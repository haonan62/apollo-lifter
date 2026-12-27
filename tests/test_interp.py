"""The interpretive language: definition against yaAGC, modes, and the effects built on them."""

import os
import random

import pytest

from agclift.interp import check as C
from agclift.interp import machine as M
from agclift.interp.modes import Modes, walk
from agclift.lift.cfg import CFG, Edge, Node
from agclift.lift.effects import node_effects
from agclift.lift.program import Program
from agclift.sim import YAAGC, Sim

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "third_party", "virtualagc")
need_src = pytest.mark.skipif(not os.path.exists(os.path.join(SRC, "Luminary099", "MAIN.agc")), reason="no sources")
need_sim = pytest.mark.skipif(not os.path.exists(os.path.join(YAAGC, "agc_engine.c")), reason="no yaAGC")
pytestmark = need_src
_cache = {}


def cfg_of(build):
    if build not in _cache:
        _cache[build] = c = CFG(Program.from_source(os.path.join(SRC, build, "MAIN.agc"), build))
        c.mode_analysis = Modes(c)
        c.mode_analysis.attach()
    return _cache[build]


@need_sim
def test_definition_agrees_with_the_flight_interpreter():
    """Up to five instructions of every operation (the reports cover all of them)."""
    cfg = cfg_of("Luminary099")
    c, seen, bad = C.Checker(cfg, seed=7), {}, []
    try:
        for node, loc, second in C.instructions(cfg):
            seen[node.op] = seen.get(node.op, 0) + 1
            if seen[node.op] > 5:
                continue
            for mode in C.modes_for(node.op):
                r = c.run(node, loc, second, mode)
                if r and not r.startswith("skipped"):
                    bad.append((cfg.prog.where(node.loc), mode, r))
    finally:
        c.close()
    assert len(seen) > 100 and bad == []


def test_operand_modifiers_reach_the_target():
    """`GOTO STRAT -3`, `DLOAD X +2`: the recorded target is the address in the rope word."""
    for build in ("Luminary099", "Comanche055"):
        n = 0
        for w in cfg_of(build).prog.words.values():
            if w.kind == "interp_operand" and w.target is not None and w.target < 0o4000 and w.argtype == 0 \
                    and not w.value & 0o40000 and w.value > 45:
                n += 1
                assert w.value in (w.target, w.target + 1), w
        assert n > 1500


@pytest.mark.parametrize("build", ["Luminary099", "Comanche055"])
def test_modes_hold_on_random_runs(build):
    m = cfg_of(build).mode_analysis
    r = walk(m, seed=3)
    assert r["wrong"] == [] and r["steps"] > 20000
    s = m.stats()
    assert s["stores, one mode"] > 0.95 * s["stores"]


def test_only_known_mode_contradiction():
    """LUNVEL is a bare RVQ in the LM ("to fool integration"), so its caller negates a scalar."""
    assert cfg_of("Luminary099").mode_analysis.stats()["contradictions"] == ["VCOMP at ORBITAL_INTEGRATION.agc:609"]
    assert cfg_of("Comanche055").mode_analysis.stats()["contradictions"] == []


def test_effects_match_what_instructions_touch():
    """Reads and writes of unswitched general erasable, for every directly addressed instruction."""
    cfg = cfg_of("Luminary099")
    prog, rng = cfg.prog, random.Random(2)
    S = prog.erasable_symbols
    F = S["VAC1USE"] + 1
    own = set(range(F, F + 43)) | set(range(S["MPAC"], S["MPAC"] + 7)) | \
        {S[n] for n in ("MODE", "PUSHLOC", "OVFIND", "FIXLOC", "LOC", "BANKSET")}
    n, wrong = 0, []
    for node, loc, second in C.instructions(cfg):
        if any((w := prog.word(o)) and w.argtype for o in [*node.operands, node.loc]):
            continue
        if node.op == "STADR":                        # runs the store word after it, a node of its own
            node = cfg.nodes[next(x.dst for x in node.succ if x.dst)]
        e = node_effects(prog, node)
        taken_only = len(node.succ) > 1               # a branch reads its indirect target only if taken
        for mode in node.modes:
            mem = [0] * 0o4000
            for a in range(0o61, 0o4000):
                mem[a] = rng.randrange(0o10000, 0o20000)     # a jump through it ends in the rope
            mem[S["FIXLOC"]], mem[S["PUSHLOC"]], mem[S["MODE"]] = F, F + 12, M.W.from_int(mode)
            mem[F + M.QPRET] = 0o10000
            m = M.Machine(prog, mem, loc, second)
            try:
                s = m.step()
            except (M.Undefined, IndexError):
                continue
            n += 1
            reads, writes, e_reads = s.reads - own, s.writes - own, e.reads - own
            if not (e.writes - own <= writes <= e.writes | e.maybe_writes) or not reads <= e_reads or \
                    (len(node.modes) == 1 and not taken_only and (e.maybe_writes or e_reads != reads)):
                wrong.append((prog.where(node.loc), node.op, mode, sorted(map(oct, reads ^ e.reads)),
                              sorted(map(oct, writes ^ e.writes))))
    assert n > 6000
    assert wrong == []


def test_returns_through_a_saved_qpret():
    cfg = cfg_of("Luminary099")
    p = cfg.prog
    ops = [n for n in cfg.nodes.values() if n.kind == "interp" and any(e.kind == "return" and e.note for e in n.succ)]
    assert len(ops) > 60
    r_to_rp = p.word(cfg.nodes[(p.loc("R-TO-RP"), 0)].operands[0]).target        # STQ RPREXIT
    assert r_to_rp in cfg.saved_returns


@need_sim
def test_luminary116_jumps_into_an_operand():
    """GOTO R21LEM12 +2 was written for `RTB LOADTIME / DAD TENSEC`; Luminary 116 packs RTB and
    DAD into one word, so +2 is the operand TENSEC. It runs as STORE,2: no 10 s are added."""
    cfg = cfg_of("Luminary116")
    prog = cfg.prog
    (j,) = C.stray_jumps(cfg)
    assert (j["where"], j["source"], j["runs_as"]) == ("P20-P25.agc:919", "TENSEC", "STORE,2")
    node = Node((j["loc"], 0), "interp", "STORE,2", succ=[Edge((j["loc"] + 1, 0), "fall")])
    c = C.Checker(cfg)
    try:                                              # the flight interpreter agrees on what it does
        got = [c.run(node, j["loc"], 0, M.DP) for _ in range(20)]
    finally:
        c.close()
    assert got.count(None) > 10 and all(g is None or g.startswith("skipped") for g in got)
    for b in ("Luminary099", "Comanche055"):
        assert C.stray_jumps(cfg_of(b)) == []


@need_sim
def test_dv_with_minus_zero_in_l():
    """yaAGC loses a unit of A here; the shim's copy is corrected to what the gates do."""
    prog = Program.from_source(os.path.join(SRC, "Luminary099", "MAIN.agc"), "Luminary099")
    dv = next(l for l, w in prog.words.items() if w.extend and w.operator == "DV" and w.operand == "BUF"
              and prog.where(l).startswith("INTERPRETER"))
    sim = Sim(prog)
    sim.power_up(1.0)
    sim.jump(dv - 1, 0)                               # at its EXTEND
    sim.lib.sim_set_allow(sim.h, 0)
    sim.set(0, 3216)
    sim.set(1, 0o77777)
    sim.set(prog.erasable("BUF"), 14464)
    sim.set(6, 0)
    assert sim.run_stops([dv + 1], 100) == dv + 1
    assert (sim.get(0) & 0o77777, sim.get(1) & 0o77777) == (3642, 13056)


@need_sim
def test_race_replay_through_interpretive_code():
    """TICKTFF: DLOAD TFF / DAD TSTART82 / STORE TFF. A tick between DLOAD and STORE is lost."""
    from agclift.restart.rules import analyze
    from agclift.timing.races import replay_interp
    an = analyze(cfg_of("Luminary099").prog)
    tff = an.prog.erasable("TFF") + 1
    (race,) = [r for r in an.races if r["addr"] == tff and an.prog.where(r["path"][0][0]) == "R30.agc:229"]
    r = replay_interp(an, race)
    assert r["verdict"] == "lost" and len(r["writers_lost"]) == 15
    assert 0 < r["exposed_mct"] < r["read_to_write_mct"] < 400


def test_wrong_ebank_is_followed_through_interpretive_code():
    """The search passes the interpreter and calls, but not `TC SETBANK`, which sets EBANK."""
    from types import SimpleNamespace
    from agclift.smt import tears as T
    cfg = cfg_of("Luminary099")
    p = cfg.prog
    at = lambda name: T._ebank_at_return(cfg, cfg.node_at(p.loc(name)), {})
    assert at("SETBANK") == {"set"}
    assert at("UPFLAG") == at("TIMEDIDL") == {"kept"}
    an = SimpleNamespace(prog=p, cfg=cfg)
    assert T.ebank_exposure(an, p.loc("FAZA") + 2) is None       # integration's MOVEACSM calls SETBANK
    assert "TETCSM" in T.ebank_exposure(an, p.loc("UPWAKE") + 3)
