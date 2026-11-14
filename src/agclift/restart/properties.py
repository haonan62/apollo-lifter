"""Restart properties R4-R9 (see docs/restart_spec.md).

R4  device locks: what STARTSB2 clears (found by emulating it), and whether
    code that takes a cleared lock is redone by an active group's restart point.
R5  single LONGBASE: no two groups depend on the one LONGBASE at once.
R6  time-base range: Waitlist delays stay within 1..16250 cs.
R7  restarts during restarts: inject a second GOJAM at every instruction of
    a restart (and of an abort) and compare the outcome.
R8  re-issued engine command: ENGONFLG is updated before every engine
    on/off write, so SETINFL re-sends the right command after a restart.
R9  no negative phases: every writer stores a non-negative PHASEg and a
    consistent pair.
"""

from __future__ import annotations

from collections import Counter

from .. import words as W
from ..lift.cfg import CFG
from ..lift.decode import decode
from ..lift.effects import node_effects
from ..lift.emu import Emu, EmuError
from ..lift.program import Program, fmt_erasable, fmt_loc, loc_of_fixed_pseudo
from .dataflow import TOP, in_os, reach
from .nested import run_job, sweep
from .relaunch import run_phaschng

DSALMOUT = 0o11
WAITLIST_MAX = 16250


def _finding(rule, code, loc, msg, detail=None, severity="warning"):
    from .rules import Finding
    return Finding(rule, code, loc, msg, detail or {}, severity)


def _const_before(prog: Program, loc: int, ops=("CA", "DCA"), back: int = 4):
    """(op, constant loc) if A was set from a fixed constant just before `loc`.

    Walks back over EXTEND/INHINT/RELINT only; the first other instruction must
    be one of `ops` reading fixed memory, otherwise the value is unknown.
    """
    for d in range(1, back + 1):
        w = prog.word(loc - d)
        if w is None or w.kind != "basic":
            return None
        i = decode(w.value, w.extend)
        if i.op in ("EXTEND", "INHINT", "RELINT"):
            continue
        if i.op in ops and w.target is not None:
            c = loc_of_fixed_pseudo(w.target)
            if c is not None:
                return i.op, c
        return None
    return None


# --- R9 --------------------------------------------------------------------

def r9(an, findings) -> dict:
    prog, cfg = an.prog, an.cfg
    ok = 0
    for s, r in zip(an.sites, an.runs):
        for w in r.writes:
            if w.name.startswith("PHASE") and W.is_neg(w.value):
                findings.append(_finding("R9", "R9-negative", s.loc, f"{w.name} gets {w.value:05o}", severity="error"))
            elif w.name.startswith("PHASE"):
                ok += 1
    pairs = {}
    for g in range(1, 7):
        pairs[prog.erasable(f"-PHASE{g}")] = g
    checked = unresolved = 0
    for nid in sorted(an.flow.direct):
        n = cfg.nodes[nid]
        if n.kind != "basic" or n.instr.op != "DXCH":
            unresolved += 1
            findings.append(_finding("R9", "R9-unresolved", nid[0],
                                     f"direct phase write ({n.op}) whose value is not a fixed constant",
                                     severity="info"))
            continue
        src = _const_before(prog, nid[0], ("DCA",))
        if src is None:
            unresolved += 1
            findings.append(_finding("R9", "R9-unresolved", nid[0],
                                     "direct DXCH into a phase pair from a computed value", severity="info"))
            continue
        neg, pos = prog.value(src[1]) or 0, prog.value(src[1] + 1) or 0
        checked += 1
        if W.is_neg(pos):
            findings.append(_finding("R9", "R9-negative", nid[0], f"stores PHASE = {pos:05o}", severity="error"))
        if neg != (~pos & W.MASK15):
            findings.append(_finding("R9", "R9-inconsistent", nid[0],
                                     f"stores an inconsistent pair ({neg:05o}, {pos:05o})", severity="error"))
    return {"phaschng_writes_nonnegative": ok, "direct_writers_checked": checked,
            "direct_writers_unresolved": unresolved}


# --- R6 --------------------------------------------------------------------

def r6(an, findings) -> dict:
    prog, cfg = an.prog, an.cfg
    checked = unknown = 0
    for nid, n in sorted(cfg.nodes.items()):
        if in_os(cfg, nid):
            continue
        for ev in n.events:
            if ev.service == "waitlist":
                src = _const_before(prog, nid[0], ("CA",))
                if src is None:
                    unknown += 1
                    continue
                v = W.to_int(prog.value(src[1]) or 0)
            elif ev.service == "fixdelay" and ev.args:
                v = W.to_int(ev.args[0])
            else:
                continue
            checked += 1
            if not 1 <= v <= WAITLIST_MAX:
                findings.append(_finding("R6", "R6-delay", nid[0],
                                         f"{n.callee} delay {v} cs is outside 1..{WAITLIST_MAX}", severity="error"))
    for (g, ph), rr in an.restarts.items():
        for a in rr.actions:
            if a.service == "WAITLIST":
                checked += 1
                v = W.to_int(a.a)
                if not 1 <= v <= WAITLIST_MAX:
                    findings.append(_finding("R6", "R6-delay", None,
                                             f"phase {g}.{ph:o} relaunches its task with delay {v} cs",
                                             severity="error"))
    findings.append(_finding("R6", "R6-not-checked", None,
                             "how long a T-bit phase stays active (TIME1 wraps after 163.84 s) needs timing "
                             "and is not checked", severity="info"))
    return {"delays_checked": checked, "delays_computed_at_run_time": unknown}


# --- R5 --------------------------------------------------------------------

def r5(an, findings) -> dict:
    cfg, sites, flow = an.cfg, an.sites, an.flow

    def uses_longbase(t, g):
        if not isinstance(t, int):
            return False
        u = next((x for x in sites[t].updates if x.param.group == g), None)
        return u is not None and (u.param.l or u.param.kind == "longcall")

    checked = 0
    for i, s in enumerate(sites):
        for u in s.updates:
            if not (u.param.l or u.param.kind == "longcall"):
                continue
            checked += 1
            g = u.param.group
            for h in range(1, 7):
                if h == g:
                    continue
                others = [t for t in flow.at(s.node.id, h) if uses_longbase(t, h)]
                for t in others:
                    findings.append(_finding(
                        "R5", "R5-two-longbase", s.loc,
                        f"group {g} sets LONGBASE here while group {h} may still depend on it "
                        f"(set at {an.prog.where(sites[t].loc)})", {"other": an.prog.where(sites[t].loc)}))
    return {"longbase_sites_checked": checked}


# --- R4 --------------------------------------------------------------------

LOCK_NAMES = ("IMUCADR", "OPTCADR", "RADCADR", "ATTCADR", "LGYRO", "DSPLOCK", "MARKSTAT", "EXTVBACT")


def emulate_startsb2(prog: Program) -> tuple[dict[int, int], dict[int, tuple[int, int]], str | None]:
    """Run STARTSB2 with every erasable word and channel preset non-zero.

    Returns (final value of each word it writes, {channel: (before, after)}, error).
    """
    e = Emu(prog)
    for a in range(0o61, 0o4000):
        e.poke(a, 0o12345)
    for c in (0o11, 0o12, 0o13, 0o14):
        e.channels[c] = 0o77777
    start = prog.loc("STARTSB2")
    home = prog.word(start).line.file

    def at_return(em):
        # STARTSB2 ends with TC Q; it overwrites Q on the way, so stop there
        loc = em.current_loc()
        w = prog.word(loc) if loc is not None else None
        return (w is not None and w.kind == "basic" and w.line.file == home
                and decode(w.value, w.extend).op == "RETURN")
    e.start_at(start)
    err = None
    try:
        e.run(20000, until=at_return)
    except EmuError as ex:
        err = str(ex)
    final = {}
    for w in e.writes:
        final[w.addr] = w.new
    chans = {c: (0o77777, e.channels[c]) for c in (0o11, 0o12, 0o13, 0o14)}
    return final, chans, err


def r4(an, findings) -> dict:
    prog, cfg, flow = an.prog, an.cfg, an.flow
    final, chans, err = emulate_startsb2(prog)
    if err:
        findings.append(_finding("R4", "R4-emu", None, f"STARTSB2 emulation stopped: {err}", severity="info"))
    cleared = {a for a, v in final.items() if v == 0 and a >= 0o61}
    locks = {prog.erasable_symbols[n]: n for n in LOCK_NAMES if n in prog.erasable_symbols}
    lock_cleared = {a: n for a, n in locks.items() if a in cleared}
    ch14 = chans[0o14][1]
    findings.append(_finding(
        "R4", "R4-gyro", None,
        f"STARTSB2 clears {', '.join(sorted(lock_cleared.values()))} but keeps channel 14 bits "
        f"{ch14:05o} (bit 6 = gyro enable): after a restart LGYRO says the gyros are free while "
        f"gyro enable is still on", {"ch14_after": ch14}, "info"))

    # who takes each cleared lock, and is that redone after a restart?
    acquire: dict[int, list] = {a: [] for a in lock_cleared}
    for nid, n in cfg.nodes.items():
        if in_os(cfg, nid) or prog.word(nid[0]).line.file == "FRESH_START_AND_RESTART.agc":
            continue
        e = node_effects(prog, n)
        for a in e.writes & set(lock_cleared):
            acquire[a].append(nid)
    reach_cache = {}

    def reaches_any(loc, targets):
        if loc not in reach_cache:
            nid = cfg.node_at(loc)
            reach_cache[loc] = reach(cfg, nid, limit=60000) if nid is not None else set()
        return any(t in reach_cache[loc] for t in targets)

    summary = {}
    for a, nodes in acquire.items():
        redone = dropped = unknown = 0
        for nid in nodes:
            targets = []
            active = False
            for g in range(1, 7):
                for t in flow.at(nid, g):
                    if isinstance(t, int):
                        rr = an.site_relaunch.get(t, {}).get(g)
                        if rr:
                            active = True
                            targets += [x.target for x in rr.actions if x.target is not None]
            if not active:
                unknown += 1
            elif any(reaches_any(t, nodes) for t in targets):
                redone += 1
            else:
                dropped += 1
                findings.append(_finding(
                    "R4", "R4-dropped", nid[0],
                    f"{lock_cleared[a]} is written here; a restart clears it and no active group's "
                    f"restart point writes it again", {"lock": lock_cleared[a]}, "info"))
        summary[lock_cleared[a]] = {"writers": len(nodes), "redone": redone, "dropped": dropped,
                                    "no_active_group": unknown}
    return {"cleared_by_startsb2": sorted(prog.erasable_names.get(a, fmt_erasable(a)) for a in cleared),
            "locks": summary, "channels_after": {f"{c:o}": f"{v[1]:05o}" for c, v in chans.items()}}


# --- R8 --------------------------------------------------------------------

def r8(an, findings) -> dict:
    prog, cfg = an.prog, an.cfg
    fw5 = prog.erasable_symbols.get("FLAGWRD5")
    counts = Counter()
    for nid, n in sorted(cfg.nodes.items()):
        if n.kind != "basic" or n.instr.op not in ("WRITE", "WOR") or n.instr.k != DSALMOUT:
            continue
        w = prog.word(nid[0])
        if w.line.file == "FRESH_START_AND_RESTART.agc":
            continue        # SETINFL / DOFSTART are the restart's own engine commands
        # what does this write command? look back for the BIT13 / BIT14 constant
        # the value written is the nearest constant loaded into or added to A
        # (skipping EXTEND and the RAND that keeps the other channel bits)
        sense = None
        for d in range(1, 7):
            pw = prog.word(nid[0] - d)
            if pw is None or pw.kind != "basic":
                break
            pi = decode(pw.value, pw.extend)
            if pi.op in ("EXTEND", "RAND"):
                continue
            if pi.op not in ("CA", "AD") or pw.target is None:
                break
            c = loc_of_fixed_pseudo(pw.target)
            v = prog.value(c) if c is not None else None
            if v is not None and v & 0o10000 and not v & 0o20000:
                sense = "on"
            elif v is not None and v & 0o20000 and not v & 0o10000:
                sense = "off"
            break
        if sense is None:
            continue
        counts[sense] += 1
        flag = None
        for d in range(1, 16):
            pw = prog.word(nid[0] - d)
            if pw is None or pw.kind != "basic":
                break
            pi = decode(pw.value, pw.extend)
            if pi.op in ("TC", "TCF", "RETURN") and pw.operand not in ("UPFLAG", "DOWNFLAG"):
                break
            if fw5 is not None and pw.target == fw5 and pi.op in ("ADS", "TS"):
                flag = "on" if pi.op == "ADS" else "off"
                break
        if flag is None:
            counts["no_flag"] += 1
            findings.append(_finding("R8", "R8-no-flag", nid[0],
                                     f"engine {sense} command with no ENGONFLG update just before it; "
                                     f"a restart here re-sends the command ENGONFLG last recorded"))
        elif flag != sense:
            counts["mismatch"] += 1
            findings.append(_finding("R8", "R8-mismatch", nid[0],
                                     f"engine {sense} command after setting ENGONFLG {flag}", severity="error"))
        else:
            counts["flag_first"] += 1
    return dict(counts)


# --- R7 --------------------------------------------------------------------

def r7(an, findings) -> dict:
    prog, cfg, sites = an.prog, an.cfg, an.sites
    # a realistic phase table: one group-4 job and one group-2 job active
    pick = []
    for g in (4, 2):
        s = next((x for x in sites if x.updates[-1].param.group == g and x.updates[-1].param.type == "C"
                  and x.updates[-1].param.kind == "job"), None)
        if s is not None:
            pick.append(s)
    state = {}
    for s in pick:
        state.update(run_phaschng(prog, s).state)
    out = {"phase_state_from": [prog.where(s.loc) for s in pick]}

    hw = sweep(prog, "hardware restart", state, 2 * 1024)
    same = sum(n for o, n in hw.outcomes.items() if o == hw.reference)
    out["hardware"] = {"reference": hw.reference.short(prog), "injection_points": hw.steps - 1,
                       "same_outcome": same}
    if same != hw.steps - 1:
        for o, n in hw.outcomes.items():
            if o != hw.reference:
                k, l = hw.examples[o]
                findings.append(_finding("R7", "R7-hardware", l if l is not None and l >= 0 else None,
                                         f"a second restart here ends with {o.short(prog)} instead of "
                                         f"{hw.reference.short(prog)} ({n} injection points)", severity="error"))

    # an abort through POODOO, with the same phase table
    po = ab = None
    if "GOPOODOO" in prog.fixed_symbols:
        # the first POODOO call site whose uninterrupted abort runs to completion
        for cand in sorted((n for n in cfg.nodes.values() if n.callee == "POODOO" and not in_os(cfg, n.id)),
                           key=lambda n: n.id):
            trial = sweep(prog, "abort", state, cand.loc, stride=10 ** 9)
            if trial.reference.error is None:
                po = cand
                ab = sweep(prog, "abort", state, cand.loc)
                break
    if ab is None:
        out["abort"] = None
    if po is not None and ab is not None:
        gp = prog.loc("GOPOODOO")
        classes = Counter()
        for o, n in ab.outcomes.items():
            if o == ab.reference:
                classes["same"] += n
            elif any(t == gp for _, t in o.relaunched):
                end = run_job(prog, ab.states[o], gp)
                classes[f"abort resumes via GOPOODOO, which ends at {end}"] += n
            else:
                classes["abort lost"] += n
                pts = [l for l in ab.points[o] if l is not None and l >= 0]
                first, last = (pts[0], pts[-1]) if pts else (None, None)
                findings.append(_finding(
                    "R7", "R7-abort-lost", po.loc,
                    f"a restart during the first {n} instructions of POODOO (from {prog.where(first) if first else '?'} "
                    f"to {prog.where(last) if last else '?'}) relaunches the aborting program "
                    f"({o.short(prog)}) instead of finishing the abort",
                    {"points": n}, "warning"))
        out["abort"] = {"from": prog.where(po.loc), "reference": ab.reference.short(prog),
                        "injection_points": ab.steps - 1, "outcomes": dict(classes)}
    return out


def check_all(an) -> dict:
    findings = an.findings
    return {
        "r4": r4(an, findings),
        "r5": r5(an, findings),
        "r6": r6(an, findings),
        "r7": r7(an, findings),
        "r8": r8(an, findings),
        "r9": r9(an, findings),
    }
