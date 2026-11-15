"""Sign ranges of erasable words, and the branches they rule out.

A `CCS X` takes one of four branches by the sign of X: >0, +0, <0, −0 (one's
complement). The CFG keeps all four. Many words never hold some of those
values: a counter loaded only with `CAF FOUR` and decremented through CCS is
never negative and never −0. This module works out, at each `CCS X`, the
signs X may hold there, and marks the CCS edges no such value takes as
infeasible (`cfg.infeasible`), which `thread_succ` then skips.

Signs: P (>0), Z (+0), N (<0), M (−0).

**Which writes reach a read.** AGC programs that never run together share
erasable (ERASABLE_ASSIGNMENTS overlays them with EQUALS), so "every value the
program ever stores in X" is useless: P32-P35 store vectors over DVCNTR. The
values at a `CCS X` in a job are those stored by
- the writes of X that reach it along sequential flow (thread edges, spawn
  edges and restart relaunch edges) without being overwritten, and
- every write of X in interrupt context, which can land at any time.
At a read in interrupt context every write of X counts.

**What a write stores**, by a short backward walk along unique predecessors:
- A after `CA/CAF K` is K's sign (a fixed constant) or the value of the
  erasable word K there (recursively); `CS` negates it;
- A after `CCS Y` is |Y| diminished by one: P or Z on every branch;
- TCF, TS, INHINT, RELINT, EXTEND and NOOP leave A alone; a BZF/BZMF branch
  says whether A is zero; where several edges arrive, their values are joined
  (a TS overflow skip arrives with A = ±1);
- INCR/AUG/DIM transform the word's own value; `DXCH` from a `DCA` constant
  stores the constant. Anything else (arithmetic, LXCH, interpretive stores,
  indexed writes) may store any sign. An interpretive store may write up to six
  words from its base (its width depends on the interpreter mode, not
  tracked), an indexed write sixteen.

**TS overflow skips.** `TS` skips the next word only if A holds an overflow,
which needs arithmetic (AD, SU, ADS, DAS) since A was last loaded. A TS whose
A comes from a load (CA, CS, CCS, XCH, DCA ...) never skips, and that edge is
marked infeasible too.

Words the crew can load through a noun (named in the Pinball noun tables) may
hold any sign. Assumptions: values before the first write (fresh start) and
the ground's erasable loads (uplink V71, V21 N01) are not modelled; another *job*
writing X while this one runs is not modelled (interrupts are); words below 61
(registers, counters) are not refined.
"""

from __future__ import annotations

from collections import deque

from .. import words as W
from ..lift.cfg import CFG, NodeId
from ..lift.effects import all_effects, erasable_of

P, Z, N, M = "P", "Z", "N", "M"
ALL = frozenset("PZNM")
NEG = {P: N, N: P, Z: M, M: Z}
CCS_SIGN = {"ccs+1": P, "ccs+2": Z, "ccs+3": N, "ccs+4": M}
A_PRESERVING = {"TCF", "TS", "INHINT", "RELINT", "EXTEND", "NOOP"}
RANGED_TAINT = 16          # words after an indexed write's base that it may hit
INTERP_TAINT = 6           # interpretive store: up to a vector


def sign_of(v: int) -> str:
    v &= 0o77777
    if v == 0:
        return Z
    if v == 0o77777:
        return M
    return N if v & 0o40000 else P


def crew_loadable(prog) -> set[int]:
    """Erasable words the crew can load through a noun (V21-V25): the words the
    Pinball noun tables name, and the next two (three-component nouns)."""
    out: set[int] = set()
    for w in prog.words.values():
        if w.line is not None and w.line.file == "PINBALL_NOUN_TABLES.agc" and \
                w.kind in ("const", "adrcon") and w.target is not None and w.target < 0o4000:
            out.update(range(w.target, w.target + 3))
    return out


def _neg(s: frozenset) -> frozenset:
    return frozenset(NEG[x] for x in s)


class SignRanges:
    def __init__(self, cfg: CFG, threads=None, extra_edges=()):
        """threads: conc.threads.Threads (contexts); extra_edges: (src, dst) node
        pairs of sequential flow outside the CFG (restart relaunch edges)."""
        from ..restart.dataflow import SPAWN_SERVICES, in_layer, thread_succ
        self.cfg = cfg
        self.prog = cfg.prog
        self.threads = threads
        self.eff = all_effects(cfg)
        cfg.infeasible = set(getattr(cfg, "infeasible", set()))
        self.raw_preds = self._preds()
        self.ts_skips = self._prune_ts_skips()
        self.raw_preds = self._preds()
        # reverse sequential flow
        self.rev: dict[NodeId, list[tuple[NodeId, str]]] = {}
        for nid in cfg.nodes:
            if in_layer(cfg, nid):
                continue
            for e in thread_succ(cfg, nid):
                self.rev.setdefault(e.dst, []).append((nid, e.kind))
            for ev in cfg.nodes[nid].events:
                if ev.service in SPAWN_SERVICES and ev.target is not None:
                    t = cfg.node_at(ev.target)
                    if t is not None:
                        self.rev.setdefault(t, []).append((nid, "spawn"))
        for a, b in extra_edges:
            self.rev.setdefault(b, []).append((a, "relaunch"))
        # writers of each word: (node, kills)
        self.writers: dict[int, list[tuple[NodeId, bool]]] = {}
        for nid, n in cfg.nodes.items():
            e = self.eff[nid]
            if n.kind == "interp":
                for a in sorted(e.writes):
                    for x in range(a, a + INTERP_TAINT):
                        self.writers.setdefault(x, []).append((nid, x == a))
            else:
                for a in e.writes:
                    self.writers.setdefault(a, []).append((nid, True))
            for a in e.ranged_writes:
                for x in range(a, a + RANGED_TAINT):
                    self.writers.setdefault(x, []).append((nid, False))
        self.crew = crew_loadable(self.prog)
        self._wset = {x: {w for w, _ in ws} for x, ws in self.writers.items()}
        self._kill = {x: {w for w, k in ws if k} for x, ws in self.writers.items()}
        self._callee_reach: dict[NodeId, set | None] = {}
        self._val: dict[tuple[int, NodeId], frozenset] = {}
        self.stats_ = {"queries": 0, "gave_up": 0}

    def _preds(self):
        preds: dict[NodeId, list] = {}
        inf = self.cfg.infeasible
        for nid, n in self.cfg.nodes.items():
            for i, e in enumerate(n.succ):
                if e.dst is not None and (nid, i) not in inf:
                    preds.setdefault(e.dst, []).append((nid, e))
        return preds

    # --- TS overflow skips ------------------------------------------------
    def _may_overflow(self, nid: NodeId) -> bool:
        """May A hold an overflow when this node runs?"""
        cur = nid
        for _ in range(10):
            ps = self.raw_preds.get(cur, [])
            if len(ps) != 1:
                return True
            p, e = ps[0]
            if e.kind not in ("fall", "branch"):
                return True
            n = self.cfg.nodes[p]
            if n.kind != "basic":
                return True
            op = n.op
            if op in ("CA", "CS", "CCS", "XCH", "DCA", "DCS", "TS", "DXCH", "MP", "DV", "LXCH") \
                    and not (op in ("XCH", "DXCH", "LXCH") and n.instr.k in (0, 1)):
                if op == "LXCH":
                    cur = p
                    continue          # A unchanged
                return False
            if op in ("INHINT", "RELINT", "EXTEND", "TCF", "INDEX", "MASK", "NOOP", "INCR", "AUG", "DIM"):
                if op in ("INCR", "AUG", "DIM") and n.instr.k == 0:
                    return True
                cur = p
                continue
            return True
        return True

    def _prune_ts_skips(self) -> int:
        k = 0
        for nid, n in self.cfg.nodes.items():
            if n.kind != "basic" or n.op != "TS" or n.indexed:
                continue
            for i, e in enumerate(n.succ):
                if e.kind == "skip" and e.note == "overflow" and not self._may_overflow(nid):
                    self.cfg.infeasible.add((nid, i))
                    k += 1
        return k

    # --- local evaluation -------------------------------------------------
    def _unique_pred(self, nid: NodeId):
        ps = self.raw_preds.get(nid, [])
        if len(ps) != 1:
            return None, None
        return ps[0]

    def a_before(self, nid: NodeId, depth: int = 0) -> frozenset:
        """Signs A may hold just before nid executes (union over predecessors)."""
        if depth > 12:
            return ALL
        ps = self.raw_preds.get(nid, [])
        if not ps or len(ps) > 4:
            return ALL
        out = frozenset()
        for p, e in ps:
            out |= self._a_via(p, e, depth)
            if out == ALL:
                break
        return out

    def _a_via(self, p: NodeId, e, depth: int) -> frozenset:
        if e.kind not in ("fall", "branch", "skip"):
            return ALL
        n = self.cfg.nodes[p]
        if n.kind != "basic" or n.indexed:
            return ALL
        op = n.op
        if e.kind == "skip" and e.note == "overflow":
            return frozenset((P, N))               # TS skipped on overflow: A = ±1
        if op == "CCS":
            return frozenset((P, Z))
        if op in A_PRESERVING:
            return self.a_before(p, depth + 1)
        if op in ("BZF", "BZMF"):
            s = self.a_before(p, depth + 1)
            zero = frozenset((Z, M)) if op == "BZF" else frozenset((Z, M, N))
            return s & zero if e.kind == "branch" else s - zero
        if op in ("CA", "CS"):
            v = self._operand(p, depth)
            return _neg(v) if op == "CS" else v
        return ALL

    def _operand(self, nid: NodeId, depth: int) -> frozenset:
        n = self.cfg.nodes[nid]
        w = self.prog.word(nid[0])
        k = n.instr.k
        if k >= 0o2000:
            loc = self.cfg._target_loc(nid[0], k, w.target)
            v = self.prog.value(loc) if loc is not None else None
            return frozenset(sign_of(v)) if v is not None else ALL
        addr = erasable_of(k, w.ebank)
        if addr is None:
            return ALL
        return self.value_at(addr, nid, depth + 1)

    def _const_pair(self, nid: NodeId) -> tuple[int, int] | None:
        p, e = self._unique_pred(nid)
        if p is None or e.kind != "fall":
            return None
        n = self.cfg.nodes[p]
        if n.op == "EXTEND":
            return self._const_pair(p)
        if n.op == "DCA" and n.instr.k >= 0o2000:
            w = self.prog.word(p[0])
            loc = self.cfg._target_loc(p[0], n.instr.k, w.target)
            if loc is not None:
                a, b = self.prog.value(loc), self.prog.value(loc + 1)
                if a is not None and b is not None:
                    return a, b
        return None

    def stored(self, nid: NodeId, addr: int, depth: int = 0) -> frozenset:
        """Signs node nid may store into addr."""
        if depth > 12:
            return ALL
        n = self.cfg.nodes[nid]
        if n.kind != "basic" or n.indexed or addr not in self.eff[nid].writes:
            return ALL
        op = n.op
        w = self.prog.word(nid[0])
        k = erasable_of(n.instr.k, w.ebank)
        if op in ("TS", "XCH") and k == addr:
            return self.a_before(nid, depth + 1)
        if op == "DXCH" and addr in (k, k + 1):
            c = self._const_pair(nid)
            if c is None:
                return ALL
            return frozenset(sign_of(c[0] if addr == k else c[1]))
        if op in ("INCR", "AUG", "DIM") and k == addr:
            old = self.value_at(addr, nid, depth + 1)
            out = set()
            for s in old:
                if op == "INCR":
                    out |= {P: {P}, Z: {P}, N: {N, M}, M: {P}}[s]
                elif op == "AUG":
                    out |= {P: {P}, Z: {P}, N: {N}, M: {N}}[s]
                else:
                    out |= {P: {P, Z}, Z: {Z}, N: {N, M}, M: {M}}[s]
            return frozenset(out)
        return ALL

    # --- reaching writes --------------------------------------------------------
    def callee_reach(self, entry: NodeId) -> set | None:
        """Nodes a callee may run before returning, along thread edges (OS
        services and the display layer stand in by their conventions: they
        write their own words, not the caller's). None if too large."""
        from ..restart.dataflow import reach
        if entry in self._callee_reach:
            return self._callee_reach[entry]
        r = reach(self.cfg, entry, limit=6000)
        res = r if len(r) < 6000 else None
        self._callee_reach[entry] = res
        return res

    def reaching(self, addr: int, nid: NodeId, limit: int = 20000) -> set | None:
        """Writers of addr that reach nid along sequential flow (None: gave up)."""
        wset = self._wset.get(addr, set())
        kill = self._kill.get(addr, set())
        out: set[NodeId] = set()
        seen = {nid}
        dq = deque([nid])
        cfg = self.cfg
        while dq:
            if len(seen) > limit:
                return None
            v = dq.popleft()
            for u, kind in self.rev.get(v, ()):
                if kind == "ret":
                    for e in cfg.nodes[u].succ:
                        if e.kind == "call" and e.dst is not None:
                            r = self.callee_reach(e.dst)
                            if r is None:
                                return None
                            out |= r & wset
                if u in seen:
                    continue
                seen.add(u)
                if u in wset:
                    out.add(u)
                    if u in kill:
                        continue
                dq.append(u)
        return out

    def value_at(self, addr: int, nid: NodeId, depth: int = 0) -> frozenset:
        """Signs erasable word addr may hold just before nid executes."""
        key = (addr, nid)
        if key in self._val:
            return self._val[key]
        if addr < 0o61 or depth > 8 or addr not in self.writers or addr in self.crew:
            return ALL
        self._val[key] = ALL                    # in progress (cycles): unknown
        self.stats_["queries"] += 1
        th = self.threads
        if th is not None and th.in_job(nid) and not th.in_rupt(nid):
            defs = self.reaching(addr, nid)
            if defs is None:
                self.stats_["gave_up"] += 1
                return ALL
            defs |= {w for w in self._wset[addr] if th.in_rupt(w)}
        else:
            defs = set(self._wset[addr])
        if not defs:
            return ALL
        s = frozenset()
        for d in defs:
            s |= self.stored(d, addr, depth + 1)
            if s == ALL:
                break
        self._val[key] = s
        return s

    # --- pruning ---------------------------------------------------------------
    def prune(self) -> list[tuple[NodeId, str, int]]:
        """Mark CCS edges no value of their word takes; return (node, branch, word)."""
        cfg = self.cfg
        out = []
        for nid, n in sorted(cfg.nodes.items()):
            if n.kind != "basic" or n.op != "CCS" or n.indexed:
                continue
            w = self.prog.word(nid[0])
            addr = erasable_of(n.instr.k, w.ebank)
            if addr is None or addr < 0o61:
                continue
            # only program threads: OS internals index their own tables beyond the
            # taint range, and code outside any thread (self-check) reads crew loads
            if self.threads is not None and not self.threads.kinds.get(nid):
                continue
            s = self.value_at(addr, nid)
            if s == ALL or not s:
                continue
            for i, e in enumerate(n.succ):
                sg = CCS_SIGN.get(e.note)
                if sg is not None and sg not in s:
                    cfg.infeasible.add((nid, i))
                    out.append((nid, e.note, addr))
        self.pruned = out
        return out

    def stats(self) -> dict:
        return {"ts_overflow_skips_pruned": self.ts_skips,
                "ccs_branches_pruned": len(getattr(self, "pruned", ())),
                "ccs_nodes_refined": len({n for n, _, _ in getattr(self, "pruned", ())}),
                "crew_loadable_words": len(self.crew),
                **self.stats_}
