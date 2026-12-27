"""Flight ropes on the gate-level replica: check the mid-instruction fault model there.

1. `phase_change`: a real PHASCHNG call, restarted at every time pulse of every memory
   cycle, up to the RELINT at its end (every restart word is written by then, and an
   interrupt may follow). The memory it leaves must be one the fault model predicts.
2. `tears`: the PHSNAME tears of `agclift model`, made by a GOJAM between the two memory
   cycles of the DXCH and followed through the program's own restart to the relaunch.
3. `erased`: an oscillator failure while RESTARTS reads PHSNAME or PHSBB.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from ..lift.emu import Emu
from ..restart.midinstr import step_faults
from ..restart.relaunch import two_cadr_loc
from ..smt.checks import GROUPS
from . import STRT2, run

NOT_MEMORY = 0o61                # registers, interrupt save area, editing words, counters
RESTART_MCT = 1132               # GOJAM to ENDRSTRT on yaAGC (agclift timing)


def rope_of(prog) -> list[int]:
    return [prog.value(l) or 0 for l in range(36 * 1024)]


def _table(prog, state: dict[int, int]) -> dict[int, int]:
    out = {}
    for g in GROUPS:
        out[prog.erasable(f"PHASE{g}")] = 0
        out[prog.erasable(f"-PHASE{g}")] = 0o77777
    return {**out, **state}


def phase_change(an, site, prev: dict[int, int], jobs: int = 8, stride: int = 1) -> dict:
    prog = an.prog
    ram = _table(prog, prev)
    ebank = prog.word(site.loc).ebank or 0
    e = Emu(prog)
    for a, v in ram.items():
        e.poke(a, v)
    e.start_at(site.loc)
    e.erasable[3] = ebank << 8
    e.erasable[6] = (e.erasable[6] & 0o76000) | ebank
    view = lambda mem, erased=None: frozenset(
        (a, v if a != erased else -1) for a, v in enumerate(mem) if a >= NOT_MEMORY and (v != ram.get(a, 0) or a == erased))
    predicted = {view(e.erasable): "between"}
    end = None                                       # the last RELINT
    while e.current_loc() != site.ret:
        if prog.value(e.current_loc()) == 0o00003 and not e.extend:
            end = e.current_loc()
        before, n = list(e.erasable), len(e.writes)
        e.touched = []
        e.step()
        for kind, a, mem in step_faults(e, before, n):
            predicted.setdefault(view(mem, a if kind == "erased" else None), kind)
        predicted.setdefault(view(e.erasable), "between")
    rope = rope_of(prog)
    base = run(rope, site.loc, regs={"EB": ebank}, ram=ram, limit=400, stop=end)
    if base.cycles >= 400:
        raise RuntimeError(f"the call at {prog.where(site.loc)} does not finish on the replica")
    pts = [(m, tp) for m in range(1, base.cycles) for tp in range(1, 13)][::stride]
    seen: dict[str, int] = {}
    hit, wrong = set(), []

    def go(p):
        return p, run(rope, site.loc, regs={"EB": ebank}, ram=ram, mct=p[0], tp=p[1], src=STRT2)
    with ThreadPoolExecutor(jobs) as ex:
        for p, r in ex.map(go, pts):
            got = frozenset((a, v if good else -1) for a, (v, good) in r.ram.items() if a >= NOT_MEMORY)
            kind = predicted.get(got)
            if kind is None:
                wrong.append((p, sorted(got)))
            else:
                hit.add(got)
                seen[kind] = seen.get(kind, 0) + 1
    return {"where": prog.where(site.loc), "cycles": base.cycles, "points": len(pts), "seen": seen,
            "unpredicted": wrong, "predicted": len(predicted), "never_seen": [(k, sorted(v)) for v, k in predicted.items() if v not in hit]}


def _boot(prog):
    from ..sim import Sim
    sim = Sim(prog)
    sim.power_up(2.0)
    return sim


def _only(prog, sim, g: int) -> None:
    for x in GROUPS:
        if x != g:
            sim.set(f"PHASE{x}", 0)
            sim.set(f"-PHASE{x}", 0o77777)


def _replica_from(prog, rope, mem: list[int], loc: int, mct: int, tp: int, after: int = 4 * RESTART_MCT):
    """Carry on from a yaAGC state on the replica, with a GOJAM at (mct, tp)."""
    return run(rope, loc, regs={"A": mem[0], "L": mem[1], "Q": mem[2], "EB": mem[3] >> 8},
               ram={a: v for a, v in enumerate(mem) if a >= 8}, mct=mct, tp=tp, after=after)


def _alarm(prog, mem, r) -> bool:
    f = prog.erasable("FAILREG")
    return any(r.ram.get(f + i, (mem[f + i], True))[0] == 0o1107 for i in range(3))


def _relaunched(prog, mem, r, name: int, bb: int) -> bool:
    """Did the restart start this 2CADR's code or queue it as a job? A job behind others in
    priority may not start for a long time."""
    now = lambda n, i: r.ram.get(prog.erasable(n) + i, (mem[prog.erasable(n) + i], True))[0]
    loc, bank = prog.erasable("LOC"), prog.erasable("BANKSET")
    return two_cadr_loc(name, bb) in r.seen or any(
        (loc + i in r.ram or bank + i in r.ram) and (now("LOC", i), now("BANKSET", i)) == (name, bb)
        for i in range(0, 12 * 8, 12))


def tears(an, found, jobs: int = 8, limit: int | None = None) -> dict:
    """GOJAM at T12 of the DXCH's first memory cycle, where any alarm can land. The old
    restart point must start, or be queued by the restart, in the control run (GOJAM before
    the DXCH) for the test to count."""
    from ..smt.tears import _name_dxch
    prog = an.prog
    todo = {}
    for t in found:
        if t.kind in ("wrong-code", "wrong-ebank") and t.prev is not None and t.write.startswith("PHSBB"):
            todo.setdefault((t.kind, t.site, t.group), t)      # one predecessor each: a run takes seconds
    rope, base = rope_of(prog), _boot(prog)
    index = _name_dxch(prog) - 1                     # NDX TEMPG (2 cycles), then DXCH PHSNAME1 -2
    work = []
    for t in list(todo.values())[:limit]:
        sim = base.clone()
        ok = sim.run_phase_change(an.sites[t.prev])
        _only(prog, sim, t.group)
        sim.jump(an.sites[t.site].loc)
        ok = ok and sim.run_until(index, 50000)
        work.append((t, ok, sim.dump()))

    def one(x):
        t, ok, mem = x
        if not ok:
            return t, False, False
        torn, old = _replica_from(prog, rope, mem, index, 3, 12), _replica_from(prog, rope, mem, index, 1, 1)
        name, bb = (mem[prog.erasable(f"{n}{t.group}")] for n in ("PHSNAME", "PHSBB"))
        half = mem[1]                                # L: the new PHSBB, stored in the first cycle
        if (two_cadr_loc(name, bb), two_cadr_loc(name, half), half & 7) != (t.old, t.seen, t.seen_ebank):
            return t, False, False
        plain = _relaunched(prog, mem, old, name, bb) and not _alarm(prog, mem, old)
        bad = _relaunched(prog, mem, torn, name, half) and not _alarm(prog, mem, torn)
        if t.kind == "wrong-code":
            bad = bad and not _relaunched(prog, mem, old, name, half)
        return t, bad, plain
    res = {"replayed": 0, "confirmed": 0, "inconclusive": [], "failed": []}
    with ThreadPoolExecutor(jobs) as ex:
        for t, bad, plain in ex.map(one, work):
            what = f"{t.kind} at {prog.where(an.sites[t.site].loc)}, group {t.group}, {prog.name_at(t.seen)}"
            res["replayed"] += 1
            if not plain:
                res["inconclusive"].append(what)
            elif bad:
                res["confirmed"] += 1
            else:
                res["failed"].append(what)
    return res


def _find(prog, start: str, op: str, operand: str, limit: int = 200) -> int:
    loc = prog.loc(start)
    for l in range(loc, loc + limit):
        w = prog.word(l)
        if w is not None and w.operator == op and (w.operand or "").startswith(operand):
            return l
    raise LookupError(f"{op} {operand} after {start}")


def erased(an, jobs: int = 8) -> list[dict]:
    """An oscillator failure (T08) as RESTARTS reads a variable job's 2CADR. Expected: a
    parity alarm restarts once more, the word is 0, no 1107, and the job never starts."""
    prog = an.prog
    rope, base = rope_of(prog), _boot(prog)
    cands = [s for s in an.sites if len(s.updates) == 1 and s.updates[0].param.type == "C" and s.updates[0].param.kind == "job"]
    out = []
    work = []
    for s in cands:
        g = s.updates[0].param.group
        sim = base.clone()
        if not sim.run_phase_change(s):
            continue
        _only(prog, sim, g)
        sim.gojam()
        # the EXTEND ; INDEX ; DCA PHSNAME1 -2 in RESTARTS
        dca = _find(prog, "RESTARTS", "DCA", "PHSNAME1")
        ext = dca
        while prog.word(ext).operator != "EXTEND":
            ext -= 1
        if sim.run_until(ext, 50000):
            work.append((s, g, ext, dca, sim.dump()))
        if len(work) == 3:
            break

    def one(w):
        s, g, ext, dca, mem = w
        rows = []
        pair = [mem[prog.erasable(f"{n}{g}")] for n in ("PHSNAME", "PHSBB")]
        control = _relaunched(prog, mem, _replica_from(prog, rope, mem, ext, 1, 1), *pair)
        lead = 1 + 2 * (dca - ext - 1)               # EXTEND, INDEX
        for label, m, a in ((f"PHSBB{g}", lead + 1, f"PHSBB{g}"), (f"PHSNAME{g}", lead + 2, f"PHSNAME{g}")):
            r = _replica_from(prog, rope, mem, ext, m, 8)
            ad = prog.erasable(a)
            rows.append({"word": label, "setting": prog.where(s.loc), "gojams": len(r.gojams),
                         "alarms": [x[0] for x in r.alarms], "value": r.ram.get(ad, (mem[ad], True))[0], "was": mem[ad],
                         "alarm1107": _alarm(prog, mem, r), "control_starts": control, "job_starts": _relaunched(prog, mem, r, *pair),
                         "restart_done": prog.loc("ENDRSTRT") in r.seen})
        return rows
    with ThreadPoolExecutor(jobs) as ex:
        for rows in ex.map(one, work):
            out += rows
    return out
