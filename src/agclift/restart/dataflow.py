"""Which phase-table setting may be in force at each node.

For every group g the state is a set of tokens: a phase-change site index
(the site whose update for g is in force), "dir@loc" for a direct write to
the phase pair, or TOP for "unknown" (entry with no known history).

Flow follows the CFG within a thread and also crosses thread boundaries the
way the phase table does: the phase table is global, so a job or task starts
with the setting that was in force where it was scheduled, and code
relaunched by a restart starts with the setting that relaunched it.

This is a may-analysis over sequential flows. Concurrent jobs and tasks can
also change a group while another thread runs; that is not modelled here.
"""

from __future__ import annotations

from collections import deque

from ..lift.cfg import CFG, NodeId
from .phases import Site

TOP = "TOP"

# OS internals: their effects are modelled by the conventions (and, for the
# interpreter, by the interpretive nodes), so flow does not descend into them.
OS_FILES = {"EXECUTIVE.agc", "WAITLIST.agc", "PHASE_TABLE_MAINTENANCE.agc",
            "RESTARTS_ROUTINE.agc", "INTER-BANK_COMMUNICATION.agc", "INTERPRETER.agc"}

# The display layer (Pinball and the display interface). Which way a display
# call goes depends on values (the verb and noun requested, the key the crew
# presses), so following its bodies joins unrelated programs: NVSUB reaches the
# extended verbs through ENTER/VERBFAN. Flow treats a display call like a
# service call: the caller continues at its return points.
UI_FILES = {"PINBALL_GAME__BUTTONS_AND_LIGHTS.agc", "DISPLAY_INTERFACE_ROUTINES.agc"}

# Alarms and aborts: an alarm returns to its caller; an abort leaves the thread
# for the software restart (WHIMPER/ENEMA), whose effects are not the thread's.
ABORT_FILES = {"ALARM_AND_ABORT.agc"}

THREAD_EDGES = {"fall", "branch", "skip", "call", "ret", "table", "interp", "exit", "rtb"}
SPAWN_SERVICES = {"waitlist", "longcall", "novac", "findvac", "twiddle"}


def in_os(cfg: CFG, nid: NodeId) -> bool:
    w = cfg.prog.word(nid[0])
    return w is not None and w.line is not None and w.line.file in OS_FILES


def in_ui(cfg: CFG, nid: NodeId) -> bool:
    w = cfg.prog.word(nid[0])
    return w is not None and w.line is not None and w.line.file in UI_FILES


def _in_abort(cfg: CFG, nid: NodeId) -> bool:
    w = cfg.prog.word(nid[0])
    return w is not None and w.line is not None and w.line.file in ABORT_FILES


def in_layer(cfg: CFG, nid: NodeId) -> bool:
    """OS internals, the display layer or alarms/aborts: flow does not descend into them."""
    w = cfg.prog.word(nid[0])
    return w is not None and w.line is not None and (
        w.line.file in OS_FILES or w.line.file in UI_FILES or w.line.file in ABORT_FILES)


def thread_succ(cfg: CFG, nid: NodeId):
    """Successors within a thread, not descending into OS internals, the display
    layer or service routines (their conventions stand in for their bodies)."""
    n = cfg.nodes[nid]
    inside_ui = in_ui(cfg, nid)
    infeasible = getattr(cfg, "infeasible", ())
    for i, e in enumerate(n.succ):
        if e.dst is None or e.kind not in THREAD_EDGES:
            continue
        if (nid, i) in infeasible:
            continue          # a CCS branch no stored value takes (conc.values)
        if e.kind == "call":
            if cfg.nodes.get(e.dst) is None or in_os(cfg, e.dst):
                continue
            if n.callee not in (None, "BANKCALL", "IBNKCALL") and _is_service_entry(cfg, e.dst):
                continue
            if n.callee in ("BANKCALL", "IBNKCALL") and _is_service_entry(cfg, e.dst):
                continue          # BANKCALL to GOFLASH etc.: the convention's returns stand in
        if in_os(cfg, e.dst):
            continue
        if not inside_ui and in_ui(cfg, e.dst):
            continue
        if _in_abort(cfg, e.dst) and not _in_abort(cfg, nid):
            continue
        yield e


def _is_service_entry(cfg: CFG, nid: NodeId) -> bool:
    from ..lift.conventions import CONVENTIONS
    return any(nm in CONVENTIONS for nm in cfg.prog.labels_at.get(nid[0], ()))


def reach(cfg: CFG, start: NodeId, stop=None, limit: int = 200000) -> set[NodeId]:
    seen = {start}
    dq = deque([start])
    while dq and len(seen) < limit:
        u = dq.popleft()
        if stop is not None and u != start and stop(u):
            continue
        for e in thread_succ(cfg, u):
            if e.dst not in seen:
                seen.add(e.dst)
                dq.append(e.dst)
    return seen


def reach_spawn(cfg: CFG, start: NodeId, limit: int = 200000) -> set[NodeId]:
    """Like reach, but also into the jobs and tasks the reached code schedules:
    everything a relaunched thread may eventually run, directly or through
    the work it requests."""
    seen = {start}
    dq = deque([start])
    while dq and len(seen) < limit:
        u = dq.popleft()
        nxt = [e.dst for e in thread_succ(cfg, u)]
        for ev in cfg.nodes[u].events:
            if ev.service in SPAWN_SERVICES and ev.target is not None:
                t = cfg.node_at(ev.target)
                if t is not None and not in_layer(cfg, t):
                    nxt.append(t)
        for v in nxt:
            if v not in seen:
                seen.add(v)
                dq.append(v)
    return seen


class PhaseFlow:
    def __init__(self, cfg: CFG, sites: list[Site], relaunch: dict[int, list[int]],
                 direct: dict[NodeId, set[int]]):
        """relaunch: phase token (site index, or "dir@loc" for a direct write) ->
        code locs a restart after it would start.
        direct: node -> groups it writes the phase pair of directly."""
        self.cfg = cfg
        self.sites = sites
        self.site_at: dict[NodeId, int] = {s.node.id: i for i, s in enumerate(sites)}
        self.relaunch = relaunch
        self.direct = direct
        self.state: dict[NodeId, dict[int, frozenset]] = {}
        self._summaries: dict[NodeId, dict[int, frozenset]] = {}
        self._run()

    # effect of one node on the state
    def transfer(self, nid: NodeId, st: dict[int, frozenset]) -> dict[int, frozenset]:
        i = self.site_at.get(nid)
        if i is not None:
            st = dict(st)
            for u in self.sites[i].updates:
                st[u.param.group] = frozenset([i])
        if nid in self.direct:
            st = dict(st)
            for g in self.direct[nid]:
                st[g] = frozenset([f"dir@{nid[0]}"])
        return st

    def summary(self, entry: NodeId) -> dict[int, frozenset]:
        """Phase updates a callee may make before returning (weak update on return edges)."""
        if entry in self._summaries:
            return self._summaries[entry]
        self._summaries[entry] = {}
        if in_layer(self.cfg, entry):
            return {}                 # OS, display and abort routines: their conventions stand in
        out: dict[int, set] = {}
        for u in reach(self.cfg, entry, limit=20000):
            i = self.site_at.get(u)
            if i is not None:
                for up in self.sites[i].updates:
                    out.setdefault(up.param.group, set()).add(i)
            for g in self.direct.get(u, ()):
                out.setdefault(g, set()).add(f"dir@{u[0]}")
        res = {g: frozenset(v) for g, v in out.items()}
        self._summaries[entry] = res
        return res

    def _run(self) -> None:
        cfg = self.cfg
        preds: dict[NodeId, int] = {}
        for nid in cfg.nodes:
            for e in thread_succ(cfg, nid) if not in_layer(cfg, nid) else ():
                preds[e.dst] = preds.get(e.dst, 0) + 1
        # Known job/task/relaunch entries get their state from where they were
        # scheduled; other code with no predecessor starts unknown (TOP).
        spawned: set[NodeId] = set()
        for n in cfg.nodes.values():
            for ev in n.events:
                if ev.service in SPAWN_SERVICES and ev.target is not None:
                    t = cfg.node_at(ev.target)
                    if t is not None:
                        spawned.add(t)
        for locs in self.relaunch.values():
            for loc in locs:
                t = cfg.node_at(loc)
                if t is not None:
                    spawned.add(t)
        self.spawned = spawned
        top = {g: frozenset([TOP]) for g in range(1, 7)}
        self.seeds: set[NodeId] = set()
        work = deque()
        for nid in cfg.nodes:
            if in_layer(cfg, nid):
                continue
            if preds.get(nid, 0) == 0 and nid not in spawned:
                self.state[nid] = dict(top)
                self.seeds.add(nid)
                work.append(nid)
        while work:
            u = work.popleft()
            st_in = self.state[u]
            st_out = self.transfer(u, st_in)
            n = cfg.nodes[u]
            outs = []
            calls = [e.dst for e in n.succ if e.kind == "call" and e.dst is not None]
            for e in thread_succ(cfg, u):
                s = st_out
                if e.kind == "ret" and calls:
                    s = dict(st_out)
                    for c in calls:
                        for g, v in self.summary(c).items():
                            s[g] = s.get(g, frozenset()) | v
                outs.append((e.dst, s))
            # spawned jobs/tasks start with the setting in force here
            for ev in n.events:
                if ev.service in SPAWN_SERVICES and ev.target is not None:
                    t = cfg.node_at(ev.target)
                    if t is not None and not in_layer(cfg, t):
                        outs.append((t, st_out))
            # code a restart after this site (or direct write) relaunches starts with the new setting
            for loc in self.relaunch_at(u):
                t = cfg.node_at(loc)
                if t is not None and not in_layer(cfg, t):
                    outs.append((t, st_out))
            for v, s in outs:
                cur = self.state.get(v)
                if cur is None:
                    self.state[v] = dict(s)
                    work.append(v)
                    continue
                changed = False
                new = dict(cur)
                for g in range(1, 7):
                    a = cur.get(g, frozenset())
                    b = s.get(g, frozenset())
                    if not b <= a:
                        new[g] = a | b
                        changed = True
                if changed:
                    self.state[v] = new
                    work.append(v)

    def relaunch_at(self, nid: NodeId) -> list[int]:
        """Code locs a restart right after nid relaunches: a phase-change site's,
        or a direct phase write's (token "dir@loc")."""
        out = []
        i = self.site_at.get(nid)
        if i is not None:
            out += self.relaunch.get(i, ())
        if nid in self.direct:
            out += self.relaunch.get(f"dir@{nid[0]}", ())
        return out

    def at(self, nid: NodeId, group: int) -> frozenset:
        st = self.state.get(nid)
        if st is None:
            return frozenset()
        return st.get(group, frozenset())
