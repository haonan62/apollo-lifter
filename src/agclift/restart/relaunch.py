"""What a restart would relaunch, found by running the program's own code.

`run_phaschng` executes PHASCHNG (or 2PHSCHNG) at a call site in the emulator
and records every erasable write in order. `run_restarts` executes RESTARTS
for one group with a given restart state and records the Executive/Waitlist
requests it makes. Together they answer: if a restart came right after this
phase change, what would run, at what priority or delay, and from where?
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import words as W
from ..lift.emu import Emu, EmuError, cpu_address
from ..lift.program import BANK_WORDS, Program, fmt_loc
from .phases import Site

RESTART_VARS = ("PHASE", "-PHASE", "PHSPRDT", "PHSNAME", "PHSBB", "TBASE")


@dataclass
class PhaseWrite:
    name: str          # e.g. PHASE4, PHSNAME4, LONGBASE
    addr: int
    value: int


@dataclass
class PhaschngRun:
    writes: list[PhaseWrite]
    state: dict[int, int]             # final values of every erasable word written
    error: str | None = None


@dataclass
class Action:
    service: str                       # FINDVAC | NOVAC | WAITLIST | LONGCALL
    target: int | None                 # rope loc of the job or task
    a: int                             # A at the call: priority or delay
    genadr: int
    bbcon: int


@dataclass
class RestartsRun:
    group: int
    phase: int
    actions: list[Action]
    error: str | None = None
    steps: int = 0


def restart_var_name(prog: Program, addr: int) -> str | None:
    for g in range(1, 7):
        for base in ("PHASE", "-PHASE", "PHSPRDT", "PHSNAME", "PHSBB", "TBASE"):
            if prog.erasable_symbols.get(f"{base}{g}") == addr:
                return f"{base}{g}"
    lb = prog.erasable_symbols.get("LONGBASE")
    if lb is not None and addr in (lb, lb + 1):
        return "LONGBASE" if addr == lb else "LONGBASE+1"
    return None


def run_phaschng(prog: Program, site: Site, preset: dict[int, int] | None = None) -> PhaschngRun:
    e = Emu(prog)
    for a, v in (preset or {}).items():
        e.poke(a, v)
    e.start_at(site.loc)
    ret = site.ret
    try:
        e.run(5000, until=lambda em: em.current_loc() == ret)
    except EmuError as ex:
        return PhaschngRun([], {}, str(ex))
    writes = []
    for w in e.writes:
        nm = restart_var_name(prog, w.addr)
        if nm:
            writes.append(PhaseWrite(nm, w.addr, w.new))
    state = {w.addr: w.new for w in e.writes}
    return PhaschngRun(writes, state)


def two_cadr_loc(genadr: int, bbcon: int) -> int | None:
    """Rope loc named by a GENADR word and a BBCON word (as the hardware switches banks)."""
    genadr &= 0o7777
    if 0o4000 <= genadr <= 0o7777:
        return (genadr // 0o2000) * BANK_WORDS + (genadr % 0o2000)
    if 0o2000 <= genadr <= 0o3777:
        fb = (bbcon >> 10) & 0o37
        sbank = (bbcon >> 4) & 7
        bank = fb + 0o10 if (fb >= 0o30 and sbank == 4) else fb
        return bank * BANK_WORDS + (genadr - 0o2000)
    return None


SERVICE_STUBS = ("FINDVAC", "NOVAC", "WAITLIST", "LONGCALL")


def run_restarts(prog: Program, group: int, phase: int, state: dict[int, int] | None = None,
                 max_steps: int = 4000) -> RestartsRun:
    """Run RESTARTS for `group` (1..6) with stored phase `phase`."""
    e = Emu(prog)
    for a, v in (state or {}).items():
        e.poke(a, v)
    mpac = prog.erasable("MPAC")
    e.poke(mpac + 5, group - 1)
    e.poke(prog.erasable("TEMPPHS"), phase)
    # RESTARTS runs with EBANK set to PHSNAME1's bank (GOPROG switches to it).
    pn = prog.erasable("PHSNAME1")
    e._wreg(3, (pn // 0o400) << 8 if pn >= 0o1400 else 0)
    for name in SERVICE_STUBS:
        e.stub(name, inline=2)
    e.stub("SWRETURN", stop=True)
    e.start_at(prog.loc("RESTARTS"))
    run = RestartsRun(group, phase, [])
    try:
        e.run(max_steps)
    except EmuError as ex:
        run.error = str(ex)
    run.steps = e.steps
    for name, info in e.calls:
        if name not in SERVICE_STUBS:
            continue
        g, b = info["args"][0], info["args"][1]
        run.actions.append(Action(name, two_cadr_loc(g, b), info["A"], g, b))
    return run
