"""Export the lifted program and restart facts for Datalog, and cross-check.

`export(an)` turns an Analysis into relations matching the inputs of
`restart.dl`. `crosscheck(an, out)` compares what the Datalog rules derive
with what the Python analysis computed: the phase settings in force at every
node (PhaseFlow) and which requests are protected (R3).
"""

from __future__ import annotations

import os

from ..lift.cfg import NodeId
from ..restart.dataflow import SPAWN_SERVICES, in_layer, thread_succ
from .engine import Program, read_facts, write_facts

RULES = os.path.join(os.path.dirname(__file__), "restart.dl")

# R3 categories (rules._r3) on each side of the Datalog "protected" split
PROTECTED = {"protected", "protected-separately", "duplicated"}


def nid_num(nid: NodeId) -> int:
    return nid[0] * 4 + nid[1]


def tok_sym(t) -> str:
    return t if isinstance(t, str) else f"s{t}"


def export(an) -> dict[str, set]:
    prog, cfg, flow = an.prog, an.cfg, an.flow
    F: dict[str, set] = {k: set() for k in (
        "node", "group", "tedge", "retcall", "spawn", "relaunch", "sets", "seed",
        "relaunch_g", "has_relaunch", "request")}
    F["group"] = {(g,) for g in range(1, 7)}
    for nid, n in cfg.nodes.items():
        F["node"].add((nid_num(nid), prog.where(nid[0])))
        if in_layer(cfg, nid):
            continue
        calls = [e.dst for e in n.succ if e.kind == "call" and e.dst is not None]
        for e in thread_succ(cfg, nid):
            F["tedge"].add((nid_num(nid), nid_num(e.dst)))
            if e.kind == "ret":
                for c in calls:
                    F["retcall"].add((nid_num(nid), nid_num(e.dst), nid_num(c)))
        for ev in n.events:
            if ev.service in SPAWN_SERVICES and ev.target is not None:
                t = cfg.node_at(ev.target)
                if t is not None and not in_layer(cfg, t):
                    F["spawn"].add((nid_num(nid), nid_num(t)))
    # what each node sets: a site's updates, overridden by a direct write (as PhaseFlow.transfer)
    for nid in set(flow.site_at) | set(flow.direct):
        eff: dict[int, str] = {}
        i = flow.site_at.get(nid)
        if i is not None:
            for u in flow.sites[i].updates:
                eff[u.param.group] = tok_sym(i)
        for g in flow.direct.get(nid, ()):
            eff[g] = f"dir@{nid[0]}"
        for g, t in eff.items():
            F["sets"].add((nid_num(nid), g, t))
    for i, locs in flow.relaunch.items():
        src = (int(i[4:]), 0) if isinstance(i, str) else flow.sites[i].node.id
        for loc in locs:
            t = cfg.node_at(loc)
            if t is not None and not in_layer(cfg, t):
                F["relaunch"].add((nid_num(src), nid_num(t)))
    for i, per_group in an.site_relaunch.items():
        for g, rr in per_group.items():
            F["has_relaunch"].add((tok_sym(i), g))
            for a in rr.actions:
                if a.target is not None and cfg.node_at(a.target) is not None:
                    F["relaunch_g"].add((tok_sym(i), g, nid_num(cfg.node_at(a.target))))
    # seeds: exactly where PhaseFlow starts with unknown history
    F["seed"] = {(nid_num(n),) for n in flow.seeds}
    for nid, n in cfg.nodes.items():
        if in_layer(cfg, nid):
            continue
        evs = [e for e in n.events if e.service in SPAWN_SERVICES]
        if evs:
            t = cfg.node_at(evs[0].target) if evs[0].target is not None else None
            F["request"].add((nid_num(nid), nid_num(t) if t is not None else -1))
    return F


def run(an, fact_dir: str | None = None) -> dict[str, set]:
    """Export facts (optionally writing them to fact_dir) and run restart.dl."""
    F = export(an)
    prog = Program(open(RULES).read())
    if fact_dir is not None:
        write_facts(fact_dir, F)
        F = read_facts(fact_dir, prog)       # round-trip through the files
    return prog.run(F)


def crosscheck(an, out: dict[str, set]) -> dict:
    flow, cfg = an.flow, an.cfg
    py = set()
    for nid, st in flow.state.items():
        for g, toks in st.items():
            for t in toks:
                py.add((nid_num(nid), g, tok_sym(t)))
    dl = out["in_force"]
    prot_dl = {n for (n,) in out["protected"]}
    unprot_dl = {n for (n,) in out["unprotected"]}
    prot_py = {nid_num(cfg.node_at(loc)) for loc, c in an.r3_class.items() if c in PROTECTED}
    unprot_py = {nid_num(cfg.node_at(loc)) for loc, c in an.r3_class.items()
                 if c not in PROTECTED and c not in ("unknown", "no-active-group")}
    return {
        "in_force_python": len(py), "in_force_datalog": len(dl),
        "in_force_only_python": len(py - dl), "in_force_only_datalog": len(dl - py),
        "protected_python": len(prot_py), "protected_datalog": len(prot_dl),
        "unprotected_python": len(unprot_py), "unprotected_datalog": len(unprot_dl),
        "r3_agree": prot_py == prot_dl and unprot_py == unprot_dl,
    }
