"""Timing-aware interference (milestone 7), and the flow facts it rests on, against yaAGC."""

import os
from collections import Counter, defaultdict

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAGC = os.path.join(ROOT, "third_party", "virtualagc")


def _an(build):
    if not os.path.exists(os.path.join(VAGC, "yaAGC", "agc_engine.c")):
        pytest.skip("run scripts/fetch_sources.sh first (yaAGC)")
    from agclift.lift.program import Program
    from agclift.restart.rules import analyze
    return analyze(Program.from_source(os.path.join(VAGC, build, "MAIN.agc"), build))


@pytest.fixture(scope="module")
def l099():
    return _an("Luminary099")


@pytest.fixture(scope="module")
def l116():
    return _an("Luminary116")


@pytest.fixture(scope="module")
def steps(l099):
    """Run every job, task and phase-change site on yaAGC: {(from, to): Counter(cycles)}."""
    from agclift.timing.exposure import _ready
    s0 = _ready(l099.prog)
    starts = sorted({u[0] for u in l099.threads.entries} | {x.loc for x in l099.sites})
    seen = defaultdict(Counter)
    s0.lib.sim_mask_interrupts(0)
    try:
        for st in starts:
            s = s0.clone()
            s.jump(st)
            prev, t = st, s.mct
            for _ in range(4000):
                s.run(1)
                now = s.loc
                if now != prev:
                    seen[prev, now][s.mct - t] += 1
                    prev, t = now, s.mct
    finally:
        s0.lib.sim_mask_interrupts(-1)
    return seen


@pytest.mark.slow
def test_costs_match_yaagc(l099, steps):
    from agclift.timing.costs import BRANCH, COST, cost
    cfg, by = l099.cfg, defaultdict(Counter)
    for (a, b), c in steps.items():
        n = cfg.nodes.get((a, 0))
        if n is None or n.kind != "basic" or n.indexed or n.op not in COST and n.op not in BRANCH:
            continue
        kinds = {e.kind for e in n.succ if e.dst == (b, 0)}
        if not kinds and n.op not in ("RETURN", "RESUME"):
            continue
        for mct, k in c.items():
            by[n.op, "branch" if kinds == {"branch"} else "fall"][mct] += k
    checked = set()
    for (op, kind), c in by.items():
        node = type("N", (), {"op": op})
        assert c.most_common(1)[0][0] == cost(node, kind), (op, kind, c)   # a counter pulse may add a cycle
        checked.add(op)
    assert (set(COST) | set(BRANCH)) - checked <= {"RESUME", "EDRUPT", "RETURN"}


@pytest.mark.slow
def test_pruned_branches_never_run(l099, steps):
    """No transition the flow analysis rules out by structure happens on yaAGC."""
    cfg, ruled_out, ran = l099.cfg, set(), {a for a, _ in steps}
    for u, i in cfg.infeasible:
        n = cfg.nodes[u]
        if n.op == "CCS" and n.instr.k != 0:
            continue                      # rests on what the program stores, not on structure
        other = {e.dst for j, e in enumerate(n.succ) if (u, j) not in cfg.infeasible}
        if n.succ[i].dst not in other:
            ruled_out.add((u[0], n.succ[i].dst[0]))
    assert not ruled_out & steps.keys()
    assert sum(a in ran for a, _ in ruled_out) > 700


@pytest.mark.slow
def test_jump_tables_through_which(l099):
    """`INDEX WHICH; TCF 13` (which decodes as CCS 13) reaches each program's entry 13."""
    p, cfg = l099.prog, l099.cfg
    at = {p.where(u[0]): n for u, n in cfg.nodes.items()}
    f = "BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc"
    t = {e.dst[0] for e in at[f"{f}:449"].succ}
    assert len(t) == 5 and all(p.word(x).operator == "TCF" for x in t)
    assert {p.word(x).operand for x in t} == {"P12IGN", "P40IGN", "P42IGN", "P63IGN", "ABRTIGN"}
    # INDEX A; TCF DISPNOT -1 with a negative A: the clock displays before DISPNOT
    assert {e.note for e in at[f"{f}:748"].succ} == {"negative index"}


@pytest.mark.slow
def test_skip_returns(l099):
    """CAGETSTQ returns one word further on unless the IMU is being caged."""
    p, cfg = l099.prog, l099.cfg
    t = p.loc("CAGETSTQ")
    calls = [u for u, n in cfg.nodes.items() if any(e.kind == "call" and e.dst == (t, 0) for e in n.succ)]
    assert calls
    for u in calls:
        assert {e.dst[0] - u[0] for e in cfg.nodes[u].succ if e.kind == "ret"} == {1, 2}


@pytest.mark.slow
@pytest.mark.parametrize("callee,inline,further", [
    ("IMUSTALL", 0, 1), ("RADSTALL", 0, 1), ("CHECKMM", 1, 1), ("MAGSUB", 1, 1), ("RRLIMCHK", 1, 1), ("BRANCH", 0, 2)])
def test_answers_by_return_address(l099, callee, inline, further):
    """Routines that answer by where they return: every return is in the CFG."""
    p, cfg = l099.prog, l099.cfg
    t, seen = p.loc(callee), 0
    for u, n in cfg.nodes.items():
        if any(e.kind == "call" and e.dst == (t, 0) for e in n.succ):
            k = 2 if p.word(u[0]).operand in ("BANKCALL", "IBNKCALL") else 1
            got = {e.dst[0] - u[0] - k - inline for e in n.succ if e.kind == "ret"}
            assert got <= set(range(further + 1)), p.where(u[0])
            seen += got == set(range(further + 1))
    assert seen


@pytest.mark.slow
def test_race_verdicts(l099):
    from agclift.timing.races import check_races
    rows = {(r["word"], r["read"]): r for r in check_races(l099, l099.threads)}
    rod = rows["RODCOUNT", "LUNAR_LANDING_GUIDANCE_EQUATIONS.agc:214"]
    assert rod["verdict"] == "lost" and rod["enabled"] == "yes"
    assert (rod["replay"]["read_to_write_mct"], rod["replay"]["exposed_mct"]) == (9, 6)
    assert rod["replay"]["writers_lost"] == ["LUNAR_LANDING_GUIDANCE_EQUATIONS.agc:1237"]    # MARKRUPT
    dap = rows["DAPBOOLS", "P70-P71.agc:155"]
    assert dap["verdict"] == "lost" and dap["certain"] and dap["replay"]["exposed_mct"] == 2
    assert rows["IMODES33", "IMU_MODE_SWITCHING_ROUTINES.agc:331"]["verdict"] == "closed"
    assert rows["RADMODES", "P20-P25.agc:2674"]["verdict"] == "closed"
    # restart code runs inhibited: none of its candidates is a race
    assert all(r["verdict"] == "closed" for r in rows.values() if r["restart_code"])
    # RMODINV: inhibited after RRDESSM's INHINT, but not when RRANGLES overflows into LUNDESCH
    rad = rows["RADMODES", "P20-P25.agc:1917"]
    assert rad["verdict"] == "lost" and rad["enabled"] == "yes"
    # NOULLAGE "MUST BE CALLED IN A TASK OR UNDER INHINT", and is
    assert not any("IGNITION_ROUTINE.agc:670" in w for _, w in rows)


@pytest.mark.slow
def test_exposure(l099):
    from agclift.timing.exposure import exposure
    e = exposure(l099)
    assert e["phase_changes"]["timed"] == len(l099.sites)
    assert e["tbase_late"] and all(t["mct"] == 8 for t in e["tbase_late"])
    req = {(r["code"], r["where"].split(".agc:")[0]): r for r in e["requests"]}
    assert req["R3-window", "P40-P47"]["gap_mct"] == 119
    assert next(r for r in e["requests"] if "TIG-30.1" in r["request"])["delay_cs"] == 490
    assert 0 < e["abort"]["mct"] < 100 and 1000 < e["restart"]["mct"] < 2000


@pytest.mark.slow
def test_ifailok_protected_by_alignment(l116):
    """IMUFINE's tasks: P51/P52's phase changes, which come after IMUSTALL's good
    return, have restart points that align the IMU again."""
    p = l116.prog
    cls = {p.where(loc): c for loc, c in l116.r3_class.items()}
    assert [cls[f"IMU_MODE_SWITCHING_ROUTINES.agc:{n}"] for n in (320, 325)] == ["protected"] * 2
