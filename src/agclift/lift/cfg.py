"""Control-flow graph over basic and interpretive code.

Every code word in the rope gets a node (interpretive opcode words get one
node per opcode). Edges are computed locally from the decoded instruction, the
assembler's provenance, and the calling conventions, so the graph covers all
code, not just what is reachable from some entry.

Edge kinds:
  fall      next instruction
  branch    conditional or unconditional jump
  skip      CCS skip, TS overflow skip
  call      to a subroutine entry (the matching return points get `ret` edges)
  return    to the caller (RVQ, TC Q, a jump through a saved QPRET); no target
  ret       from a call site to where the callee comes back
  table     one target of an INDEX-modified jump
  interp    basic code entering the interpreter (TC INTPRET)
  exit      interpretive EXIT back to basic code
  rtb       interpretive RTB to a basic routine (returns via DANZIG)

Places the builder could not resolve are recorded in `unresolved`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property

from ..asm import tables as T
from .conventions import CONVENTIONS, Conv, phaschng_inline, poly_inline
from .decode import FB, Instr, L, Q, Z, A, decode, agrees
from .program import BANK_WORDS, Program, bank_of, fmt_loc, loc_of_fixed_pseudo

NodeId = tuple[int, int]     # (loc, sub): sub is 0, or 1 for the second opcode of an interpretive word

INTERRUPT_VECTORS = {
    0o4000: "GOJAM", 0o4004: "T6RUPT", 0o4010: "T5RUPT", 0o4014: "T3RUPT", 0o4020: "T4RUPT",
    0o4024: "KEYRUPT1", 0o4030: "KEYRUPT2", 0o4034: "UPRUPT", 0o4040: "DOWNRUPT",
    0o4044: "RADARUPT", 0o4050: "HANDRUPT",
}

QPRET = 42                   # the interpreter's return address, in the work area

# Interpretive control ops.
I_GOTO = {"GOTO"}
I_CALL = {"CALL", "CALRB"}
I_RETURN = {"RVQ", "ITCQ"}
I_EXIT = {"EXIT"}
I_RTB = {"RTB"}
I_BRANCH1 = {"BZE", "BPL", "BMN", "BHIZ", "BOV", "BOVB", "TIX,1", "TIX,2"}
I_FLAGBRANCH = {"BON", "BOFF", "BOF", "BONCLR", "BOFCLR", "BONSET", "BOFSET", "BONINV", "BOFINV"}
I_FLAGGOTO = {"SETGO", "CLRGO", "INVGO"}
I_COMPUTED = {"CGOTO", "CGOTO*", "CCALL", "CCALL*"}
I_FLAGOPS = {"SET", "CLEAR", "CLR", "INVERT"} | I_FLAGBRANCH | I_FLAGGOTO


@dataclass
class Edge:
    dst: NodeId | None       # None: target unknown
    kind: str
    note: str = ""


@dataclass
class Event:
    """A service request or phase change made at a node."""
    service: str
    target: int | None = None        # loc of the job/task/routine requested
    args: tuple[int, ...] = ()       # inline argument words
    inline_locs: tuple[int, ...] = ()


@dataclass
class Node:
    id: NodeId
    kind: str                         # basic | interp
    op: str                           # mnemonic or interpretive opcode
    instr: Instr | None = None
    operands: list[int] = field(default_factory=list)   # interpretive operand word locs
    succ: list[Edge] = field(default_factory=list)
    callee: str | None = None         # convention name for calls into known routines
    events: list[Event] = field(default_factory=list)
    modes: frozenset = frozenset()    # interp: MPAC modes it may start in (interp.modes); empty: not analysed
    indexed: bool = False             # basic: modified by a preceding INDEX

    @property
    def loc(self) -> int:
        return self.id[0]


STORES = ("TS", "XCH", "DXCH", "LXCH", "QXCH", "ADS", "DAS", "INCR", "AUG", "DIM")


class CFG:
    def __init__(self, prog: Program):
        self.prog = prog
        self.nodes: dict[NodeId, Node] = {}
        self.unresolved: list[tuple[NodeId, str]] = []
        self.decode_mismatch: list[int] = []
        self._writers: dict[int, list[int]] | None = None
        self._skips: dict[int, set[int]] = {}
        self._build()

    # ---- helpers ----

    def node_at(self, loc: int) -> NodeId | None:
        """Entry node for a code location (first opcode for interpretive words)."""
        if (loc, 0) in self.nodes:
            return (loc, 0)
        return None

    def _target_loc(self, site: int, k: int, prov_target: int | None) -> int | None:
        """Where a basic instruction's 12-bit address field points in fixed memory."""
        if 0o4000 <= k <= 0o7777:
            return (k // 0o2000) * BANK_WORDS + (k % 0o2000)
        if 0o2000 <= k <= 0o3777:
            b = bank_of(site)
            if b not in (2, 3):
                return b * BANK_WORDS + (k - 0o2000)
            # fixed-fixed code reaching into a switched bank: trust the source symbol
            if prov_target is not None:
                return loc_of_fixed_pseudo(prov_target)
        return None

    def _first_code(self, start: int, limit: int = 8) -> int | None:
        for d in range(limit):
            w = self.prog.word(start + d)
            if w is None:
                return None
            if w.kind in ("basic", "interp_op", "store"):
                return start + d
        return None

    def _const_target(self, loc: int) -> int | None:
        """Fixed location that the constant word at `loc` (CADR, 2CADR, ADRES...) names."""
        w = self.prog.word(loc)
        if w is None or w.target is None:
            return None
        return loc_of_fixed_pseudo(w.target)

    def _a_source(self, site: int) -> int | None:
        """If A was just loaded from a fixed constant (CAF/CA c, or EXTEND; DCA c), return c's loc."""
        p = self.prog.word(site - 1)
        if p is None or p.kind != "basic":
            return None
        i = decode(p.value, p.extend)
        if i.op in ("CA", "DCA") and p.target is not None:
            return loc_of_fixed_pseudo(p.target)
        return None

    # ---- construction ----

    def _build(self) -> None:
        words = self.prog.words
        # Return cells: erasable words a QXCH saves Q into. `TC cell` then
        # returns through the saved address (e.g. "EXTEND; QXCH RTRN ... TC RTRN").
        self.return_cells: set[int] = set()
        for w in words.values():
            if w.kind == "basic" and w.extend:
                i = decode(w.value, True)
                if i.op == "QXCH":
                    self.return_cells.add(i.k)
        for loc in sorted(words):
            w = words[loc]
            if w.kind == "basic":
                self._basic(loc)
            elif w.kind == "interp_op":
                self._interp_word(loc)
            elif w.kind == "store":
                self._store_word(loc)
        # Edges into data cannot be taken at run time (a CCS whose operand is never
        # negative, a TS that cannot overflow, a callee that never returns there).
        # Drop them, but keep a record.
        self.pruned: list[tuple[NodeId, Edge]] = []
        for n in self.nodes.values():
            keep = []
            for e in n.succ:
                if e.dst is not None and e.dst not in self.nodes:
                    self.pruned.append((n.id, e))
                else:
                    keep.append(e)
            n.succ = keep

    def _add(self, n: Node) -> Node:
        self.nodes[n.id] = n
        return n

    def _basic(self, loc: int) -> None:
        w = self.prog.word(loc)
        i = decode(w.value, w.extend)
        if (not agrees(i, w.operator) and not w.indexed and get_numeric(w.operator) is None
                and not w.operator.startswith("-")):
            self.decode_mismatch.append(loc)
        n = self._add(Node((loc, 0), "basic", i.op, i, indexed=w.indexed))
        nxt = (loc + 1, 0)
        op = i.op
        if n.indexed and op == "CCS" and w.operator == "TCF":
            op = n.op = "TCF"           # `INDEX WHICH; TCF 13`: the small address decodes as CCS
        if n.indexed and op in ("TC", "TCF"):
            self._jump_table(n, loc, i, w)
            if op == "TC":
                n.succ.append(Edge((loc + 1, 0), "ret"))
            return
        if op in ("INHINT", "RELINT", "EXTEND"):
            n.succ.append(Edge(nxt, "fall"))
        elif op == "RETURN":
            n.succ.append(Edge(None, "return"))
        elif op == "RESUME":
            n.succ.append(Edge(None, "rupt_return"))
        elif op == "EDRUPT":
            n.succ.append(Edge(None, "edrupt"))
        elif op == "TC":
            self._tc(n, loc, i, w)
        elif op == "TCF":
            self._tcf(n, loc, i, w)
        elif op == "CCS":
            for d in range(1, 5):
                n.succ.append(Edge((loc + d, 0), "skip" if d > 1 else "fall", f"ccs+{d}"))
        elif op in ("BZF", "BZMF"):
            t = self._target_loc(loc, i.k, w.target)
            n.succ.append(Edge(nxt, "fall"))
            n.succ.append(Edge((t, 0) if t is not None else None, "branch"))
            if t is None:
                self.unresolved.append((n.id, f"{op} target {i.k:04o}"))
        elif op == "TS":
            if i.k == Z:
                n.succ.append(Edge(None, "computed", "TS Z"))
                self.unresolved.append((n.id, "TS Z"))
            else:
                n.succ.append(Edge(nxt, "fall"))
                n.succ.append(Edge((loc + 2, 0), "skip", "overflow"))
        elif op == "DXCH" and i.k in (Z, FB):
            self._dxch_jump(n, loc, i)
        elif op == "XCH" and i.k == Z:
            n.succ.append(Edge(None, "computed", "XCH Z"))
            self.unresolved.append((n.id, "XCH Z"))
        else:
            n.succ.append(Edge(nxt, "fall"))

    def _jump_table(self, n: Node, loc: int, i: Instr, w) -> None:
        base = self._target_loc(loc, i.k, w.target)
        if base is None and (tables := self._index_values(loc)):
            # the table's address is in the index word: one target per table stored there
            starts = sorted({s for _, s in tables})
            for v, start in sorted(tables):
                t = self._target_loc(loc, (v + i.k) & 0o7777, None)
                # an entry outside the table the constant names belongs to another
                # program's table (P41 has entries 5-12 only: its base is P41TABLE -5)
                if t is not None and max((s for s in starts if s <= t), default=None) == start:
                    n.succ.append(Edge((t, 0), "table", "address in the index word"))
            return
        if base is None:
            n.succ.append(Edge(None, "table", "unresolved base"))
            self.unresolved.append((n.id, "indexed jump with unknown base"))
            return
        if (counts := self._negative_index(loc)):
            for v in counts:                    # CCS left |X|-1, COM negated it
                n.succ.append(Edge((base - (v - 1), 0), "table", "negative index"))
            return
        # Entries are consecutive transfer instructions at the base.
        k = 0
        while k < 64:
            e = self.prog.word(base + k)
            if e is not None and e.kind != "basic" and k > 0 and self._is_call(base + k - 1) \
                    and self._is_call(base + k + 1):
                k += 1                          # an argument: `TC INITREAD; OCT 16; TC INITREAD ...`
                continue
            if e is None or e.kind != "basic":
                break
            ei = decode(e.value, e.extend)
            if ei.op not in ("TC", "TCF", "RETURN", "CA", "CAF", "CS", "CCS", "OCT") and k > 0:
                break
            n.succ.append(Edge((base + k, 0), "table"))
            k += 1
            if ei.op not in ("TC", "TCF"):
                break
        if k == 0:
            n.succ.append(Edge((base, 0), "table"))

    def _is_call(self, loc: int) -> bool:
        w = self.prog.word(loc)
        return w is not None and w.kind == "basic" and w.operator == "TC"

    def _stores(self, target: int) -> list[int]:
        """Locations of the basic instructions that write an erasable word by name."""
        if self._writers is None:
            self._writers = {}
            for a, w in self.prog.words.items():
                if w.kind == "basic" and w.target is not None and w.target < 0o4000 \
                        and decode(w.value, w.extend).op in STORES:
                    self._writers.setdefault(w.target, []).append(a)
        return self._writers.get(target, [])

    def _negative_index(self, loc: int) -> list[int]:
        """|X| for the negative constants stored in X (`CS VB97DEX; TS DISPDEX`), at a
        jump by a negative word: `CCS X; ..; ..; COM; INDEX A; TCF base`. Other
        stores in X (not constant) are not followed."""
        def op(a):
            w = self.prog.word(a)
            return decode(w.value, w.extend) if w is not None and w.kind == "basic" else None
        ix, a = op(loc - 1), loc - 2
        if ix is None or ix.op != "INDEX" or ix.k != A:
            return []
        while (i := op(a)) is not None and i.op in ("RELINT", "INHINT"):
            a -= 1
        if i is None or i.op != "CS" or i.k != A or (c := op(a - 3)) is None or c.op != "CCS":
            return []
        x, out = self.prog.word(a - 3).target, set()
        for s in self._stores(x) if x is not None and x >= 0o60 else ():
            src, w = op(s - 1), self.prog.word(s - 1)
            if op(s).op == "TS" and src is not None and src.op == "CS" and w.target is not None and w.target >= 0o4000:
                v = self.prog.value(loc_of_fixed_pseudo(w.target))
                if v is not None and 0 < v < 0o40000:
                    out.add(v)
        return sorted(out)

    def _index_values(self, loc: int) -> set[tuple[int, int]] | None:
        """Every (value, table start) the word that indexes the jump at `loc` can hold,
        if the program only ever stores table addresses there (`CAF P40ADRES; TS WHICH`)."""
        ix = self.prog.word(loc - 1)
        if ix is None or ix.operator not in ("INDEX", "NDX") or ix.target is None \
                or not 0o60 <= ix.target < 0o4000:
            return None
        out = set()
        for a in self._stores(ix.target):
            src = self._a_source(a) if decode(self.prog.word(a).value, self.prog.word(a).extend).op == "TS" else None
            v = self.prog.value(src) if src is not None else None
            start = self.prog.fixed_symbols.get(self.prog.word(src).operand) if v is not None else None
            if start is None:
                return None
            out.add((v, start))
        return out or None

    def _dxch_jump(self, n: Node, loc: int, i: Instr) -> None:
        src = self._a_source(loc)
        tgt = self._const_target(src) if src is not None else None
        if tgt is not None:
            n.succ.append(Edge((tgt, 0), "branch", "DTCB" if i.k == Z else "DTCF"))
        else:
            n.succ.append(Edge(None, "computed", "DXCH Z/FB"))
            self.unresolved.append((n.id, "DXCH Z/FB with unknown A,L"))

    def _conv_for(self, w, target: int | None) -> Conv | None:
        c = CONVENTIONS.get(w.operand)
        if c is None and target is not None:
            for name in self.prog.labels_at.get(target, ()):
                if name in CONVENTIONS:
                    return CONVENTIONS[name]
        return c

    def _tc(self, n: Node, loc: int, i: Instr, w) -> None:
        if i.k in (A, L):
            n.succ.append(Edge(None, "computed", f"TC {'A' if i.k == A else 'L'}"))
            n.succ.append(Edge((loc + 1, 0), "ret", "assumed"))
            self.unresolved.append((n.id, "TC A/L"))
            return
        target = self._target_loc(loc, i.k, w.target)
        if target is None and i.k in self.return_cells:
            n.succ.append(Edge(None, "return", f"TC {i.k:04o} (saved Q)"))
            return
        if target is None:
            # into erasable: GOLOC-style code built at run time, or a computed address
            n.succ.append(Edge(None, "erasable_call", f"TC {i.k:04o}"))
            n.succ.append(Edge((loc + 1, 0), "ret", "assumed"))
            self.unresolved.append((n.id, f"TC into erasable {i.k:04o}"))
            return
        conv = self._conv_for(w, target)
        if conv is None:
            n.succ.append(Edge((target, 0), "call"))
            r = self._first_code(loc + 1)
            if r is not None:
                n.succ.append(Edge((r, 0), "ret"))
            for d in self._skip_returns(target):
                if (loc + 1 + d) != r:
                    n.succ.append(Edge((loc + 1 + d, 0), "ret", f"returns {d} further on"))
            return
        n.callee = conv.name
        self._apply_conv(n, loc, conv, target, call=True)

    def _skip_returns(self, target: int) -> set[int]:
        """How many words past the call a routine may return: `INCR Q; TC Q` skips one
        (CAGETSTQ), `INDEX Q; TC 2` two. Follows the routine until it calls, saves or
        changes Q otherwise."""
        if target in self._skips:
            return self._skips[target]
        out, seen, todo = set(), set(), [(target, 0)]
        while todo and len(seen) < 200:
            loc, d = todo.pop()
            w = self.prog.word(loc)
            if (loc, d) in seen or d > 3 or w is None or w.kind != "basic":
                continue
            seen.add((loc, d))
            i = decode(w.value, w.extend)
            if i.op == "RETURN":
                out.add(d)
            if i.op == "INDEX" and i.k == Q:
                t = self.prog.word(loc + 1)
                j = decode(t.value, t.extend) if t is not None and t.kind == "basic" else None
                if j is not None and j.op in ("TC", "TCF") and j.k < 4:
                    out.add(d + j.k)
                    continue
            if i.op in ("RETURN", "TC", "RESUME", "EDRUPT") or w.indexed and i.op in ("TCF", "BZF", "BZMF"):
                continue
            if i.op == "INCR" and i.k == Q:
                todo.append((loc + 1, d + 1))
                continue
            if i.k in (Q, Z) and i.op in STORES or i.op == "DXCH" and i.k in (1, 4):
                continue
            if i.op in ("TCF", "BZF", "BZMF"):
                t = self._target_loc(loc, i.k, w.target)
                if t is not None:
                    todo.append((t, d))
            if i.op != "TCF":
                todo += [(loc + j, d) for j in {"CCS": (1, 2, 3, 4), "TS": (1, 2)}.get(i.op, (1,))]
        self._skips[target] = out - {0}
        return self._skips[target]

    def _tcf(self, n: Node, loc: int, i: Instr, w) -> None:
        target = self._target_loc(loc, i.k, w.target)
        if target is None:
            n.succ.append(Edge(None, "computed", f"TCF {i.k:04o}"))
            self.unresolved.append((n.id, f"TCF {i.k:04o}"))
            return
        conv = self._conv_for(w, target)
        n.succ.append(Edge((target, 0), "branch"))
        if conv is not None and conv.returns is None and conv.service:
            n.callee = conv.name
            n.events.append(Event(conv.service))

    def _inline_count(self, conv: Conv, loc: int) -> int:
        if isinstance(conv.inline, int):
            return conv.inline
        w1 = self.prog.value(loc + 1) or 0
        if conv.inline == "phaschng":
            return phaschng_inline(w1)
        if conv.inline == "2phschng":
            w2 = self.prog.value(loc + 2) or 0
            return 1 + phaschng_inline(w2)
        if conv.inline == "poly":
            return poly_inline(w1)
        raise ValueError(conv.inline)

    def _apply_conv(self, n: Node, loc: int, conv: Conv, target: int, call: bool) -> None:
        k = self._inline_count(conv, loc)
        after = loc + 1 + k
        args = tuple(self.prog.value(loc + 1 + j) or 0 for j in range(k))
        inl = tuple(loc + 1 + j for j in range(k))
        returns = conv.returns
        if conv.kind in ("bankcall", "jump"):
            callee = self._const_target(loc + 1)
            cw = self.prog.word(loc + 1)
            cconv = CONVENTIONS.get(cw.operand) if cw is not None else None
            if callee is None:
                n.succ.append(Edge(None, "computed", conv.name))
                self.unresolved.append((n.id, f"{conv.name} with unknown CADR"))
            else:
                n.succ.append(Edge((callee, 0), "call" if conv.kind == "bankcall" else "branch"))
                if cconv is not None:
                    n.callee = cconv.name
                    if cconv.service:
                        n.events.append(Event(cconv.service, callee))
                    if conv.kind == "bankcall":
                        returns = cconv.returns
            if conv.kind == "jump":
                returns = None
        elif conv.kind in ("swcall", "bankjump"):
            src = self._a_source(loc)
            callee = self._const_target(src) if src is not None else None
            n.succ.append(Edge((callee, 0) if callee is not None else None,
                               "call" if conv.kind == "swcall" else "branch", conv.name))
            if callee is None:
                self.unresolved.append((n.id, f"{conv.name} with CADR in A unknown"))
        elif conv.kind == "dxchz":
            n.succ.append(Edge(None, "computed", conv.name))
            self.unresolved.append((n.id, conv.name))
        elif conv.kind == "interp":
            n.succ.append(Edge((after, 0), "interp"))
        elif conv.kind == "danzig":
            n.succ.append(Edge(None, "danzig"))
        else:
            n.succ.append(Edge((target, 0), "call"))
        if conv.service:
            tgt = None
            if conv.service in ("waitlist", "longcall", "novac", "findvac", "twiddle", "killtask") and k:
                tgt = self._const_target(loc + 1)
            elif conv.service in ("jobsleep", "jobwake", "vardelay"):
                src = self._a_source(loc)
                tgt = self._const_target(src) if src is not None else None
            n.events.append(Event(conv.service, tgt, args, inl))
        if returns is not None:
            for r in returns:
                n.succ.append(Edge((after + r, 0), "ret"))

    # ---- interpretive ----

    def _interp_word(self, loc: int) -> None:
        w = self.prog.word(loc)
        names = w.interp or (w.operator,)
        ops = [T.INTERP.get(nm) for nm in names]
        nops = [o.nops if o else 0 for o in ops]
        # Operands actually present: an omitted operand means the op uses the
        # push-down list, and the next word is already the next opcode word.
        count = 0
        while count < sum(nops):
            ow = self.prog.word(loc + 1 + count)
            if ow is None or ow.kind != "interp_operand":
                break
            count += 1
        operands = [loc + 1 + j for j in range(count)]
        after = loc + 1 + count
        split = [operands[:nops[0]], operands[nops[0]:]]
        for sub, nm in enumerate(names):
            nxt = (loc, 1) if sub == 0 and len(names) > 1 else (after, 0)
            node = self._add(Node((loc, sub), "interp", nm, operands=split[sub]))
            self._interp_edges(node, nm, split[sub], nxt, after)

    def _operand_target(self, oloc: int) -> tuple[int | None, bool]:
        """Fixed target of an interpretive address operand, and whether it is indirect."""
        w = self.prog.word(oloc)
        if w is None or w.target is None:
            return None, False
        t = loc_of_fixed_pseudo(w.target)
        if t is None:
            return None, True     # erasable operand: transfer through the address stored there
        return t, False

    @cached_property
    def saved_returns(self) -> set[int]:
        """Words that hold a return address: QPRET, and what STQ saves it in. A transfer
        through one (`GOTO QSAVE`, `STCALL X / QSAVE`) returns to this routine's caller."""
        out = {QPRET}
        for w in self.prog.words.values():
            if w.kind == "interp_operand" and w.target is not None:
                slots = [nm for nm in w.interp for _ in range(T.INTERP[nm].nops if nm in T.INTERP else 0)]
                if 0 <= w.slot < len(slots) and slots[w.slot] in ("STQ", "ITA"):
                    out.add(w.target)
        return out

    @cached_property
    def _index_targets(self) -> dict[tuple[int, str], list[int]]:
        """(index register, source file) -> code addresses AXT puts there, for `GOTO X1`."""
        out: dict = {}
        for w in self.prog.words.values():
            if w.kind != "interp_operand" or w.target is None:
                continue
            slots = [nm for nm in w.interp for _ in range(T.INTERP[nm].nops if nm in T.INTERP else 0)]
            nm = slots[w.slot] if 0 <= w.slot < len(slots) else ""
            t = loc_of_fixed_pseudo(w.target)
            tw = self.prog.word(t) if t is not None else None
            if nm in ("AXT,1", "AXT,2") and tw is not None and tw.kind in ("interp_op", "store"):
                out.setdefault((QPRET - 4 + (nm[-1] == "2"), w.line.file), []).append(t)
        return {k: sorted(set(v)) for k, v in out.items()}

    def _returns(self, oloc: int | None) -> bool:
        w = self.prog.word(oloc) if oloc is not None else None
        return w is not None and w.kind == "interp_operand" and w.target in self.saved_returns

    def _interp_edges(self, node: Node, nm: str, opnds: list[int], nxt: NodeId, after: int) -> None:
        opnds = list(opnds) + [None, None]
        def tgt_edge(oloc: int | None, kind: str) -> None:
            w = self.prog.word(oloc) if oloc is not None else None
            via = self._index_targets.get((w.target, w.line.file), []) if w is not None else []
            node.succ.extend(Edge((t, 0), "table", f"{nm} through an index register") for t in via)
            if self._returns(oloc):
                node.succ.append(Edge(None, "return", f"{nm} through a saved QPRET"))
            if via or self._returns(oloc):
                return
            if oloc is None:
                node.succ.append(Edge(None, "computed", f"{nm} push-down"))
                self.unresolved.append((node.id, f"interpretive {nm} target from push-down"))
                return
            t, indirect = self._operand_target(oloc)
            if t is not None:
                node.succ.append(Edge((t, 0), kind))
            else:
                node.succ.append(Edge(None, "computed", f"{nm} {'indirect' if indirect else 'unknown'}"))
                self.unresolved.append((node.id, f"interpretive {nm} target"))

        if nm in I_GOTO:
            tgt_edge(opnds[0], "branch")
        elif nm in I_CALL:
            tgt_edge(opnds[0], "call")
            if not self._returns(opnds[0]):
                node.succ.append(Edge(nxt, "ret"))
        elif nm in I_RETURN:
            node.succ.append(Edge(None, "return"))
        elif nm in I_EXIT:
            node.succ.append(Edge((after, 0) if nxt == (after, 0) else nxt, "exit"))
        elif nm in I_RTB:
            tgt_edge(opnds[0], "rtb")
            node.succ.append(Edge(nxt, "ret"))
        elif nm in I_BRANCH1:
            node.succ.append(Edge(nxt, "fall"))
            tgt_edge(opnds[0], "branch")
        elif nm in I_FLAGBRANCH:
            node.succ.append(Edge(nxt, "fall"))
            tgt_edge(opnds[1], "branch")
        elif nm in I_FLAGGOTO:
            tgt_edge(opnds[1], "branch")
        elif nm in I_COMPUTED:
            node.succ.append(Edge(None, "computed", nm))
            if nm.startswith("CCALL"):
                node.succ.append(Edge(nxt, "ret"))
            self.unresolved.append((node.id, nm))
        else:
            node.succ.append(Edge(nxt, "fall"))

    def _store_word(self, loc: int) -> None:
        w = self.prog.word(loc)
        op = w.operator.rstrip("*")
        if op == "STORE":
            n = self._add(Node((loc, 0), "interp", "STORE"))
            n.succ.append(Edge((loc + 1, 0), "fall"))
        elif op in ("STODL", "STOVL"):
            # the load operand may be omitted (load from the push-down list)
            nw = self.prog.word(loc + 1)
            has = nw is not None and nw.kind == "interp_operand"
            n = self._add(Node((loc, 0), "interp", op, operands=[loc + 1] if has else []))
            n.succ.append(Edge((loc + 2 if has else loc + 1, 0), "fall"))
        elif op == "STCALL":
            n = self._add(Node((loc, 0), "interp", op, operands=[loc + 1]))
            if self._returns(loc + 1):
                n.succ.append(Edge(None, "return", "STCALL through a saved QPRET"))
                return
            t, _ = self._operand_target(loc + 1)
            n.succ.append(Edge((t, 0) if t is not None else None, "call"))
            if t is None:
                self.unresolved.append((n.id, "STCALL target"))
            n.succ.append(Edge((loc + 2, 0), "ret"))

    # ---- queries ----

    def stats(self) -> dict:
        kinds = Counter(e.kind for n in self.nodes.values() for e in n.succ)
        return {
            "nodes": len(self.nodes),
            "basic": sum(1 for n in self.nodes.values() if n.kind == "basic"),
            "interp": sum(1 for n in self.nodes.values() if n.kind == "interp"),
            "edges": sum(kinds.values()),
            "edge_kinds": dict(kinds),
            "unresolved": len(self.unresolved),
            "unresolved_kinds": dict(Counter(r for _, r in self.unresolved).most_common()),
            "pruned_into_data": dict(Counter(e.kind for _, e in self.pruned)),
            "decode_mismatch": len(self.decode_mismatch),
        }


def get_numeric(s: str):
    from ..asm.address import get_oct_or_dec
    return get_oct_or_dec(s)
