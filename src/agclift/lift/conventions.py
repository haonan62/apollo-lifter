"""Calling conventions of Luminary/Comanche service routines.

Many AGC routines take arguments as words placed right after the `TC` that
calls them, and some return to more than one place. The CFG needs to know how
many words to skip and where control comes back.

The inline-argument counts were checked against every call site in
Luminary 099: the word after the arguments is code at (nearly) all sites.
Routines not listed here get a default: return to the first code word within
a few words after the call, or no return if there is none.
"""

from __future__ import annotations

from dataclasses import dataclass

NEVER = None


@dataclass(frozen=True)
class Conv:
    name: str
    inline: int | str = 0          # word count, or "phaschng" / "2phschng" / "poly"
    returns: tuple[int, ...] | None = (0,)   # offsets after the inline words; None = never returns
    kind: str = "call"             # call | bankcall | jump | swcall | bankjump | interp | dxchz
    service: str | None = None     # what the call asks the OS to do (see SERVICES)


# Service kinds the restart analysis cares about.
SERVICES = {
    "waitlist": "schedule a task (2CADR inline, delay in A)",
    "longcall": "schedule a long-delay task (2CADR inline)",
    "novac": "start a job without a VAC area (2CADR inline, priority in A)",
    "findvac": "start a job with a VAC area (2CADR inline, priority in A)",
    "twiddle": "schedule a task in the caller's bank (ADRES inline)",
    "fixdelay": "suspend the job for a fixed delay (DEC inline)",
    "vardelay": "suspend the job for a delay in A",
    "killtask": "remove a waitlist task (CADR inline)",
    "phase": "update restart phase tables",
    "endjob": "end the current job",
    "endtask": "end the current task",
    "jobsleep": "suspend the job until JOBWAKE",
    "jobwake": "wake a sleeping job",
    "alarm": "record a program alarm",
    "abort": "abort / software restart",
    "p00": "go to P00",
    "priochng": "change job priority",
}

_D3 = (0, 1, 2)       # terminate / proceed / enter returns of the display routines
_D4 = (0, 1, 2, 3)    # the R variants also have an immediate return

CONVENTIONS: dict[str, Conv] = {c.name: c for c in [
    # bank switching
    Conv("BANKCALL", 1, (0,), "bankcall"),
    Conv("IBNKCALL", 1, (0,), "bankcall"),
    Conv("POSTJUMP", 1, NEVER, "jump"),
    Conv("SWCALL", 0, (0,), "swcall"),
    Conv("ISWCALL", 0, (0,), "swcall"),
    Conv("BANKJUMP", 0, NEVER, "bankjump"),
    Conv("SUPDXCHZ", 0, NEVER, "dxchz"),
    # interpreter
    Conv("INTPRET", 0, NEVER, "interp"),
    Conv("DANZIG", 0, NEVER, "danzig"),
    # restart tables
    Conv("PHASCHNG", "phaschng", (0,), service="phase"),
    Conv("2PHSCHNG", "2phschng", (0,), service="phase"),
    # waitlist
    Conv("WAITLIST", 2, (0,), service="waitlist"),
    Conv("LONGCALL", 2, (0,), service="longcall"),
    Conv("TWIDDLE", 1, (0,), service="twiddle"),
    Conv("VARDELAY", 0, (0,), service="vardelay"),
    Conv("FIXDELAY", 1, (0,), service="fixdelay"),
    Conv("KILLTASK", 1, (0,), service="killtask"),
    Conv("TASKOVER", 0, NEVER, service="endtask"),
    # interrupt exits: `TC RESUME` does not come back
    Conv("RESUME", 0, NEVER), Conv("NOQRSM", 0, NEVER), Conv("NOQBRSM", 0, NEVER),
    # executive
    Conv("NOVAC", 2, (0,), service="novac"),
    Conv("FINDVAC", 2, (0,), service="findvac"),
    Conv("SPVAC", 0, (0,), service="findvac"),
    Conv("ENDOFJOB", 0, NEVER, service="endjob"),
    Conv("JOBSLEEP", 0, NEVER, service="jobsleep"),
    Conv("JOBWAKE", 0, (0,), service="jobwake"),
    Conv("PRIOCHNG", 0, (0,), service="priochng"),
    Conv("CHANG1", 0, (0,)),
    Conv("CHANG2", 0, (0,)),
    # alarms and aborts
    Conv("ALARM", 1, (0,), service="alarm"),
    Conv("ALARM2", 1, (0,), service="alarm"),
    Conv("BAILOUT", 1, NEVER, service="abort"),
    Conv("BAILOUT1", 1, NEVER, service="abort"),
    Conv("POODOO", 1, NEVER, service="abort"),
    Conv("POODOO1", 1, NEVER, service="abort"),
    Conv("CURTAINS", 0, NEVER, service="abort"),
    Conv("CCSHOLE", 0, NEVER, service="abort"),
    Conv("GOTOPOOH", 0, NEVER, service="p00"),
    Conv("GOTOV56", 0, NEVER),
    Conv("ENDEXT", 0, NEVER),
    Conv("ALM/END", 0, NEVER),
    # flag words and small helpers with one inline word
    Conv("UPFLAG", 1), Conv("DOWNFLAG", 1), Conv("INVFLAG", 1),
    Conv("DMP", 1), Conv("DVOVSUB", 1),
    # these answer a question by where they return
    Conv("MAGSUB", 1, (0, 1)),                                # greater / within
    Conv("RRLIMCHK", 1, (0, 1)), Conv("RRLIMNB", 1, (0, 1)),  # out of limits / within
    Conv("CHECKMM", 1, (0, 1)),                               # other mode / this mode
    Conv("BRANCH", 0, (0, 1, 2)),                             # MPAC positive / zero / negative
    Conv("ALTCHK", 0, (0, 1)),                                # above / below the altitude
    *[Conv(n, 0, (0, 1)) for n in ("IMUSTALL", "OPTSTALL", "AOTSTALL", "RADSTALL")],  # failed / good
    Conv("P370GOF", 0, (0, 1)), Conv("P37GFRB1", 0, (0, 1)),  # recycle / proceed (P37)
    Conv("NEWMODEX", 1), Conv("USPRCADR", 1), Conv("INITREAD", 1),
    Conv("GSELECT", 1), Conv("DOWNENT2", 1), Conv("UPENT2", 1),
    Conv("BORTENT", 1), Conv("WTLST2", 1),
    Conv("GENTRAN", 2),
    Conv("POLY", "poly"),
    # display routines (reached through BANKCALL): terminate / proceed / enter
    *[Conv(n, 0, _D3) for n in ("GOFLASH", "GOPERF1", "GOPERF2", "GOPERF3", "GOPERF4",
                                "GOPERFS", "GOMARKF", "GOMARK2", "GOMARK3", "GOMARK4",
                                "GOXDSPF", "REFLASH", "PRIODSP", "CLOCPLAY", "PRIOMONR")],
    *[Conv(n, 0, _D4) for n in ("GOFLASHR", "GOPERF1R", "GOPERF2R", "GOPERF4R", "GOPERFRS",
                                "GOMARKFR", "GOMARK2R", "GOMARK3R", "GOXDSPFR",
                                "REFLASHR", "PRIODSPR", "PRIOLARM")],
    # "REGODSP DOES A TCF ENDOFJOB" (BURN, BABY, BURN): re-display, then end the job
    Conv("REGODSP", 0, NEVER),
]}


def phaschng_inline(word: int) -> int:
    """Inline words consumed by PHASCHNG for parameter word W: 1 + D + 2*A."""
    if (word >> 12) & 1:                 # type B: D = bit 12, A = bit 11
        d, a = (word >> 11) & 1, (word >> 10) & 1
    elif (word >> 11) & 1:               # type C: A = bit 11, D = bit 10
        a, d = (word >> 10) & 1, (word >> 9) & 1
    else:
        d = a = 0
    return 1 + d + 2 * a


def poly_inline(n_word: int) -> int:
    """POLY: `DEC N-1`, then coefficients A(0)..A(N), two words each."""
    return 1 + 2 * (n_word + 2)
