"""Bounded model checks of the program's own restart code.

Each check runs flight routines (PHASCHNG, 2PHSCHNG, GOPROG3, RESTARTS,
LONGCALL) symbolically from an arbitrary memory, over every path, and asks z3
for an input that breaks a contract taken from docs/restart_spec.md. "proved"
means no path has such an input under the listed assumptions; "refuted" comes
with a concrete state; "bound" means the exploration limit was hit, so nothing
is claimed.

A restart is modelled as a cut after any single erasable write, which includes
the point between the two words of a DXCH (the GOJAM pilot showed hardware
restarts land there). Writes are taken as atomic.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import z3

from .. import words as W
from ..lift.emu import BB, EB, L, Q, A
from ..lift.program import Program
from ..restart.relaunch import restart_var_name, two_cadr_loc
from . import symex as S
from .symex import Bound, Sym, bv, correct, explore, norm

GROUPS = range(1, 7)
FIELDS = ("PHASE", "-PHASE", "PHSPRDT", "PHSNAME", "PHSBB", "TBASE")
SERVICES = ("FINDVAC", "NOVAC", "WAITLIST", "LONGCALL")


@dataclass
class Check:
    id: str
    title: str
    claim: str
    status: str = "proved"                    # proved | refuted | bound
    assumptions: list[str] = field(default_factory=list)
    paths: int = 0
    queries: int = 0
    longest: int = 0                          # instructions on the longest path
    counterexample: dict | None = None
    note: str = ""

    def absorb(self, ex) -> None:
        self.paths += len(ex.paths)
        self.queries += ex.queries
        self.longest = max(self.longest, ex.steps)

    def require_all(self, path, claims: list, shown: dict, assuming=True) -> None:
        """All (claim, what) pairs at once; on failure, find the one that fails."""
        todo = [(norm(c), w) for c, w in claims]
        todo = [(c, w) for c, w in todo if c is not True]
        if not todo:
            return
        s = z3.Solver()
        s.add(*path.cond, assuming)
        s.add(z3.Not(z3.And(*[S.bv_bool(c) for c, _ in todo])))
        self.queries += 1
        if s.check() == z3.unsat:
            return
        for c, w in todo:
            self.require(path, z3.Implies(S.bv_bool(assuming), S.bv_bool(c)), w, shown)

    def require(self, path, claim, what: str, shown: dict) -> bool:
        """Every input that takes this path satisfies `claim`."""
        claim = norm(claim)
        if claim is True:
            return True
        self.queries += 1
        s = z3.Solver()
        s.add(*path.cond)
        s.add(z3.Not(claim) if not isinstance(claim, bool) else not claim)
        r = s.check()
        if r == z3.unsat:
            return True
        if r == z3.unknown:
            self.status = "bound" if self.status == "proved" else self.status
            self.note = "solver returned unknown"
            return False
        if self.status != "refuted":
            m = s.model()
            self.status = "refuted"
            self.counterexample = {"violates": what, **{k: _oct(m, v) for k, v in shown.items()}}
        return False


def _oct(m, v):
    if isinstance(v, int):
        return f"{v:05o}"
    return f"{m.eval(v, model_completion=True).as_long():05o}"


def _guard(c: Check, body) -> Check:
    try:
        body()
    except Bound as ex:
        if c.status == "proved":
            c.status, c.note = "bound", str(ex)
    return c


def var(prog: Program, name: str, g: int) -> int:
    return prog.erasable(f"{name}{g}")


def table_addrs(prog: Program) -> set[int]:
    lb = prog.erasable("LONGBASE")
    return {var(prog, f, g) for f in FIELDS for g in GROUPS} | {lb, lb + 1}


def restart_var(prog: Program, addr: int) -> str:
    return restart_var_name(prog, addr) or prog.erasable_names.get(addr, oct(addr))


def eqs(pairs) -> object:
    return z3.And(*[bv(a, 15) == bv(b, 15) for a, b in pairs]) if pairs else True


def fresh(name: str, n: int = 15):
    return z3.BitVec(name, n)


def consistent(p, c):
    return bv(c, 15) == ~bv(p, 15)


# ---------------------------------------------------------------------------
# M1, M2: PHASCHNG and 2PHSCHNG store what their parameter words say

def _scratch(prog: Program) -> int:
    """Six unswitched erasable words nothing here uses, to hold a symbolic call's
    inline words (the routines read them through Q, wherever they are)."""
    busy = table_addrs(prog) | {prog.erasable(n) for n in ("MPAC", "TIME1", "TIME2")}
    for base in range(0o1370, 0o200, -8):
        if not any(base - 4 <= a <= base + 12 for a in busy):
            return base
    raise Bound("no scratch words")


def _valid_param(w, a_only: bool = False):
    """Parameter words of the three documented types, for groups 1-6."""
    g = z3.And((w & 7) >= 1, z3.ULE(w & 7, 6))
    ta = (w & 0o16000) == 0
    if a_only:
        return z3.And(g, ta)
    return z3.And(g, z3.Or(ta, (w & 0o10000) != 0, (w & 0o14000) == 0o4000))


def _call_setup(prog, two: bool):
    q = _scratch(prog)
    w1, w = fresh("W1"), fresh("W")
    args = [fresh(f"arg{i}") for i in range(3)]

    def setup(s: Sym) -> None:
        words = ([w1] if two else []) + [w] + args
        for i, v in enumerate(words):
            s.poke(q + i, v)
        s.o.assume(_valid_param(w))
        if two:
            s.o.assume(_valid_param(w1, a_only=True))
            s.o.assume((w1 & 7) != (w & 7))
        s.reg16[Q] = q
        s.set_bb(norm(fresh("callerBB") & 0o76007))
        s.initial["BB"] = s.peek(BB)
        s.start_at(prog.loc("2PHSCHNG" if two else "PHASCHNG"))
    return q, w1, w, args, setup


def _explore_call(prog, two: bool):
    q, w1, w, args, setup = _call_setup(prog, two)
    ex = explore(prog, setup, until=lambda s: s.steps > 2 and q <= s.z < q + 8)
    return q, w1, w, args, ex


def _path_group(path, w) -> int:
    """The group a path decided on (every path fixes it by indexing)."""
    s = z3.Solver()
    s.add(*path.cond)
    assert s.check() == z3.sat
    g = s.model().eval(w & 7, model_completion=True).as_long()
    s.add((w & 7) != g)
    if s.check() != z3.unsat:
        raise Bound("group not decided on a path")
    return g


def _expected(prog, s: Sym, q, w, args, g: int, first: int) -> tuple[dict, object, object]:
    """Contract of a parameter word: {addr: value} for the group's words, plus
    LONGBASE and the return address. `first` counts words before the parameter."""
    b, c = (w & 0o10000) != 0, (w & 0o14000) == 0o4000
    d = z3.Or(z3.And(b, (w & 0o4000) != 0), z3.And(c, (w & 0o1000) != 0))
    a = z3.And(z3.Or(b, c), (w & 0o2000) != 0)
    t, l = (w & 0o40000) != 0, (w & 0o20000) != 0
    stored = z3.LShR(w & 0o17770, 3)
    old = lambda f: bv(s.init(var(prog, f, g)), 15)
    name = z3.If(d, args[1], args[0])
    bb2 = z3.If(d, args[2], args[1])
    n = first + 1 + z3.If(d, z3.BitVecVal(1, 15), 0) + z3.If(a, z3.BitVecVal(2, 15), 0)
    ret = z3.BitVecVal(q, 15) + n
    # a 2CADR's words are used as given; otherwise the caller's return address and
    # banks, with the superbank bits of channel 7
    caller = bv(s.initial["BB"], 15) | bv(s.chan(7), 15)
    exp = {
        var(prog, "PHASE", g): stored,
        var(prog, "-PHASE", g): ~stored,
        var(prog, "PHSPRDT", g): z3.If(d, args[0], old("PHSPRDT")),
        var(prog, "PHSNAME", g): z3.If(z3.Or(b, c), z3.If(a, name, ret), old("PHSNAME")),
        var(prog, "PHSBB", g): z3.If(z3.Or(b, c), z3.If(a, bb2, caller), old("PHSBB")),
        var(prog, "TBASE", g): z3.If(t, ~bv(s.init(prog.erasable("TIME1")), 15), old("TBASE")),
    }
    return exp, l, ret


def check_phaschng(prog: Program, two: bool = False) -> tuple[Check, object]:
    name = "2PHSCHNG" if two else "PHASCHNG"
    c = Check("M2" if two else "M1", f"{name} stores what its parameter words say",
              "For every parameter word of type A, B or C, every inline argument, clock and prior memory: "
              "the group's phase pair, PHSPRDT, PHSNAME, PHSBB and TBASE, and LONGBASE, get the documented "
              "values, no other restart word changes, and control returns past the inline words with the "
              "caller's banks.",
              assumptions=["groups 1-6, bits the format requires to be 0 are 0"]
              + (["the two groups differ", "the first word is type A, as documented"] if two else []))
    keep = {}

    def body():
        q, w1, w, args, ex = _explore_call(prog, two)
        keep["ex"] = (q, w1, w, args, ex)
        c.absorb(ex)
        lb = prog.erasable("LONGBASE")
        for p in ex.paths:
            s = p.sym
            g = _path_group(p, w)
            exp, l, ret = _expected(prog, s, q, w, args, g, 1 if two else 0)
            if two:
                g1 = _path_group(p, w1)
                st1 = z3.LShR(w1 & 0o17770, 3)
                exp[var(prog, "PHASE", g1)] = st1
                exp[var(prog, "-PHASE", g1)] = ~st1
                exp[var(prog, "TBASE", g1)] = z3.If((w1 & 0o40000) != 0, ~bv(s.init(prog.erasable("TIME1")), 15),
                                                   bv(s.init(var(prog, "TBASE", g1)), 15))
            for i, t in enumerate(("TIME2", "TIME1")):
                exp[lb + i] = z3.If(l, bv(s.init(prog.erasable(t)), 15), bv(s.init(lb + i), 15))
            shown = {"W": w, **({"W1": w1} if two else {}), **{f"arg{i}": a for i, a in enumerate(args)}}
            claims = [(bv(s.peek(a), 15) == bv(exp.get(a, s.init(a)), 15), f"final {restart_var(prog, a)}")
                      for a in sorted(table_addrs(prog))]
            claims += [(z3.BitVecVal(s.z, 15) == ret, "return address"),
                       (bv(s.peek(BB), 15) == bv(s.initial["BB"], 15), "caller's BBANK restored")]
            c.require_all(p, claims, shown)
    return _guard(c, body), keep.get("ex")


# ---------------------------------------------------------------------------
# M3: a restart after any single write inside a phase change

def cuts(prog: Program, s: Sym):
    """(write, memory after it) for each write to a restart word, in order."""
    addrs = table_addrs(prog)
    mem = {a: s.init(a) for a in addrs}
    for w in s.writes:
        if w.addr in addrs:
            mem[w.addr] = w.value
            yield w, dict(mem)


def faults(prog: Program, s: Sym):
    """Like `cuts`, for a GOJAM inside an instruction, as measured on the gate-level replica:
    (what, address, pc, memory) for each restart word an instruction reads or writes, while
    that word is erased. It reads back as 0, after one more restart. Half-written pairs are
    already among the `cuts`."""
    addrs = table_addrs(prog)
    mem = {a: s.init(a) for a in addrs}
    steps: dict[int, tuple[list, list]] = {}
    for n, a, pc in s.reads:
        if a in addrs:
            steps.setdefault(n, ([], []))[0].append((a, pc))
    for w in s.writes:
        if w.addr in addrs:
            steps.setdefault(w.step, ([], []))[1].append(w)
    for n in sorted(steps):
        reads, writes = steps[n]
        written = {w.addr for w in writes}
        for a, pc in dict.fromkeys(reads):
            if a not in written:
                yield "reads", a, pc, {**mem, a: 0}
        for w in writes:
            yield "writes", w.addr, w.pc, {**mem, w.addr: 0}
            mem[w.addr] = w.value


def view_equal(prog, g: int, m1: dict, m2: dict):
    """Would RESTARTS do the same for group g from both memories? The words it
    reads depend on the phase; TBASE and LONGBASE are compared whenever the phase
    could be a timed one (table phases always count as timed, which is safe)."""
    f = lambda m, n: bv(m[var(prog, n, g)], 15)
    p = f(m1, "PHASE")
    lb = prog.erasable("LONGBASE")
    variable = (p & 0o1400) != 0
    job = z3.And((p & 0o1400) == 0o400, (p & 7) == 2)
    timed = z3.And(p != 0, z3.Not(job), p != 1)
    same = lambda n: f(m1, n) == f(m2, n)
    return z3.And(same("PHASE"), z3.Implies(variable, z3.And(same("PHSPRDT"), same("PHSNAME"), same("PHSBB"))),
                  z3.Implies(timed, z3.And(same("TBASE"), *[bv(m1[lb + i], 15) == bv(m2[lb + i], 15) for i in (0, 1)])))


def check_crash(prog: Program, explored, two: bool = False) -> list[Check]:
    name = "2PHSCHNG" if two else "PHASCHNG"
    who = "its second group" if two else "its group"
    atomic = Check(f"M3{'b' if two else 'a'}", f"A restart inside {name} is safe when the stored phase changes",
                   f"If the stored phase of {who} changes, a restart after any single write sees the old "
                   "setting, the new setting, or a broken pair that alarm 1107 catches.",
                   assumptions=["the phase pairs were consistent and not negative before the call"])
    same = Check(f"M4{'b' if two else 'a'}", f"A restart inside {name} is safe when the stored phase stays the same",
                 "The same, for an update that stores the phase value already there (e.g. one type C job after "
                 "another in a group).", assumptions=list(atomic.assumptions))
    first = Check("M5", "A restart inside 2PHSCHNG is safe for its first group",
                  "A restart after any single write sees the first group's old or new setting, or a broken pair.",
                  assumptions=["the phase pairs were consistent and not negative before the call",
                               "LONGBASE is left alone (the second word's L bit is off)"])
    q, w1, w, args, ex = explored

    def body(c, word, want_same):
        def go():
            for p in ex.paths:
                s = p.sym
                g = _path_group(p, word)
                old = {a: s.init(a) for a in table_addrs(prog)}
                new = {a: s.peek(a) for a in table_addrs(prog)}
                P, N = var(prog, "PHASE", g), var(prog, "-PHASE", g)
                pre = z3.And(consistent(s.init(P), s.init(N)), (bv(old[P], 15) & 0o40000) == 0)
                changes = bv(old[P], 15) != bv(new[P], 15)
                if want_same is True:
                    pre = z3.And(pre, z3.Not(changes))
                elif want_same is False:
                    pre = z3.And(pre, changes)
                else:
                    pre = z3.And(pre, (w & 0o20000) == 0)
                claims, seen = [], []
                for wr, mem in cuts(prog, s):
                    ok = z3.Or(z3.Not(consistent(mem[P], mem[N])), view_equal(prog, g, mem, old),
                               view_equal(prog, g, mem, new))
                    claims.append((ok, f"restart after the write to {restart_var(prog, wr.addr)} at "
                                       f"{prog.where(wr.pc)}"))
                    seen.append(mem)
                shown = {"W": word, "old phase": old[P], "old name": old[var(prog, "PHSNAME", g)],
                         "new name": new[var(prog, "PHSNAME", g)], "old TBASE": old[var(prog, "TBASE", g)],
                         "new TBASE": new[var(prog, "TBASE", g)]}
                c.require_all(p, claims, shown, pre)
            c.paths, c.longest = len(ex.paths), ex.steps
        return _guard(c, go)
    out = [body(atomic, w, False), body(same, w, True)]
    if two:
        out.append(body(first, w1, None))
    return out


def check_faults(prog: Program, explored, two: bool = False) -> Check:
    """M14: the same as M3, with the GOJAM inside an instruction."""
    name = "2PHSCHNG" if two else "PHASCHNG"
    c = Check(f"M14{'b' if two else 'a'}", f"An oscillator failure inside {name} is safe when the stored phase changes",
              f"If the stored phase of {'its second group' if two else 'its group'} changes, erasing any restart word "
              "the routine reads or writes leaves the old setting, the new setting, or a broken pair that alarm 1107 "
              "catches.",
              assumptions=["the phase pairs were consistent and not negative before the call",
                           "a word is erased only while an instruction uses it, and reads back as 0 (gate-level replica)",
                           "a type B or C word brings its own priority or delay: with the D bit off the routine reads the old "
                           "PHSPRDT while the old phase is in force, and erasing it there goes unseen"])
    q, w1, w, args, ex = explored

    def body():
        for p in ex.paths:
            s = p.sym
            g = _path_group(p, w)
            old = {a: s.init(a) for a in table_addrs(prog)}
            new = {a: s.peek(a) for a in table_addrs(prog)}
            P, N = var(prog, "PHASE", g), var(prog, "-PHASE", g)
            pre = z3.And(consistent(s.init(P), s.init(N)), (bv(old[P], 15) & 0o40000) == 0,
                         bv(old[P], 15) != bv(new[P], 15), z3.Implies((w & 0o14000) == 0o04000, (w & 0o1000) != 0),
                         z3.Implies((w & 0o10000) != 0, (w & 0o4000) != 0))
            claims = [(z3.Or(z3.Not(consistent(m[P], m[N])), view_equal(prog, g, m, old), view_equal(prog, g, m, new)),
                       f"{restart_var(prog, a)} erased as the instruction at {prog.where(pc)} {what} it")
                      for what, a, pc, m in faults(prog, s)]
            shown = {"W": w, "old phase": old[P], "new phase": new[P]}
            c.require_all(p, claims, shown, pre)
        c.paths, c.longest = len(ex.paths), ex.steps
    return _guard(c, body)


def check_erased_pair() -> Check:
    """M15: with M6, an erased phase word cannot pass for another phase."""
    c = Check("M15", "An erased phase word is caught",
              "If one word of a consistent, non-negative phase pair is replaced by 0, the pair is inconsistent "
              "(alarm 1107, by M6) or unchanged.", assumptions=["phases are not negative (R9)"], paths=1)
    p, n = fresh("P"), fresh("N")

    def body():
        s = z3.Solver()
        s.add(consistent(p, n), (p & 0o40000) == 0)
        s.add(z3.Or(z3.And(consistent(0, n), p != 0), z3.And(consistent(p, 0), n != 0)))
        c.queries += 1
        if s.check() != z3.unsat:
            c.status = "refuted"
    return _guard(c, body)


# ---------------------------------------------------------------------------
# M6: GOPROG3 validates the table and restarts exactly the active groups

def check_goprog3(prog: Program) -> Check:
    c = Check("M6", "GOPROG3 checks the phase table and restarts exactly the active groups",
              "For every phase table: alarm 1107 if and only if some pair is inconsistent; otherwise RESTARTS is "
              "entered once for each group with a nonzero phase, in the order 6 to 1, with that phase; and P00 is "
              "entered if and only if no group is active and MODREG is not negative.",
              assumptions=["phases are not negative (R9)"])
    neg = z3.BitVecVal(0o40000, 15)

    def run_group(s: Sym) -> None:
        s.active.append((s.peek(prog.erasable("MPAC") + 5), s.peek("MPAC")))

    def setup(s: Sym) -> None:
        s.active = []
        for g in GROUPS:
            s.o.assume((s.init(var(prog, "PHASE", g)) & neg) == 0)
        s.stub("SWCALL", handler=run_group)
        s.stub("RESTARTS", handler=run_group)            # Luminary 210 calls it through BANKCALL
        if "CALGOPOO" in prog.fixed_symbols:
            s.stub("CALGOPOO", stop=True)                # 210's jump to GOTOPOOH
        s.stub("MMDSPLAY")
        for n in ("PTBAD", "ENDRSTRT", "GOTOPOOH"):
            s.stub(n, stop=True)
        s.mem[EB] = prog.erasable("PHASE1") // 0o400 << 8 if prog.erasable("PHASE1") >= 0o1400 else 0
        s.start_at(prog.loc("GOPROG3"))

    def body():
        ex = explore(prog, setup, max_steps=2000)
        c.absorb(ex)
        for p in ex.paths:
            s = p.sym
            ph = {g: bv(s.init(var(prog, "PHASE", g)), 15) for g in GROUPS}
            good = z3.And(*[consistent(ph[g], s.init(var(prog, "-PHASE", g))) for g in GROUPS])
            shown = {f"PHASE{g}": ph[g] for g in GROUPS} | {
                f"-PHASE{g}": s.init(var(prog, "-PHASE", g)) for g in GROUPS}
            if p.stop == "PTBAD":
                c.require(p, z3.Not(good), "alarm 1107 with a consistent table", shown)
                continue
            c.require(p, good, "no alarm with an inconsistent table", shown)
            ran = [int(g) + 1 for g, _ in s.active]
            if ran != sorted(ran, reverse=True) or len(set(ran)) != len(ran):
                c.require(p, False, f"order {ran}", shown)
            for g in GROUPS:
                c.require(p, (ph[g] != 0) == z3.BoolVal(g in ran), f"group {g} restarted iff active", shown)
            for g, v in s.active:
                c.require(p, bv(v, 15) == ph[g + 1], "phase handed to RESTARTS", shown)
            mode = bv(s.init(prog.erasable("MODREG")), 15)
            idle = z3.And(*[ph[g] == 0 for g in GROUPS], (mode & neg) == 0)
            c.require(p, idle == z3.BoolVal(p.stop in ("GOTOPOOH", "CALGOPOO")), "P00 iff idle", shown | {"MODREG": mode})
            bad = {w.addr for w in s.writes} & table_addrs(prog)
            c.require(p, not bad, "GOPROG3 writes the restart table", shown)
    return _guard(c, body)


# ---------------------------------------------------------------------------
# M7-M11: RESTARTS

def _restarts(prog: Program, assume, *, group=None, phase=None, preset=None, max_values: int = 64):
    mpac = prog.erasable("MPAC")

    def setup(s: Sym) -> None:
        g = group - 1 if group else fresh("g")
        ph = phase if phase is not None else fresh("phase")
        s.poke(mpac + 5, g)
        s.poke("TEMPPHS", ph)
        pn = prog.erasable("PHSNAME1")
        s.mem[EB] = (pn // 0o400) << 8 if pn >= 0o1400 else 0
        for n in SERVICES:
            s.stub(n, inline=2)
        s.stub("SWRETURN", stop=True)
        if group is None:
            s.o.assume(z3.ULE(g, 5))
        for a, v in (preset or {}).items():
            s.poke(a, v)
        for t in ("TIME1", "TIME2"):
            s.o.assume((s.init(prog.erasable(t)) & 0o40000) == 0)     # the clock is never negative
        assume(s, ph)
        s.start_at(prog.loc("RESTARTS"))
    return explore(prog, setup, max_steps=600, max_values=max_values)


def _group_of(prog, p) -> int:
    v = p.sym.initial[prog.erasable("MPAC") + 5]
    if isinstance(v, int):
        return v + 1
    return _decided(p, v) + 1


def _decided(p, v) -> int:
    s = z3.Solver()
    s.add(*p.cond)
    assert s.check() == z3.sat
    x = s.model().eval(v, model_completion=True).as_long()
    s.add(v != x)
    if s.check() != z3.unsat:
        raise Bound("value not decided on a path")
    return x


def _frame(c: Check, prog, p, shown) -> None:
    bad = {w.addr for w in p.sym.writes} & table_addrs(prog)
    c.require(p, not bad, "RESTARTS writes the restart table", shown)


def _elapsed(prog, s: Sym, g: int):
    """Centiseconds since TBASEg = -t0 was set, by a clock that wraps at 2**14."""
    t0 = z3.ZeroExt(17, ~bv(s.init(var(prog, "TBASE", g)), 15))
    now = z3.ZeroExt(17, bv(s.init(prog.erasable("TIME1")), 15))
    return (now - t0) & 0o37777


def check_job(prog: Program) -> Check:
    c = Check("M7", "RESTARTS restarts a variable job as stored",
              "For every type B or C job setting: the first request is FINDVAC with PHSPRDT when it is positive, "
              "NOVAC with -PHSPRDT otherwise, for exactly the 2CADR in PHSNAME/PHSBB; a type C phase makes no "
              "other request.", assumptions=["type B phases carry table phase 1 (table parts are M10, M11)"])

    def assume(s, ph):
        s.o.assume(z3.Or(z3.And((ph & 0o77400) == 0o400, (ph & 7) == 2),
                         z3.And((ph & 0o77000) == 0o1000, (ph & 0o177) == 1)))

    def body():
        ex = _restarts(prog, assume)
        c.absorb(ex)
        for p in ex.paths:
            s, g = p.sym, _group_of(prog, p)
            f = lambda n: bv(s.init(var(prog, n, g)), 15)
            shown = {"phase": s.initial[prog.erasable("TEMPPHS")], "PHSPRDT": f("PHSPRDT")}
            call = s.calls[0]
            pos = z3.And(f("PHSPRDT") != 0, (f("PHSPRDT") & 0o40000) == 0)
            c.require(p, pos if call.name == "FINDVAC" else z3.Not(pos) if call.name == "NOVAC" else False,
                      f"{call.name} for this priority", shown)
            c.require(p, bv(call.A, 15) == z3.If(pos, f("PHSPRDT"), ~f("PHSPRDT")), "priority passed", shown)
            c.require(p, eqs([(call.args[0], f("PHSNAME")), (call.args[1], f("PHSBB"))]), "2CADR passed", shown)
            typ_b = (bv(s.initial[prog.erasable("TEMPPHS")], 15) & 0o1000) != 0
            n = len([k for k in s.calls if k.name in SERVICES])
            c.require(p, n == 2 if n == 2 else z3.Not(typ_b), "number of requests", shown)
            if n == 2:
                c.require(p, typ_b, "second request only for type B", shown)
            _frame(c, prog, p, shown)
    return _guard(c, body)


def _delay_claim(prog, s, g, d, a):
    """A at WAITLIST is d minus the elapsed time, or 1 when that is not positive."""
    left = d - _elapsed(prog, s, g)
    return S.to_int(a) == z3.If(left > 0, left, 1)


def check_task(prog: Program) -> Check:
    c = Check("M8", "RESTARTS reschedules a variable task for the time it was due",
              "For every type C task setting with a direct delay, every TBASE and clock: WAITLIST is called for "
              "the stored 2CADR with delay - ((TIME1 - start) mod 2^14) centiseconds, or 1 when that is not "
              "positive; a stored -0 gives 1.",
              assumptions=["the start time stored in TBASE is not negative", "the clock did not wrap past the "
                           "start again (163.84 s, R6)"])

    def assume(s, ph):
        s.o.assume(z3.And((ph & 0o77400) == 0o400, (ph & 7) == 1))
        for g in GROUPS:
            s.o.assume((s.init(var(prog, "TBASE", g)) & 0o40000) != 0)
            d = s.init(var(prog, "PHSPRDT", g))
            s.o.assume(z3.Or((d & 0o40000) == 0, d == W.NEG0))

    def body():
        ex = _restarts(prog, assume)
        c.absorb(ex)
        for p in ex.paths:
            s, g = p.sym, _group_of(prog, p)
            f = lambda n: bv(s.init(var(prog, n, g)), 15)
            shown = {"delay": f("PHSPRDT"), "TBASE": f("TBASE"), "TIME1": s.init(prog.erasable("TIME1"))}
            c.require(p, len(s.calls) == 2 and s.calls[0].name == "WAITLIST", "exactly one WAITLIST", shown)
            call = s.calls[0]
            c.require(p, z3.If(f("PHSPRDT") == W.NEG0, bv(call.A, 15) == 1,
                               _delay_claim(prog, s, g, S.to_int(f("PHSPRDT")), bv(call.A, 15))),
                      "delay passed", shown | {"delay passed": call.A})
            c.require(p, eqs([(call.args[0], f("PHSNAME")), (call.args[1], f("PHSBB"))]), "2CADR passed", shown)
            _frame(c, prog, p, shown)
    return _guard(c, body)


def check_indirect_tasks(prog: Program, uses: list[tuple[int, int, int, int]]) -> Check:
    """uses: (group, PHSPRDT, GENADR, BBCON) of the type C task sites whose delay is indirect."""
    c = Check("M8b", "RESTARTS reschedules variable tasks with indirect delays",
              "For every type C task site whose delay word is a -GENADR: the same, with the delay read from the "
              "named erasable in the EBANK of the task's BBCON.",
              assumptions=["the start time in TBASE and the delay word are not negative",
                           "the clock did not wrap past the start again (R6)"],
              note=f"{len(uses)} sites")
    if not uses:
        c.status = "vacuous"

    def body():
        for g, prdt, gen, bb in uses:
            word = lambda s: _delay_word(prog, s, ~prdt & W.MASK15, bb)

            def assume(s, _):
                s.o.assume((s.init(var(prog, "TBASE", g)) & 0o40000) != 0)
                _nonneg(s, word(s))
            ex = _restarts(prog, assume, group=g, phase=0o401, preset={
                var(prog, "PHSPRDT", g): prdt, var(prog, "PHSNAME", g): gen, var(prog, "PHSBB", g): bb})
            c.absorb(ex)
            for p in ex.paths:
                s, call = p.sym, p.sym.calls[0]
                shown = {"delay": word(s), "delay passed": call.A}
                c.require(p, call.name == "WAITLIST" and same_target(call.args, gen, bb), "2CADR", shown)
                c.require(p, _delay_claim(prog, s, g, S.to_int(word(s)), bv(call.A, 15)), "delay", shown)
                _frame(c, prog, p, shown)
    return _guard(c, body)


# --- table phases ---------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    group: int
    phase: int
    kind: str                      # job | task | longcall
    prdt: int
    genadr: int
    bbcon: int
    loc: int


def table_entries(prog: Program, group: int, phase: int) -> list[Entry]:
    """Read the restart table as RESTART_TABLES.agc documents it, independently of
    the RESTARTS code: SIZETAB gives each group's odd and even table offsets."""
    size = prog.loc("SIZETAB") + 2 * (group - 1)
    prdt = prog.loc("PRDTTAB")
    if phase & 1:
        offs = [prog.value(size + 1) + phase + (phase >> 1)]
    else:
        b = prog.value(size) + 3 * phase
        offs = [b, b + 3]
    out = []
    for o in offs:
        d, n, b = (prog.value(prdt + o + i) or 0 for i in range(3))
        if not n & W.BIT15:
            kind = "job"
        elif b & 0o1000:                 # bit 10 is set only in a complemented BBCON
            kind, n, b = "task", ~n & W.MASK15, ~b & W.MASK15
        else:
            kind, n = "longcall", ~n & W.MASK15
        out.append(Entry(group, phase, kind, d, n, b, prdt + o))
    return out


def _delay_word(prog: Program, s: Sym, k: int, bbcon: int):
    """The word a delay address names under the target's banks: erasable in its
    EBANK, or a constant in its fixed bank (2.3's delay is one)."""
    if k >= 0o2000:
        return prog.value(two_cadr_loc(k, bbcon)) or 0
    return s.init(k if k < 0o1400 else (bbcon & 7) * 0o400 + k - 0o1400)


def _nonneg(s: Sym, v) -> None:
    s.o.assume(norm((bv(v, 15) & 0o40000) == 0))


def same_target(args: list, genadr: int, bbcon: int) -> bool:
    """The 2CADR handed over names the same rope location and EBANK. (Reading an
    indirect delay passes the BBCON through BBANK, which drops its superbank bits;
    that matters only for a target in banks 40-43.)"""
    g, b = args
    return S.known(g, b) and two_cadr_loc(g, b) == two_cadr_loc(genadr, bbcon) and b & 7 == bbcon & 7


def _dp(hi, lo, n: int = 40):
    return S.to_int(hi, n) * 0o40000 + S.to_int(lo, n)


def check_tables(prog: Program, phases: list[tuple[int, int]]) -> list[Check]:
    jobs = Check("M9", "RESTARTS restarts table jobs as listed",
                 "For every table phase a site sets, the requests are the entries of the table, in order, with "
                 "their kinds, 2CADRs and priorities, whatever else is in memory.")
    tasks = Check("M10", "RESTARTS reschedules table tasks for the time they were due",
                  "For every task entry, every TBASE, clock and (for indirect delays) delay word: WAITLIST gets "
                  "delay - ((TIME1 - start) mod 2^14), or 1 when that is not positive.",
                  assumptions=["the start time in TBASE is not negative", "delay words are not negative",
                               "the clock did not wrap past the start again (R6)"])
    longs = Check("M11", "RESTARTS reschedules long calls for the time they were due",
                  "For every long-call entry, every LONGBASE, two-word clock and delay: with left = delay - "
                  "(TIME2:TIME1 - LONGBASE), LONGCALL gets left when it is positive, WAITLIST gets 1 otherwise.",
                  assumptions=["LONGBASE, the clock and the delay are not negative", "LONGBASE is not after now"])
    lb, t2, t1 = prog.erasable("LONGBASE"), prog.erasable("TIME2"), prog.erasable("TIME1")
    counts = {"job": 0, "task": 0, "longcall": 0}

    def one(g, ph):
        ents = table_entries(prog, g, ph)
        kinds = {e.kind for e in ents}

        def assume(s, _):
            s.o.assume((s.init(var(prog, "TBASE", g)) & 0o40000) != 0)
            for e in ents:
                if e.kind == "task" and e.prdt & W.BIT15 and e.prdt != W.NEG0:
                    _nonneg(s, _delay_word(prog, s, ~e.prdt & W.MASK15, e.bbcon))
                if e.kind == "longcall":
                    for v in (*(_delay_word(prog, s, e.prdt + i, e.bbcon) for i in (0, 1)), s.init(lb),
                              s.init(lb + 1)):
                        _nonneg(s, v)
                    s.o.assume(_dp(s.init(lb), s.init(lb + 1)) <= _dp(s.init(t2), s.init(t1)))
        ex = _restarts(prog, assume, group=g, phase=ph)
        for c, k in ((jobs, "job"), (tasks, "task"), (longs, "longcall")):
            if k in kinds or k == "job":
                c.absorb(ex)
        for p in ex.paths:
            s = p.sym
            calls = [k for k in s.calls if k.name in SERVICES]
            label = f"{g}.{ph:o}"
            jobs.require(p, len(calls) == len(ents), f"{label}: number of requests", {})
            for e, call in zip(ents, calls):
                counts[e.kind] += 1
                c = {"job": jobs, "task": tasks, "longcall": longs}[e.kind]
                c.require(p, same_target(call.args, e.genadr, e.bbcon), f"{label}: 2CADR", {})
                if e.kind == "job":
                    novac = bool(e.prdt & W.BIT15)
                    c.require(p, call.name == ("NOVAC" if novac else "FINDVAC"), f"{label}: kind", {})
                    c.require(p, eqs([(call.A, ~e.prdt & W.MASK15 if novac else e.prdt)]), f"{label}: priority", {})
                elif e.kind == "task":
                    c.require(p, call.name == "WAITLIST", f"{label}: kind", {})
                    if e.prdt == W.NEG0:
                        c.require(p, eqs([(call.A, 1)]), f"{label}: immediate", {})
                        continue
                    d = _delay_word(prog, s, ~e.prdt & W.MASK15, e.bbcon) if e.prdt & W.BIT15 else e.prdt
                    c.require(p, _delay_claim(prog, s, g, S.to_int(d), bv(call.A, 15)), f"{label}: delay",
                              {"delay": d, "TBASE": s.init(var(prog, "TBASE", g)), "TIME1": s.init(t1),
                               "delay passed": call.A})
                else:
                    d0, d1 = (_delay_word(prog, s, e.prdt + i, e.bbcon) for i in (0, 1))
                    left = _dp(d0, d1) - (_dp(s.init(t2), s.init(t1))
                                                            - _dp(s.init(lb), s.init(lb + 1)))
                    shown = {"delay": d0, "delay+1": d1, "TIME2": s.init(t2), "TIME1": s.init(t1),
                             "LONGBASE": s.init(lb), "LONGBASE+1": s.init(lb + 1), "A": call.A, "L": call.L}
                    if call.name == "LONGCALL":
                        c.require(p, z3.And(left > 0, _dp(call.A, call.L) == left), f"{label}: LONGCALL time", shown)
                    else:
                        c.require(p, z3.And(left <= 0, bv(call.A, 15) == 1), f"{label}: already due", shown)
            _frame(jobs, prog, p, {})
    for g, ph in phases:
        try:
            one(g, ph)
        except Bound as ex:
            for c in (jobs, tasks, longs):
                if c.status == "proved":
                    c.status, c.note = "bound", f"{g}.{ph:o}: {ex}"
    for c, k in ((jobs, "job"), (tasks, "task"), (longs, "longcall")):
        c.note = c.note or f"{len({(g, ph) for g, ph in phases})} table phases"
        if not counts[k]:
            c.status, c.note = "vacuous", f"no {k} entry in the phases sites set"
    return [jobs, tasks, longs]


# ---------------------------------------------------------------------------
# M12: LONGCALL accepts what RESTARTS hands it

def check_longcall(prog: Program) -> Check:
    c = Check("M12", "LONGCALL splits a long delay without losing time",
              "For every positive two-word delay, including words of opposite sign as DAS leaves them: LONGCALL "
              "does not abort, and either schedules its last task with exactly the time left, or schedules "
              "another cycle of 2^13 cs and keeps the rest, still positive.")
    lt, cadr = prog.erasable("LONGTIME"), prog.erasable("LONGCADR")
    hi, lo = fresh("hi"), fresh("lo")
    abort = "LONGPOOH" if "LONGPOOH" in prog.fixed_symbols else None

    def setup(s: Sym) -> None:
        q = prog.loc("RESTARTS")                 # any fixed caller; its inline words are not used
        s.reg16[A], s.reg16[Q] = S.sign_extend(hi), _scratch(prog)
        s.mem[L] = lo
        s.set_bb(0)
        s.o.assume(_dp(hi, lo) > 0)
        s.stub("WAITLIST", inline=2, stop=True)
        if "LASTTIME" in prog.fixed_symbols and prog.word(prog.loc("LASTTIME") + 2).operand == "TWIDDLE":
            s.stub("TWIDDLE", inline=1, stop=True)     # Luminary 210's last task
        if abort:
            s.stub(abort, stop=True)
        s.start_at(prog.loc("LONGCALL"))

    def body():
        ex = explore(prog, setup, max_steps=200)
        c.absorb(ex)
        for p in ex.paths:
            s = p.sym
            shown = {"hi": hi, "lo": lo}
            if p.stop not in ("WAITLIST", "TWIDDLE"):
                c.require(p, False, "aborts on a positive delay", shown)
                continue
            a = s.calls[-1].A
            more = p.stop == "WAITLIST" and two_cadr_loc(*s.calls[-1].args) == prog.loc("LONGCYCL")
            shown |= {"A": a, "LONGTIME": s.peek(lt), "LONGTIME+1": s.peek(lt + 1)}
            if more:
                rest = _dp(s.peek(lt), s.peek(lt + 1))
                c.require(p, z3.And(bv(a, 15) == 0o20000, rest == _dp(hi, lo) - 0o20000, rest > 0),
                          "another cycle", shown)
            else:
                c.require(p, z3.ZeroExt(25, bv(a, 15)) == _dp(hi, lo), "last task", shown)
    return _guard(c, body)


# ---------------------------------------------------------------------------
# M13: the hardware-restart path never touches the restart table

def check_entry_frame(prog: Program) -> Check:
    c = Check("M13", "The restart entry keeps the restart table",
              "From address 4000 with any memory, no write before GOPROG3 touches a phase pair, PHSNAME, PHSPRDT, "
              "TBASE or LONGBASE. With M6-M11 (the same for GOPROG3 and RESTARTS), any number of restarts during "
              "a restart ends in the same requests as one, with delays measured from the same base.",
              assumptions=["no erasable test was interrupted (ERESTORE = +0)",
                           "the crew is not holding the fresh-start buttons (LIGHTSET returns)",
                           "the AGC warning light is off (Comanche takes a fresh start when it is on)"])

    def setup(s: Sym) -> None:
        s.poke("ERESTORE", 0)
        s.o.assume((s.chan(0o33) & 0o20000) != 0)
        s.stub("LIGHTSET")
        for n in ("GOPROG3", "DOFSTART"):
            if n in prog.fixed_symbols:
                s.stub(n, stop=True)
        s.set_bb(0)
        s.start_at(2 * 1024)

    def body():
        ex = explore(prog, setup, max_steps=3000)
        c.absorb(ex)
        for p in ex.paths:
            bad = sorted({w.addr for w in p.sym.writes} & table_addrs(prog))
            c.require(p, not bad, "writes " + ", ".join(prog.erasable_names.get(a, oct(a)) for a in bad), {})
            c.require(p, p.stop == "GOPROG3", f"ends at {p.stop}", {})
    return _guard(c, body)


def site_inputs(sites) -> tuple[list, list]:
    """Table phases and indirect type C task settings the program's sites use."""
    phases, uses = set(), set()
    for s in sites:
        for u in s.updates:
            if u.param.type in ("A", "B") and u.param.phase > 1:
                phases.add((u.param.group, u.param.phase))
            if u.param.kind == "task" and u.prdt is not None and u.prdt & W.BIT15 and u.prdt != W.NEG0 \
                    and u.name_inline:
                uses.add((u.param.group, u.prdt, *s.inline_name))
    return sorted(phases), sorted(uses)


def run_checks(prog: Program, sites) -> list[Check]:
    phases, uses = site_inputs(sites)
    m1, one = check_phaschng(prog)
    m2, two = check_phaschng(prog, two=True)
    out = [m1, m2]
    if one:
        out += check_crash(prog, one) + [check_faults(prog, one)]
    if two:
        out += check_crash(prog, two, two=True) + [check_faults(prog, two, two=True)]
    out += [check_goprog3(prog), check_job(prog), check_task(prog), check_indirect_tasks(prog, uses), *check_tables(prog, phases),
            check_longcall(prog), check_entry_frame(prog), check_erased_pair()]
    return sorted(out, key=lambda c: (int("".join(ch for ch in c.id if ch.isdigit())), c.id))
