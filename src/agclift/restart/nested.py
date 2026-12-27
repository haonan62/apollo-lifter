"""R7: restarts during restarts, by fault injection in the emulator.

A scenario is a starting state plus a starting point (a hardware restart at
4000, or an abort through POODOO). The uninterrupted run is the reference.
Then, for every instruction boundary k of the reference run, the scenario is
re-run for k instructions, a GOJAM is injected, and the run continues to the
end. The outcome after the injected restart (what is relaunched, the final
phase table, fresh start or not) is compared with the reference.

Restarts land only on instruction boundaries here, as in yaAGC. The GOJAM
pilot showed they can also land inside an instruction; midinstr.py models that,
not this sweep.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from ..lift.emu import Emu, EmuError
from ..lift.program import Program
from .relaunch import two_cadr_loc

SERVICES = ("FINDVAC", "NOVAC", "WAITLIST", "LONGCALL")
STOPS = ("ENDRSTRT", "DOFSTRT1", "DOFSTART", "GOTOPOOH", "ENDOFJOB", "SELFCHK", "DUMMYJOB")


@dataclass(frozen=True)
class Outcome:
    stop: str | None
    relaunched: tuple             # sorted (service, target loc)
    phases: tuple                 # (PHASE1..6) at the end
    error: str | None = None

    def short(self, prog: Program) -> str:
        if self.error:
            return f"error: {self.error}"
        rel = ", ".join(f"{s} {prog.name_at(t) if t is not None else '?'}" for s, t in self.relaunched)
        return f"{self.stop}; relaunches [{rel}]"


@dataclass
class Sweep:
    name: str
    reference: Outcome
    steps: int
    outcomes: Counter = field(default_factory=Counter)
    examples: dict = field(default_factory=dict)      # outcome -> (k, loc of instruction before the GOJAM)
    states: dict = field(default_factory=dict)        # outcome -> erasable memory at the end of that run
    points: dict = field(default_factory=dict)        # outcome -> [loc of the instruction before each GOJAM]


def _emu(prog: Program, state: dict[int, int]) -> Emu:
    e = Emu(prog)
    for g in range(1, 7):
        e.poke(prog.erasable(f"-PHASE{g}"), 0o77777)
        e.poke(prog.erasable(f"PHASE{g}"), 0)
    for a, v in state.items():
        e.poke(a, v)
    for n in SERVICES:
        e.stub(n, inline=2)
    for n in STOPS:
        if n in prog.fixed_symbols:
            e.stub(n, stop=True)
    return e


def _outcome(prog: Program, e: Emu, calls_from: int, err: str | None) -> Outcome:
    rel = sorted(((c, two_cadr_loc(i["args"][0], i["args"][1])) for c, i in e.calls[calls_from:] if c in SERVICES),
                 key=lambda r: (r[0], -1 if r[1] is None else r[1]))
    phases = tuple(e.peek(prog.erasable(f"PHASE{g}")) for g in range(1, 7))
    return Outcome(e.stopped, tuple(rel), phases, err)


def _start(prog: Program, e: Emu, start: int, q: int | None) -> None:
    e.start_at(start)
    if q is not None:
        e.reg16[2] = q


def sweep(prog: Program, name: str, state: dict[int, int], start: int, q: int | None = None,
          max_steps: int = 20000, stride: int = 1) -> Sweep:
    e = _emu(prog, state)
    _start(prog, e, start, q)
    err = None
    try:
        e.run(max_steps)
    except EmuError as ex:
        err = str(ex)
    ref = _outcome(prog, e, 0, err)
    n = e.steps
    sw = Sweep(name, ref, n)
    if err:
        return sw
    for k in range(1, n, stride):
        e = _emu(prog, state)
        _start(prog, e, start, q)
        err = None
        try:
            e.run(max_steps, until=lambda em: em.steps >= k)
            if e.stopped is None:
                last = e.trace[-1] if e.trace else None
                mark = len(e.calls)
                e.gojam()
                e.run(max_steps)
            else:
                last, mark = None, 0
        except EmuError as ex:
            err = str(ex)
            last, mark = None, len(e.calls)
        out = _outcome(prog, e, mark, err)
        sw.outcomes[out] += 1
        sw.points.setdefault(out, []).append(last)
        if out not in sw.examples:
            sw.examples[out] = (k, last)
            sw.states[out] = {a: v for a, v in enumerate(e.erasable) if v}
    return sw


def run_job(prog: Program, state: dict[int, int], loc: int, max_steps: int = 20000) -> str | None:
    """Run a relaunched job from `loc` with the given erasable state; return where it stops."""
    e = Emu(prog)
    for a, v in state.items():
        e.poke(a, v)
    for n in SERVICES:
        e.stub(n, inline=2)
    for n in STOPS + ("ENDOFJOB", "TASKOVER"):
        if n in prog.fixed_symbols:
            e.stub(n, stop=True)
    e.start_at(loc)
    try:
        e.run(max_steps)
    except EmuError as ex:
        return f"error: {ex}"
    return e.stopped
