"""Run lifted programs on the yaAGC CPU core, with restarts injected.

`Sim` loads the rope agclift assembled (not a separately built image) into
yaAGC's `agc_engine` through a small C shim (`agcshim.c`), so experiments run
exactly the words the analysis lifted, with the real Executive, Waitlist,
interrupts and counters. yaAGC is compiled on first use from
`third_party/virtualagc/yaAGC` (fetched by scripts/fetch_sources.sh; GPL v2,
built locally into build/agcsim/, not distributed).

The shim counts how often each rope location executes, logs output-channel
writes, gives access to erasable memory and channels, and performs a GOJAM the
way yaAGC does when a hardware alarm fires (between instructions; the GOJAM
pilot showed real restarts can also land inside one).
"""

from __future__ import annotations

import ctypes
import os
import subprocess

from ..lift.program import BANK_WORDS, Program

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
YAAGC = os.path.join(ROOT, "third_party", "virtualagc", "yaAGC")
BUILD = os.path.join(ROOT, "build", "agcsim")
SHIM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agcshim.c")
LIB = os.path.join(BUILD, "libagcsim.dylib" if os.uname().sysname == "Darwin" else "libagcsim.so")

CYCLES_PER_SECOND = 1024000 // 12          # one memory cycle is 11.72 microseconds
NLOCS = 36 * BANK_WORDS


class SimUnavailable(RuntimeError):
    pass


def build(force: bool = False) -> str:
    srcs = [SHIM, os.path.join(YAAGC, "agc_engine.c"), os.path.join(YAAGC, "agc_engine_init.c")]
    if not all(os.path.exists(s) for s in srcs):
        raise SimUnavailable("yaAGC sources missing: run scripts/fetch_sources.sh")
    if not force and os.path.exists(LIB) and \
            os.path.getmtime(LIB) >= max(os.path.getmtime(s) for s in [*srcs, __file__]):
        return LIB
    os.makedirs(BUILD, exist_ok=True)
    srcs[1] = _corrected_engine(srcs[1])
    tmp = f"{LIB}.{os.getpid()}"               # moved into place: several runs may build at once
    cmd = [os.environ.get("CC", "cc"), "-O2", "-fcommon", "-shared", "-fPIC", "-w", "-I", YAAGC, "-o", tmp, *srcs]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SimUnavailable(f"building the yaAGC shim failed:\n{r.stderr[-2000:]}")
    os.replace(tmp, LIB)
    return LIB


def _corrected_engine(path: str) -> str:
    """A copy of agc_engine.c with one bug fixed. DV takes L as 16 bits but tests it for
    -0 as 15, so a positive A with L = -0 loses a unit of A: 3216,-0 / 14464 gives 3641
    where the gate-level replica gives 3642 (tests/test_interp.py). The interpreter's
    DDV gets there for a negative dividend whose low word is +0."""
    s = open(path).read()
    old = "AccPair[1] = c (RegL);\n\t  Dividend = SpToDecent"
    if s.count(old) != 1:
        raise SimUnavailable("agc_engine.c: the DV code has changed; check whether its -0 bug is fixed")
    out = os.path.join(BUILD, "agc_engine_dv.c")
    with open(f"{out}.{os.getpid()}", "w") as f:
        f.write(s.replace(old, old.replace("c (RegL)", "077777 & c (RegL)")))
    os.replace(f.name, out)
    return out


_lib = None


def _load():
    global _lib
    if _lib is None:
        lib = ctypes.CDLL(build())
        P, I, U64 = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint64
        for name, res, args in [
            ("sim_new", P, [ctypes.c_char_p]), ("sim_free", None, [P]),
            ("sim_run", U64, [P, U64]), ("sim_run_until", U64, [P, I, U64]),
            ("sim_run_stops", I, [P, ctypes.POINTER(ctypes.c_int32), I, U64]), ("sim_load", None, [P, ctypes.POINTER(ctypes.c_int32), I]),
            ("sim_cycles", U64, [P]), ("sim_mct", U64, [P]), ("sim_loc", I, [P]),
            ("sim_counts", ctypes.POINTER(ctypes.c_uint32), [P]), ("sim_clear_counts", None, [P]),
            ("sim_log", I, [P, ctypes.POINTER(ctypes.c_int32), I]), ("sim_clear_log", None, [P]),
            ("sim_get", I, [P, I]), ("sim_set", None, [P, I, I]),
            ("sim_get_channel", I, [P, I]), ("sim_set_input", None, [P, I, I]),
            ("sim_in_isr", I, [P]), ("sim_allow_interrupt", I, [P]), ("sim_gojam", None, [P]),
            ("sim_jump", None, [P, I, I]), ("sim_fixed", I, [P, I]), ("sim_alarms", None, [I, I]), ("sim_flags", I, [P]), ("sim_clone", P, [P]),
            ("sim_mask_interrupts", None, [I]), ("sim_request_interrupt", None, [P, I]),
            ("sim_set_allow", None, [P, I]), ("sim_rupt_seen", ctypes.POINTER(ctypes.c_uint8), [P]),
            ("sim_dump", None, [P, ctypes.POINTER(ctypes.c_int32)]),
        ]:
            f = getattr(lib, name)
            f.restype = res
            f.argtypes = args
        _lib = lib
    return _lib


def write_bin(prog: Program, path: str) -> None:
    """The rope in yaYUL .bin layout: banks 2, 3, 0, 1, 4 ... 35; each word is
    big-endian (value << 1), parity bit 0 (so yaAGC does not check parity)."""
    out = bytearray()
    for bank in [2, 3, 0, 1, *range(4, 36)]:
        for off in range(BANK_WORDS):
            v = prog.value(bank * BANK_WORDS + off) or 0
            w = (v & 0o77777) << 1
            out += bytes((w >> 8, w & 0xFF))
    with open(path, "wb") as f:
        f.write(out)


class Sim:
    def __init__(self, prog: Program):
        self.prog = prog
        self.lib = _load()
        os.makedirs(BUILD, exist_ok=True)
        self.rom = os.path.join(BUILD, f"{prog.name or 'rope'}.bin")
        write_bin(prog, self.rom)
        self.h = self.lib.sim_new(self.rom.encode())
        if not self.h:
            raise SimUnavailable(f"yaAGC could not load {self.rom}")

    def clone(self) -> "Sim":
        """An independent copy of this simulator, to branch an experiment from."""
        c = Sim.__new__(Sim)
        c.prog, c.lib, c.rom = self.prog, self.lib, self.rom
        c.h = self.lib.sim_clone(self.h)
        return c

    def step_instructions(self, n: int, in_isr: bool = False, max_cycles: int = 10 ** 7) -> int:
        """Run until n more instructions have started outside interrupt
        service (or anywhere, with in_isr); returns cycles run."""
        prev = self.loc
        done = 0
        c0 = self.cycles
        while done < n and self.cycles - c0 < max_cycles:
            self.run(1)
            l = self.loc
            if l != prev and (in_isr or not self.lib.sim_in_isr(self.h)):
                done += 1
            prev = l
        return self.cycles - c0

    def run_phase_change(self, site) -> bool:
        """Run a PHASCHNG/2PHSCHNG call site in yaAGC (the flight code writes
        the restart words) and stop when it returns to its caller."""
        self.jump(site.loc)
        return self.run_until(site.ret, 50000)

    def __del__(self):
        h = getattr(self, "h", None)
        if h:
            self.lib.sim_free(h)
            self.h = None

    # --- running ---------------------------------------------------------------
    def run(self, cycles: int) -> int:
        return self.lib.sim_run(self.h, cycles)

    def run_seconds(self, s: float) -> int:
        return self.run(int(s * CYCLES_PER_SECOND))

    def run_until(self, where, max_cycles: int) -> bool:
        """Run until the location (label or loc) executes; True if it did."""
        loc = self._loc(where)
        return self.lib.sim_run_until(self.h, loc, max_cycles) < max_cycles

    def run_stops(self, locs, max_cycles: int) -> int | None:
        """Take a step, then run until one of the locations is reached; that location or None."""
        r = self.lib.sim_run_stops(self.h, (ctypes.c_int32 * len(locs))(*locs), len(locs), max_cycles)
        return None if r < 0 else r

    def jump(self, where, ebank: int | None = None) -> None:
        """Continue at a rope location, with its source EBANK= unless given.
        Waits until no interrupt is being serviced, so the jump leaves the
        interrupted job (it does not return through RESUME)."""
        loc = self._loc(where)
        for _ in range(100000):
            if not self.lib.sim_in_isr(self.h):
                break
            self.run(1)
        if ebank is None:
            w = self.prog.word(loc)
            ebank = w.ebank if w is not None and w.ebank is not None else -1
        self.lib.sim_jump(self.h, loc, ebank)

    def power_up(self, seconds: float = 3.0) -> None:
        """Power up into P00. yaAGC's erasable starts all zero, which makes every
        phase pair inconsistent (PHASE = -PHASE = 0): GOPROG then raises 1107 and
        restarts from garbage. Writing consistent, inactive pairs first
        (PHASE = +0, -PHASE = -0) gives the clean path: no active group, mode not
        -0, so GOPROG goes to P00 (GOTOPOOH)."""
        for g in range(1, 7):
            self.set(f"PHASE{g}", 0)
            self.set(f"-PHASE{g}", 0o77777)
        self.run_seconds(seconds)

    def gojam(self) -> None:
        self.lib.sim_gojam(self.h)

    @property
    def cycles(self) -> int:
        return self.lib.sim_cycles(self.h)

    @property
    def mct(self) -> int:
        """Cycles as the hardware counts them: yaAGC charges an untaken BZF/BZMF one, not two."""
        return self.lib.sim_mct(self.h)

    @property
    def loc(self) -> int:
        return self.lib.sim_loc(self.h)

    # --- observing ----------------------------------------------------------------
    def counts(self) -> list[int]:
        p = self.lib.sim_counts(self.h)
        return p[:NLOCS]

    def clear_counts(self) -> None:
        self.lib.sim_clear_counts(self.h)

    def executed(self, where) -> int:
        return self.lib.sim_counts(self.h)[self._loc(where)]

    def channel_log(self, max_entries: int = 262144) -> list[tuple[int, int, int]]:
        buf = (ctypes.c_int32 * (3 * max_entries))()
        n = self.lib.sim_log(self.h, buf, max_entries)
        return [(buf[3 * i], buf[3 * i + 1], buf[3 * i + 2]) for i in range(n)]

    def clear_log(self) -> None:
        self.lib.sim_clear_log(self.h)

    # --- memory -----------------------------------------------------------------------
    def addr(self, name_or_addr) -> int:
        if isinstance(name_or_addr, int):
            return name_or_addr
        base, _, off = name_or_addr.partition("+")
        return self.prog.erasable_symbols[base.strip()] + (int(off, 0) if off.strip() else 0)

    def get(self, name_or_addr) -> int:
        return self.lib.sim_get(self.h, self.addr(name_or_addr))

    def dump(self) -> list[int]:
        """All 2048 erasable words."""
        buf = (ctypes.c_int32 * 0o4000)()
        self.lib.sim_dump(self.h, buf)
        return list(buf)

    def load(self, mem: list[int], start: int = 0o61) -> None:
        """Set all erasable words from `start` (past the registers and counters) on."""
        self.lib.sim_load(self.h, (ctypes.c_int32 * 0o4000)(*mem), start)

    def set(self, name_or_addr, value: int) -> None:
        self.lib.sim_set(self.h, self.addr(name_or_addr), value)

    def fixed(self, loc: int) -> int:
        return self.lib.sim_fixed(self.h, loc)

    def channel(self, ch: int) -> int:
        return self.lib.sim_get_channel(self.h, ch)

    def set_input(self, ch: int, value: int) -> None:
        self.lib.sim_set_input(self.h, ch, value)

    def _loc(self, where) -> int:
        return where if isinstance(where, int) else self.prog.loc(where)
