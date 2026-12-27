"""M4/M5 per site: which phase changes in the program can a restart tear unseen?

For every PHASCHNG/2PHSCHNG site the call runs symbolically once, with the
site's own banks. For every setting the phase flow says may be in force before
it, and every single write, the restart words at that instant are compared with
the old and the new setting. A cut is silent when the phase pair is consistent
(no alarm 1107) and RESTARTS would act on a mixture of the two.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import z3

from .. import words as W
from ..lift.emu import BB, EB, SUPERBNK
from ..restart.dataflow import thread_succ
from ..restart.relaunch import two_cadr_loc
from .checks import GROUPS, _nonneg, consistent, cuts, restart_var, table_addrs, var, view_equal
from .symex import Bound, bv, explore, norm

MEM_OPS = {"CA", "CS", "AD", "SU", "MASK", "MP", "DV", "MSU", "CCS", "INDEX", "TS", "XCH", "LXCH", "QXCH",
           "INCR", "AUG", "DIM", "ADS", "DCA", "DCS", "DXCH", "DAS"}
KINDS = {
    "wrong-code": "relaunches code that is neither the old nor the new restart point",
    "wrong-ebank": "relaunches the old restart point with the new one's EBANK",
    "class-flip": "relaunches the old job as the other kind (FINDVAC/NOVAC)",
    "stale-tbase": "times the new setting from the old TBASE",
    "torn-longbase": "times a long call from a half-written LONGBASE",
    "priority": "relaunches the old job with the new priority",
    "other": "mixes old and new restart words",
}


@dataclass
class Tear:
    kind: str
    site: int
    group: int
    prev: int | None                # site index of the setting in force before; None: any other phase
    write: str                      # last restart word written before the GOJAM
    seen: int | None                # rope loc RESTARTS would relaunch (variable restarts)
    seen_ebank: int | None
    old: int | None
    new: int | None


def _run(an, site):
    prog = an.prog
    w = prog.word(site.loc)

    def setup(s):
        s.start_at(site.loc)
        if site.loc // 1024 in (2, 3):
            s._wbank(4, 0)
        s.channels.setdefault(SUPERBNK, 0)
        s._wbank(EB, ((w.ebank or 0) & 7) << 8)
        _nonneg(s, s.init(prog.erasable("TIME1")))
    ex = explore(prog, setup, until=lambda s: s.steps > 2 and s.loc() == site.ret, max_steps=400)
    if len(ex.paths) != 1:
        raise Bound(f"{len(ex.paths)} paths at {prog.where(site.loc)}")
    return ex.paths[0].sym


def _const(sym, a):
    v = sym.peek(a)
    return v if isinstance(v, int) else None


def find_tears(an) -> tuple[list[Tear], dict]:
    prog = an.prog
    runs = [_run(an, s) for s in an.sites]
    out: list[Tear] = []
    stats = {"sites": len(runs), "pairs": 0, "cuts": 0, "silent_cuts": 0, "undecided": 0}
    addrs = sorted(table_addrs(prog))
    for i, (site, s) in enumerate(zip(an.sites, runs)):
        new = {a: s.peek(a) for a in addrs}
        steps = list(cuts(prog, s))
        for u in site.updates:
            g = u.param.group
            P, N = var(prog, "PHASE", g), var(prog, "-PHASE", g)
            names = {n: var(prog, n, g) for n in ("PHSPRDT", "PHSNAME", "PHSBB", "TBASE")}
            # None stands for a setting the flow cannot name (or an inactive group):
            # any consistent one with a different phase
            for t in [None, *sorted(t for t in an.flow.at(site.node.id, g) if isinstance(t, int))]:
                stats["pairs"] += 1
                # what the previous setting left; words it did not write stay unknown
                sub, old = [], {a: s.init(a) for a in addrs}
                for a in () if t is None else (P, N, names["PHSPRDT"], names["PHSNAME"], names["PHSBB"]):
                    v = _const(runs[t], a)
                    if v is not None:
                        sub.append((s.init(a), z3.BitVecVal(v, 15)))
                        old[a] = v
                inst = lambda e: e if isinstance(e, int) else norm(z3.substitute(bv(e, 15), *sub)) if sub else e
                pre = True
                if t is None:
                    pre = z3.And(consistent(old[P], old[N]), old[P] != bv(new[P], 15), (old[P] & 0o40000) == 0)
                nw = {a: inst(v) for a, v in new.items()}
                for wr, mem in steps:
                    stats["cuts"] += 1
                    m = {a: inst(v) for a, v in mem.items()}
                    silent = norm(z3.And(pre, consistent(m[P], m[N]), z3.Not(view_equal(prog, g, m, old)),
                                         z3.Not(view_equal(prog, g, m, nw))))
                    if silent is False:
                        continue
                    if silent is not True:
                        sol = z3.Solver()
                        sol.add(silent)
                        r = sol.check()
                        if r == z3.unknown:
                            stats["undecided"] += 1
                        if r != z3.sat:
                            continue
                    stats["silent_cuts"] += 1
                    out.append(_classify(prog, i, g, t, wr, m, old, nw, names))
    return out, stats


def _classify(prog, i, g, t, wr, m, old, new, names) -> Tear:
    f = lambda mem, n: mem[names[n]]
    phase = m[var(prog, "PHASE", g)]
    variable = isinstance(phase, int) and phase & 0o1400

    def target(mem):
        a, b = f(mem, "PHSNAME"), f(mem, "PHSBB")
        return two_cadr_loc(a, b) if isinstance(a, int) and isinstance(b, int) else None
    kind = "other"
    seen = o = n = eb = None
    if variable:
        seen, o, n = target(m), target(old), target(new)
        b = f(m, "PHSBB")
        eb = b & 7 if isinstance(b, int) else None
        at_new = str(f(m, "PHSNAME")) == str(f(new, "PHSNAME")) and str(b) == str(f(new, "PHSBB"))
        ob, op, mp = f(old, "PHSBB"), f(old, "PHSPRDT"), f(m, "PHSPRDT")
        if seen is not None and seen not in (o, n):
            kind = "wrong-code"
        elif seen is not None and seen == o and not at_new and isinstance(ob, int) and eb != ob & 7:
            kind = "wrong-ebank"
        elif str(f(m, "TBASE")) != str(f(new, "TBASE")) and at_new:
            kind = "stale-tbase"
        elif str(mp) != str(op) and seen == o:
            if isinstance(mp, int) and isinstance(op, int):
                kind = "class-flip" if W.is_neg(mp) != W.is_neg(op) else "priority"
            else:
                kind = "priority"
    elif str(f(m, "TBASE")) != str(f(new, "TBASE")):
        kind = "stale-tbase"
    if kind == "other" and wr.addr in (prog.erasable("LONGBASE"), prog.erasable("LONGBASE") + 1):
        kind = "torn-longbase"
    return Tear(kind, i, g, t, restart_var(prog, wr.addr), seen, eb, o, n)


def _sets_ebank(n) -> bool:
    return n.kind == "basic" and n.instr is not None and n.callee != "INTPRET" and \
        n.instr.op in ("TS", "XCH", "LXCH", "QXCH", "DXCH") and n.instr.k in (3, 5, 6)


def _ebank_at_return(cfg, entry, memo: dict, limit: int = 3000) -> frozenset:
    """What a routine does to EBANK, over its known returns: "kept", or "set" when the last
    write was a constant (`TC SETBANK`). Any other write is taken to put back the caller's
    (PHASCHNG), and a routine without a known return (`TC UPTEMP`) to keep it."""
    if entry not in memo:
        memo[entry] = frozenset({"kept"})             # recursion
        seen, todo, out = {(entry, "kept")}, deque([(entry, "kept")]), set()
        while todo and len(seen) < limit:
            u, st = todo.popleft()
            n = cfg.nodes[u]
            if _sets_ebank(n):
                w = cfg.nodes.get((u[0] - 1, 0))
                st = "set" if n.op == "TS" and w is not None and w.kind == "basic" and w.instr is not None and \
                    w.instr.op == "CA" and w.instr.k >= 0o2000 else "kept"
            if any(e.kind == "return" for e in n.succ):
                out.add(st)
            for v, x in _onward(cfg, u, st, memo):
                if (v, x) not in seen:
                    seen.add((v, x))
                    todo.append((v, x))
        if len(seen) < limit and out:
            memo[entry] = frozenset(out)
    return memo[entry]


def _onward(cfg, nid, st: str, memo: dict) -> list[tuple]:
    """(successor, EBANK state) within the same routine; calls are stepped over. What an
    RTB routine sets is undone by the interpreter."""
    n = cfg.nodes[nid]
    calls = [e.dst for e in n.succ if e.kind == "call" and e.dst in cfg.nodes]
    after = set().union(*(_ebank_at_return(cfg, c, memo) for c in calls)) or {"kept"}
    out = []
    for e in thread_succ(cfg, nid):
        if e.kind == "ret":
            out += [(e.dst, st if x == "kept" else x) for x in after]
        elif e.kind not in ("call", "rtb"):
            out.append((e.dst, st))
    return out


def ebank_exposure(an, loc: int, limit: int = 20000) -> str | None:
    """The nearest basic instruction after a restart point that uses switched erasable
    before the code sets EBANK; None if there is none (a wrong EBANK is then harmless).
    Interpretive code does not depend on EBANK, but keeps it: INTPRET saves it in BANKSET
    and EXIT and RTB put it back, so the search goes on behind it."""
    prog, cfg = an.prog, an.cfg
    start = cfg.node_at(loc)
    if start is None:
        return None
    memo: dict = {}
    seen, todo = {start}, deque([start])
    while todo and len(seen) < limit:
        nid = todo.popleft()
        n = cfg.nodes[nid]
        basic = n.kind == "basic" and n.instr is not None and n.callee != "INTPRET"
        op, k = (n.instr.op, n.instr.k) if basic else ("", 0)
        if 0o1400 <= k <= 0o1777 and op in MEM_OPS:
            w = prog.word(n.loc)
            a = (w.ebank or 0) * 0o400 + k - 0o1400
            return f"{op} {w.operand or prog.erasable_names.get(a, oct(k))} at {prog.where(n.loc)}"
        if basic and _sets_ebank(n):
            continue
        inside = [e.dst for e in thread_succ(cfg, nid) if e.kind in ("call", "rtb")]
        for v in [v for v, x in _onward(cfg, nid, "kept", memo) if x == "kept"] + inside:
            if v not in seen:
                seen.add(v)
                todo.append(v)
    return None


def summarize(an, tears: list[Tear]) -> list[dict]:
    """One row per site, group and kind, with the predecessors that allow it."""
    prog = an.prog
    nm = lambda l: None if l is None else prog.name_at(l)
    rows: dict[tuple, dict] = {}
    for t in tears:
        r = rows.setdefault((t.kind, t.site, t.group), {
            "kind": t.kind, "effect": KINDS[t.kind], "where": prog.where(an.sites[t.site].loc),
            "label": prog.name_at(an.sites[t.site].loc), "group": t.group, "after_write": set(),
            "previous": set(), "seen": set(), "exposed": set(), "new": nm(t.new)})
        r["after_write"].add(t.write)
        r["previous"].add("any other phase" if t.prev is None else prog.where(an.sites[t.prev].loc))
        if t.seen is not None:
            r["seen"].add(nm(t.seen) + (f" (EBANK {t.seen_ebank})" if t.kind == "wrong-ebank" else ""))
            if t.kind == "wrong-ebank":
                x = ebank_exposure(an, t.seen)
                if x:
                    r["exposed"].add(f"{nm(t.seen)}: {x}")
    order = list(KINDS)
    out = [{k: sorted(v) if isinstance(v, set) else v for k, v in r.items()} for r in rows.values()]
    return sorted(out, key=lambda r: (order.index(r["kind"]), r["where"]))


def replay(an, tears: list[Tear], limit: int | None = None) -> dict:
    """Perform each PHSNAME tear on yaAGC: run the previous setting's site, run this
    site up to its PHSNAME DXCH, write only that DXCH's second word, GOJAM, and see
    which code the restart starts and with which EBANK. The control does the same
    without the half DXCH: the old restart point must start. If it does not (a job
    with an inherited priority of 0, say), the replay is inconclusive."""
    from ..sim import CYCLES_PER_SECOND, Sim
    prog = an.prog
    todo = {}
    for t in tears:
        if t.kind in ("wrong-code", "wrong-ebank") and t.prev is not None and t.write.startswith("PHSBB"):
            todo.setdefault((t.kind, t.site, t.group, t.seen), t)
    base = Sim(prog)
    base.power_up(2.0)
    dxch = _name_dxch(prog)
    res = {"replayed": 0, "confirmed": 0, "inconclusive": [], "failed": []}

    def starts(sim, loc):
        sim.gojam()
        return sim.run_until(loc, 5 * CYCLES_PER_SECOND) and sim.get("FAILREG") != 0o1107
    for t in list(todo.values())[:limit]:
        sim = base.clone()
        ok = sim.run_phase_change(an.sites[t.prev])
        for g in GROUPS:
            if g != t.group:
                sim.set(f"PHASE{g}", 0)
                sim.set(f"-PHASE{g}", 0o77777)
        sim.jump(an.sites[t.site].loc)
        ok = ok and sim.run_until(dxch, 50000)
        control = sim.clone()
        old_eb = control.get(f"PHSBB{t.group}") & 7
        sim.set(f"PHSBB{t.group}", sim.get(1))        # L goes to the second word first
        torn = ok and starts(sim, t.seen) and sim.get(3) >> 8 == t.seen_ebank
        plain = ok and starts(control, t.old) and control.get(3) >> 8 == old_eb
        what = f"{t.kind} at {prog.where(an.sites[t.site].loc)}, group {t.group}, {prog.name_at(t.seen)}"
        res["replayed"] += 1
        if not plain:
            res["inconclusive"].append(what)
        elif torn:
            res["confirmed"] += 1
        else:
            res["failed"].append(what)
    return res


def _name_dxch(prog) -> int:
    """The DXCH PHSNAME1 -2 in PHASCHNG's second half (CON2)."""
    loc = prog.loc("CON2")
    while prog.word(loc).operator != "DXCH":
        loc += 1
    return loc
