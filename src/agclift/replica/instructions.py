"""What a GOJAM inside each instruction leaves in erasable memory, measured on the replica.

Every instruction that reads or writes erasable memory runs once per memory cycle and
time pulse. Each word it touches is then OLD, ERASED (0 with bad parity) or NEW.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import VFAIL, run

E = 0o00006                               # EXTEND
T = 0o30 * 1024 + 0o100                   # where the instruction under test sits (bank 30, 2100)
Z = 0o2100
X = 0o400                                 # its operand, erasable bank 1
REGS = {"A": 0o34567, "L": 0o05432, "Q": 0o1111, "EB": 1}
RAM = {X: 0o12345, X + 1: 0o23456}

# name -> (words, cycles before the instruction's own ones: 1 for EXTEND)
CODE = {
    "CA": [0o30400], "CS": [0o40400], "AD": [0o60400], "MASK": [0o70400], "CCS": [0o10400],
    "INDEX": [0o50400], "TS": [0o54400], "XCH": [0o56400], "LXCH": [0o22400], "INCR": [0o24400],
    "ADS": [0o26400], "DXCH": [0o52401], "DAS": [0o20401],
    "QXCH": [E, 0o22400], "AUG": [E, 0o24400], "DIM": [E, 0o26400], "DCA": [E, 0o30401], "DCS": [E, 0o40401],
    "SU": [E, 0o60400], "MSU": [E, 0o20400], "MP": [E, 0o70400], "DV": [E, 0o10400], "INDEX (extended)": [E, 0o50400],
}
CYCLES = {"CA": 2, "CS": 2, "AD": 2, "MASK": 2, "CCS": 2, "INDEX": 2, "TS": 2, "XCH": 2, "LXCH": 2, "INCR": 2,
          "ADS": 2, "DXCH": 3, "DAS": 3, "QXCH": 2, "AUG": 2, "DIM": 2, "DCA": 3, "DCS": 3, "SU": 2, "MSU": 2,
          "MP": 3, "DV": 6, "INDEX (extended)": 2}
OLD, ERASED, NEW = "old", "erased", "new"


def rope(words: list[int]) -> dict[int, int]:
    """The instruction, then harmless words that end in a two-word loop."""
    out = {T + i: w for i, w in enumerate(words)}
    n = len(words)
    for i in range(4):                    # CCS may skip up to three
        out[T + n + i] = 0o30000          # CA A
    out[T + n + 4] = 0o10000 | Z + n + 5  # TCF
    out[T + n + 5] = 0o10000 | Z + n + 4
    return out


@dataclass
class Row:
    name: str
    cycles: int
    after: dict[int, int]                          # operand words once it has finished
    states: dict[tuple[int, int], tuple[str, ...]]     # (cycle, time pulse) -> state of X, X+1
    touches: list[tuple[int, int, bool]]           # (cycle, word offset, changed) in order

    @property
    def writes(self) -> list[int]:
        return [o for _, o, c in self.touches if c]


def _state(a: int, r, after: dict[int, int]) -> str:
    v, good = r.ram.get(a, (RAM[a], True))
    if not good:
        return ERASED if v == 0 else f"bad:{v:05o}"
    if v == RAM[a]:
        return OLD                                 # reads: nothing to tell old from new
    return NEW if v == after[a] else f"other:{v:05o}"


def measure(name: str, ex=map) -> Row:
    words, n = CODE[name], CYCLES[name]
    lead = len(words) - 1
    base = run(rope(words), T, regs=REGS, ram=RAM, limit=lead + n + 3, trace=True)
    after = {a: base.ram.get(a, (RAM[a], True))[0] for a in RAM}
    touches = [(m - lead, a - X, after[a] != RAM[a]) for m, tp, a, w in base.trace if a in RAM and w == 0]
    pts = [(m, tp) for m in range(1, n + 1) for tp in range(1, 13)]
    runs = ex(lambda p: run(rope(words), T, regs=REGS, ram=RAM, mct=p[0] + lead, tp=p[1]), pts)
    states = {p: tuple(_state(a, r, after) for a in RAM) for p, r in zip(pts, runs)}
    return Row(name, n, after, states, touches)


def predicted(row: Row, m: int, tp: int) -> tuple[str, ...]:
    """The rule the rest of agclift uses: a touched word is erased from T06 to T10 of its
    cycle, and has its new value from T11."""
    out = [OLD, OLD]
    for c, o, changed in row.touches:
        if (m, tp) >= (c, 11):
            out[o] = NEW if changed else OLD
        elif (m, tp) >= (c, 6):
            out[o] = ERASED
    return tuple(out)


def reread(name: str):
    """Run the instruction on an operand that an earlier GOJAM erased."""
    words = CODE[name]
    r = run(rope(words), T, regs=REGS, ram=RAM, bad={X: 0}, limit=len(words) + 12, after=2)
    v, good = r.ram.get(X, (None, True))
    return r.gojams, r.alarms, v, good


def measure_all(jobs: int = 8) -> list[Row]:
    with ThreadPoolExecutor(jobs) as ex:
        return [measure(n, ex.map) for n in CODE]


def alarm_times(jobs: int = 8) -> dict[str, list[tuple[int, int]]]:
    """(memory cycle, time pulse) of the GOJAM each alarm raises, over many starting points."""
    loop = {T: 0o52401, T + 1: 0o30000, T + 2: 0o10000 | Z}      # DXCH X ; CA A ; TCF back
    straight = {T + i: 0o30000 for i in range(0o1600)}           # nothing but CA A: no TC or TCF at all
    cases = [("oscillator", dict(mct=1 + p // 12, tp=1 + p % 12), loop) for p in range(24)]
    cases += [("voltage", dict(src=VFAIL, mct=m, tp=1 + m % 12, width=700_000, limit=600), loop) for m in range(1, 300, 9)]
    cases += [("parity", dict(bad={X: 0}, limit=20), rope(CODE[n])) for n in CODE]
    cases += [("tc-trap", dict(limit=4000), c) for c in ({T: 0o10000 | Z}, {T: Z}, straight)]
    cases += [("rupt-lock", dict(limit=12000), {**{T + i: 0o30000 for i in range(pad)}, T + pad: 0o10000 | Z}) for pad in range(1, 5)]
    out: dict[str, list] = {}
    with ThreadPoolExecutor(jobs) as ex:
        for (name, kw, code), r in zip(cases, ex.map(lambda c: run(c[2], T, regs=REGS, ram=RAM, **c[1]), cases)):
            seen = r.alarms[0][0] if r.alarms else None
            if name != "oscillator" and seen != name:
                name = f"{name} expected, {seen} seen"
            out.setdefault(name, []).extend(r.gojams[:1])
    return out


def clock(jobs: int = 8) -> list[tuple[tuple[int, int], str]]:
    """A GOJAM around a TIME1 overflow (which counts TIME2 in the next cycle): is time lost?"""
    t2, t1 = 0o24, 0o25
    code = {T: 0o30000, T + 1: 0o30000, T + 2: 0o10000 | Z, 2048: 4, 2049: 0o30000, 2050: 0o30000, 2051: 0o14001}
    ram = {t2: 5, t1: 0o37777}
    base = run(code, T, ram=ram, limit=900, trace=True)
    m0 = next(m for m, _, a, _ in base.trace if a == t1)
    pts = [(m, tp) for m in (m0 - 1, m0, m0 + 1, m0 + 2) for tp in range(1, 13)]
    out = []
    with ThreadPoolExecutor(jobs) as ex:
        for (m, tp), r in zip(pts, ex.map(lambda p: run(code, T, ram=ram, mct=p[0], tp=p[1], after=30), pts)):
            now = tuple(r.ram.get(a, (ram[a], True))[0] for a in (t2, t1))
            out.append(((m - m0, tp), "kept" if now == (6, 0) else "TIME1 lost" if m == m0 else "TIME2 lost"))
    return out
