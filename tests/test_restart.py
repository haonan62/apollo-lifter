import os

import pytest

from agclift.restart.phases import decode_param
from agclift.lift.conventions import phaschng_inline

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LUM = os.path.join(ROOT, "third_party", "virtualagc", "Luminary099", "MAIN.agc")


def test_decode_param_types():
    a = decode_param(0o00214)          # P51-P53: phase 4.21
    assert (a.type, a.group, a.phase, a.stored) == ("A", 4, 0o21, 0o21)
    c = decode_param(0o04026)          # type C job in group 6, old priority, return address
    assert (c.type, c.group, c.kind, c.d, c.a, c.stored) == ("C", 6, "job", False, False, 0o402)
    c2 = decode_param(0o47014)         # T and L bits, D and A set
    assert (c2.type, c2.t, c2.l, c2.d, c2.a) == ("C", True, False, True, True)
    assert phaschng_inline(0o47014) == 4
    assert phaschng_inline(0o00014) == 1


@pytest.fixture(scope="module")
def analysis():
    if not os.path.exists(LUM):
        pytest.skip("run scripts/fetch_sources.sh first")
    from agclift.lift.program import Program
    from agclift.restart.rules import analyze
    return analyze(Program.from_source(LUM, "Luminary099"))


@pytest.mark.slow
def test_site_statistics(analysis):
    F = analysis.facts
    assert F["updates"] == 140
    assert F["by_type"] == {"C": 86, "A": 51, "B": 3}
    assert F["type_c_kinds"] == {"job": 82, "task": 4}
    assert F["by_group"] == {1: 2, 2: 37, 3: 9, 4: 71, 5: 9, 6: 12}
    assert F["t_bit_updates"] == 13


@pytest.mark.slow
def test_emulated_phaschng_matches_spec(analysis):
    F = analysis.facts
    assert F["stored_formula_confirmed"] == 140
    # every single-group PHASCHNG writes PHASE first and -PHASE last
    assert F["write_order_confirmed"] + sum(
        1 for x in analysis.findings if x.code == "R0b-tbase-after-commit") >= 140


@pytest.mark.slow
def test_longbase_sites(analysis):
    where = analysis.facts["longbase_updates"]
    assert any(w.startswith("BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc:") for w in where)
    assert any(w.startswith("INTEGRATION_INITIALIZATION.agc:") for w in where)
    assert len(where) == 2


@pytest.mark.slow
def test_restart_tables_consistent(analysis):
    assert not [x for x in analysis.findings if x.code in ("R1-bbcon", "R1-not-code", "R1-kind", "R1-empty")]


@pytest.mark.slow
def test_restarts_minus_zero_dispatch_selects_job(analysis):
    # A type C job site relaunches through NOVAC/FINDVAC: the kind dispatch
    # computes 2 - 2 = -0 and CCS takes the job branch.
    from agclift.restart.relaunch import run_restarts
    prog = analysis.prog
    site = next(s for s in analysis.sites if s.updates[-1].param.type == "C"
                and s.updates[-1].param.kind == "job")
    run = analysis.runs[analysis.sites.index(site)]
    u = site.updates[-1]
    rr = run_restarts(prog, u.param.group, u.param.stored, run.state)
    assert rr.error is None
    assert [a.service for a in rr.actions] in (["NOVAC"], ["FINDVAC"])
    assert rr.actions[0].target == site.ret


@pytest.mark.slow
def test_r4_to_r9(analysis):
    F = analysis.facts
    # STARTSB2 clears the device locks
    for lock in ("IMUCADR", "OPTCADR", "RADCADR", "ATTCADR", "LGYRO", "DSPLOCK"):
        assert lock in F["r4"]["cleared_by_startsb2"]
    # a second hardware restart at any instruction boundary changes nothing
    hw = F["r7"]["hardware"]
    assert hw["same_outcome"] == hw["injection_points"] > 400
    # an early restart loses a POODOO abort; a later one resumes it to P00
    outs = F["r7"]["abort"]["outcomes"]
    assert outs.get("abort lost", 0) > 0
    assert any("GOTOPOOH" in k for k in outs)
    # every engine command follows its ENGONFLG update; no negative or broken phases
    assert F["r8"].get("flag_first", 0) == 4 and "mismatch" not in F["r8"] and "no_flag" not in F["r8"]
    assert F["r9"]["phaschng_writes_nonnegative"] == 140
    assert not [x for x in analysis.findings if x.code in ("R9-negative", "R9-inconsistent", "R6-delay")]


@pytest.mark.slow
def test_r3_contexts(analysis):
    prog = analysis.prog
    by = {}
    for x in analysis.findings:
        if x.rule == "R3":
            by.setdefault(x.code, []).append(prog.where(x.loc))
    # the engine-off task is scheduled just before the 2PHSCHNG that protects it
    assert by.get("R3-window") == ["P40-P47.agc:593"]
    # duplicates need both groups in force together: SERVICER's own FINDVAC is not one
    dups = by.get("R3-duplicate", [])
    assert "SERVICER.agc:107" not in dups and dups
    # Pinball's key path no longer joins every program to the extended verbs
    assert not [w for w in dups if w.startswith("EXTENDED_VERBS.agc")]
    assert all(w.startswith("EXTENDED_VERBS.agc") for w in by.get("R3-unprotected-crew", []))


@pytest.mark.slow
def test_datalog_agrees_with_python(analysis):
    from agclift.datalog.export import crosscheck, run
    d = crosscheck(analysis, run(analysis))
    assert d["in_force_only_python"] == d["in_force_only_datalog"] == 0
    assert d["in_force_python"] > 100000
    assert d["r3_agree"]


@pytest.mark.slow
def test_value_signs_prune_dvcntr(analysis):
    prog, cfg = analysis.prog, analysis.cfg
    # DVCNTR is loaded with CAF FOUR / CAF ONE and decremented through CCS: never -0,
    # so LOTHRUST's CCS DVCNTR cannot take the -0 branch that skipped the COMFAIL guard
    assert any(p.startswith("SERVICER.agc:310 ccs+4") for p in analysis.facts["values"]["pruned"])
    assert analysis.facts["values"]["ts_overflow_skips_pruned"] > 500
    dups = [prog.where(x.loc) for x in analysis.findings if x.code == "R3-duplicate"]
    assert "SERVICER.agc:320" not in dups


@pytest.mark.slow
def test_thread_contexts(analysis):
    prog, cfg, th = analysis.prog, analysis.cfg, analysis.threads
    at = lambda name: cfg.node_at(prog.loc(name))
    assert th.kinds[at("SERVICER")] == {"job"}
    assert th.kinds[at("T4RUPT")] == {"rupt"} and th.kinds[at("ENGOFTSK")] == {"rupt"}
    assert th.in_rupt(at("DAPIDLER"))                     # a T5RUPT entry stored into T5ADR
    # COPYCYC returns inhibited ("STILL UNDER INHINT"), so LOTHRUST runs inhibited
    assert th.enabled_out[at("LOTHRUST")] == frozenset("I")
    assert th.in_restart(at("GOPROG"))


@pytest.mark.slow
def test_direct_phase_writes_resolved(analysis):
    vals = analysis.facts["direct_phase_values"]
    bbb = "BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc"
    assert vals[f"{bbb}:338"] == {4: "2"}        # CAF TWO; TS L; CS TWO; DXCH -PHASE4: 4.2SPOT
    assert vals[f"{bbb}:319"] == {1: "3"}        # 1.3SPOT protects ULLGTASK
    assert vals["SERVICER.agc:140"] == {2: "21"}


@pytest.mark.slow
def test_r10_r11(analysis):
    prog = analysis.prog
    by = {}
    for x in analysis.findings:
        if x.rule in ("R10", "R11"):
            by.setdefault(x.code, []).append(prog.where(x.loc))
    # 3.3's restart point is ZOOM = P40ZOOMA, which only clears group 3: the
    # pending throttle-up (P40ZOOM) is not redone (Luminary 116 changed ZOOM)
    assert "BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc:486" in by["R10-pending"]
    # P70 clears DAPBOOLS bits with CS/MASK/TS while the DAP may write it
    assert "P70-P71.agc:155" in by["R11-flag"]
    assert not [w for w in by.get("R11-data", []) + by.get("R11-flag", []) if w.startswith("FRESH_START")]


L116 = os.path.join(ROOT, "third_party", "virtualagc", "Luminary116", "MAIN.agc")


@pytest.mark.slow
def test_luminary116_zoom_restart_fixed():
    if not os.path.exists(L116):
        pytest.skip("run scripts/fetch_sources.sh first")
    from agclift.lift.program import Program
    from agclift.restart.rules import analyze
    an = analyze(Program.from_source(L116, "Luminary116"))
    pending = [an.prog.where(x.loc) for x in an.findings if x.code == "R10-pending"]
    assert not [w for w in pending if w.startswith("BURN,_BABY")]
