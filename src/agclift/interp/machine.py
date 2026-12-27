"""What each interpretive instruction does, as an executable definition.

The interpreter is a 24-bit-ish virtual machine built on the AGC: an accumulator
MPAC holding a double (DP, 2 words) or triple precision (TP, 3) scalar or a vector
of three doubles, a push-down list in the job's 43-word work area, index registers
X1/X2 with steps S1/S2, a return address QPRET and an overflow flag. `Machine.step`
executes one instruction from the words in the rope.

Arithmetic is defined by its mathematical meaning on exact integers, not by the
flight code's algorithm: a DP number is an integer number of units of 2^-28, a TP
one of 2^-42. What moves data, indexes, pushes or branches is exact to the word.
Results of arithmetic are recorded in `Step.approx` with the exact value; the flight
interpreter's answer differs from it by a rounding error that `check` measures.

    SIN     sin(2 pi x) / 2         ARCSIN  asin(2x) / 2 pi
    COS     cos(2 pi x) / 2         ARCCOS  acos(2x) / 2 pi
    UNIT    V / (2 |V|)             everything else: the operation its name says

Overflow wraps modulo 1 and sets OVFIND, except that a quotient saturates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction

from .. import words as W
from ..lift.program import BANK_WORDS, Program, loc_of_fixed_pseudo

DP, TP, VEC = 0, 1, -1
WIDTH = {DP: 2, TP: 3, VEC: 6}
ONE = 1 << 28                 # 1.0 in DP units
M15, HALFW = 0o77777, 1 << 14
WORK_AREA = 45                # operand addresses below this are relative to the work area
LVSQUARE, LV, X1, S1, QPRET = 34, 36, 38, 40, 42

IND = ("VLOAD TAD SIGN VXSC CGOTO TLOAD DLOAD V/SC SLOAD SSP PDDL MXV PDVL CCALL VXM NORM "
       "DMPR DDV BDDV SHIFT VAD VSU BVSU DOT VXV VPROJ DSU BDSU DAD ? DMP SETPD").split()
MISC = ("AXT AXC LXA LXC SXA XCHX INCR TIX XAD XSU BZE/GOTO BPL/BMN RTB/BHIZ CALL/ITA SWITCH BOV").split()
UNARY = ("EXIT SQRT SIN COS ARCSIN ARCCOS DSQ ROUND COMP VDEF UNIT ABS/ABVAL VSQ STADR RVQ PUSH").split()
STORES = ("STORE", "STORE,1", "STORE,2", "STODL", "STODL*", "STOVL", "STOVL*", "STCALL")


class Undefined(Exception):
    """The instruction has no meaning in this state (the flight code aborts or alarms)."""


def neg(w: int) -> int:
    return ~w & M15


def add(a: int, b: int) -> int:
    """One's complement sum as ADS stores it: overflow is dropped, the sign corrected.
    x + (-x) is -0, so an indexed address that works out to 0 is not work area word 0 but
    77777, in the last fixed bank."""
    t = a + b
    t = (t & M15) + (t >> 15)
    return t ^ 0o40000 if (a ^ t) & (b ^ t) & 0o40000 else t


def word(v: int) -> int:
    if v >= HALFW:
        v -= HALFW
    elif v <= -HALFW:
        v += HALFW
    return v if v >= 0 else ~(-v) & M15


def dec(ws) -> int:
    """The number held by 2 or 3 words, in units of the last one. Signs may differ."""
    v = 0
    for w in ws:
        v = v * HALFW + W.to_int(w)
    return v


def enc(v: int, n: int) -> list[int]:
    """v as n words with agreeing signs."""
    s, v, out = v < 0, abs(v), []
    for _ in range(n):
        out.append(v % HALFW)
        v //= HALFW
    return [neg(w) if s else w for w in reversed(out)]


def rnd(x: Fraction) -> int:
    return math.floor(x + Fraction(1, 2)) if x >= 0 else -math.floor(-x + Fraction(1, 2))


def dp_sum(a, b, lo2=0) -> tuple[int, bool]:
    """DAS: sum of two DP word pairs (modulo 1) and whether the high word overflowed."""
    lo = W.to_int(a[1]) + W.to_int(b[1]) + lo2
    c = 1 if lo >= HALFW else -1 if lo <= -HALFW else 0
    hi = W.to_int(a[0]) + W.to_int(b[0]) + c
    ov = abs(hi) >= HALFW
    s = 1 if hi > 0 else -1
    return (hi - (s * HALFW if ov else 0)) * HALFW + lo - c * HALFW, ov


@dataclass
class Step:
    op: str
    mode_in: int
    reads: set[int] = field(default_factory=set)
    writes: set[int] = field(default_factory=set)
    approx: list[tuple] = field(default_factory=list)  # (address, words, exact value in last-word units, tolerance)
    junk: set[int] = field(default_factory=set)       # words left with no defined value
    fixed: set[int] = field(default_factory=set)      # rope words read as data
    out: tuple = ()          # ("next" | "goto" | "call" | "return", loc, second opcode) or ("basic", loc)
    ea: int | None = None    # effective erasable address of the operand


class Machine:
    def __init__(self, prog: Program, mem: list[int], loc: int, second: int = 0, fixed=None):
        """At the opcode word `loc` (second = 0), or at the leftover right-hand opcode
        `second` - 1 with `loc` the last word already used."""
        self.prog, self.mem, self.loc, self.second = prog, mem, loc, second
        S = prog.erasable_symbols
        self.mpac, self.mode_a, self.push = S["MPAC"], S["MODE"], S["PUSHLOC"]
        self.ovf, self.fixloc_a, self.state = S["OVFIND"], S["FIXLOC"], S.get("STATE", S.get("FLAGWRD0"))
        self.fixed = fixed or (lambda l: prog.value(l) or 0)
        self.bank = loc // BANK_WORDS
        self.sup: bool | None = None      # superbank bit the operand needs, once known
        self.s: Step | None = None

    # --- memory -----------------------------------------------------------------
    @property
    def fixloc(self) -> int:
        return self.mem[self.fixloc_a]

    @property
    def mode(self) -> int:
        return W.to_int(self.mem[self.mode_a])

    def rope(self, a15: int) -> int:
        """Rope location of a 15-bit fixed address. Banks 30-33 depend on the superbank bit,
        which the interpreter never sets: it is what the source assumed for this operand."""
        b = a15 >> 10
        if b >= 0o30:
            w = self.prog.word(self.loc)
            t = loc_of_fixed_pseudo(w.target) if w is not None and w.target is not None else None
            if t is not None and t >= 0o30 * BANK_WORDS:
                self.sup = t >= 0o40 * BANK_WORDS
            elif self.sup is None:
                self.sup = self.bank >= 0o40
            b += 8 if self.sup else 0
        return b * BANK_WORDS + (a15 & 0o1777)

    def rd(self, a, n=1) -> list[int]:
        """n words at a: an erasable address, or ("fixed", rope location)."""
        if isinstance(a, tuple):
            if a[1] // BANK_WORDS != (a[1] + n - 1) // BANK_WORDS or any(self.prog.word(a[1] + i) is None for i in range(n)):
                raise Undefined("operand runs off the program's fixed memory")
            self.s.fixed.update(range(a[1], a[1] + n))
            return [self.fixed(a[1] + i) for i in range(n)]
        self.whole(a, n)
        self.s.reads.update(range(a, a + n))
        return self.mem[a:a + n]

    def wr(self, a: int, ws) -> None:
        if isinstance(a, tuple):
            raise Undefined("store into fixed memory")
        self.whole(a, len(ws))
        for i, w in enumerate(ws):
            self.mem[a + i] = w & M15
            self.s.writes.add(a + i)
            self.s.junk.discard(a + i)

    def whole(self, a: int, n: int) -> None:
        """General erasable is reached through EBANK, so an operand there ends with its bank."""
        if a >> 8 != (a + n - 1) >> 8 and not self.fixloc <= a < self.fixloc + 43 and a >= 0o100:
            raise Undefined("operand crosses an EBANK boundary")

    def value(self, a: int, n: int, x: Fraction, tol: float = 2) -> None:
        """Store the arithmetic result x (in units of the n-th word); the flight code's
        rounding error should stay below tol DP units."""
        lim = HALFW ** n
        self.wr(a, enc(max(-lim + 1, min(lim - 1, rnd(x))), n))
        self.s.approx.append((a, n, x, tol))

    def junk(self, a: int) -> None:
        self.s.writes.add(a)
        self.s.junk.add(a)

    def overflow(self) -> None:
        self.wr(self.ovf, [1])

    def set_mode(self, m: int) -> None:
        self.wr(self.mode_a, [W.from_int(m)])

    # --- the accumulator ------------------------------------------------------------
    def acc(self, mode=None) -> list[list[int]]:
        """MPAC as one scalar (2 or 3 words) or three doubles."""
        m, mode = self.mpac, self.mode if mode is None else mode
        return [self.rd(m, 2), self.rd(m + 3, 2), self.rd(m + 5, 2)] if mode == VEC else [self.rd(m, WIDTH[mode])]

    def vec_at(self, a) -> list[int]:
        w = self.rd(a, 6)
        return [dec(w[i:i + 2]) for i in (0, 2, 4)]

    def dp(self, x: Fraction, tol: float = 2) -> None:
        self.value(self.mpac, 2, x, tol)

    def vec(self, xs, wrap=False, tol: float = 3) -> None:
        for a, x in zip((0, 3, 5), xs):
            if wrap and abs(rnd(x)) >= ONE:
                x -= ONE if x > 0 else -ONE
                self.overflow()
            self.value(self.mpac + a, 2, Fraction(x), tol)

    def tp(self, x: Fraction) -> None:
        self.value(self.mpac, 3, x)

    def do_store(self, a: int) -> None:
        self.wr(a, [w for part in self.acc() for w in part])

    def load(self, a, mode: int) -> None:
        if mode == VEC:
            w = self.rd(a, 6)
            for i, d in ((0, 0), (2, 3), (4, 5)):
                self.wr(self.mpac + d, w[i:i + 2])
        else:
            self.wr(self.mpac, (self.rd(a, WIDTH[mode]) + [0])[:3])
        self.set_mode(mode)

    def push_acc(self, words=None) -> None:
        p = self.rd(self.push)[0]
        ws = words or [w for part in self.acc() for w in part]
        self.wr(p, ws)
        self.wr(self.push, [p + len(ws)])

    def push_load(self, a, mode: int) -> None:
        """PDDL, PDVL: the operand is read and MPAC pushed a pair at a time, so an operand
        that overlaps the pushed words is partly overwritten before it is read."""
        old, was, m = self.acc(), self.mode, self.mpac
        p = self.rd(self.push)[0]
        at = lambda i: ("fixed", a[1] + i) if isinstance(a, tuple) else a + i
        if not isinstance(a, tuple):
            self.whole(a, WIDTH[mode])
        self.wr(m, self.rd(a, 2))
        self.wr(p, old[0][:2])
        self.wr(self.push, [p + WIDTH[was]])
        for i, d in ((2, 3), (4, 5)):
            if mode == VEC:
                self.wr(m + d, self.rd(at(i), 2))
            if was == VEC:
                self.wr(p + i, old[i // 2])
            if was == TP and i == 2:
                self.wr(p + 2, old[0][2:])
        if mode == DP:
            self.wr(m + 2, [0])
            if was == VEC:
                for i in (3, 4, 5, 6):          # the stack's old contents
                    self.junk(m + i)
        self.set_mode(mode)

    def complement(self) -> None:
        for d in (0, 1, 2) if self.mode != VEC else (0, 1, 3, 4, 5, 6):
            self.wr(self.mpac + d, [neg(self.rd(self.mpac + d)[0])])

    def sign(self) -> int:
        """Sign of the three-word number in MPAC, whatever the mode says (BZE, BPL, BMN, ABS)."""
        for w in self.rd(self.mpac, 3):
            if W.to_int(w):
                return 1 if W.to_int(w) > 0 else -1
        return 0

    # --- addresses ------------------------------------------------------------------------
    def word_at(self, loc: int) -> int:
        self.s.fixed.discard(loc)
        return self.fixed(loc)

    def next_word(self) -> int:
        self.loc += 1
        return self.word_at(self.loc)

    def place(self, a: int):
        """An operand address: work area, erasable, or fixed (with bit 15 of the running bank)."""
        if a < WORK_AREA:
            return self.fixloc + a
        if a < 0o4000:
            return a
        return ("fixed", self.rope(a & 0o37777 | (0o40000 if self.high else 0)))

    @property
    def high(self) -> bool:
        b = self.bank - 8 if self.bank >= 0o40 else self.bank
        return b >= 0o20

    def direct(self, opc: int):
        """The operand address in the next word, or the top of the push-down list if the
        next word is an opcode word."""
        w = self.word_at(self.loc + 1)
        if not w & 0o40000 and w:
            self.loc += 1
            return self.place(w - 1)
        mode = self.mode
        if opc & 0o20:
            n = WIDTH[mode]
        elif opc & 3 == 3:
            n = 2 if mode == VEC else 6
        else:
            n = (6, 3, 2)[opc & 3]
        p = self.rd(self.push)[0] - n
        self.wr(self.push, [p])
        return p

    def indexed(self):
        w = self.next_word()
        x, a = (X1 + 1, neg(w) - 1) if w & 0o40000 else (X1, w - 1)
        if a & 0o74000 and self.high:
            a |= 0o40000
        a = add(a, neg(self.rd(self.fixloc + x)[0]))
        if a < 0o100:
            return self.fixloc + a
        return a if a < 0o4000 else ("fixed", self.rope(a))

    def polish_erasable(self, a: int) -> int:
        return self.fixloc + a if a < WORK_AREA else a & 0o3777

    # --- transfers ------------------------------------------------------------------------
    def goto(self, a: int, kind: str = "goto") -> None:
        for _ in range(8):
            if a & 0o74000:
                self.s.out = (kind, self.rope(a), 0)
                return
            a = self.rd(self.polish_erasable(a))[0]
        raise Undefined("chain of indirect addresses")

    def call(self, a: int) -> None:
        b = self.bank - 8 if self.bank >= 0o40 else self.bank
        self.wr(self.fixloc + QPRET, [(b * BANK_WORDS + (self.loc & 0o1777)) + 1])
        self.goto(a, "call")

    # --- execution ----------------------------------------------------------------------------
    def step(self) -> Step:
        self.s = Step("", self.mode)
        if self.second:
            code, self.second = self.second - 1, 0
        else:
            w = self.word_at(self.loc)
            if not w & 0o40000 and w:
                self.store_code(w - 1)
                return self.done()
            v = neg(w) - 1
            code, self.second = v & 0o177, v >> 7
        self.execute(code)
        return self.done()

    def done(self) -> Step:
        if not self.s.out:
            self.s.out = ("next", self.loc, self.second) if self.second else ("next", self.loc + 1, 0)
        return self.s

    def execute(self, code: int) -> None:
        if code & 1:
            opc = code >> 2
            star = code >> 1 & 1
            self.s.op = IND[opc] + ("*" if star else "")
            a = self.indexed() if star else self.direct(opc)
            self.s.ea = None if isinstance(a, tuple) else a
            self.addressed(IND[opc], a)
        elif code & 2:
            self.misc(MISC[code >> 3], code >> 2 & 1)
        elif code & 4:
            n = code >> 3
            right = n & 1
            if self.mode == VEC:
                self.s.op = f"VS{'LR'[right]}{(n >> 1) + 1}"
                self.shift(-((n >> 1) + 1) if right else (n >> 1) + 1, False)
            else:
                self.s.op = f"S{'LR'[right]}{(n >> 2) + 1}{'' if n & 2 else 'R'}"
                self.shift(-((n >> 2) + 1) if right else (n >> 2) + 1, not n & 2)
        else:
            self.unary(UNARY[code >> 3])

    def store_code(self, v: int) -> None:
        kind = STORES[v >> 11]
        self.s.op, a = kind, v & 0o3777
        if kind in ("STORE,1", "STORE,2"):
            a = add(a, neg(self.rd(self.fixloc + X1 + (kind == "STORE,2"))[0]))
            if a & 0o74000:
                raise Undefined("store index outside erasable")
        a = self.fixloc + a if a < WORK_AREA else a
        self.s.ea = a
        self.do_store(a)
        if kind.startswith("STODL") or kind.startswith("STOVL"):
            opc = 6 if "DL" in kind else 0
            self.load(self.indexed() if kind[-1] == "*" else self.direct(opc), DP if opc else VEC)
        elif kind == "STCALL":
            self.call(self.next_word())

    def addressed(self, op: str, a) -> None:
        m = self.mpac
        F = Fraction
        if op in ("VLOAD", "DLOAD", "TLOAD"):
            self.load(a, {"V": VEC, "D": DP, "T": TP}[op[0]])
        elif op == "SLOAD":
            self.wr(m, self.rd(a) + [0, 0])
            self.set_mode(DP)
        elif op in ("PDDL", "PDVL"):
            self.push_load(a, DP if op == "PDDL" else VEC)
        elif op == "SSP":
            self.wr(a, [self.next_word()])
        elif op == "SETPD":
            self.wr(self.push, [a])
        elif op == "SIGN":
            w = self.rd(a, 2)
            if (W.to_int(w[0]) or W.to_int(w[1])) < 0:
                self.complement()
        elif op in ("DAD", "DSU", "BDSU"):
            x, y = self.rd(m, 2), self.rd(a, 2)
            self.sums([(0, [neg(w) for w in x] if op == "BDSU" else x, [neg(w) for w in y] if op == "DSU" else y)])
        elif op in ("VAD", "VSU", "BVSU"):
            y = self.rd(a, 6)
            out = []
            for i, x in enumerate(self.acc(VEC)):
                b = y[2 * i:2 * i + 2]
                out.append(((0, 3, 5)[i], [neg(w) for w in x] if op == "BVSU" else x,
                            [neg(w) for w in b] if op == "VSU" else b))
            self.sums(out)
        elif op == "TAD":
            v = dec(self.rd(m, 3)) + dec(self.rd(a, 3))
            lim = HALFW ** 3
            if abs(v) >= lim:
                v -= lim if v > 0 else -lim
                self.overflow()
            self.tp(F(v))
        elif op in ("DMP", "DMPR"):
            p = F(dec(self.rd(m, 2)) * dec(self.rd(a, 2)), ONE)
            if op == "DMP":
                self.tp(p * HALFW)
            else:
                self.dp(p)
                self.wr(m + 2, [0])
                self.set_mode(DP)
        elif op in ("DDV", "BDDV"):
            x, y = dec(self.rd(m, 2)), dec(self.rd(a, 2))
            self.quotient(*((x, y) if op == "DDV" else (y, x)))
        elif op == "DOT":
            self.dot_result(self.vec_at_acc(), self.vec_at(a))
        elif op == "VXV":
            (x, y, z), (p, q, r) = self.vec_at_acc(), self.vec_at(a)
            self.vec([F(y * r - z * q, ONE), F(z * p - x * r, ONE), F(x * q - y * p, ONE)], wrap=True)
            self.junk(m + 2)
        elif op == "VXSC":
            if self.mode == VEC:
                v, k = self.vec_at_acc(), dec(self.rd(a, 2))
            else:
                v, k = self.vec_at(a), dec(self.rd(m, 2))
            self.vec([F(x * k, ONE) for x in v])
            self.vector_result()
        elif op == "V/SC":
            if self.mode == VEC:
                v, k = self.vec_at_acc(), dec(self.rd(a, 2))
            else:
                v, k = self.vec_at(a), dec(self.rd(m, 2))
            if k == 0 or any(abs(x) >= abs(k) for x in v):
                raise Undefined("vector quotient of 1 or more")
            self.vec([F(x * ONE, k) for x in v], tol=6)
            self.vector_result()
        elif op == "VPROJ":
            v, u = self.vec_at_acc(), self.vec_at(a)
            d = F(sum(x * y for x, y in zip(v, u)), ONE)
            if abs(d) >= ONE:
                raise Undefined("projection of 1 or more")
            self.vec([d * x / ONE for x in u])
            self.vector_result()
        elif op in ("MXV", "VXM"):
            v = self.vec_at_acc()
            w = self.rd(a, 18)
            mat = [[dec(w[6 * i + 2 * j:6 * i + 2 * j + 2]) for j in range(3)] for i in range(3)]
            if op == "VXM":
                mat = [list(r) for r in zip(*mat)]
            self.vec([self.dot(v, r) for r in mat])
            self.junk(m + 2)
        elif op == "NORM":
            v, n = dec(self.rd(m, 3)), 0
            if v:
                while abs(v) < HALFW ** 3 // 2:
                    v, n = 2 * v, n + 1
                self.wr(m, enc(v, 3))
            self.wr(a, [neg(n)])
        elif op == "SHIFT":
            v = a[1] & 0o1777 if isinstance(a, tuple) else None
            if v is None:
                raise Undefined("shift count out of range")
            d = v & 0o777
            n = d - 0o200 if d < 0o400 else 0o600 - d          # left if positive
            self.s.op = self.s.op.replace("SHIFT", ("V" if self.mode == VEC else "") + "SL" + "/SR")
            self.shift(n, bool(v & 0o1000))
        elif op in ("CGOTO", "CCALL"):
            i = self.rd(a)[0]
            t = add(self.next_word(), i)
            target = self.rd(("fixed", self.rope(t)))[0]
            self.call(target) if op == "CCALL" else self.goto(target)
        else:
            raise Undefined(op)

    def vec_at_acc(self) -> list[int]:
        return [dec(p) for p in self.acc(VEC)]

    def vector_result(self) -> None:
        self.junk(self.mpac + 2)
        self.set_mode(VEC)

    def sums(self, parts) -> None:
        for d, x, y in parts:
            v, ov = dp_sum(x, y)
            self.wr(self.mpac + d, enc(v, 2))
            if ov:
                self.overflow()

    def dot(self, u, v) -> Fraction:
        """Sum of products, wrapped after each addition."""
        d = Fraction(0)
        for x, y in zip(u, v):
            d += Fraction(x * y, ONE)
            if abs(d) >= ONE:
                d -= ONE if d > 0 else -ONE
                self.overflow()
        return d

    def dot_result(self, u, v) -> None:
        self.tp(self.dot(u, v) * HALFW)
        for i in (3, 4, 5, 6):
            self.junk(self.mpac + i)
        self.set_mode(DP)

    def quotient(self, x: int, y: int) -> None:
        if x == 0 and y != 0:
            self.dp(Fraction(0))
        elif abs(x) >= abs(y):
            s = 1 if (x >= 0) == (y >= 0) else -1
            self.overflow()
            self.dp(Fraction(s * (ONE - 1)))
        else:
            self.dp(Fraction(x * ONE, y), 6)
        self.junk(self.mpac + 2)

    def shift(self, n: int, rounded: bool) -> None:
        """Multiply by 2^n. Scalars shift all three words; vectors two each."""
        m = self.mpac
        if self.mode == VEC:
            out = []
            for v in self.vec_at_acc():
                for _ in range(max(n, 0)):
                    v *= 2
                    if abs(v) >= ONE:
                        v -= ONE if v > 0 else -ONE
                        self.overflow()
                out.append(Fraction(v) * Fraction(1, 2 ** max(-n, 0)))
            self.vec(out)
            if n < 0:
                self.junk(m + 2)
            return
        v, lim = dec(self.rd(m, 3)), HALFW ** 3
        for _ in range(max(n, 0)):
            v *= 2
            if abs(v) >= lim:
                v -= lim if v > 0 else -lim
                self.overflow()
        x = Fraction(v) * Fraction(1, 2 ** max(-n, 0))
        if rounded:
            if abs(rnd(x / HALFW)) >= ONE:          # rounding up past 1 wraps to 0
                x = Fraction(0)
                self.overflow()
            self.dp(x / HALFW)
            self.wr(m + 2, [0])
            self.set_mode(DP)
        elif n:
            self.tp(x)

    def unary(self, op: str) -> None:
        m, F = self.mpac, Fraction
        self.s.op = op
        if op == "EXIT":
            self.s.out = ("basic", self.loc + 1)
        elif op == "RVQ":
            self.goto(self.rd(self.fixloc + QPRET)[0], "return")
        elif op == "PUSH":
            self.push_acc()
        elif op == "STADR":
            w = neg(self.next_word())
            self.second = 0
            self.store_code(w - 1)
            self.s.op = "STADR " + self.s.op
        elif op == "COMP":
            self.complement()
        elif op == "ROUND":
            self.shift(0, True)
        elif op == "DSQ":
            self.tp(F(dec(self.rd(m, 2)) ** 2, ONE) * HALFW)
        elif op == "VSQ":
            v = self.vec_at_acc()
            self.dot_result(v, v)
        elif op == "VDEF":
            p = self.rd(self.push)[0] - 4
            w = self.rd(p, 4)
            self.wr(self.push, [p])
            self.wr(m + 3, w[2:])
            self.wr(m + 5, w[:2])
            self.set_mode(VEC)
        elif op == "ABS/ABVAL" and self.mode != VEC:
            self.s.op = "ABS"
            if self.sign() < 0:
                self.complement()
        elif op in ("ABS/ABVAL", "UNIT"):
            v = self.vec_at_acc()
            sq = sum(x * x for x in v)
            if sq >= ONE * ONE:
                raise Undefined("vector as long as 1")
            self.value(self.fixloc + LVSQUARE, 2, F(sq, ONE))
            # a short vector's length is less precise: a fixed error in its square
            tol = 8 + ONE / math.sqrt(sq) if sq else 8
            if op == "UNIT":
                if sq < (ONE >> 13) ** 2:
                    raise Undefined("unit of a vector shorter than 2^-13")
                n = root(sq)
                self.value(self.fixloc + LV, 2, n, tol)
                self.vec([F(x * ONE, 2) / n for x in v], tol=tol)
                self.junk(m + 2)
            else:
                self.s.op = "ABVAL"
                self.dp(root(sq), tol)
                for i in (2, 3, 4, 5, 6):
                    self.junk(m + i)
                self.set_mode(DP)
        elif op == "SQRT":
            v = dec(self.rd(m, 3))
            if v < 0:
                raise Undefined("square root of a negative number (POODOO 1302)")
            self.dp(root(F(v, HALFW) * ONE), 8)
            self.junk(m + 2)
        else:
            x = dec(self.rd(m, 2)) / ONE
            if op in ("SIN", "COS"):
                y = (math.sin if op == "SIN" else math.cos)(2 * math.pi * x) / 2
            else:
                if abs(x) > 0.5:
                    raise Undefined("arc function of more than 1 (alarm 1301)")
                y = (math.asin if op == "ARCSIN" else math.acos)(2 * x) / (2 * math.pi)
            self.dp(F(y) * ONE, 8 if op in ("SIN", "COS") else 256)   # the flight code's polynomials
            self.junk(m + 2)

    def misc(self, op: str, one: int) -> None:
        w = self.next_word()
        x = self.fixloc + X1 + (0 if one else 1)
        self.s.op = op + (",1" if one else ",2")
        if op in ("AXT", "AXC"):
            self.wr(x, [w if op == "AXT" else neg(w)])
        elif op == "INCR":
            self.wr(x, [add(self.rd(x)[0], w)])
        elif op in ("LXA", "LXC", "XAD", "XSU", "SXA", "XCHX"):
            a = self.s.ea = self.polish_erasable(w)
            if op == "SXA":
                self.wr(a, self.rd(x))
            elif op == "XCHX":
                old, new = self.rd(x), self.rd(a)
                self.wr(x, new)
                self.wr(a, old)
            else:
                v = self.rd(a)[0]
                v = neg(v) if op in ("LXC", "XSU") else v
                self.wr(x, [v if op[0] == "L" else add(self.rd(x)[0], v)])
        elif op == "TIX":
            d = W.to_int(self.rd(x)[0]) - W.to_int(self.rd(x + 2)[0])
            if d > 0:
                self.wr(x, [word(d)])
                self.goto(w)
        elif op == "BZE/GOTO":
            self.s.op = "GOTO" if one else "BZE"
            if one or self.sign() == 0:
                self.goto(w)
        elif op == "BPL/BMN":
            self.s.op = "BMN" if one else "BPL"
            if (self.sign() < 0) == bool(one):
                self.goto(w)
        elif op == "RTB/BHIZ":
            self.s.op = "BHIZ" if one else "RTB"
            if not one:
                self.s.out = ("basic", self.rope(w))
            elif W.to_int(self.rd(self.mpac)[0]) == 0:
                self.goto(w)
        elif op == "CALL/ITA":
            self.s.op = "STQ" if one else "CALL"
            if one:
                a = self.s.ea = self.polish_erasable(w)
                self.wr(a, self.rd(self.fixloc + QPRET))
            else:
                self.call(w)
        elif op == "BOV":
            self.s.op = "BOV" if one else "BOVB"
            v = self.rd(self.ovf)[0]
            if v:
                self.wr(self.ovf, [abs(W.to_int(v)) - 1])
                if one:
                    self.goto(w)
                else:
                    self.s.out = ("basic", self.rope(w))
        else:
            self.switch(w)

    def switch(self, w: int) -> None:
        """Set, invert, clear or keep a flag bit; branch if it was on, off, always, or never."""
        a, bit = self.state + (w >> 8), 0o40000 >> (w & 0o17)
        change, test = w >> 6 & 3, w >> 4 & 3
        self.s.ea = a
        old = self.rd(a)[0]
        self.s.op = ("SET", "INVERT", "CLEAR", "")[change] + ("BON", "GO", "BOFF", "")[test]
        if change != 3:
            self.wr(a, [old | bit if change == 0 else old ^ bit if change == 1 else old & ~bit])
        if test == 3:
            return
        t = self.next_word()
        if test == 1 or bool(old & bit) == (test == 0):
            self.goto(t)


def root(v) -> Fraction:
    """Square root to well below a DP unit."""
    v = Fraction(v)
    k = 1 << 40
    return Fraction(math.isqrt(v.numerator * k * k // v.denominator), k)
