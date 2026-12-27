"""Restart experiments on the yaAGC core (needs third_party/virtualagc/yaAGC)."""

import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAGC = os.path.join(ROOT, "third_party", "virtualagc")
BBB = "BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc"


def _need():
    if not os.path.exists(os.path.join(VAGC, "yaAGC", "agc_engine.c")):
        pytest.skip("run scripts/fetch_sources.sh first (yaAGC)")


def _prog(build):
    from agclift.lift.program import Program
    return Program.from_source(os.path.join(VAGC, build, "MAIN.agc"), build)


@pytest.fixture(scope="module")
def l099():
    _need()
    from agclift.restart.rules import analyze
    return analyze(_prog("Luminary099"), properties=False)


@pytest.mark.slow
def test_rope_loads_and_idles(l099):
    from agclift.sim import Sim
    prog = l099.prog
    sim = Sim(prog)
    assert all((prog.value(l) or 0) == sim.fixed(l) for l in range(0, 36 * 1024, 97))
    sim.power_up(2.0)
    r = sim.get("REDOCTR")
    sim.run_seconds(10)
    assert sim.get("REDOCTR") == r          # no further restarts in P00
    assert sim.executed("T4RUPT") > 50


def _zoom_site(prog):
    from agclift.sim.scenarios import phase_sites
    return next(s for s in phase_sites(prog) if prog.where(s.loc).startswith(BBB)
                and any(u.param.group == 3 and u.param.stored == 3 for u in s.updates))


@pytest.mark.slow
@pytest.mark.parametrize("build,throttles_up", [("Luminary099", False), ("Luminary116", True)])
def test_zoom_after_restart(build, throttles_up):
    """A restart after "3.3SPOT FOR ZOOM RESTART": Luminary 099's ZOOM = P40ZOOMA
    only clears group 3; from Luminary 116 ZOOM goes on to P40ZOOM (THRUST = BIT13)."""
    _need()
    from agclift.sim.scenarios import restart_after_site
    prog = _prog(build)
    o = restart_after_site(prog, _zoom_site(prog), preset={"ZOOMTIME": 500, "MODREG": 40}, keep_groups={3},
                           seconds=8, watch=("P40ZOOM", "P40ZOOMA"), words=("THRUST",))
    assert o.executed["P40ZOOMA"] == 1 and o.restarts == 0
    assert (o.executed["P40ZOOM"] == 1) == throttles_up
    assert (o.words["THRUST"] == 0o10000) == throttles_up


@pytest.mark.slow
@pytest.mark.parametrize("build,redone", [("Luminary099", False), ("Luminary116", True)])
def test_landing_throttle_up_after_restart(build, redone):
    """The same table entry in the landing: after TIG-0 in P63, a Luminary 099 restart
    never runs P63ZOOM, which throttles up and is the only place that connects LUNLAND."""
    _need()
    from agclift.sim.scenarios import phase_sites, restart_after_site
    prog = _prog(build)
    where = {"Luminary099": 411, "Luminary116": 383}[build]
    site = next(s for s in phase_sites(prog) if prog.where(s.loc) == f"{BBB}:{where}")
    for keep in ({3}, None):
        o = restart_after_site(prog, site, preset={"ZOOMTIME": 500, "MODREG": 63}, keep_groups=keep,
                               seconds=8, watch=("P63ZOOM", "FLATOUT", "P40ZOOMA"), words=("THRUST",))
        assert o.phases_before[3] == 3 and o.restarts == 0 and o.executed["P40ZOOMA"] == 1
        assert (o.executed["P63ZOOM"], o.executed["FLATOUT"]) == ((1, 1) if redone else (0, 0))
        assert (o.words["THRUST"] == 0o10000) == redone


@pytest.mark.slow
def test_requests_after_restart(l099):
    from agclift.sim.scenarios import check_request
    prog = l099.prog
    at = lambda where: next(l for l, w in prog.words.items() if w.line is not None and w.line.where == where)
    # R3: nothing protects P47's start during its delay
    assert check_request(l099, at("P40-P47.agc:371")).verdict == "lost"
    # REDO6.7 falls into DYNMDISP's own code: redone (R3 no longer reports it)
    assert check_request(l099, at("P40-P47.agc:272")).verdict == "redone"
    assert "P40-P47.agc:272" not in [prog.where(f.loc) for f in l099.findings if f.code == "R3-unprotected"]


@pytest.mark.slow
def test_abort_window_matches_r7(l099):
    from agclift.lift.cfg import CFG
    from agclift.sim.scenarios import abort_sweep
    prog = l099.prog
    pick = [s for s in l099.sites if prog.where(s.loc) in ("P76.agc:136", "INTEGRATION_INITIALIZATION.agc:1107")]
    loc = next(l for l, w in prog.words.items() if w.line is not None
               and w.line.where == "PINBALL_GAME__BUTTONS_AND_LIGHTS.agc:3181")
    sw = abort_sweep(prog, loc, pick)
    assert sw.reference_completes
    # the call itself plus R7's 27 instructions, up to the DXCH -PHASE4 that sets 4.35
    assert len(sw.lost) == 28 and sw.lost == list(range(28))
    assert sw.lost_range[1] == "ALARM_AND_ABORT.agc:166"
