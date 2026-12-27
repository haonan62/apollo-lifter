"""A small concrete emulator for Block II basic instructions.

It runs the assembled rope directly, so the restart analysis can execute the
program's own PHASCHNG and RESTARTS code instead of re-implementing them.
Service routines (NOVAC, FINDVAC, WAITLIST, ...) can be replaced by stubs that
record the request and return the way the real routine would.

Not modelled: interrupts, counters, timing, the interpreter, I/O devices
(channels are plain storage). Instruction semantics follow the Block II
instruction set; MP and DV are exact for the operand ranges used by the
restart code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .. import words as W
from .decode import decode
from .program import BANK_WORDS, Program

A, L, Q, EB, FB, Z, BB, ZERO = range(8)
CYR, SR, CYL, EDOP = 0o20, 0o21, 0o22, 0o23
SUPERBNK = 7  # channel 7


class EmuError(RuntimeError):
    pass


@dataclass
class Write:
    step: int
    addr: int          # erasable pseudo-address (EB*0400 + offset for banked)
    old: int
    new: int
    pc: int            # rope loc (or -1 - erasable address) of the writing instruction


@dataclass
class Stub:
    name: str
    inline: int                       # words to skip after Q
    handler: Callable[["Emu"], None] | None = None
    stop: bool = False


def cpu_address(loc: int) -> tuple[int, int, bool]:
    """(FB bank number, 12-bit address, superbank) for executing at a rope loc."""
    bank, off = divmod(loc, BANK_WORDS)
    if bank == 2:
        return 2, 0o4000 + off, False
    if bank == 3:
        return 3, 0o6000 + off, False
    if bank >= 0o40:
        return 0o30 + (bank - 0o40), 0o2000 + off, True
    return bank, 0o2000 + off, False


class Emu:
    def __init__(self, prog: Program):
        self.prog = prog
        self.erasable = [0] * 0o4000           # 2048 words, pseudo-addressed
        self.reg16 = {A: 0, Q: 0}              # 16-bit registers
        self.channels = [0] * 0o1000
        self.z = 0
        self.extend = False
        self.index = 0
        self.index_pending = False
        self.inhint = False
        self.in_rupt = False
        self.steps = 0
        self.writes: list[Write] = []
        self.trace: list[int] = []
        self.touched: list[int] | None = None  # set to [] to log each erasable word a step reads
        self.calls: list[tuple[str, dict]] = []
        self.stubs: dict[int, Stub] = {}      # rope loc -> stub
        self.stopped: str | None = None
        self._pc_loc = -1
        self._prefetch: tuple[int, int] | None = None

    # ---- memory ----

    def fb(self) -> int:
        return (self.erasable[FB] >> 10) & 0o37

    def eb(self) -> int:
        return (self.erasable[EB] >> 8) & 0o7

    def superbit(self) -> bool:
        return bool(self.channels[SUPERBNK] & 0o100)

    def set_bank(self, fb: int, superbank: bool = False) -> None:
        self._wreg(FB, fb << 10)
        if superbank:
            self.channels[SUPERBNK] |= 0o100
        else:
            self.channels[SUPERBNK] &= ~0o100

    def erasable_pseudo(self, k: int) -> int:
        if k < 0o1400:
            return k
        return self.eb() * 0o400 + (k - 0o1400)

    def fixed_loc(self, k: int) -> int:
        if 0o4000 <= k <= 0o7777:
            return (k // 0o2000) * BANK_WORDS + (k % 0o2000)
        b = self.fb()
        if b >= 0o30 and self.superbit():
            b += 0o10
        return b * BANK_WORDS + (k - 0o2000)

    def read(self, k: int) -> int:
        """15-bit view of memory or register k (12-bit address)."""
        k &= 0o7777
        if k >= 0o2000:
            v = self.prog.value(self.fixed_loc(k))
            return 0 if v is None else v
        if k in (A, Q):
            return W.correct(self.reg16[k])
        if k == ZERO:
            return 0
        e = self.erasable_pseudo(k)
        if self.touched is not None and e >= 8:
            self.touched.append(e)
        return self.erasable[e]

    def read16(self, k: int) -> int:
        k &= 0o7777
        if k in (A, Q):
            return self.reg16[k]
        return W.sign_extend(self.read(k))

    def _wreg(self, k: int, v: int) -> None:
        v &= W.MASK15
        if k == EB:
            self.erasable[EB] = v & 0o3400
            self.erasable[BB] = (self.erasable[BB] & 0o76000) | (v >> 8 & 7)
        elif k == FB:
            self.erasable[FB] = v & 0o76000
            self.erasable[BB] = (v & 0o76000) | (self.erasable[BB] & 7)
        elif k == BB:
            self.erasable[BB] = v & 0o76007
            self.erasable[FB] = v & 0o76000
            self.erasable[EB] = (v & 7) << 8
        else:
            self.erasable[k] = v

    def write(self, k: int, v: int, v16: int | None = None) -> None:
        """Store into memory/register k. v16 is the full A-style value if known."""
        k &= 0o7777
        if k >= 0o2000:
            return                                   # fixed memory: ignored
        if k in (A, Q):
            self.reg16[k] = (v16 if v16 is not None else W.sign_extend(v)) & W.MASK16
            return
        v &= W.MASK15
        if k == ZERO:
            return
        if k == Z:
            self.z = v & 0o7777
            self.erasable[Z] = self.z
            return
        if k == CYR:
            v = W.cyr(v)
        elif k == SR:
            v = W.sr(v)
        elif k == CYL:
            v = W.cyl(v)
        elif k == EDOP:
            v = W.edop(v)
        e = self.erasable_pseudo(k)
        old = self.erasable[e]
        if k in (EB, FB, BB):
            self._wreg(k, v)
        else:
            self.erasable[e] = v
        self.writes.append(Write(self.steps, e, old, v, self._pc_loc))

    def poke(self, addr: int, v: int) -> None:
        """Set an erasable word by pseudo-address (no write record)."""
        self.erasable[addr] = v & W.MASK15

    def peek(self, addr: int) -> int:
        return self.erasable[addr]

    # ---- control ----

    def start_at(self, loc: int) -> None:
        fb, z, sup = cpu_address(loc)
        if loc // BANK_WORDS not in (2, 3):
            self.set_bank(fb, sup)
        self.z = z

    def current_loc(self) -> int | None:
        if self.z >= 0o2000:
            return self.fixed_loc(self.z)
        return None

    def gojam(self) -> None:
        """Hardware restart between instructions, as yaAGC models it: Q gets Z,
        Z goes to 4000, interrupts are enabled, channels 5, 6 and 10-14 are
        cleared, erasable memory is untouched."""
        self.reg16[Q] = self.z
        self.z = 0o4000
        self.erasable[Z] = self.z
        self.inhint = False
        self.extend = False
        self.index_pending = False
        self._prefetch = None
        for c in (5, 6, 0o10, 0o11, 0o12, 0o13, 0o14):
            self.channels[c] = 0
        self.stopped = None

    def snapshot(self) -> dict:
        return {"erasable": list(self.erasable), "reg16": dict(self.reg16),
                "channels": list(self.channels), "z": self.z, "extend": self.extend,
                "index": self.index, "index_pending": self.index_pending,
                "inhint": self.inhint, "prefetch": self._prefetch}

    def stub(self, name: str, inline: int = 0, handler=None, stop: bool = False) -> None:
        self.stubs[self.prog.loc(name)] = Stub(name, inline, handler, stop)

    def run(self, max_steps: int = 20000, until: Callable[["Emu"], bool] | None = None) -> None:
        while self.stopped is None:
            if until is not None and until(self):
                return
            if self.steps >= max_steps:
                raise EmuError(f"step limit at Z={self.z:04o}")
            self.step()

    def _do_stub(self, st: Stub) -> None:
        q = W.correct(self.reg16[Q]) & 0o7777
        args = [self.read(q + i) for i in range(st.inline)]
        self.calls.append((st.name, {"A": W.correct(self.reg16[A]), "L": self.read(L),
                                     "args": args, "q": q, "step": self.steps}))
        if st.handler:
            st.handler(self)
        if st.stop:
            self.stopped = st.name
            return
        self.z = (q + st.inline) & 0o7777

    def step(self) -> None:
        loc = self.current_loc()
        if loc is not None and loc in self.stubs and not self.extend and not self.index_pending:
            self._do_stub(self.stubs[loc])
            return
        self._pc_loc = loc if loc is not None else -1 - self.erasable_pseudo(self.z)
        self.trace.append(self._pc_loc)
        if self._prefetch is not None and self._prefetch[1] == self.z:
            word = self._prefetch[0]
        else:
            word = self.read(self.z)
        self._prefetch = None
        here = self.z
        self.z = (self.z + 1) & 0o7777
        self.erasable[Z] = self.z
        if self.index_pending:
            word = (word + self.index) & W.MASK15
            self.index_pending = False
        ext = self.extend
        self.extend = False
        self.steps += 1
        self._exec(decode(word, ext), word, here, ext)

    # ---- instruction semantics ----

    def _a16(self) -> int:
        return self.reg16[A]

    def _set_a(self, v16: int) -> None:
        self.reg16[A] = v16 & W.MASK16

    def _bump(self, k: int, d: int) -> int:
        """k plus or minus one, overflow-corrected: 37777 + 1 wraps to +0."""
        return W.correct(W.add16(self.read16(k), W.sign_extend(W.from_int(d))))

    def _exec(self, ins, word: int, here: int, ext: bool) -> None:
        op = ins.op
        k = word & (0o7777 if op in ("TC", "TCF", "CA", "CS", "AD", "MASK", "DCA", "DCS", "BZF",
                                     "BZMF", "MP", "INDEX") else 0o1777)
        if op in ("DCA", "DCS"):
            k = (word & 0o7777) - 1
        if op in ("DXCH", "DAS"):
            k = (word & 0o1777) - 1
        if op == "INHINT":
            self.inhint = True
        elif op == "RELINT":
            self.inhint = False
        elif op == "EXTEND":
            self.extend = True
        elif op in ("TC", "RETURN"):
            # The next instruction is fetched during TC's own memory cycle, before
            # Q changes: that is why TC Q (RETURN) executes the old return address.
            self._prefetch = (self.read(k), k)
            self.reg16[Q] = self.z
            self.z = k
        elif op == "TCF":
            self.z = k
        elif op == "CCS":
            # A and Q keep their overflow bit: an overflowed value is never a zero
            skip, dabs = W.ccs16(self.reg16[k]) if k in (A, Q) else W.ccs(self.read(k))
            self._set_a(dabs)
            self.z = (self.z + skip) & 0o7777
        elif op == "INDEX":
            self.index = self.read(k)
            self.index_pending = True
            self.extend = ext
        elif op == "RESUME":
            # leave interrupt state: execute the saved instruction (BRUPT) as if
            # it were at ZRUPT - 1, then continue from ZRUPT
            zr = self.erasable[0o15] & 0o7777
            self.z = (zr - 1) & 0o7777
            self._prefetch = (self.erasable[0o17], self.z)
            self.in_rupt = False
        elif op == "CA":
            self._set_a(self.read16(k))
        elif op == "CS":
            self._set_a(~self.read16(k))
        elif op == "AD":
            self._set_a(W.add16(self._a16(), self.read16(k)))
        elif op == "SU":
            self._set_a(W.add16(self._a16(), ~self.read16(k) & W.MASK16))
        elif op == "MASK":
            # with a memory operand A is overflow-corrected first; registers use all 16 bits
            self._set_a(self._a16() & self.reg16[k] if k in (A, Q)
                        else W.sign_extend(W.correct(self._a16()) & self.read(k)))
        elif op == "TS":
            a = self._a16()
            self.write(k, W.correct(a), a)
            ov = W.overflow(a)
            if ov and k != A:
                self._set_a(1 if ov > 0 else W.MASK16 - 1)
                self.z = (self.z + 1) & 0o7777
            elif ov and k == A:
                self.z = (self.z + 1) & 0o7777
        elif op == "XCH":
            v = self.read16(k)
            self.write(k, W.correct(self._a16()), self._a16())
            self._set_a(v)
        elif op == "LXCH":
            v = self.read(k)
            self.write(k, self.read(L))
            self.write(L, v)
        elif op == "QXCH":
            v = self.read16(k)
            self.write(k, W.correct(self.reg16[Q]), self.reg16[Q])
            self.reg16[Q] = v
        elif op == "DXCH":
            a, l_ = self._a16(), self.read(L)
            v0, v1 = self.read16(k), self.read(k + 1)
            self.write(k + 1, l_)
            self.write(k, W.correct(a), a)
            self.write(L, v1)
            self._set_a(v0)
        elif op == "DCA":
            v1 = self.read(k + 1)
            self._set_a(self.read16(k))
            self.write(L, v1)
        elif op == "DCS":
            v1 = self.read(k + 1)
            self._set_a(~self.read16(k))
            self.write(L, ~v1)
        elif op == "INCR":
            self.write(k, self._bump(k, 1))
        elif op == "ADS":
            s = W.add16(self._a16(), self.read16(k))
            self._set_a(s)
            self.write(k, W.correct(s), s)
        elif op == "DAS":
            self._das(k)
        elif op == "AUG":
            v = self.read(k)
            self.write(k, self._bump(k, -1 if W.is_neg(v) else 1))
        elif op == "DIM":
            v = self.read(k)
            if not W.is_zero(v):
                self.write(k, self._bump(k, 1 if W.is_neg(v) else -1))
        elif op == "MSU":
            d = (W.to_int(W.correct(self._a16())) - W.to_int(self.read(k))) % 0o100000
            self._set_a(W.sign_extend(d if d < 0o40000 else d))
        elif op == "BZF":
            if W.is_zero(W.correct(self._a16())) and not W.overflow(self._a16()):
                self.z = k
        elif op == "BZMF":
            a = self._a16()
            if (W.is_zero(W.correct(a)) or W.is_neg(W.correct(a))) and not W.overflow(a) > 0:
                self.z = k
        elif op == "MP":
            self._mp(k)
        elif op == "DV":
            self._dv(k)
        elif op in ("READ", "WRITE", "RAND", "WAND", "ROR", "WOR", "RXOR"):
            self._chan(op, word & 0o777)
        else:
            raise EmuError(f"{op} not modelled at {here:04o}")

    def _chan(self, op: str, ch: int) -> None:
        def get(c):
            if c == 1:
                return self.read(L)
            if c == 2:
                return W.correct(self.reg16[Q])
            return self.channels[c] & W.MASK15

        def put(c, v):
            if c == 1:
                self.write(L, v)
            elif c == 2:
                self.reg16[Q] = W.sign_extend(v)
            else:
                self.channels[c] = v & W.MASK15
        a = W.correct(self._a16())
        cv = get(ch)
        if op == "READ":
            self._set_a(W.sign_extend(cv))
        elif op == "WRITE":
            put(ch, a)
        elif op == "RAND":
            self._set_a(W.sign_extend(a & cv))
        elif op == "WAND":
            put(ch, a & cv)
            self._set_a(W.sign_extend(a & cv))
        elif op == "ROR":
            self._set_a(W.sign_extend(a | cv))
        elif op == "WOR":
            put(ch, a | cv)
            self._set_a(W.sign_extend(a | cv))
        elif op == "RXOR":
            self._set_a(W.sign_extend(a ^ cv))

    def _das(self, k: int) -> None:
        # The words are added separately, with the carry out of the low word
        # added to the high one, so their signs may differ (as in yaAGC).
        lo = W.add16(W.sign_extend(self.read(L)), self.read16(k + 1))
        hi = W.add16(self._a16(), self.read16(k))
        carry = W.overflow(lo)
        if carry:
            hi = W.add16(hi, 1 if carry > 0 else W.MASK16 - 1)
        ov = W.overflow(hi)
        self.write(k + 1, W.correct(lo))
        self.write(k, W.correct(hi), hi)
        self._set_a(1 if ov > 0 else W.MASK16 - 1 if ov < 0 else 0)
        self.write(L, 0)

    def _mp(self, k: int) -> None:
        a = W.to_int(W.correct(self._a16()))
        b = W.to_int(self.read(k))
        p = a * b
        # A = +-0 times a nonzero word gives a zero of the product's sign;
        # anything times a zero in memory gives +0 (as in yaAGC)
        neg = (p < 0) or (b != 0 and a == 0 and (W.is_neg(W.correct(self._a16())) != (b < 0)))
        m = abs(p)
        hi, lo = m >> 14, m & 0o37777
        if neg:
            self._set_a(W.sign_extend(W.from_int(-hi) if hi else W.NEG0))
            self.write(L, W.from_int(-lo) if lo else W.NEG0)
        else:
            self._set_a(hi)
            self.write(L, lo)

    def _dv(self, k: int) -> None:
        num = W.to_int(W.correct(self._a16())) * 0o40000 + W.to_int(self.read(L))
        den = W.to_int(self.read(k))
        if den == 0:
            raise EmuError("DV by zero")
        q = int(abs(num) / abs(den))
        r = abs(num) - q * abs(den)
        qs = -1 if (num < 0) != (den < 0) else 1
        q = min(q, 0o37777)
        self._set_a(W.sign_extend(W.from_int(qs * q)))
        self.write(L, W.from_int((-1 if num < 0 else 1) * r))
