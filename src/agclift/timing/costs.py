"""Memory cycles (MCT, 11.72 us) per basic instruction.

An EXTEND or INDEX prefix is an instruction of its own. BZF and BZMF take one
cycle when they branch and two when they fall through; yaAGC always charges one
(its agc_engine.c says that its timing table "does not properly handle" them, or
EDRUPT), so measured times come from Sim.mct, which adds the missing cycle.
tests/test_timing.py checks the other entries against yaAGC.
"""

from __future__ import annotations

MCT_US = 1e6 * 12 / 1024000

COST = {
    "TC": 1, "RETURN": 1, "RELINT": 1, "INHINT": 1, "EXTEND": 1, "TCF": 1,
    "CCS": 2, "DAS": 3, "LXCH": 2, "INCR": 2, "ADS": 2, "CA": 2, "CS": 2,
    "INDEX": 2, "RESUME": 2, "DXCH": 3, "TS": 2, "XCH": 2, "AD": 2, "MASK": 2,
    "READ": 2, "WRITE": 2, "RAND": 2, "WAND": 2, "ROR": 2, "WOR": 2, "RXOR": 2, "EDRUPT": 3,
    "DV": 6, "MSU": 2, "QXCH": 2, "AUG": 2, "DIM": 2, "DCA": 3, "DCS": 3, "SU": 2, "MP": 3,
}
BRANCH = {"BZF": (1, 2), "BZMF": (1, 2)}        # taken, not taken


def cost(node, edge_kind: str = "fall") -> int:
    """Cycles of a basic node when control leaves it on the given edge kind."""
    if node.op in BRANCH:
        return BRANCH[node.op][0 if edge_kind == "branch" else 1]
    return COST[node.op]


def path_cost(cfg, path) -> int | None:
    """Cycles to run path[:-1], up to the start of path[-1]; None through the interpreter."""
    t = 0
    for u, v in zip(path, path[1:]):
        n = cfg.nodes[u]
        if n.kind != "basic":
            return None
        kinds = {e.kind for e in n.succ if e.dst == v}
        t += cost(n, "branch" if kinds == {"branch"} else "fall")
    return t


def fmt(mct: float) -> str:
    us = mct * MCT_US
    return f"{us:.0f} us" if us < 1000 else f"{us / 1000:.1f} ms" if us < 1e6 else f"{us / 1e6:.2f} s"
