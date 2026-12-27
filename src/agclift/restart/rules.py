"""Restart-safety checks R0-R3 (see docs/restart_spec.md).

R0  commit discipline: phase updates whose `-PHASE` write does not change the
    pair, so a restart inside the update is not caught by alarm 1107.
R1  valid targets: every restart-table entry decodes to the code its source
    names, and every reachable table phase relaunches sensible code.
R2  safe re-execution (candidates): erasable words written after a phase point
    that the relaunched code reads before writing (must-write analysis with
    callee summaries; flag words reported apart).
R3  lost or duplicated work: Waitlist/Executive requests that no active group
    would redo after a restart, or that two groups in force together (pairwise
    joint flow, phase guards) would both redo.
"""

from __future__ import annotations

import re
from collections import Counter, deque
from dataclasses import dataclass, field

from .. import words as W
from ..lift.cfg import CFG, NodeId
from ..interp.modes import Modes
from ..lift.effects import node_effects
from ..lift.program import Program, fmt_erasable, fmt_loc, loc_of_fixed_pseudo
from .dataflow import SPAWN_SERVICES, TOP, PhaseFlow, in_layer, in_os, in_ui, reach, reach_spawn, thread_succ
from .joint import PairFlow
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


def _direct_phase(prog: Program, cfg: CFG, nid: NodeId, g: int) -> int | None:
    """PHASEg stored by a direct `DXCH -PHASEg`: L is the phase (the pair is
    -PHASE, PHASE). Recognises `CA/CAF K; TS L; ...` and `EXTEND; DCA K` with K
    a fixed constant, walking back over instructions that leave L alone."""
    n = cfg.nodes[nid]
    if n.kind != "basic" or n.op != "DXCH" or n.indexed:
        return None
    if n.instr.k != prog.erasable_symbols.get(f"-PHASE{g}"):
        return None
    from ..lift.decode import decode
    for d in range(1, 8):
        w = prog.word(nid[0] - d)
        if w is None or w.kind != "basic":
            return None
        i = decode(w.value, w.extend)
        if i.op == "DCA":
            c = loc_of_fixed_pseudo(w.target) if w.target is not None else None
            v = prog.value(c + 1) if c is not None else None
            return v & W.MASK15 if v is not None else None
        if i.op == "TS" and i.k == 1:            # TS L: A before it
            for d2 in range(d + 1, d + 4):
                w2 = prog.word(nid[0] - d2)
                if w2 is None or w2.kind != "basic":
                    return None
                i2 = decode(w2.value, w2.extend)
                if i2.op in ("EXTEND", "INHINT", "RELINT"):
                    continue
                if i2.op == "CA" and w2.target is not None:
                    c = loc_of_fixed_pseudo(w2.target)
                    v = prog.value(c) if c is not None else None
                    return v & W.MASK15 if v is not None else None
                return None
            return None
        if i.op in ("LXCH", "DCS", "DXCH", "MP", "DV", "QXCH", "ROR", "RAND", "READ", "WOR", "WAND", "RXOR",
                    "TC", "TCF", "CCS", "BZF", "BZMF") \
                or (i.k == 1 and i.op not in ("CA", "CS", "AD", "SU", "MASK")):
            return None                          # L may change, or control flow joins
        if prog.labels_at.get(nid[0] - d + 1) and d > 1:
            return None                          # a label in between: other paths join
    return None


def _tok_node(cfg: CFG, sites: list[Site], tok) -> NodeId:
    """The node that sets a phase token: a site's call, or a direct writer."""
    if isinstance(tok, str):
        return (int(tok[4:]), 0)
    return sites[tok].node.id


def _tok_where(prog: Program, sites: list[Site], tok) -> str:
    return prog.where(int(tok[4:])) if isinstance(tok, str) else prog.where(sites[tok].loc)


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
    Modes(cfg).attach()                  # before any effects are taken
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

    # --- direct writes of a phase pair (DXCH -PHASEg) with constant values:
    # their token "dir@loc" relaunches like a site does
    direct = _direct_writers(prog, cfg)
    dir_phase: dict[str, dict[int, int]] = {}
    for nid, gs in direct.items():
        tok = f"dir@{nid[0]}"
        for g in gs:
            v = _direct_phase(prog, cfg, nid, g)
            if v is None:
                continue
            dir_phase.setdefault(tok, {})[g] = v
            if v == 0 or W.is_neg(v):
                site_relaunch.setdefault(tok, {})
                continue
            key = (g, v, ())
            rr = restarts_cache.get(key)
            if rr is None:
                rr = run_restarts(prog, g, v, {})
                restarts_cache[key] = rr
            if rr.error:
                continue
            site_relaunch.setdefault(tok, {})[g] = rr
            relaunch_locs.setdefault(tok, []).extend(a.target for a in rr.actions if a.target is not None)

    # --- thread contexts, and CCS / TS-skip edges no stored value takes
    from ..conc.threads import Threads
    from ..conc.values import SignRanges
    actions = [a for per in site_relaunch.values() for rr in per.values() for a in rr.actions]
    extra = [(_tok_node(cfg, sites, i), cfg.node_at(loc)) for i in relaunch_locs
             for loc in relaunch_locs[i] if cfg.node_at(loc) is not None]
    signs = SignRanges(cfg, Threads(cfg, actions), extra)
    pruned = signs.prune()
    threads = Threads(cfg, actions)       # again, on the pruned graph

    flow = PhaseFlow(cfg, sites, relaunch_locs, direct)
    pairs = PairFlow(flow)

    table_runs = _r1(prog, cfg, sites, runs, findings)
    r0 = _r0(prog, cfg, sites, runs, flow, findings)
    r3_class: dict[int, str] = {}
    r3 = _r3(prog, cfg, sites, flow, pairs, site_relaunch, findings, r3_class, dir_phase)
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
        "direct_phase_values": {prog.where(int(t[4:])): {g: f"{v:o}" for g, v in d.items()}
                                for t, d in sorted(dir_phase.items())},
        "table_phases_run": len(table_runs),
        "cfg": cfg.stats(),
        "r0": r0,
        "r3": r3,
        "r2": r2,
    }
    facts["pair_flow"] = pairs.stats()
    facts["values"] = {**signs.stats(),
                       "pruned": [f"{prog.where(n[0])} {br} ({prog.erasable_names.get(a, f'{a:04o}')})"
                                  for n, br, a in pruned]}
    an = Analysis(prog, cfg, sites, runs, table_runs, site_relaunch, flow, findings, facts)
    an.pairs = pairs
    an.r3_class = r3_class        # request loc -> R3 category
    an.threads = threads
    an.dir_phase = dir_phase
    an.signs = signs
    if properties:
        from .properties import check_all
        from .interference import check as check_interference
        facts.update(check_all(an))
        facts.update(check_interference(an, threads))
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

# Requests whose loss after a restart is by design rather than a program defect:
# extended verbs are keyed by the crew (a restart ends them, and the crew keys
# the verb again); the IMU performance tests are ground-test programs.
WINDOW = 40          # nodes searched after a request for the phase change that covers it

ORIGIN_FILES = {
    "EXTENDED_VERBS.agc": "crew",
    "IMU_PERFORMANCE_TESTS_1.agc": "ground-test", "IMU_PERFORMANCE_TESTS_2.agc": "ground-test",
    "IMU_PERFORMANCE_TESTS_3.agc": "ground-test", "IMU_PERFORMANCE_TESTS_4.agc": "ground-test",
}
ORIGIN_TEXT = {
    "crew": "the request belongs to a crew-keyed extended verb, which a restart ends by design",
    "ground-test": "the request belongs to a ground-test program (IMU performance tests)",
}


def _display_words(prog: Program, cfg: CFG) -> set[int]:
    """Erasable words the display layer writes (DSPTAB, NOUN/VERB registers ...)."""
    out = set()
    for nid, n in cfg.nodes.items():
        if in_ui(cfg, nid):
            out |= node_effects(prog, n).writes
    for nm in ("DISPDEX",):
        if nm in prog.erasable_symbols:
            out.add(prog.erasable_symbols[nm])
    # shared with the lamp and display code, but they hold the IMU's state
    return out - {prog.erasable_symbols.get(nm) for nm in ("IMODES30", "IMODES33")}


def _r3(prog, cfg, sites, flow, pairs, site_relaunch, findings, classes: dict, dir_phase=None) -> dict:
    dir_phase = dir_phase or {}
    reach_cache: dict[int, set[NodeId]] = {}

    def reach_of(loc):
        if loc not in reach_cache:
            nid = cfg.node_at(loc)
            reach_cache[loc] = reach(cfg, nid, limit=60000) if nid is not None else set()
        return reach_cache[loc]

    spawn_cache: dict[int, set[NodeId]] = {}

    def eventually(loc):
        if loc not in spawn_cache:
            nid = cfg.node_at(loc)
            spawn_cache[loc] = reach_spawn(cfg, nid) if nid is not None else set()
        return spawn_cache[loc]

    excluded = _excluded(prog)
    display = _display_words(prog, cfg)
    kind_cache: dict[int, tuple[str, list[str]]] = {}

    def request_kind(target: int | None) -> tuple[str, list[str]]:
        """'display' if the requested job/task only writes display or scratch
        words, no output channel, and schedules nothing else; otherwise 'state' and what it writes."""
        if target is None or cfg.node_at(target) is None:
            return "unknown", []
        if target not in kind_cache:
            w: set[int] = set()
            ch: set[int] = set()
            spawns = False
            for u in reach(cfg, cfg.node_at(target), stop=lambda x: x in flow.site_at, limit=4000):
                eff = node_effects(prog, cfg.nodes[u])
                w |= eff.writes | eff.maybe_writes
                ch |= eff.channels_written - {0o10, 0o11}     # DSKY and lamps
                spawns |= any(e.service in SPAWN_SERVICES for e in cfg.nodes[u].events)
            state = sorted(prog.erasable_names.get(a, fmt_erasable(a)) for a in w - excluded - display) \
                + [f"channel {c:o}" for c in sorted(ch) if c > 0o4]
            kind_cache[target] = ("state" if state or spawns else "display", state)
        return kind_cache[target]

    def origin(nid) -> str | None:
        f = prog.word(nid[0]).line.file
        return ORIGIN_FILES.get(f)

    def covered_after(nid, target) -> tuple[int, int] | None:
        """If the request is followed, on every path of at most WINDOW nodes, by
        a phase change whose restart relaunches the requested code itself:
        (instructions in the gap, site index). Paths may only run through
        straight-line code and calls to modelled routines."""
        best = None
        frontier = [(nid, 0)]
        seen = {nid}
        while frontier:
            u, d = frontier.pop()
            if u != nid and u in flow.site_at:
                i = flow.site_at[u]
                hit = any(a.target == target for rr in site_relaunch.get(i, {}).values()
                          for a in rr.actions)
                if not hit:
                    return None
                best = (max(d, best[0]) if best else d, i)
                continue
            succ = [e.dst for e in thread_succ(cfg, u) if e.kind in ("fall", "ret", "skip", "branch")]
            if not succ or d >= WINDOW:
                return None
            for v in succ:
                if v not in seen:
                    seen.add(v)
                    frontier.append((v, d + 1))
        return best

    # Phase guards: `CCS PHASEg` takes +1 if group g's stored phase is positive,
    # +2 if it is +0. Code such as LOTHRUST ("COMFAIL JOB ACTIVE?") uses them to
    # avoid requesting work a group already protects.
    phase_addr = {prog.erasable_symbols[f"PHASE{g}"]: g for g in range(1, 7)
                  if f"PHASE{g}" in prog.erasable_symbols}
    guard: dict[NodeId, int] = {}
    for gid, gn in cfg.nodes.items():
        if gn.kind == "basic" and gn.op == "CCS" and gn.instr is not None and gn.instr.k in phase_addr:
            guard[gid] = phase_addr[gn.instr.k]

    def stored(tok, g):
        if isinstance(tok, str):
            return dir_phase.get(tok, {}).get(g)
        for u in sites[tok].updates:
            if u.param.group == g:
                return u.param.stored
        return None

    def reach_in_context(start: NodeId, goal: NodeId, ctx: dict[int, object], limit=60000) -> bool:
        """Does start reach goal when the groups in ctx hold those tokens, pruning
        phase guards that disagree and following phase changes on the way?"""
        key0 = tuple(sorted(ctx.items(), key=lambda kv: kv[0]))
        seen = {(start, key0)}
        dq = deque([(start, key0)])
        while dq and len(seen) < limit:
            u, key = dq.popleft()
            if u == goal:
                return True
            c = dict(key)
            i = flow.site_at.get(u)
            if i is not None:
                for up in sites[i].updates:
                    if up.param.group in c:
                        c[up.param.group] = i
            for g in flow.direct.get(u, ()):
                if g in c:
                    c[g] = f"dir@{u[0]}"
            nkey = tuple(sorted(c.items(), key=lambda kv: kv[0]))
            g = guard.get(u)
            want = None
            if g is not None and g in c:
                sp = stored(c[g], g)
                if sp is not None:
                    want = "ccs+1" if sp > 0 else "ccs+2"
            for e in thread_succ(cfg, u):
                if want is not None and e.note != want:
                    continue
                st = (e.dst, nkey)
                if st not in seen:
                    seen.add(st)
                    dq.append(st)
        return False

    def leads_back(tok, g, ctx, nid, target) -> bool:
        rr = site_relaunch.get(tok, {}).get(g)
        if rr is None:
            return False
        for a in rr.actions:
            if a.target is None:
                continue
            if a.target == target:
                return True
            t = cfg.node_at(a.target)
            if t is not None and reach_in_context(t, nid, ctx):
                return True
            tn = cfg.node_at(target) if target is not None else None
            if t is not None and tn is not None and reach_in_context(t, tn, ctx):
                return True
        return False

    counts = Counter()
    for nid, n in sorted(cfg.nodes.items()):
        if in_layer(cfg, nid) or nid not in flow.state:
            if any(e.service in SPAWN_SERVICES for e in n.events) and in_ui(cfg, nid):
                counts["display-layer"] += 1          # not classified: inside the display layer
            continue
        evs = [e for e in n.events if e.service in SPAWN_SERVICES]
        if not evs:
            continue
        ev = evs[0]
        protecting: dict[int, set] = {}
        later = False             # re-requested by work a restart point schedules
        unknown = False
        active = False
        for g in range(1, 7):
            for t in flow.at(nid, g):
                if t == TOP:
                    unknown = True
                    continue
                rr = site_relaunch.get(t, {}).get(g)
                if rr is None:
                    continue          # group cleared at that site
                active = True
                targets = [a.target for a in rr.actions if a.target is not None]
                # redone if the restart relaunches the work, reaches this request
                # again, or runs the work's own code (REDO6.7 falls into DYNMDISP)
                tnode = cfg.node_at(ev.target) if ev.target is not None else None
                if ev.target in targets or any(nid in reach_of(x) or (tnode is not None and tnode in reach_of(x))
                                               for x in targets):
                    protecting.setdefault(g, set()).add(t)
                elif any(nid in eventually(x) for x in targets):
                    later = True
        groups = sorted(protecting)
        what = f"{n.callee} {prog.name_at(ev.target) if ev.target is not None else '?'}"
        # duplicates: two groups whose restart points both lead back here, in force together
        dup = []
        for i, g1 in enumerate(groups):
            for g2 in groups[i + 1:]:
                both = [(t1, t2) for t1, t2 in sorted(pairs.together(nid, g1, g2), key=str)
                        if t1 in protecting[g1] and t2 in protecting[g2]
                        and leads_back(t1, g1, {g1: t1, g2: t2}, nid, ev.target)
                        and leads_back(t2, g2, {g1: t1, g2: t2}, nid, ev.target)]
                if both:
                    dup += [(g1, g2, b) for b in both]
        if dup:
            counts["duplicated"] += 1
            classes[n.loc] = "duplicated"
            g1, g2, (t1, t2) = dup[0]
            findings.append(Finding(
                "R3", "R3-duplicate", n.loc,
                f"{what}: groups {g1} and {g2} can be in force together here "
                f"(set at {_tok_where(prog, sites, t1)} and {_tok_where(prog, sites, t2)}), and each one's "
                f"restart point leads back here, so a restart may request this twice",
                {"groups": sorted({g for d in dup for g in d[:2]}),
                 "example": [_tok_where(prog, sites, t1), _tok_where(prog, sites, t2)],
                 "pairs": len(dup), "tokens": [{a: x, b: y} for a, b, (x, y) in dup]}))
        elif len(groups) >= 2:
            counts["protected-separately"] += 1
            classes[n.loc] = "protected-separately"   # several groups protect it, never together
        elif groups:
            counts["protected"] += 1
            classes[n.loc] = "protected"
        elif later:
            counts["protected-later"] += 1
            classes[n.loc] = "protected-later"   # a restart point schedules work that re-requests it
        elif active and (win := covered_after(nid, ev.target)) is not None:
            gap, i = win
            counts["window"] += 1
            classes[n.loc] = "window"
            findings.append(Finding(
                "R3", "R3-window", n.loc,
                f"{what}: protected only once the phase change at {prog.where(sites[i].loc)} commits "
                f"({gap - 1} instruction(s) in between, plus the phase change's own entry); a restart "
                f"before that relaunches the old phase and loses the request",
                {"gap": gap - 1, "site": prog.where(sites[i].loc)}, "info"))
        elif active:
            kind, state = request_kind(ev.target)
            org = origin(nid)
            if org is not None and kind != "display":
                kind = org
            counts[f"unprotected-{kind}"] += 1
            classes[n.loc] = f"unprotected-{kind}"
            if kind in ORIGIN_TEXT:
                findings.append(Finding(
                    "R3", f"R3-unprotected-{kind}", n.loc,
                    f"{what}: no active group's restart point leads back here; {ORIGIN_TEXT[kind]}",
                    {"writes": state}, "info"))
            elif kind == "display":
                findings.append(Finding(
                    "R3", "R3-unprotected-display", n.loc,
                    f"{what}: no active group's restart point leads back here, but the request "
                    f"only updates the display; a restart after it loses that display update", {}, "info"))
            else:
                findings.append(Finding(
                    "R3", "R3-unprotected", n.loc,
                    f"{what}: no active group's restart point leads back here; a restart after it "
                    f"loses the request"
                    + (f" (it writes {', '.join(state[:6])}{' ...' if len(state) > 6 else ''})" if state else ""),
                    {"writes": state}))
        elif unknown:
            counts["unknown"] += 1
            classes[n.loc] = "unknown"
        else:
            counts["no-active-group"] += 1
            classes[n.loc] = "no-active-group"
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


def _flag_words(prog: Program) -> set[int]:
    """Words that hold independent flag bits. R2 works on whole words, so a flag
    word set in the window and read on relaunch usually concerns different bits."""
    pat = re.compile(r"^(FLAGWRD\d+|FLGWRD\d+|DAPBOOLS|RCSFLAGS|STATE)$")
    return {a for nm, a in prog.erasable_symbols.items() if pat.match(nm)}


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

    msum_cache: dict[NodeId, set[int] | None] = {}

    def callees(u) -> list[NodeId]:
        return [e.dst for e in cfg.nodes[u].succ if e.kind == "call" and e.dst is not None
                and e.dst in cfg.nodes]

    def solve_must(nodes: list[NodeId], start: NodeId, edges) -> dict[NodeId, set[int]]:
        """Words written on every path from start to each node. On a return edge
        the callee's must-write summary is added (context-sensitive: a callee's
        writes count for the caller that called it, not for every caller)."""
        inset = set(nodes)
        preds: dict[NodeId, list[tuple[NodeId, str]]] = {n: [] for n in nodes}
        for u in nodes:
            for e in edges(u):
                if e.dst in inset:
                    preds[e.dst].append((u, e.kind))
        out_ret: dict[NodeId, set[int]] = {}
        for u in nodes:
            extra = set()
            for c in callees(u):
                extra |= must_summary(c)
            out_ret[u] = extra
        allw = set()
        for u in nodes:
            allw |= eff(u).writes | out_ret[u]
        must = {n: set(allw) for n in nodes}
        must[start] = set()
        changed = True
        while changed:
            changed = False
            for u in nodes:
                if u == start:
                    continue
                m = None
                for p, kind in preds[u]:
                    out = must[p] | eff(p).writes
                    if kind == "ret":
                        out = out | out_ret[p]
                    m = out if m is None else (m & out)
                m = m or set()
                if m != must[u]:
                    must[u] = m
                    changed = True
        return must

    def must_summary(entry: NodeId) -> set[int]:
        """Words a routine writes on every path from its entry to a RETURN."""
        if entry in msum_cache:
            return msum_cache[entry] or set()
        msum_cache[entry] = None          # recursion: assume nothing
        nodes = list(reach(cfg, entry, limit=1500))
        if len(nodes) >= 1500:
            msum_cache[entry] = set()
            return set()
        must = solve_must(nodes, entry, lambda u: thread_succ(cfg, u))
        exits = [u for u in nodes if any(e.kind == "return" for e in cfg.nodes[u].succ)]
        res: set[int] | None = None
        for x in exits:
            w = must[x] | eff(x).writes
            res = w if res is None else (res & w)
        msum_cache[entry] = res or set()
        return msum_cache[entry]

    def exposed_reads(start: NodeId, group: int) -> set[int]:
        nodes = _region(cfg, start, group, groups_at)

        def edges(u):
            if u != start and group in groups_at.get(u, ()):
                return ()
            return thread_succ(cfg, u)
        must = solve_must(nodes, start, edges)
        exp = set()
        for u in nodes:
            exp |= (eff(u).reads - must[u])
        return exp

    def window_writes(start: NodeId, group: int) -> set[int]:
        w = set()
        for u in _region(cfg, start, group, groups_at):
            w |= eff(u).writes | eff(u).maybe_writes
        return w

    flags = _flag_words(prog)
    total = flag_total = 0
    sites_with = flag_only = 0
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
            fl = hz & flags
            data = hz - flags
            flag_total += len(fl)
            if not data:
                if fl:
                    flag_only += 1
                continue
            sites_with += 1
            total += len(data)
            names = sorted(prog.erasable_names.get(a, fmt_erasable(a)) for a in data)
            fnames = sorted(prog.erasable_names.get(a, fmt_erasable(a)) for a in fl)
            findings.append(Finding(
                "R2", "R2-reexec", s.loc,
                f"group {g}: {len(data)} word(s) written after this phase point are read by the "
                f"relaunched code before it writes them: {', '.join(names[:8])}"
                + (" ..." if len(names) > 8 else "")
                + (f" (and {len(fl)} flag word(s), not tracked by bit)" if fl else ""),
                {"group": g, "vars": names, "flag_words": fnames}, "info"))
    return {"sites_with_candidates": sites_with, "candidate_words": total,
            "flag_word_candidates": flag_total, "sites_with_flag_words_only": flag_only}
