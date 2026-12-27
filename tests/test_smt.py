"""Symbolic executor and bounded model checks of the restart code (needs z3)."""

import os
import random

import pytest

z3 = pytest.importorskip("z3")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAGC = os.path.join(ROOT, "third_party", "virtualagc")
EDGE = [0, 1, 2, 0o37777, 0o37776, 0o40000, 0o40001, 0o77777, 0o77776, 0o20000, 0o57777]


class TinyProg:
    """A few words of rope at 4000, enough for Emu and Sym."""

    def __init__(self, words):
        self.w = {0o4000 // 0o2000 * 1024 + i: v for i, v in enumerate(words)}
        self.erasable_names = {}

    def value(self, loc):
        return self.w.get(loc)


X = 0o100                                     # operand pair X, X+1
OPS = {                                       # name -> words
    "CCS X": [0o10000 | X], "CCS A": [0o10000], "AD X": [0o60000 | X], "CS X": [0o40000 | X],
    "MASK X": [0o70000 | X], "TS X": [0o54000 | X], "XCH X": [0o56000 | X], "LXCH X": [0o22000 | X],
    "DXCH X": [0o52001 + X], "DAS X": [0o20001 + X], "INCR X": [0o24000 | X], "ADS X": [0o26000 | X],
    "DCA X": [6, 0o30001 + X], "DCS X": [6, 0o40001 + X], "SU X": [6, 0o60000 | X],
    "BZF": [6, 0o14010], "BZMF": [6, 0o64010], "MP X": [6, 0o70000 | X], "QXCH X": [6, 0o22000 | X],
    "MASK Q": [0o70002],
    "TS CYR": [0o54020], "TS SR": [0o54021], "TS CYL": [0o54022], "TS EDOP": [0o54023],
}


def _word(rng):
    return rng.choice(EDGE) if rng.random() < 0.5 else rng.randrange(0o100000)


def _emu(prog, n, a, l, q, x, y):
    from agclift.lift.emu import Emu
    e = Emu(prog)
    e.start_at(2048)
    e.reg16 = {0: a, 2: q}
    e.poke(1, l), e.poke(X, x), e.poke(X + 1, y)
    for _ in range(n):
        e.step()
    return (e.reg16[0], e.reg16[2], e.peek(1), e.peek(X), e.peek(X + 1), e.z,
            *(e.peek(r) for r in range(0o20, 0o24)))


@pytest.mark.parametrize("name", OPS)
def test_symbolic_matches_concrete(name):
    """Run each instruction once symbolically over all operands, then evaluate
    the matching path on random and edge-case operands and compare with Emu."""
    from agclift.smt.symex import bv, explore
    words = OPS[name]
    prog = TinyProg(words + [0] * 16)
    n = len(words)

    def setup(s):
        s.start_at(2048)
        for r in range(0o20, 0o24):
            s.poke(r, 0)
    ex = explore(prog, setup, until=lambda s: s.steps == n)
    A, Q = z3.BitVec("A", 16), z3.BitVec("Q", 16)
    L, MX, MY = (z3.BitVec(f"m{i:04o}", 15) for i in (1, X, X + 1))
    rng = random.Random(name)
    for _ in range(60):
        a = rng.choice([0, 0o177777, 0o40000, 0o137777]) if rng.random() < .3 else rng.randrange(0o200000)
        l, q, x, y = _word(rng), rng.randrange(0o200000), _word(rng), _word(rng)
        sub = [(A, z3.BitVecVal(a, 16)), (Q, z3.BitVecVal(q, 16)), (L, z3.BitVecVal(l, 15)),
               (MX, z3.BitVecVal(x, 15)), (MY, z3.BitVecVal(y, 15))]
        ev = lambda e, w: z3.simplify(z3.substitute(bv(e, w), *sub)).as_long()
        hit = [p for p in ex.paths
               if all(z3.is_true(z3.simplify(z3.substitute(c, *sub))) for c in p.cond)]
        assert len(hit) == 1                  # the paths partition the inputs
        s = hit[0].sym
        got = (ev(s.reg16[0], 16), ev(s.reg16[2], 16), ev(s.peek(1), 15), ev(s.peek(X), 15),
               ev(s.peek(X + 1), 15), s.z, *(ev(s.peek(r), 15) for r in range(0o20, 0o24)))
        assert got == _emu(prog, n, a, l, q, x, y), (name, oct(a), oct(l), oct(q), oct(x), oct(y))


@pytest.mark.slow
@pytest.mark.parametrize("name", [n for n in OPS if "Q" not in n])
def test_emulator_matches_yaagc(name):
    """The same instructions on yaAGC's CPU core, with overflowed A values too."""
    if not os.path.exists(os.path.join(VAGC, "yaAGC", "agc_engine.c")):
        pytest.skip("run scripts/fetch_sources.sh first (yaAGC)")
    from agclift.lift.emu import Emu
    from agclift.sim import Sim
    P, R, LL = 0o110, 0o111, 0o112
    pre = [0o00004, 0o22000 | LL, 0o30000 | P, 0o60000 | R]       # INHINT; LXCH LL; CA P; AD R
    words = pre + OPS[name]
    n = len(words)
    words += [0o10000 | (0o4000 + n + i) for i in range(16 - n)]   # each landing spot loops on itself
    prog = TinyProg(words)
    prog.name = "tiny"
    base = Sim(prog)
    rng = random.Random(name)
    for _ in range(60):
        init = {X: _word(rng), X + 1: _word(rng), P: _word(rng), R: _word(rng), LL: _word(rng)}
        sim, e = base.clone(), Emu(prog)
        e.start_at(2048)
        for a, v in init.items():
            sim.set(a, v)
            e.poke(a, v)
        for _ in range(n):
            e.step()
        sim.run(60)
        got = [sim.get(a) for a in (1, X, X + 1, LL, 0o20, 0o21, 0o22, 0o23)]
        want = [e.peek(a) for a in (1, X, X + 1, LL, 0o20, 0o21, 0o22, 0o23)]
        assert got == want and sim.loc == e.current_loc(), (name, init, sim.loc, e.current_loc())
        assert sim.get(0) == e.reg16[0] & 0o77777


def _need(build="Luminary099"):
    main = os.path.join(VAGC, build, "MAIN.agc")
    if not os.path.exists(main):
        pytest.skip("run scripts/fetch_sources.sh first")
    return main


@pytest.fixture(scope="module")
def l099():
    from agclift.lift.program import Program
    from agclift.restart.rules import analyze
    return analyze(Program.from_source(_need(), "Luminary099"), properties=False)


@pytest.mark.slow
def test_phaschng_contract_and_crash_safety(l099):
    from agclift.smt import checks as C
    m1, ex = C.check_phaschng(l099.prog)
    assert m1.status == "proved" and m1.paths == 216
    m3, m4 = C.check_crash(l099.prog, ex)
    assert m3.status == "proved"             # a changed phase value makes -PHASE a commit
    assert m4.status == "refuted" and m4.counterexample


@pytest.mark.slow
def test_restarts_contracts(l099):
    from agclift.smt import checks as C
    prog = l099.prog
    phases, uses = C.site_inputs(l099.sites)
    got = [C.check_goprog3(prog), C.check_job(prog), C.check_task(prog), C.check_indirect_tasks(prog, uses),
           *C.check_tables(prog, phases), C.check_longcall(prog), C.check_entry_frame(prog)]
    assert {c.id: c.status for c in got} == dict.fromkeys(
        ("M6", "M7", "M8", "M8b", "M9", "M10", "M11", "M12", "M13"), "proved"), [c.counterexample for c in got]


@pytest.mark.slow
def test_checks_catch_a_seeded_bug(l099):
    """Not vacuous: drop the AD ONE that turns CCS's result back into a delay."""
    from agclift.smt import checks as C
    prog = l099.prog
    loc = prog.loc("IMEDIATE")
    w = prog.words[loc]
    keep = w.value
    try:
        w.value = 0o30000                    # NOOP (CA A)
        assert C.check_task(prog).status == "refuted"
    finally:
        w.value = keep
    assert C.check_task(prog).status == "proved"


@pytest.mark.slow
def test_site_tears(l099):
    from agclift.smt.report import model
    res = model(l099, checks=False, yaagc=os.path.exists(os.path.join(VAGC, "yaAGC", "agc_engine.c")))
    assert res["static_r0c"] == {"both": 25, "only_static": [], "only_model": []}
    kinds = [r["kind"] for r in res["tears"]]
    assert (kinds.count("wrong-ebank"), kinds.count("stale-tbase")) == (5, 5)
    if res["replay"]:
        assert res["replay"]["confirmed"] == res["replay"]["replayed"] > 100
