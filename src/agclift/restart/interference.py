"""Concurrency checks: R10 (restart protection across threads) and R11
(lost updates between interrupts and jobs). See docs/restart_spec.md.

Both use the thread model of `conc.threads`: which code runs in job and in
interrupt context, where a job may be interrupted (interrupts enabled, not
right after EXTEND/INDEX), and where it may give up the processor.

R10  A restart clears the Waitlist and the Executive, so work that is
     requested but has not started yet must stay protected until it starts, not
     only at the moment it is requested (which is what R3 checks).

     R10-pending: a Waitlist/LONGCALL/TWIDDLE request that R3 found protected,
     followed in the requester's own thread by a phase change after which no
     group's restart point leads back to the request. If the task has not run
     by then (its delay is longer than the gap, or the requester is not
     interrupted first), a restart in that state loses it.

     R10-handoff: a job sets group g, then schedules a task that changes g
     itself, and keeps working. If the task runs before the job is done, g's
     restart point is the task's, and a restart then does not redo the rest of
     the job.

R11  A job reads a word and writes it back a few instructions later with an
     interrupt possible in between (interrupts enabled), and interrupt-context
     code (a task or an interrupt handler) writes the same word: the
     interrupt's write can be lost (classic flag-word read-modify-write).
     Only plain overwrites (TS, interpretive STORE) lose the interrupt's
     write: single-instruction updates (INCR, ADS, DAS, XCH, interpretive
     SET/CLEAR) keep it and are not reported. (`CS X; MASK BIT; ADS X` is
     still unsafe if the interrupt sets the same bit; that is not reported.)
     Erasable shared by programs that never run together (EQUALS overlays)
     would pair unrelated code, so only interrupt writers that name the word by
     the same symbol as the job are counted.

Like the rest of the analysis, contexts come from sequential flow and calling
context is not kept; whether two pieces of work can be live at the same time
in a real mission (which programs coexist) is not known, so these are
candidates.
"""

from __future__ import annotations

from collections import Counter, deque

from .. import words as W
from ..conc.threads import TASK_SERVICES, Threads
from ..lift.cfg import NodeId
from ..lift.effects import all_effects
from .dataflow import SPAWN_SERVICES, in_layer, reach, thread_succ
from .properties import _const_before
from .rules import _tok_where

R11_WINDOW = 8
LOCAL = ("fall", "branch", "skip", "interp", "exit")


def _finding(rule, code, loc, msg, detail=None, severity="warning"):
    from .rules import Finding
    return Finding(rule, code, loc, msg, detail or {}, severity)


def check(an, threads: Threads) -> dict:
    from .rules import _excluded, _flag_words
    prog, cfg, flow = an.prog, an.cfg, an.flow
    eff = all_effects(cfg)
    excluded = _excluded(prog)
    flags = _flag_words(prog)
    out = {"threads": threads.stats()}
    out["r10"] = _r10(an, threads, eff, excluded)
    out["r11"] = _r11(an, threads, eff, excluded, flags)
    return out


# ---------------------------------------------------------------------------
# R10

def _delay(prog, nid) -> int | None:
    src = _const_before(prog, nid[0], ("CA",))
    if src is None:
        return None
    return W.to_int(prog.value(src[1]) or 0)


def _r10(an, th: Threads, eff, excluded) -> dict:
    prog, cfg, flow, sites = an.prog, an.cfg, an.flow, an.sites
    findings = an.findings
    reach_cache: dict[int, set] = {}

    def reach_of(loc):
        if loc not in reach_cache:
            nid = cfg.node_at(loc)
            reach_cache[loc] = reach(cfg, nid, limit=60000) if nid is not None else set()
        return reach_cache[loc]

    requests_of: dict[int, set[NodeId]] = {}
    for nid, n in cfg.nodes.items():
        for ev in n.events:
            if ev.service in SPAWN_SERVICES and ev.target is not None:
                requests_of.setdefault(ev.target, set()).add(nid)

    def protects(tok, g, req: NodeId, target) -> bool:
        """Does a restart with tok in force for g redo the request for `target`:
        relaunch it, run code that requests it again (here or elsewhere), or run
        its code (a restart entry such as P40ZOOMA that goes on into P40ZOOM)?"""
        rr = an.site_relaunch.get(tok, {}).get(g)
        if rr is None:
            return False
        again = requests_of.get(target, set()) | {req}
        tnode = cfg.node_at(target) if target is not None else None
        for a in rr.actions:
            if a.target is None:
                continue
            r = reach_of(a.target)
            if a.target == target or r & again or (tnode is not None and tnode in r):
                return True           # relaunched, requested again, or its code run
        return False

    def protected(st: dict, req, target) -> bool:
        return any(protects(t, g, req, target) for g, toks in st.items() for t in toks)

    counts = Counter()
    # --- pending requests ------------------------------------------------
    for nid, n in sorted(cfg.nodes.items()):
        if in_layer(cfg, nid) or nid not in flow.state:
            continue
        evs = [e for e in n.events if e.service in TASK_SERVICES]
        if not evs:
            continue
        cls = an.r3_class.get(nid[0], "")
        if cls not in ("protected", "protected-separately", "duplicated"):
            continue
        counts["checked"] += 1
        ev = evs[0]
        # Walk the requester's own thread on from the request. Calls are not
        # entered: calling context is not kept, so their returns would join other
        # programs, and a callee's (weak) phase summary includes its abort paths.
        seen = {nid}
        dq = deque([(nid, 0, False)])
        lost = None
        while dq and len(seen) < 4000 and lost is None:
            u, d, waited = dq.popleft()
            if u != nid:
                st = flow.transfer(u, flow.state.get(u, {}))
                if (u in flow.site_at or u in flow.direct) and not protected(st, nid, ev.target):
                    lost = (u, d, waited, None)
                    break
            w2 = waited or (u != nid and th.preempt_point(u))
            for e in thread_succ(cfg, u):
                if e.kind == "call":
                    continue
                if e.dst not in seen:
                    seen.add(e.dst)
                    dq.append((e.dst, d + 1, w2))
        if lost is None:
            counts["stays-protected"] += 1
            continue
        u, d, waited, via = lost
        delay = _delay(prog, nid)
        counts["dropped"] += 1
        what = f"{n.callee} {prog.name_at(ev.target) if ev.target is not None else '?'}"
        if via is not None:
            c, g, t = via
            how = (f"the call at {prog.where(u[0])}, whose callee {prog.name_at(c[0])} may set group {g} "
                   f"(at {_tok_where(prog, sites, t)}),")
        elif u in flow.site_at:
            how = f"the phase change at {prog.where(u[0])}"
        else:
            how = f"the phase write at {prog.where(u[0])}"
        # a short delay and no wait in between: the task has normally run already
        sev = "warning" if (waited or delay is None or delay > 2 * d) else "info"
        findings.append(_finding(
            "R10", "R10-pending", nid[0],
            f"{what} (delay {delay if delay is not None else '?'} cs): protected when requested, but "
            f"{how} {d} instructions on{' after a job switch point' if waited else ''}, leaves no group "
            f"whose restart point requests it again; a restart after that and before the task runs loses it",
            {"dropped_at": prog.where(u[0]), "gap": d, "delay_cs": delay, "job_switch_between": waited},
            sev))

    # --- handoff: a job's task moves the job's group on ---------------------
    task_sets: dict[int, dict[int, list[int]]] = {}

    def task_groups(loc) -> dict[int, list[int]]:
        """Groups a task changes, and the sites that change them."""
        if loc not in task_sets:
            res: dict[int, list[int]] = {}
            nid = cfg.node_at(loc)
            if nid is not None:
                for v in reach(cfg, nid, limit=4000):
                    i = flow.site_at.get(v)
                    if i is not None:
                        for up in sites[i].updates:
                            res.setdefault(up.param.group, []).append(i)
            task_sets[loc] = res
        return task_sets[loc]

    hand = 0
    for i, s in enumerate(sites):
        sid = s.node.id
        if not th.in_job(sid) or th.in_rupt(sid):
            continue
        for up in s.updates:
            g = up.param.group
            if up.param.stored == 0:
                continue
            # the job's region with this setting in force
            seen = {sid}
            dq = deque([sid])
            region = []
            while dq and len(seen) < 3000:
                u = dq.popleft()
                region.append(u)
                for e in thread_succ(cfg, u):
                    v = e.dst
                    if v in seen:
                        continue
                    seen.add(v)
                    if v in flow.site_at and any(x.param.group == g for x in sites[flow.site_at[v]].updates):
                        continue
                    if g in flow.direct.get(v, ()):
                        continue
                    dq.append(v)
            rset = set(region)
            for u in region:
                for ev in cfg.nodes[u].events:
                    if ev.service not in TASK_SERVICES or ev.target is None:
                        continue
                    tg = task_groups(ev.target)
                    if g not in tg:
                        continue
                    # the job's work after the request, still in the region
                    rest = set()
                    dq2 = deque([u])
                    seen2 = {u}
                    while dq2:
                        x = dq2.popleft()
                        for e in thread_succ(cfg, x):
                            if e.dst in rset and e.dst not in seen2:
                                seen2.add(e.dst)
                                rest.add(e.dst)
                                dq2.append(e.dst)
                    work = set()
                    requests = []
                    for x in rest:
                        work |= (eff[x].writes | eff[x].maybe_writes) - excluded
                        requests += [e for e in cfg.nodes[x].events if e.service in SPAWN_SERVICES]
                        work |= {("ch", c) for c in eff[x].channels_written}
                    if not work and not requests:
                        continue
                    if not any(th.interruptible_after(x) or th.preempt_point(x) for x in [u, *rest]):
                        continue
                    # does the task's own restart point lead back into the rest, or
                    # does another group the job holds protect it anyway?
                    back = False
                    for j in tg[g]:
                        rr = an.site_relaunch.get(j, {}).get(g)
                        if rr is None:
                            continue
                        for a in rr.actions:
                            if a.target is not None and reach_of(a.target) & rest:
                                back = True
                    st = flow.state.get(u, {})
                    for g2, toks in st.items():
                        if g2 == g or back:
                            continue
                        for t in toks:
                            rr = an.site_relaunch.get(t, {}).get(g2)
                            if rr is not None and any(a.target is not None and reach_of(a.target) & rest
                                                      for a in rr.actions):
                                back = True
                                break
                    if back:
                        continue
                    hand += 1
                    words = sorted(prog.erasable_names.get(a, f"{a:04o}") for a in work if isinstance(a, int))
                    chans = sorted(c for k, c in (w for w in work if isinstance(w, tuple)))
                    delay = _delay(prog, u)
                    waits = any(th.preempt_point(x) for x in rest)
                    findings.append(_finding(
                        "R10", "R10-handoff", u[0],
                        f"{cfg.nodes[u].callee} {prog.name_at(ev.target)} (delay "
                        f"{delay if delay is not None else '?'} cs) changes group {g}, which "
                        f"{prog.where(s.loc)} set for this job, while the job goes on"
                        f"{' (through a job switch point)' if waits else ''}; if the task runs first, a restart "
                        f"relaunches the task's phase and does not redo the job's remaining "
                        + (f"writes ({', '.join(words[:6])}{' ...' if len(words) > 6 else ''})" if words else "work")
                        + (f", channels {', '.join(f'{c:o}' for c in chans)}" if chans else "")
                        + (f", {len(requests)} request(s)" if requests else ""),
                        {"group": g, "job_site": prog.where(s.loc), "task_sites": [prog.where(sites[j].loc) for j in tg[g]],
                         "delay_cs": delay, "writes": words, "channels": chans, "switch_point": waits},
                        "warning" if (waits or delay is None or delay <= 10) else "info"))
    counts["handoff"] = hand
    # --- who writes each group ---------------------------------------------
    owners: dict[int, Counter] = {}
    for i, s in enumerate(sites):
        ks = th.kinds.get(s.node.id, set())
        for up in s.updates:
            owners.setdefault(up.param.group, Counter())["+".join(sorted(ks)) or "unknown"] += 1
    return {**dict(counts), "writers_by_context": {g: dict(c) for g, c in sorted(owners.items())}}


# ---------------------------------------------------------------------------
# R11

def _r11(an, th: Threads, eff, excluded, flags) -> dict:
    prog, cfg = an.prog, an.cfg
    findings = an.findings
    rupt_w: dict[int, list[NodeId]] = {}
    for nid, ks in th.kinds.items():
        if "rupt" in ks:
            for a in eff[nid].writes | eff[nid].maybe_writes:
                rupt_w.setdefault(a, []).append(nid)
    def syms(nid: NodeId) -> set[str]:
        """Base symbols the node names its erasable operands by."""
        n = cfg.nodes[nid]
        locs = [nid[0]] if n.kind == "basic" else [nid[0], *n.operands]
        out = set()
        for l in locs:
            w = prog.word(l)
            op = (getattr(w, "operand", None) or "").strip() if w is not None else ""
            if op:
                out.add(op.replace(",", " ").replace("+", " ").split()[0].lstrip("-"))
        return out

    counts = Counter()
    by_word: dict[int, list] = {}
    an.races = []               # the reported pairs as nodes, for agclift.timing
    for r, ks in sorted(th.kinds.items()):
        if not ks & {"job", "restart"}:
            continue
        # code interrupts may run as well (AOTMARK's display loop): a job in it is
        # still open to interrupts, but only code of theirs alone counts as a writer
        shared = "rupt" in ks
        cands = (eff[r].reads & rupt_w.keys()) - excluded
        if not cands:
            continue
        for x in sorted(cands):
            # forward along straight-line flow from the read; gap: 0 none,
            # 1 an interrupt may be possible, 2 one is certainly possible
            frontier = [(r, 0, 0)]
            seen = {r}
            came = {}
            hit = None
            while frontier:
                u, d, gap = frontier.pop()
                gap = max(gap, 2 if th.interruptible_after(u, must=True) else 1 if th.interruptible_after(u) else 0)
                if d >= R11_WINDOW:
                    continue
                for e in thread_succ(cfg, u):
                    if e.kind not in LOCAL:
                        continue
                    v = e.dst
                    if v in seen:
                        continue
                    seen.add(v)
                    came[v] = u
                    ev = eff[v]
                    if (x in ev.writes or x in ev.maybe_writes) and x not in ev.reads:
                        # a plain overwrite (TS, STORE): an interrupt's write since the read is lost
                        if gap and (hit is None or gap > hit[1]):
                            hit = (v, gap)
                        continue
                    if x in ev.reads or x in ev.writes or x in ev.ranged_writes:
                        continue      # re-read, or an atomic update (ADS, INCR, DAS ...): keeps it
                    frontier.append((v, d + 1, gap))
            if hit is None:
                continue
            w, gap = hit
            # Programs that never run together share erasable through EQUALS
            # overlays (P40's TTOGO is reentry's DVL): count only interrupt
            # writers that name the word as this job does.
            mine = syms(r) | syms(w)
            ws = [v for v in rupt_w[x] if (not mine or not syms(v) or syms(v) & mine)
                  and not (shared and th.kinds[v] != {"rupt"})]
            if not ws:
                counts["overlay"] += 1
                continue
            kind = "flag" if x in flags else "data"
            sure = gap == 2
            counts[f"{kind}{'' if sure else '-maybe'}"] += 1
            by_word.setdefault(x, []).append((r, w))
            path = [w]
            while path[-1] != r:
                path.append(came[path[-1]])
            an.races.append({"addr": x, "path": path[::-1], "writers": ws, "kind": kind, "certain": sure,
                             "name": None})
            own = sorted(syms(r) & set(prog.erasable_symbols)) if cfg.nodes[r].kind == "basic" else []
            name = own[0] if len(own) == 1 else prog.erasable_names.get(x, f"{x:04o}")
            an.races[-1]["name"] = name
            findings.append(_finding(
                "R11", f"R11-{kind}" if sure else "R11-maybe", r[0],
                f"reads {name} and writes it back at {prog.where(w[0])} with interrupts "
                f"{'enabled' if sure else 'possibly enabled'} in between; interrupt-context code also writes "
                f"{name} (e.g. {', '.join(prog.where(v[0]) for v in ws[:3])}{' ...' if len(ws) > 3 else ''}), "
                f"and an interrupt there loses that write",
                {"word": name, "write": prog.where(w[0]), "rupt_writers": [prog.where(v[0]) for v in ws[:8]],
                 "certainly_enabled": sure},
                "warning" if sure else "info"))
    return {**dict(counts), "words": len(by_word),
            "words_written_in_interrupts": len(rupt_w)}
