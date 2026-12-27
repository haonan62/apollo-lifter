"""Restarts inside an instruction, on the gate-level AGC replica.

The netlist is virtualagc/agc_simulation (MIT; fetched into third_party/, compiled
locally with Icarus Verilog). `run` starts any instruction of a rope with given
registers and erasable memory, raises GOJAM at a chosen time pulse of a chosen
memory cycle, and returns what is left in memory.

Hardware words carry an odd-parity bit: bit 16 is the sign, bit 15 the parity.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
SIMDIR = os.path.join(ROOT, "third_party", "agc_simulation")
BUILD = os.path.join(ROOT, "build", "replica")
NWORDS = 36 * 1024
STUB = 0o4000                    # where GOJAM starts the program
STRT2, VFAIL = 0, 1              # oscillator fail (asynchronous), voltage fail


def available() -> bool:
    return shutil.which("iverilog") is not None and os.path.exists(os.path.join(SIMDIR, "modules", "timer.v"))


def hw(w: int) -> int:
    """15-bit word -> 16-bit hardware word with odd parity."""
    w &= 0o77777
    return (w & 0o40000) << 1 | (w.bit_count() % 2 == 0) << 14 | w & 0o37777


def unhw(h: int) -> tuple[int, bool]:
    """Hardware word -> (15-bit word, parity is good)."""
    return (h >> 1) & 0o40000 | h & 0o37777, h.bit_count() % 2 == 1


def _component(name: str) -> str:
    """The replica's memory chips, made loadable and observable."""
    s = open(os.path.join(SIMDIR, "components", name)).read()

    def sub(a, b):
        nonlocal s
        if s.count(a) != 1:
            raise RuntimeError(f"{name}: expected {a!r} once; is agc_simulation at another revision?")
        s = s.replace(a, b)
    if name == "SST39VF200A.v":
        sub('            case (addr)\n`include "roms/rom.v"\n            default: data = 16\'hFFFF;\n            endcase',
            "            data = rom[addr];\n            seen[addr] = seen[addr] + 1;\n            reads = reads + 1;")
        sub("    reg [15:0] data;\n", "    reg [15:0] data;\n    reg [15:0] rom[0:131071];\n    integer seen[0:131071];\n"
            "    integer reads = 0, k;\n    initial for (k = 0; k < 131072; k = k + 1) begin rom[k] = 16'hFFFF; seen[k] = 0; end\n")
    else:
        sub("            ram[addr] = write_word;\n", "            ram[addr] = write_word;\n            writes = writes + 1;\n")
        # both strobes at once (T04): the chip's write enable turns its outputs off, so it writes the bus
        sub('            $display("ERROR: Write and read on MRAM");\n            $finish;\n',
            '            $display("OVERLAP %0t %0o", $time, addr);\n            ram[addr] = write_word;\n            writes = writes + 1;\n')
        sub("    reg [15:0] ram[0:2047];\n", "    reg [15:0] ram[0:2047];\n    integer writes = 0;\n")
    return s


def build() -> str:
    """Compile the replica with the test bench (cached by content)."""
    if not available():
        raise RuntimeError("needs Icarus Verilog and scripts/fetch_sources.sh")
    patched = {n: _component(n) for n in ("SST39VF200A.v", "MR0A16A.v")}
    src = [os.path.join(SIMDIR, d, f) for d in ("components", "modules") for f in sorted(os.listdir(os.path.join(SIMDIR, d)))
           if f.endswith(".v") and f not in patched]
    src += [os.path.join(SIMDIR, "agc.v"), os.path.join(HERE, "tb.v")]
    h = hashlib.sha256("".join(patched.values()).encode())
    for f in src:
        h.update(open(f, "rb").read())
    out = os.path.join(BUILD, h.hexdigest()[:16] + ".vvp")
    if not os.path.exists(out):
        os.makedirs(BUILD, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            for n, s in patched.items():
                open(os.path.join(tmp, n), "w").write(s)
            r = subprocess.run(["iverilog", "-g2005", "-o", out + f".{os.getpid()}", *src, *(os.path.join(tmp, n) for n in patched)],
                               capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("iverilog failed:\n" + r.stderr[-2000:])
        os.replace(out + f".{os.getpid()}", out)
    return out


@dataclass
class Run:
    gojams: list[tuple[int, int]]             # (memory cycle, time pulse); cycle < 0: after the first one
    ram: dict[int, tuple[int, bool]]          # changed words: address -> (value, parity good)
    before: dict[int, int]
    seen: dict[int, int]                      # rope words read after the first GOJAM -> times
    overlap: bool                             # read and write strobes met (T04)
    cycles: int
    alarms: list[tuple[str, int, int]] = field(default_factory=list)     # (line, memory cycle, time pulse)
    trace: list[tuple[int, int, int, int]] = field(default_factory=list)   # (mct, tp, address, hw word)


def _stub(target: int, regs: dict[str, int], relint: bool = False) -> dict[int, int]:
    """Code at 4000 that sets the registers and jumps to target (a rope location)."""
    bank, off = divmod(target, 1024)
    code, const = [], []
    base = 2 * 1024

    def load(v):
        const.append(v & 0o77777)
        code.append(("CA", len(const) - 1))
    sup = bank >= 0o40                        # banks 40-43 are 30-33 with the superbank bit
    fb = bank - 0o10 if sup else bank
    if not relint:
        code.append(0o00004)                  # INHINT
    load(0o100 if sup else 0)
    code += [0o00006, 0o01007]                # EXTEND; WRITE 7
    load(fb << 10 | regs.get("EB", 0) & 7)    # BBANK
    code.append(0o54006)                      # TS BB
    for r, op in (("Q", 0o54002), ("L", 0o54001)):
        load(regs.get(r, 0))
        code.append(op)
    load(regs.get("A", 0))
    z = 0o4000 + (bank - 2) * 0o2000 + off if bank in (2, 3) else 0o2000 + off
    code.append(0o10000 | z)                  # TCF target
    n = len(code)
    if target in range(base, base + n + len(const)):
        raise ValueError("target overlaps the boot stub")
    out = {base + i: 0o30000 | (0o4000 + n + c[1]) if isinstance(c, tuple) else c for i, c in enumerate(code)}
    out.update({base + n + i: v for i, v in enumerate(const)})
    return out


def run(rope: dict[int, int] | list[int], target: int, *, regs: dict[str, int] | None = None,
        ram: dict[int, int] | None = None, mct: int = -1, tp: int = 1, ns: int = 0, width: int = 2000,
        src: int = STRT2, after: int = 0, limit: int = 40, trace: bool = False,
        bad: dict[int, int] | None = None, relint: bool = False,
        stop: int | None = None) -> Run:
    """Run `target` with interrupts inhibited (unless `relint`); GOJAM at time pulse `tp` of its memory cycle
    `mct` (1 = first). Finish `after` cycles past GOJAM, `limit` cycles past the start, or
    when the rope word `stop` is read.
    A `width` well under a time pulse makes the replica write to stray addresses; an
    oscillator failure lasts far longer, so the default is 2 us. `ram` maps erasable addresses to words; `bad` overrides them with raw hardware words."""
    exe = build()
    if mct > 0 and stop is None:
        limit = max(limit, mct + 1)
    words = [hw(0)] * NWORDS
    for l, w in (rope.items() if isinstance(rope, dict) else enumerate(rope)):
        words[l] = hw(w or 0)
    boot = list(words)
    for l, w in _stub(target, regs or {}, relint).items():
        boot[l] = hw(w)
    mem = [hw(0)] * 2048
    for a, w in (ram or {}).items():
        mem[a] = hw(w)
    for a, w in (bad or {}).items():
        mem[a] = w
    with tempfile.TemporaryDirectory() as tmp:
        for n, ws in (("boot", boot), ("rope", words), ("ram", mem)):
            with open(os.path.join(tmp, n), "w") as f:
                f.write("\n".join(f"{w:04x}" for w in ws))
        r = subprocess.run(["vvp", "-n", exe, "+boot=boot", "+rope=rope", "+ram=ram", f"+target={target}", f"+mct={mct}",
                            f"+tp={tp}", f"+ns={ns}", f"+width={width}", f"+src={src}", f"+after={after}", f"+limit={limit}",
                            f"+trace={int(trace)}", f"+stop={-1 if stop is None else stop}"], cwd=tmp, capture_output=True, text=True)
    if "DONE" not in r.stdout:
        raise RuntimeError("replica run did not finish:\n" + r.stdout[-1500:] + r.stderr[-500:])
    out = Run([], {}, {}, {}, False, 0)
    for line in r.stdout.splitlines():
        k, *f = line.split()
        if k == "GOJAM":
            out.gojams.append((int(f[1]), int(f[2])))
        elif k == "ALARM":
            out.alarms.append((f[3], int(f[1]), int(f[2])))
        elif k == "RAM":
            a = int(f[0], 8)
            out.before[a] = unhw(int(f[1], 8))[0]
            out.ram[a] = unhw(int(f[2], 8)) if not re.search("[xz]", f[2], re.I) else (-1, False)
        elif k == "SEEN":
            out.seen[int(f[0])] = int(f[1])
        elif k == "OVERLAP":
            out.overlap = True
        elif k == "MEMW":
            out.trace.append((int(f[1]), int(f[2]), int(f[3], 8), int(f[4], 8) if f[4].isdigit() else -1))
        elif k == "DONE":
            out.cycles = int(f[1]) + int(f[2])
    if mct > 0 and src == STRT2 and not out.gojams:
        raise RuntimeError(f"no GOJAM: the run ended after {out.cycles} cycles, before cycle {mct}")
    return out
