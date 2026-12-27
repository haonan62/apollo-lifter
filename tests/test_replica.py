"""Restarts inside an instruction: the replica's measurements and the fault model built on them."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from agclift import replica
from agclift.lift.program import Program
from agclift.replica import instructions as I
from agclift.restart import midinstr
from agclift.restart.rules import analyze

SRC = os.path.join(replica.ROOT, "third_party", "virtualagc", "Luminary099", "MAIN.agc")
gates = pytest.mark.skipif(not replica.available(), reason="needs Icarus Verilog and the netlist")
source = pytest.mark.skipif(not os.path.exists(SRC), reason="needs the Luminary 099 source")


@pytest.fixture(scope="module")
def an():
    return analyze(Program.from_source(SRC, "Luminary099"), properties=False)


def test_parity():
    for w in (0, 1, 0o77777, 0o12345, 0o40000):
        assert replica.unhw(replica.hw(w)) == (w, True)
    assert replica.unhw(0) == (0, False)


@gates
def test_dxch_follows_the_rule():
    with ThreadPoolExecutor(8) as ex:
        row = I.measure("DXCH", ex.map)
    assert row.touches == [(1, 1, True), (2, 0, True)]
    assert {k for k, v in row.states.items() if v != I.predicted(row, *k)} <= {(1, 4), (2, 4)}
    assert row.states[1, 12] == (I.OLD, I.NEW)
    assert row.states[1, 8] == (I.OLD, I.ERASED)


@gates
def test_touching_an_erased_word_restarts():
    for name, value in (("CA", 0), ("TS", 0o34567)):
        jams, alarms, v, good = I.reread(name)
        assert jams == [(1, 12)] and alarms[0][0] == "parity" and (v, good) == (value, True)


@gates
def test_voltage_alarm_waits_for_t12():
    r = replica.run({I.T: 0o10000 | I.Z}, I.T, src=replica.VFAIL, mct=1, tp=7, width=700_000, limit=100)
    # the bare TCF loop would trap only after 830 cycles
    assert r.alarms[0][0] == "voltage" and r.gojams[0][1] == 12


@gates
def test_a_missed_injection_is_an_error():
    with pytest.raises(RuntimeError, match="no GOJAM"):
        replica.run({I.T: 0o30000, I.T + 1: 0o10000 | I.Z}, I.T, mct=30, stop=I.T + 1)


@source
def test_restart_faults(an):
    first = midinstr.restart_faults(an)[0]
    c = first.counts()
    assert c["torn", True] > 0 and c["torn", False] == 0
    effects = {}
    for f, r in first.changed():
        effects.setdefault(midinstr.describe(an.prog, f, r, first.reference), set()).add(
            midinstr.word_name(an.prog, f.addr, f.pc))
    assert all(w.startswith(("PHASE", "-PHASE")) for w in effects["alarm 1107, fresh start"])
    assert {w[:-1] for w in effects["relaunches address 0"]} == {"PHSNAME"}


@gates
@source
def test_real_phase_change_leaves_predicted_states(an):
    from agclift.replica import confirm
    from agclift.restart.relaunch import run_phaschng
    c = [s for s in an.sites if len(s.updates) == 1 and s.updates[0].param.type == "C"
         and s.updates[0].param.group == 4 and s.updates[0].param.kind == "job"]
    r = confirm.phase_change(an, c[1], run_phaschng(an.prog, c[0]).state, stride=29)
    assert r["unpredicted"] == [] and r["seen"].get("erased", 0) > 0


@gates
@source
def test_a_tear_relaunches_the_wrong_code(an):
    from agclift.replica import confirm
    from agclift.sim import SimUnavailable
    from agclift.smt.tears import find_tears
    try:
        r = confirm.tears(an, find_tears(an)[0], limit=1)
    except SimUnavailable as ex:
        pytest.skip(str(ex))
    assert r == {"replayed": 1, "confirmed": 1, "inconclusive": [], "failed": []}


@pytest.mark.skipif(not os.path.exists(SRC), reason="needs the Luminary 099 source")
def test_an_erased_phase_word_is_caught():
    pytest.importorskip("z3")
    from agclift.smt.checks import check_erased_pair
    assert check_erased_pair().status == "proved"
