"""Restart-safety checks R0-R3 (see docs/restart_spec.md).

R0  commit discipline: phase updates whose `-PHASE` write does not change the
    pair, so a restart inside the update is not caught by alarm 1107.
R1  valid targets: every restart-table entry decodes to the code its source
    names, and every reachable table phase relaunches sensible code.
R2  safe re-execution (first cut): erasable words written after a phase point
    that the relaunched code reads before writing.
R3  lost or duplicated work: Waitlist/Executive requests that no active group
    would redo after a restart, or that two groups would both redo.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field

from .. import words as W
from ..lift.cfg import CFG, NodeId
from ..lift.effects import node_effects
from ..lift.program import Program, fmt_erasable, fmt_loc, loc_of_fixed_pseudo
from .dataflow import SPAWN_SERVICES, TOP, PhaseFlow, in_os, reach, thread_succ
from .phases import Site, find_sites
from .relaunch import PhaschngRun, RestartsRun, run_phaschng, run_restarts, two_cadr_loc


@dataclass
class Finding:
    rule: str
    code: str              # short category, e.g. R0c-torn-name
    loc: int | None
    message: str
    detail: dict = field(default_factory=dict)
    severity: str = "warning"


@dataclass
class Analysis:
    prog: Program
    cfg: CFG
    sites: list[Site]
    runs: list[PhaschngRun]
    restarts: dict[tuple[int, int], RestartsRun]
    site_relaunch: dict[int, dict[int, RestartsRun]]
    flow: PhaseFlow
    findings: list[Finding]
    facts: dict


# ---------------------------------------------------------------------------

def _direct_writers(prog: Program, cfg: CFG) -> dict[NodeId, set[int]]:
    pairs = {}
    for g in range(1, 7):
        for nm in (f"PHASE{g}", f"-PHASE{g}"):
            a = prog.erasable_symbols.get(nm)
            if a is not None:
                pairs[a] = g
    out: dict[NodeId, set[int]] = {}
    for nid, n in cfg.nodes.items():
        if in_os(cfg, nid):
            continue
        e = node_effects(prog, n)
        gs = {pairs[a] for a in e.writes if a in pairs}
        if gs:
            out[nid] = gs
    return out


def _excluded(prog: Program) -> set[int]:
    """Erasable words not treated as persistent state by R2."""
    ex = set(range(0, 0o61))
    S = prog.erasable_symbols
    for base, n in (("MPAC", 7), ("MODE", 1), ("LOC", 1), ("BANKSET", 1), ("PUSHLOC", 1),
                    ("PRIORITY", 1), ("RUPTREG1", 4), ("ITEMP1", 6), ("BUF", 3), ("BUF2", 2),
                    ("MPTEMP", 1), ("NEWLOC", 2), ("NEWPRIO", 1), ("GOLOC", 3), ("TEMPPHS", 1)):
        if base in S:
            ex.update(range(S[base], S[base] + n))
    for g in range(1, 7):
        for nm in (f"PHASE{g}", f"-PHASE{g}", f"PHSNAME{g}", f"PHSBB{g}", f"PHSPRDT{g}", f"TBASE{g}"):
            if nm in S:
                ex.add(S[nm])
    for nm, n in (("LONGBASE", 2), ("REDOCTR", 1)):
        if nm in S:
            ex.update(range(S[nm], S[nm] + n))
    for v in range(1, 6):
        a = S.get(f"VAC{v}")
        if a is not None:
            ex.update(range(a, a + 0o53))
    return ex


def analyze(prog: Program, cfg: CFG | None = None, properties: bool = True) -> Analysis:
    cfg = cfg or CFG(prog)
    sites = find_sites(cfg)
    findings: list[Finding] = []

    # --- emulate every phase change, check the spec's stored-phase formula and write order
    runs = [run_phaschng(prog, s) for s in sites]
    order_ok = 0
    formula_ok = 0
    for s, r in zip(sites, runs):
        if r.error:
            findings.append(Finding("R0", "emu-error", s.loc, f"PHASCHNG emulation failed: {r.error}",
                                    severity="info"))
            continue
        for u in s.updates:
            g = u.param.group
            stored = [w.value for w in r.writes if w.name == f"PHASE{g}"]
            comp = [w.value for w in r.writes if w.name == f"-PHASE{g}"]
            if stored and stored[-1] == u.param.stored:
                formula_ok += 1
            seq = [w.name for w in r.writes if w.name.endswith(str(g)) or w.name.startswith("LONGBASE")]
            if seq and seq[0] == f"PHASE{g}" and seq[-1] == f"-PHASE{g}" and comp and \
                    comp[-1] == (~stored[-1] & W.MASK15):
                order_ok += 1
            elif seq and seq[:2] == [f"PHASE{g}", f"-PHASE{g}"] and f"TBASE{g}" in seq[2:]:
                # 2PHSCHNG commits its first group with one DXCH, then sets TBASE
                findings.append(Finding(
                    "R0", "R0b-tbase-after-commit", s.loc,
                    f"group {g}: the phase pair is committed before TBASE{g} is set; a restart in "
                    f"between relaunches phase {g}.{u.param.phase:o} timed from the old TBASE{g}, "
                    f"and alarm 1107 cannot see it", {"order": seq, "group": g}))
            else:
                findings.append(Finding("R0", "order", s.loc,
                                        f"group {g}: write order {seq} does not end with -PHASE{g}",
                                        {"order": seq}, "error"))

    # --- what a restart right after each site relaunches
    site_relaunch: dict[int, dict[int, RestartsRun]] = {}
    relaunch_locs: dict[int, list[int]] = {}
    restarts_cache: dict[tuple, RestartsRun] = {}
    for i, (s, r) in enumerate(zip(sites, runs)):
        site_relaunch[i] = {}
        locs: list[int] = []
        for u in s.updates:
            if u.param.stored == 0:
                continue
            key = (u.param.group, u.param.stored, tuple(sorted(r.state.items())))
            rr = restarts_cache.get(key)
            if rr is None:
                rr = run_restarts(prog, u.param.group, u.param.stored, r.state)
                restarts_cache[key] = rr
            site_relaunch[i][u.param.group] = rr
            locs.extend(a.target for a in rr.actions if a.target is not None)
        relaunch_locs[i] = locs

    direct = _direct_writers(prog, cfg)
    flow = PhaseFlow(cfg, sites, relaunch_locs, direct)

    table_runs = _r1(prog, cfg, sites, runs, findings)
    r0 = _r0(prog, cfg, sites, runs, flow, findings)
    r3 = _r3(prog, cfg, sites, flow, site_relaunch, findings)
    r2 = _r2(prog, cfg, sites, flow, site_relaunch, findings)

    ups = [u for s in sites for u in s.updates]
    facts = {
        "program": prog.name,
        "phase_change_sites": len(sites),
        "updates": len(ups),
        "by_type": dict(Counter(u.param.type for u in ups)),
        "type_c_kinds": dict(Counter(u.param.kind for u in ups if u.param.type == "C")),
        "by_group": dict(sorted(Counter(u.param.group for u in ups).items())),
        "t_bit_updates": sum(u.param.t for u in ups),
        "longbase_updates": [prog.where(s.loc) for s in sites for u in s.updates if u.param.l],
        "stored_formula_confirmed": formula_ok,
        "write_order_confirmed": order_ok,
        "direct_phase_writers": [prog.where(n[0]) for n in sorted(direct)],
        "table_phases_run": len(table_runs),
        "cfg": cfg.stats(),
        "r0": r0,
        "r3": r3,
        "r2": r2,
    }
    an = Analysis(prog, cfg, sites, runs, table_runs, site_relaunch, flow, findings, facts)
    if properties:
        from .properties import check_all
        facts.update(check_all(an))
    return an


# ---------------------------------------------------------------------------
# R1

def _terminals(prog: Program, cfg: CFG, loc: int) -> set[str]:
    nid = cfg.node_at(loc)
    if nid is None:
        return {"not-code"}
    out = set()
    for u in reach(cfg, nid, limit=30000):
        for ev in cfg.nodes[u].events:
            if ev.service in ("endjob", "endtask", "jobsleep", "abort", "p00"):
                out.add(ev.service)
    return out


def _r1(prog, cfg, sites, runs, findings) -> dict[tuple[int, int], RestartsRun]:
    # (1) every restart-table 2CADR decodes to the code its source line names
    checked = 0
    for loc in sorted(prog.words):
        w = prog.words[loc]
        if w.line is None or w.line.file != "RESTART_TABLES.agc" or w.index_in_line != 0:
            continue
        if w.operator not in ("2CADR", "-2CADR"):
            continue
        g, b = w.value, prog.value(loc + 1)
        if w.operator == "-2CADR":
            g, b = ~g & W.MASK15, ~b & W.MASK15
        got = two_cadr_loc(g, b)
        want = loc_of_fixed_pseudo(w.target) if w.target is not None else None
        checked += 1
        if got != want:
            findings.append(Finding("R1", "R1-bbcon", loc,
                                    f"table entry {w.operand}: GENADR/BBCON decode to "
                                    f"{fmt_loc(got) if got is not None else '?'} but the source names "
                                    f"{fmt_loc(want) if want is not None else '?'}", severity="error"))
    findings.append(Finding("R1", "R1-table-checked", None,
                            f"{checked} restart-table 2CADR entries decode to the code their source names",
                            {"checked": checked}, "info"))

    # (2) every table phase some site can set relaunches labelled code of the right kind
    table_runs: dict[tuple[int, int], RestartsRun] = {}
    for s, r in zip(sites, runs):
        for u in s.updates:
            if u.param.type not in ("A", "B") or u.param.stored == 0:
                continue
            key = (u.param.group, u.param.phase)
            if key in table_runs:
                continue
            rr = run_restarts(prog, u.param.group, u.param.stored, r.state)
            table_runs[key] = rr
            label = f"{key[0]}.{key[1]:o}"
            if rr.error:
                findings.append(Finding("R1", "R1-emu", s.loc, f"phase {label}: RESTARTS emulation failed: {rr.error}",
                                        severity="info"))
                continue
            if not rr.actions and key[1] != 1:
                findings.append(Finding("R1", "R1-empty", s.loc, f"phase {label} relaunches nothing",
                                        severity="error"))
            for a in rr.actions:
                if a.target is None or cfg.node_at(a.target) is None:
                    findings.append(Finding("R1", "R1-not-code", s.loc,
                                            f"phase {label}: {a.service} target is not code",
                                            {"genadr": a.genadr, "bbcon": a.bbcon}, "error"))
                    continue
                if a.target not in prog.labels_at:
                    findings.append(Finding("R1", "R1-unlabelled", s.loc,
                                            f"phase {label}: {a.service} target is {prog.name_at(a.target)}, "
                                            f"an offset from a label", severity="info"))
                term = _terminals(prog, cfg, a.target)
                job = a.service in ("FINDVAC", "NOVAC")
                if job and "endtask" in term and not term & {"endjob", "jobsleep"}:
                    findings.append(Finding("R1", "R1-kind", s.loc,
                                            f"phase {label}: job {prog.name_at(a.target)} only ends with TASKOVER",
                                            severity="error"))
                if not job and "endjob" in term and "endtask" not in term:
                    findings.append(Finding("R1", "R1-kind", s.loc,
                                            f"phase {label}: task {prog.name_at(a.target)} only ends with ENDOFJOB",
                                            severity="error"))
            if key == (1, 2):
                findings.append(Finding("R1", "R1-1.2SPOT", s.loc, "phase 1.2 (the dummy 1.2SPOT entry) is set here",
                                        severity="error"))
    return table_runs


# ---------------------------------------------------------------------------
# R0

def _var(run: PhaschngRun, name: str) -> int | None:
    vals = [w.value for w in run.writes if w.name == name]
    return vals[-1] if vals else None


def _r0(prog, cfg, sites, runs, flow, findings) -> dict:
    torn: dict[tuple[int, int], list[Finding]] = {}
    benign_tears: set[tuple[int, int]] = set()
    silent = 0
    for i, (s, r) in enumerate(zip(sites, runs)):
        for u in s.updates:
            g = u.param.group
            if u.param.type not in ("B", "C"):
                continue
            pre = flow.at(s.node.id, g)
            new_name = (_var(r, f"PHSNAME{g}"), _var(r, f"PHSBB{g}"))
            for t in sorted(pre, key=str):
                if t == TOP or isinstance(t, str):
                    continue
                if t == i:
                    pass
                sj, rj = sites[t], runs[t]
                uj = next(x for x in sj.updates if x.param.group == g)
                if uj.param.stored != u.param.stored:
                    continue        # -PHASE changes: a tear is caught by alarm 1107
                silent += 1
                old_name = (_var(rj, f"PHSNAME{g}"), _var(rj, f"PHSBB{g}"))
                ctx = {"group": g, "previous": prog.where(sj.loc), "kind": u.param.kind}
                # (c) DXCH writes PHSBB first: a restart inside it pairs the old
                #     PHSNAME with the new PHSBB.
                if None not in new_name and None not in old_name and new_name != old_name:
                    hybrid = two_cadr_loc(old_name[0], new_name[1])
                    newt = two_cadr_loc(*new_name)
                    oldt = two_cadr_loc(*old_name)
                    # With the same bank the torn pair is just the old restart point,
                    # which is the right pre-update behaviour.
                    if hybrid in (oldt, newt):
                        benign_tears.add((i, g))
                        continue
                    hyb_desc = prog.name_at(hybrid) if hybrid is not None else "?"
                    is_code = hybrid is not None and cfg.node_at(hybrid) is not None
                    torn.setdefault((i, g), []).append(Finding(
                        "R0", "R0c-torn-name", s.loc,
                        f"group {g}: a restart inside the PHSNAME{g} DXCH (after {prog.where(sj.loc)}, "
                        f"same stored phase) pairs the old PHSNAME with the new PHSBB and relaunches "
                        f"{hyb_desc}" + ("" if is_code else " (not the start of an instruction)")
                        + f" instead of {prog.name_at(newt) if newt is not None else '?'}",
                        {**ctx, "old": prog.name_at(oldt) if oldt is not None else None,
                         "new": prog.name_at(newt) if newt is not None else None,
                         "hybrid": hyb_desc, "hybrid_is_code": is_code}, "error"))
                # (a) new priority/delay with the old name
                if u.param.d and uj.param.d is not None:
                    newp, oldp = u.prdt, (uj.prdt if uj.param.d else None)
                    if newp is not None and oldp is not None and u.param.kind == "job" \
                            and W.is_neg(newp) != W.is_neg(oldp) and new_name != old_name:
                        findings.append(Finding(
                            "R0", "R0a-class-flip", s.loc,
                            f"group {g}: restart between PHSPRDT and PHSNAME relaunches the old job "
                            f"with {'NOVAC' if W.is_neg(newp) else 'FINDVAC'} instead of "
                            f"{'NOVAC' if W.is_neg(oldp) else 'FINDVAC'}", ctx))
                # (b) TBASE written after PHSNAME
                if u.param.t and u.param.kind in ("task", "longcall") and new_name != old_name:
                    findings.append(Finding(
                        "R0", "R0b-stale-tbase", s.loc,
                        f"group {g}: restart between PHSNAME and TBASE times the new {u.param.kind} "
                        f"from the old time base", ctx))
    for (i, g), fs in torn.items():
        # one finding per site and group, listing the predecessors that allow it
        f = fs[0]
        f.detail["predecessors"] = [x.detail["previous"] for x in fs]
        f.detail["hybrids"] = sorted({x.detail["hybrid"] for x in fs})
        if len(fs) > 1:
            f.message += f" ({len(fs)} possible predecessors)"
        findings.append(f)
    return {"silent_pairs": silent, "benign_same_bank_tears": len(benign_tears),
            "cross_bank_tears": len(torn)}


# ---------------------------------------------------------------------------
# R3

def _r3(prog, cfg, sites, flow, site_relaunch, findings) -> dict:
    reach_cache: dict[int, set[NodeId]] = {}

    def reach_of(loc):
        if loc not in reach_cache:
            nid = cfg.node_at(loc)
            reach_cache[loc] = reach(cfg, nid, limit=60000) if nid is not None else set()
        return reach_cache[loc]

    counts = Counter()
    for nid, n in sorted(cfg.nodes.items()):
        if in_os(cfg, nid) or nid not in flow.state:
            continue
        evs = [e for e in n.events if e.service in SPAWN_SERVICES]
        if not evs:
            continue
        ev = evs[0]
        protecting = []
        unknown = False
        active = False
        for g in range(1, 7):
            for t in flow.at(nid, g):
                if t == TOP:
                    unknown = True
                    continue
                if isinstance(t, str):
                    continue
                rr = site_relaunch.get(t, {}).get(g)
                if rr is None:
                    continue          # group cleared at that site
                active = True
                targets = [a.target for a in rr.actions if a.target is not None]
                if ev.target in targets or any(nid in reach_of(x) for x in targets):
                    protecting.append((g, t))
        groups = sorted({g for g, _ in protecting})
        what = f"{n.callee} {prog.name_at(ev.target) if ev.target is not None else '?'}"
        if len(groups) >= 2:
            counts["duplicated"] += 1
            findings.append(Finding("R3", "R3-maybe-duplicate", n.loc,
                                    f"{what}: groups {groups} may each be active here, and each one's "
                                    f"restart point leads back here (not checked for the same context)",
                                    {"groups": groups}, "info"))
        elif groups:
            counts["protected"] += 1
        elif active:
            counts["unprotected"] += 1
            findings.append(Finding("R3", "R3-unprotected", n.loc,
                                    f"{what}: no active group's restart point leads back here; "
                                    f"a restart after it loses the request", {}))
        elif unknown:
            counts["unknown"] += 1
        else:
            counts["no-active-group"] += 1
    return dict(counts)


# ---------------------------------------------------------------------------
# R2 (first cut)

def _region(cfg, start: NodeId, group: int, flow_sites: dict[NodeId, set[int]], limit=3000) -> list[NodeId]:
    seen = {start}
    order = [start]
    dq = deque([start])
    while dq and len(seen) < limit:
        u = dq.popleft()
        if u != start and group in flow_sites.get(u, ()):
            continue
        for e in thread_succ(cfg, u):
            if e.dst not in seen:
                seen.add(e.dst)
                order.append(e.dst)
                dq.append(e.dst)
    return order


def _r2(prog, cfg, sites, flow, site_relaunch, findings) -> dict:
    excluded = _excluded(prog)
    eff_cache: dict[NodeId, object] = {}

    def eff(nid):
        if nid not in eff_cache:
            eff_cache[nid] = node_effects(prog, cfg.nodes[nid])
        return eff_cache[nid]

    groups_at: dict[NodeId, set[int]] = {}
    for s in sites:
        groups_at.setdefault(s.node.id, set()).update(u.param.group for u in s.updates)
    for nid, gs in flow.direct.items():
        groups_at.setdefault(nid, set()).update(gs)

    def exposed_reads(start: NodeId, group: int) -> set[int]:
        nodes = _region(cfg, start, group, groups_at)
        inset = set(nodes)
        preds: dict[NodeId, list[NodeId]] = {n: [] for n in nodes}
        for u in nodes:
            if u != start and group in groups_at.get(u, ()):
                continue
            for e in thread_succ(cfg, u):
                if e.dst in inset:
                    preds[e.dst].append(u)
        allw = set()
        for u in nodes:
            allw |= eff(u).writes
        must = {n: set(allw) for n in nodes}
        must[start] = set()
        changed = True
        while changed:
            changed = False
            for u in nodes:
                if u == start:
                    continue
                ps = preds[u]
                if not ps:
                    m = set()
                else:
                    m = None
                    for p in ps:
                        out = must[p] | eff(p).writes
                        m = out if m is None else (m & out)
                if m != must[u]:
                    must[u] = m
                    changed = True
        exp = set()
        for u in nodes:
            exp |= (eff(u).reads - must[u])
        return exp

    def window_writes(start: NodeId, group: int) -> set[int]:
        w = set()
        for u in _region(cfg, start, group, groups_at):
            w |= eff(u).writes
        return w

    total = 0
    sites_with = 0
    for i, s in enumerate(sites):
        if s.ret is None or cfg.node_at(s.ret) is None:
            continue
        for g, rr in site_relaunch.get(i, {}).items():
            targets = [a.target for a in rr.actions if a.target is not None and cfg.node_at(a.target)]
            if not targets:
                continue
            ww = window_writes(cfg.node_at(s.ret), g) - excluded
            hz = set()
            for t in targets:
                hz |= (exposed_reads(cfg.node_at(t), g) & ww)
            hz -= excluded
            if hz:
                sites_with += 1
                total += len(hz)
                names = sorted(prog.erasable_names.get(a, fmt_erasable(a)) for a in hz)
                findings.append(Finding(
                    "R2", "R2-reexec", s.loc,
                    f"group {g}: {len(hz)} word(s) written after this phase point are read by the "
                    f"relaunched code before it writes them: {', '.join(names[:8])}"
                    + (" ..." if len(names) > 8 else ""),
                    {"group": g, "vars": names}, "info"))
    return {"sites_with_candidates": sites_with, "candidate_words": total}
