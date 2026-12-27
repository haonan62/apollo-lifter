"""Restarts inside an instruction, in the emulator.

The faults are the ones measured on the gate-level replica (agclift.replica): an
instruction handles its erasable words one per memory cycle, second word of a pair
first. A GOJAM between two of them leaves a half-written pair ("torn"; any alarm can
do it). A GOJAM between a word's readout and its rewrite leaves the word erased (only
an oscillator failure can, the others wait for T12). The first later instruction to
touch an erased word fails the parity check, which restarts once more and leaves 0
there (or the value that instruction stored).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from ..lift.emu import EmuError, Emu
from ..lift.program import Program
from .nested import SERVICES, Outcome, _emu, _outcome, _start
from .relaunch import restart_var_name, run_phaschng


@dataclass(frozen=True)
class Fault:
    kind: str                    # torn | erased
    addr: int                    # last word written, or the erased word
    pc: int                      # rope loc of the instruction
    step: int                    # instructions run before it


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    args: tuple                  # (service, priority or delay, 2CADR) of every relaunch
    kept: tuple = ()             # words the scenario must preserve or restore
    alarm: bool = False          # 1107 raised


@dataclass
class MidSweep:
    name: str
    reference: Result
    steps: int
    faults: list[tuple[Fault, Result, int]] = field(default_factory=list)      # with the parity restarts seen

    def counts(self) -> Counter:
        return Counter((f.kind, o == self.reference) for f, o, _ in self.faults)

    def changed(self) -> list[tuple[Fault, Result]]:
        return [(f, o) for f, o, _ in self.faults if o != self.reference]


def step_faults(e: Emu, before: list[int], n_writes: int) -> list[tuple[str, int, list[int]]]:
    """(kind, address, memory) for each GOJAM inside the instruction `e` has just run."""
    writes = [w for w in e.writes[n_writes:] if w.addr >= 8]
    written = {w.addr for w in writes}
    out = []
    for a in dict.fromkeys(e.touched):
        if a not in written:
            m = list(before)
            m[a] = 0
            out.append(("erased", a, m))
    m = list(before)
    for i, w in enumerate(writes):
        x = list(m)
        x[w.addr] = 0
        out.append(("erased", w.addr, x))
        m[w.addr] = w.new
        if i + 1 < len(writes):
            out.append(("torn", w.addr, list(m)))
    return out


def run_with_erased(e: Emu, erased: int | None, max_steps: int) -> int:
    """Run to a stop; touching the erased word restarts the computer. Returns how often."""
    jams = 0
    while e.stopped is None:
        if e.steps >= max_steps:
            raise EmuError(f"step limit at Z={e.z:04o}")
        e.touched = []
        n = len(e.writes)
        e.step()
        if erased is not None and (erased in e.touched or any(w.addr == erased for w in e.writes[n:])):
            # GOJAM at the end of that memory cycle: undo the words the instruction wrote later
            here = [w.addr for w in e.writes[n:]]
            later = e.writes[n:][here.index(erased) + 1:] if erased in here else e.writes[n:]
            for w in reversed(later):
                if w.addr >= 8:
                    e.erasable[w.addr] = w.old
            erased = None
            jams += 1
            e.calls.clear()                          # the restart empties the executive's queues
            e.gojam()
    return jams


def _result(prog: Program, e: Emu, err: str | None, keep: tuple) -> Result:
    args = sorted((c, i["A"], *i["args"][:2]) for c, i in e.calls if c in SERVICES)
    return Result(_outcome(prog, e, 0, err), tuple(args), tuple(e.peek(a) for a in keep),
                  any(e.peek(prog.erasable("FAILREG") + i) == 0o1107 for i in range(3)))


def restart_from(prog: Program, memory: list[int], channels: list[int], erased: int | None,
                 keep: tuple = (), max_steps: int = 20000) -> tuple[Result, int]:
    e = _emu(prog, {})
    e.erasable = list(memory)
    e.channels = list(channels)
    e.gojam()
    err, jams = None, 0
    try:
        jams = run_with_erased(e, erased, max_steps)
    except EmuError as ex:
        err = str(ex)
    return _result(prog, e, err, keep), jams


def mid_sweep(prog: Program, name: str, state: dict[int, int], start: int, q: int | None = None,
              keep: tuple = (), max_steps: int = 20000) -> MidSweep:
    """A GOJAM inside every instruction of the scenario (see `nested.sweep` for those between them)."""
    e = _emu(prog, state)
    _start(prog, e, start, q)
    todo = []
    while e.stopped is None and e.steps < max_steps:
        before, chans, n, k = list(e.erasable), list(e.channels), len(e.writes), e.steps
        e.touched = []
        e.step()
        if e.steps == k:
            continue                                  # a stub ran
        for kind, a, mem in step_faults(e, before, n):
            todo.append((Fault(kind, a, e.trace[-1], k), mem, chans))
    sw = MidSweep(name, _result(prog, e, None, keep), e.steps)
    for f, mem, chans in todo:
        out, jams = restart_from(prog, mem, chans, f.addr if f.kind == "erased" else None, keep, max_steps)
        sw.faults.append((f, out, jams))
    return sw


def full_table(an) -> dict[int, int]:
    """Restart words with one group of each kind active: two variable jobs, a variable
    task and a table phase, each written by one of the program's own phase changes."""
    prog = an.prog
    state: dict[int, int] = {prog.erasable("TIME1"): 0o20000}
    used: set[int] = set()

    def take(want) -> None:
        for s in an.sites:
            p = s.updates[-1].param
            if len(s.updates) == 1 and p.group not in used and want(p):
                used.add(p.group)
                state.update(run_phaschng(prog, s).state)
                return
    take(lambda p: p.type == "C" and p.kind == "job")
    take(lambda p: p.type == "C" and p.kind == "job")
    take(lambda p: p.type == "C" and p.kind != "job")
    take(lambda p: p.type == "A" and p.phase > 1)
    return state


def describe(prog: Program, f: Fault, r: Result, ref: Result) -> str:
    """What a changed outcome means for the program."""
    if r.outcome.error:
        return f"runs wild: {r.outcome.error}"
    if r.outcome.stop != ref.outcome.stop:
        if not r.outcome.stop.startswith("DOFST"):
            return f"ends at {r.outcome.stop}"
        return "alarm 1107, fresh start" if r.alarm else "fresh start"
    if r.kept != ref.kept:
        return "erasable under test is not restored"
    if Counter(t for _, t in r.outcome.relaunched) == Counter(t for _, t in ref.outcome.relaunched) != Counter():
        kinds = [Counter(c for c, _ in x.outcome.relaunched) for x in (r, ref)]
        return "relaunches it as the other kind of job" if kinds[0] != kinds[1] else "relaunches it with a wrong priority or delay"
    lost = Counter(ref.outcome.relaunched) - Counter(r.outcome.relaunched)
    if lost:
        got = Counter(r.outcome.relaunched) - Counter(ref.outcome.relaunched)
        if any(t is None for _, t in got):
            return "relaunches address 0"
        return "relaunches the wrong code" if got else "loses a relaunch"
    return "relaunches with a wrong priority or delay"


def restart_faults(an) -> list[MidSweep]:
    """A second GOJAM anywhere inside the restart, with a full phase table and (separately)
    with the self-check's erasable test interrupted."""
    prog = an.prog
    out = [mid_sweep(prog, "restart", full_table(an), 2 * 1024)]
    names = ("ERESTORE", "SKEEP4", "SKEEP5", "SKEEP6", "SKEEP7")
    if all(n in prog.erasable_symbols for n in names):
        er, eb, x, x1, at = (prog.erasable(n) for n in names)
        a = 4 * 0o400 + 0o300                         # a word pair the restart itself leaves alone
        at_12 = 0o1400 + a % 0o400
        st = {**full_table(an), er: at_12, at: at_12, eb: 4 << 8, x: 0o1234, x1: 0o4321, a: 0, a + 1: 0o77777}
        out.append(mid_sweep(prog, "restart during the erasable test", st, 2 * 1024, keep=(a, a + 1)))
    return out


def word_name(prog: Program, a: int, pc: int) -> str:
    """A restart word's own name; otherwise what the source calls it where it was erased."""
    w = prog.word(pc)
    return restart_var_name(prog, a) or (w.operand if w is not None and w.operand else prog.erasable_names.get(a, oct(a)))


def phase_change_faults(an) -> dict:
    """An oscillator failure inside every phase change of the program, after every setting
    the phase flow says may be in force: does the restart act on the old setting, the new
    one, take alarm 1107, do what a restart just before or after the instruction does, or
    go wrong unseen?"""
    prog = an.prog
    runs = [run_phaschng(prog, s).state for s in an.sites]
    clock = {prog.erasable("TIME1"): 0o20000}
    cache: dict[tuple, Result] = {}

    def restart(mem, erased=None) -> Result:
        key = (tuple(mem), erased)
        if key not in cache:
            cache[key] = restart_from(prog, mem, chans, erased)[0]
        return cache[key]
    counts, rows, pcs = Counter(), {}, {}
    for i, site in enumerate(an.sites):
        prevs = {t for u in site.updates for t in an.flow.at(site.node.id, u.param.group) if isinstance(t, int)}
        for t in sorted(prevs):
            e = _emu(prog, {**clock, **runs[t]})
            e.stubs.clear()
            e.start_at(site.loc)
            eb = prog.word(site.loc).ebank or 0
            e.erasable[3] = eb << 8
            e.erasable[6] = (e.erasable[6] & 0o76000) | eb
            chans, first, todo = list(e.channels), list(e.erasable), []
            while e.current_loc() != site.ret and e.steps < 1000:
                before, n = list(e.erasable), len(e.writes)
                e.touched = []
                e.step()
                todo += [(a, e.trace[-1], m, before, list(e.erasable)) for kind, a, m in step_faults(e, before, n)
                         if kind == "erased"]
            old, new = restart(first), restart(list(e.erasable))
            for a, pc, m, before, after in todo:
                r = restart(m, a)
                if (r.outcome, r.args) == (old.outcome, old.args):
                    c = "old setting"
                elif (r.outcome, r.args) == (new.outcome, new.args):
                    c = "new setting"
                elif r.alarm:
                    c = "alarm 1107"
                elif any((r.outcome, r.args) == (x.outcome, x.args) for x in (restart(before), restart(after))):
                    c = "as between instructions"          # e.g. 2PHSCHNG with one group changed
                else:
                    c = "silent"
                    pcs[prog.where(pc)] = pc
                    w = (prog.where(site.loc), prog.where(pc), describe(prog, None, r, old))
                    rows.setdefault(w, [set(), a])[0].add(prog.where(an.sites[t].loc))
                counts[c] += 1
    return {"counts": dict(counts), "sites": len(an.sites),
            "silent": [{"where": w, "at": pc, "word": word_name(prog, a, pcs[pc]),
                        "effect": eff, "previous": sorted(p)} for (w, pc, eff), (p, a) in sorted(rows.items())]}
