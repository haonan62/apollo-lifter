"""Symbolic execution of lifted Block II basic code.

`Sym` executes the same instruction set as `lift.emu.Emu`, but any erasable
word, channel or register may hold a z3 bit-vector: a word nobody has set is a
fresh variable named after its address, so a run covers every initial memory.
Values that are known stay plain ints, which keeps the solver out of the
ordinary bookkeeping.

`explore` enumerates paths by re-execution: a run follows a list of recorded
decisions, and at the first new two-way branch or address choice asks z3 which
outcomes are possible, queues the others and goes on. A path that hits the
step limit, or an address with too many possible values, raises `Bound`; the
callers report such checks as not proved, never as proved.

Not modelled, as in `Emu`: interrupts, counters ticking during the run, I/O.
Interrupts are inhibited in the routines checked here; the clock is frozen for
the few hundred microseconds a run lasts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import z3

from .. import words as W
from ..lift.decode import decode
from ..lift.emu import A, BB, CYL, CYR, EB, EDOP, FB, L, Q, SR, SUPERBNK, Z, ZERO, cpu_address
from ..lift.program import BANK_WORDS, Program

Value = "int | z3.BitVecRef"


class Bound(RuntimeError):
    """The exploration limit was reached: the result would not cover every case."""


# --- values: plain ints when known, z3 bit-vectors otherwise ----------------

def known(*vs) -> bool:
    return all(isinstance(v, int) for v in vs)


def bv(v, n: int):
    return z3.BitVecVal(v, n) if isinstance(v, int) else v


def norm(e):
    """Simplify; a constant becomes an int (or a bool)."""
    if isinstance(e, (int, bool)):
        return e
    e = z3.simplify(e)
    if z3.is_bv_value(e):
        return e.as_long()
    if z3.is_true(e):
        return True
    if z3.is_false(e):
        return False
    return e


def sign_extend(w):
    return W.sign_extend(w) if known(w) else norm(z3.SignExt(1, w))


def correct(a16):
    if known(a16):
        return W.correct(a16)
    return norm(z3.Concat(z3.Extract(15, 15, a16), z3.Extract(13, 0, a16)))


def _add(a, b, n: int):
    """One's-complement add with end-around carry."""
    s = z3.ZeroExt(1, bv(a, n)) + z3.ZeroExt(1, bv(b, n))
    return norm(z3.Extract(n - 1, 0, s) + z3.ZeroExt(n - 1, z3.Extract(n, n, s)))


def add16(a, b):
    return W.add16(a, b) if known(a, b) else _add(a, b, 16)


def add15(a, b):
    return W.add15(a, b) if known(a, b) else _add(a, b, 15)


def inv(v, n: int):
    return ~v & ((1 << n) - 1) if known(v) else norm(~v)


def and_(a, b, n: int):
    return a & b if known(a, b) else norm(bv(a, n) & bv(b, n))


def or_(a, b, n: int):
    return a | b if known(a, b) else norm(bv(a, n) | bv(b, n))


def eq(a, b, n: int = 15):
    return a == b if known(a, b) else norm(bv(a, n) == bv(b, n))


def is_neg(w):
    return W.is_neg(w) if known(w) else norm(z3.Extract(14, 14, w) == 1)


def is_zero(w):
    return W.is_zero(w) if known(w) else norm(z3.Or(w == 0, w == W.NEG0))


def pos_ov(a16):
    return W.overflow(a16) > 0 if known(a16) else norm(z3.Extract(15, 14, a16) == 1)


def neg_ov(a16):
    return W.overflow(a16) < 0 if known(a16) else norm(z3.Extract(15, 14, a16) == 2)


def to_int(w, n: int = 32):
    """Signed value of a 15-bit word as an n-bit two's-complement number."""
    if known(w):
        return z3.BitVecVal(W.to_int(w), n)
    return z3.If(z3.Extract(14, 14, w) == 1, -z3.ZeroExt(n - 15, ~w), z3.ZeroExt(n - 15, w))


# --- machine -------------------------------------------------------------------

@dataclass
class Write:
    step: int
    addr: int
    value: object
    pc: int


@dataclass
class Stub:
    name: str
    inline: int
    handler: Callable | None = None
    stop: bool = False


@dataclass
class Call:
    name: str
    A: object
    L: object
    args: list


@dataclass
class Path:
    """A finished run: the machine state and the condition under which it happens."""
    sym: "Sym"
    cond: list
    stop: str


@dataclass
class _Oracle:
    prefix: list
    queue: list
    max_values: int
    solver: z3.Solver = field(default_factory=z3.Solver)
    cond: list = field(default_factory=list)
    taken: list = field(default_factory=list)
    queries: int = 0

    def assume(self, c) -> None:
        if c is True:
            return
        self.cond.append(c)
        self.solver.add(c)

    def _sat(self, c) -> bool:
        self.queries += 1
        r = self.solver.check(c)
        if r == z3.unknown:
            raise Bound("solver returned unknown")
        return r == z3.sat

    def branch(self, c) -> bool:
        if isinstance(c, bool):
            return c
        i = len(self.taken)
        if i < len(self.prefix):
            choice = self.prefix[i]
        else:
            t, f = self._sat(c), self._sat(z3.Not(c))
            choice = t
            if t and f:
                self.queue.append(self.taken + [False])
        self.taken.append(choice)
        self.assume(c if choice else z3.Not(c))
        return choice

    def concretize(self, v, n: int, what: str) -> int:
        """Case split on every value v can take here."""
        if isinstance(v, int):
            return v
        i = len(self.taken)
        if i < len(self.prefix):
            choice = self.prefix[i]
        else:
            vals = []
            self.solver.push()
            while True:
                self.queries += 1
                r = self.solver.check()
                if r == z3.unknown:
                    raise Bound("solver returned unknown")
                if r == z3.unsat:
                    break
                x = self.solver.model().eval(v, model_completion=True).as_long()
                vals.append(x)
                if len(vals) > self.max_values:
                    self.solver.pop()
                    raise Bound(f"{what} has more than {self.max_values} possible values")
                self.solver.add(v != x)
            self.solver.pop()
            if not vals:
                raise Bound("infeasible path")
            choice = vals[0]
            self.queue += [self.taken + [x] for x in vals[1:]]
        self.taken.append(choice)
        self.assume(v == choice)
        return choice


class Sym:
    def __init__(self, prog: Program, oracle: _Oracle):
        self.prog = prog
        self.o = oracle
        self.initial: dict[int, object] = {}      # erasable words as first seen
        self.mem: dict[int, object] = {}
        self.reg16 = {A: z3.BitVec("A", 16), Q: z3.BitVec("Q", 16)}
        self.channels: dict[int, object] = {}
        self.z = 0
        self.extend = False
        self.index: object = None
        self.steps = 0
        self.writes: list[Write] = []
        self.reads: list[tuple[int, int, int]] = []      # (step, address, pc) of each erasable read
        self.calls: list[Call] = []
        self.stubs: dict[int, Stub] = {}
        self.stopped: str | None = None
        self._pc = -1
        self._prefetch = None
        self._edited: set[int] = set()

    # ---- memory ----
    def init(self, addr: int):
        """The word as it was at the start of the run."""
        if addr not in self.initial:
            nm = self.prog.erasable_names.get(addr, "")
            self.initial[addr] = z3.BitVec(f"m{addr:04o}{'_' + nm if nm else ''}", 15)
        return self.initial[addr]

    def poke(self, addr, v) -> None:
        """Set a word of the initial state (int or 15-bit expression)."""
        if isinstance(addr, str):
            addr = self.prog.erasable(addr)
        self.initial[addr] = v
        self.mem[addr] = v

    def peek(self, addr):
        if isinstance(addr, str):
            addr = self.prog.erasable(addr)
        return self.mem[addr] if addr in self.mem else self.init(addr)

    def chan(self, c: int):
        if c not in self.channels:
            v = z3.BitVec(f"ch{c:o}", 15)
            self.channels[c] = norm(v & 0o160) if c == SUPERBNK else v
        return self.channels[c]

    def set_bb(self, v) -> None:
        self._wbank(BB, v)

    def _wbank(self, k: int, v) -> None:
        """EBANK, FBANK and BBANK are views of the same bits."""
        def shl8(x):
            return (x & 7) << 8 if known(x) else norm((x & 7) << 8)
        bb = self.peek(BB)
        if k == EB:
            self.mem[EB] = and_(v, 0o3400, 15)
            low = v >> 8 & 7 if known(v) else norm(z3.LShR(v, 8) & 7)
            self.mem[BB] = or_(and_(bb, 0o76000, 15), low, 15)
        elif k == FB:
            self.mem[FB] = and_(v, 0o76000, 15)
            self.mem[BB] = or_(self.mem[FB], and_(bb, 7, 15), 15)
        else:
            self.mem[BB] = and_(v, 0o76007, 15)
            self.mem[FB] = and_(v, 0o76000, 15)
            self.mem[EB] = shl8(v)

    def fixed_loc(self, k: int) -> int:
        if k >= 0o4000:
            return (k // 0o2000) * BANK_WORDS + k % 0o2000
        b = self.o.concretize(self.peek(FB), 15, "FBANK") >> 10
        if b >= 0o30:
            sup = self.o.branch(norm(and_(self.chan(SUPERBNK), 0o100, 15) != 0)
                                if not known(self.chan(SUPERBNK)) else bool(self.chan(SUPERBNK) & 0o100))
            b += 0o10 if sup else 0
        return b * BANK_WORDS + (k - 0o2000)

    def eaddr(self, k: int) -> int:
        if k < 0o1400:
            return k
        return self.o.concretize(self.peek(EB), 15, "EBANK") + (k - 0o1400)

    def read(self, k: int):
        k &= 0o7777
        if k >= 0o2000:
            return self.prog.value(self.fixed_loc(k)) or 0
        if k in (A, Q):
            return correct(self.reg16[k])
        if k == ZERO:
            return 0
        if k == Z:
            return self.z
        if k in (CYR, SR, CYL, EDOP):
            # a read rewrites (and so edits) the word again; only one is modelled
            if k in self._edited:
                raise Bound("second read of an editing register")
            self._edited.add(k)
        e = self.eaddr(k)
        if e >= 8:
            self.reads.append((self.steps, e, self._pc))
        return self.peek(e)

    def read16(self, k: int):
        k &= 0o7777
        return self.reg16[k] if k in (A, Q) else sign_extend(self.read(k))

    def write(self, k: int, v, v16=None) -> None:
        k &= 0o7777
        if k >= 0o2000:
            return
        if k in (A, Q):
            self.reg16[k] = v16 if v16 is not None else sign_extend(v)
            return
        if k == ZERO:
            return
        if k == Z:
            self.z = self.o.concretize(v, 15, "Z") & 0o7777
            return
        if k in (CYR, SR, CYL, EDOP):
            self._edited.discard(k)
            if known(v):
                v = {CYR: W.cyr, SR: W.sr, CYL: W.cyl, EDOP: W.edop}[k](v)
            else:
                v = norm({CYR: lambda x: z3.RotateRight(x, 1), SR: lambda x: x >> 1,
                          CYL: lambda x: z3.RotateLeft(x, 1),
                          EDOP: lambda x: z3.LShR(x, 7) & 0o177}[k](v))
        e = self.eaddr(k)
        self.init(e)
        if k in (EB, FB, BB):
            self._wbank(k, v)
        else:
            self.mem[e] = v
        self.writes.append(Write(self.steps, e, v, self._pc))

    # ---- control ----
    def start_at(self, loc: int) -> None:
        fb, z, sup = cpu_address(loc)
        if loc // BANK_WORDS not in (2, 3):
            self._wbank(FB, fb << 10)
            self.channels[SUPERBNK] = 0o100 if sup else 0
        self.z = z

    def loc(self) -> int | None:
        return self.fixed_loc(self.z) if self.z >= 0o2000 else None

    def stub(self, name: str, inline: int = 0, handler=None, stop: bool = False) -> None:
        self.stubs[self.prog.loc(name)] = Stub(name, inline, handler, stop)

    def step(self) -> None:
        loc = self.loc()
        if loc in self.stubs and not self.extend and self.index is None:
            st = self.stubs[loc]
            q = None
            args = []
            if st.inline or not st.stop:
                q = self.o.concretize(correct(self.reg16[Q]), 15, "Q") & 0o7777
                args = [self.read(q + i) for i in range(st.inline)]
            self.calls.append(Call(st.name, correct(self.reg16[A]), self.read(L), args))
            if st.handler:
                st.handler(self)
            if st.stop:
                self.stopped = st.name
            else:
                self.z = (q + st.inline) & 0o7777
            return
        self._pc = loc if loc is not None else -1 - self.eaddr(self.z)
        if self._prefetch is not None and self._prefetch[1] == self.z:
            word = self._prefetch[0]
        else:
            word = self.read(self.z)
        self._prefetch = None
        self.z = (self.z + 1) & 0o7777
        if self.index is not None:
            word = add15(word, self.index) if known(word, self.index) else _add(word, self.index, 15)
            self.index = None
        word = self.o.concretize(word, 15, "instruction word")
        ext, self.extend = self.extend, False
        self.steps += 1
        self._exec(decode(word, ext), word, ext)

    def _exec(self, ins, word: int, ext: bool) -> None:
        op, br = ins.op, self.o.branch
        k = word & (0o7777 if op in ("TC", "TCF", "CA", "CS", "AD", "MASK", "BZF", "BZMF", "MP",
                                     "INDEX") else 0o1777)
        if op in ("DCA", "DCS"):
            k = (word & 0o7777) - 1
        elif op in ("DXCH", "DAS"):
            k = (word & 0o1777) - 1
        a = self.reg16[A]
        if op in ("INHINT", "RELINT"):
            pass
        elif op == "EXTEND":
            self.extend = True
        elif op in ("TC", "RETURN"):
            self._prefetch = (self.read(k), k)
            self.reg16[Q] = self.z
            self.z = k
        elif op == "TCF":
            self.z = k
        elif op == "CCS":
            n = 16 if k in (A, Q) else 15          # registers keep their overflow bit
            v = self.reg16[k] if n == 16 else self.read(k)
            ones = (1 << n) - 1
            if known(v):
                skip, d = W.ccs16(v) if n == 16 else W.ccs(v)
            elif br(norm(v == 0)):
                skip, d = 1, 0
            elif br(norm(v == ones)):
                skip, d = 3, 0
            elif br(norm(z3.Extract(n - 1, n - 1, v) == 1)):
                skip, d = 2, norm(~v - 1)
            else:
                skip, d = 0, norm(v - 1)
            self.reg16[A] = d if known(d) or n == 16 else norm(z3.ZeroExt(1, d))
            self.z = (self.z + skip) & 0o7777
        elif op == "INDEX":
            self.index = self.read(k)
            self.extend = ext
        elif op == "CA":
            self.reg16[A] = self.read16(k)
        elif op == "CS":
            self.reg16[A] = inv(self.read16(k), 16)
        elif op == "AD":
            self.reg16[A] = add16(a, self.read16(k))
        elif op == "SU":
            self.reg16[A] = add16(a, inv(self.read16(k), 16))
        elif op == "MASK":
            self.reg16[A] = (and_(a, self.reg16[k], 16) if k in (A, Q)
                             else sign_extend(and_(correct(a), self.read(k), 15)))
        elif op == "TS":
            p = br(pos_ov(a))
            n = not p and br(neg_ov(a))
            self.write(k, correct(a), a)
            if p or n:
                if k != A:
                    self.reg16[A] = 1 if p else W.MASK16 - 1
                self.z = (self.z + 1) & 0o7777
        elif op == "XCH":
            v = self.read16(k)
            self.write(k, correct(a), a)
            self.reg16[A] = v
        elif op == "LXCH":
            v = self.read(k)
            self.write(k, self.read(L))
            self.write(L, v)
        elif op == "QXCH":
            v = self.read16(k)
            self.write(k, correct(self.reg16[Q]), self.reg16[Q])
            self.reg16[Q] = v
        elif op == "DXCH":
            l_ = self.read(L)
            v0, v1 = self.read16(k), self.read(k + 1)
            self.write(k + 1, l_)
            self.write(k, correct(a), a)
            self.write(L, v1)
            self.reg16[A] = v0
        elif op in ("DCA", "DCS"):
            v1, v0 = self.read(k + 1), self.read16(k)
            if op == "DCS":
                v1, v0 = inv(v1, 15), inv(v0, 16)
            self.reg16[A] = v0
            self.write(L, v1)
        elif op == "INCR":
            self.write(k, correct(add16(self.read16(k), 1)))   # 37777 + 1 wraps to +0
        elif op == "ADS":
            s = add16(a, self.read16(k))
            self.reg16[A] = s
            self.write(k, correct(s), s)
        elif op == "DAS":
            lo = add16(sign_extend(self.read(L)), self.read16(k + 1))
            hi = add16(a, self.read16(k))
            if br(pos_ov(lo)):
                hi = add16(hi, 1)
            elif br(neg_ov(lo)):
                hi = add16(hi, W.MASK16 - 1)
            top = 1 if br(pos_ov(hi)) else W.MASK16 - 1 if br(neg_ov(hi)) else 0
            self.write(k + 1, correct(lo))
            self.write(k, correct(hi), hi)
            self.reg16[A] = top
            self.write(L, 0)
        elif op == "BZF":
            if known(a):
                z = W.is_zero(W.correct(a)) and not W.overflow(a)
            else:
                z = norm(z3.Or(a == 0, a == W.MASK16))
            if br(z):
                self.z = k
        elif op == "BZMF":
            if known(a):
                z = a == 0 or bool(a & W.BIT16)
            else:
                z = norm(z3.Or(a == 0, z3.Extract(15, 15, a) == 1))
            if br(z):
                self.z = k
        elif op == "MP":
            self._mp(k)
        elif op in ("READ", "WRITE", "RAND", "WAND", "ROR", "WOR", "RXOR"):
            self._chan(op, word & 0o777)
        else:
            raise Bound(f"{op} is not modelled symbolically")

    def _mp(self, k: int) -> None:
        x, y = correct(self.reg16[A]), self.read(k)
        ix, iy = to_int(x, 30), to_int(y, 30)
        p = ix * iy
        # zeros as in yaAGC: +-0 in A gives a signed zero, a zero in memory gives +0
        neg = norm(z3.Or(p < 0, z3.And(iy != 0, ix == 0, bv_bool(is_neg(x)) != (iy < 0))))
        m = z3.If(p < 0, -p, p)
        hi, lo = z3.Extract(28, 14, m), z3.ZeroExt(1, z3.Extract(13, 0, m))
        self.reg16[A] = sign_extend(norm(z3.If(bv_bool(neg), ~hi, hi)))
        self.write(L, norm(z3.If(bv_bool(neg), ~lo, lo)))

    def _chan(self, op: str, c: int) -> None:
        a = correct(self.reg16[A])
        cv = self.read(L) if c == 1 else correct(self.reg16[Q]) if c == 2 else self.chan(c)
        if op == "READ":
            r, store = cv, False
        elif op == "WRITE":
            r, store = a, True
        elif op in ("RAND", "WAND"):
            r, store = and_(a, cv, 15), op == "WAND"
        elif op in ("ROR", "WOR"):
            r, store = or_(a, cv, 15), op == "WOR"
        else:
            r, store = (a ^ cv if known(a, cv) else norm(bv(a, 15) ^ bv(cv, 15))), False
        if store:
            if c == 1:
                self.write(L, r)
            elif c == 2:
                self.reg16[Q] = sign_extend(r)
            elif 0o30 <= c <= 0o33:
                pass                         # input channels: a write stores nothing
            else:
                self.channels[c] = and_(r, 0o160, 15) if c == SUPERBNK else r
        if op != "WRITE":
            self.reg16[A] = sign_extend(r)


def bv_bool(b):
    return z3.BoolVal(b) if isinstance(b, bool) else b


@dataclass
class Exploration:
    paths: list[Path]
    queries: int
    steps: int                       # longest path, in instructions


def explore(prog: Program, setup: Callable[[Sym], None], *, until: Callable[[Sym], bool] | None = None,
            max_steps: int = 3000, max_paths: int = 5000, max_values: int = 64) -> Exploration:
    """Every path from the state `setup` builds until a stopping stub or `until`.
    `setup` may constrain the start with sym.o.assume(...); it must be deterministic."""
    queue: list[list] = [[]]
    out: list[Path] = []
    queries = steps = 0
    while queue:
        if len(out) >= max_paths:
            raise Bound(f"more than {max_paths} paths")
        o = _Oracle(queue.pop(), queue, max_values)
        s = Sym(prog, o)
        setup(s)
        while s.stopped is None and not (until is not None and until(s)):
            if s.steps >= max_steps:
                raise Bound(f"more than {max_steps} instructions at Z={s.z:04o}")
            s.step()
        out.append(Path(s, o.cond, s.stopped or "until"))
        queries += o.queries
        steps = max(steps, s.steps)
    return Exploration(out, queries, steps)
