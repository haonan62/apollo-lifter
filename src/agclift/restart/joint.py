"""Pairwise phase flow: which settings of two groups may be in force together.

PhaseFlow keeps one token set per group, so it cannot tell whether group 2 at
site a and group 5 at site b can be in force at the same time. PairFlow keeps,
at each node and for each pair of groups (g1 < g2), the set of token pairs
(t1, t2) they may hold together. That is enough to ask whether two groups can
both be about to redo the same work in one context (R3 duplicates). Full
6-group vectors were tried first: hubs such as SERVICER join so many program
histories that most nodes had to be widened.

Tokens are those of PhaseFlow: a site index, "dir@loc", or TOP.

Flow edges are those of PhaseFlow: thread successors, spawn edges (a job or
task starts with the settings in force where it was scheduled) and relaunch
edges (code a restart after a site relaunches starts with the settings after
that site). On a return edge the callee's relational summary is applied: the
set of update maps (group -> token) the callee may return with, found by
flowing the callee from an all-unchanged vector to its exits. Where that fails
(recursion, blow-up) the weak summary is used: no update, or any one of its
updates.

Like PhaseFlow, this follows sequential flows only: a group changed by another
job or task while this one runs is not seen.
"""

from __future__ import annotations

from collections import deque

from ..lift.cfg import NodeId
from .dataflow import SPAWN_SERVICES, TOP, PhaseFlow, in_layer, thread_succ

Vec = tuple          # 6 tokens, index g-1 (used by the callee summaries)


class PairFlow:
    def __init__(self, flow: PhaseFlow):
        self.flow = flow
        self.cfg = flow.cfg
        self.pairs: dict[NodeId, set[tuple]] = {}     # (g1, g2, t1, t2), g1 < g2
        self._rs: dict[NodeId, list | None] = {}
        self._run()

    def _site_effect(self, nid: NodeId) -> dict[int, object]:
        fl = self.flow
        eff: dict[int, object] = {}
        i = fl.site_at.get(nid)
        if i is not None:
            for u in fl.sites[i].updates:
                eff[u.param.group] = i
        for g in fl.direct.get(nid, ()):
            eff[g] = f"dir@{nid[0]}"
        return eff

    @staticmethod
    def _apply(v: Vec, eff: dict[int, object]) -> Vec:
        if not eff:
            return v
        lst = list(v)
        for g, t in eff.items():
            lst[g - 1] = t
        return tuple(lst)

    def _ret_choices(self, calls) -> list[dict[int, object]]:
        """The update maps the callees may return with (relational summaries)."""
        out: list[dict[int, object]] = []
        seen = set()
        for c in calls:
            for m in self.rsummary(c):
                key = tuple(sorted(m.items(), key=lambda kv: kv[0]))
                if key not in seen:
                    seen.add(key)
                    out.append(m)
        return out or [{}]

    def rsummary(self, entry: NodeId, depth: int = 0) -> list[dict[int, object]]:
        """Run the callee from an all-unchanged vector and collect the vectors at
        its exits (nodes with no thread successor). Each is a partial map of the
        groups the callee set on that path. Falls back to the weak per-group
        summary (one map per single update, plus none) on cycles or blow-up."""
        if entry in self._rs:
            r = self._rs[entry]
            return r if r is not None else self._weak(entry)
        if in_layer(self.cfg, entry):
            self._rs[entry] = [{}]
            return [{}]
        self._rs[entry] = None              # in progress: recursive calls use the weak form
        cfg = self.cfg
        same = tuple(["="] * 6)
        vecs: dict[NodeId, set] = {entry: {same}}
        dq = deque([entry])
        exits: set = set()
        budget = 40000
        ok = True
        while dq and ok:
            u = dq.popleft()
            budget -= 1
            if budget < 0:
                ok = False
                break
            eff = self._site_effect(u)
            out = {self._apply(v, eff) for v in vecs[u]}
            n = cfg.nodes[u]
            calls = [e.dst for e in n.succ if e.kind == "call" and e.dst is not None]
            succ = list(thread_succ(cfg, u))
            if not succ:
                exits |= out
            for e in succ:
                s = out
                if e.kind == "ret" and calls:
                    chs = []
                    for c in calls:
                        if c == entry:
                            chs.extend(self._weak(c))
                        elif depth < 8:
                            chs.extend(self.rsummary(c, depth + 1))
                        else:
                            chs.extend(self._weak(c))
                    s = {self._apply(v, ch) for v in out for ch in chs}
                cur = vecs.setdefault(e.dst, set())
                new = s - cur
                if new:
                    cur |= new
                    if len(cur) > 64:
                        ok = False
                        break
                    dq.append(e.dst)
        if not ok:
            self._rs[entry] = None
            return self._weak(entry)
        maps = []
        for v in exits:
            maps.append({g: t for g, t in zip(range(1, 7), v) if t != "="})
        if not maps:
            maps = [{}]
        self._rs[entry] = maps
        return maps

    def _weak(self, entry: NodeId) -> list[dict[int, object]]:
        out: list[dict[int, object]] = [{}]
        for g, toks in self.flow.summary(entry).items():
            for t in sorted(toks, key=str):
                out.append({g: t})
        return out

    def _run(self) -> None:
        cfg, fl = self.cfg, self.flow
        work: deque = deque()
        pending: dict[NodeId, set] = {}

        def add(v: NodeId, new: set) -> None:
            cur = self.pairs.setdefault(v, set())
            delta = new - cur
            if not delta:
                return
            cur |= delta
            if v not in pending:
                pending[v] = set()
                work.append(v)
            pending[v] |= delta

        seed = {(a, b, TOP, TOP) for a, b in PAIRS}
        preds: dict[NodeId, int] = {}
        for nid in cfg.nodes:
            if in_layer(cfg, nid):
                continue
            for e in thread_succ(cfg, nid):
                preds[e.dst] = preds.get(e.dst, 0) + 1
        for nid in cfg.nodes:
            if not in_layer(cfg, nid) and preds.get(nid, 0) == 0 and nid not in fl.spawned:
                add(nid, seed)

        while work:
            u = work.popleft()
            delta = pending.pop(u, None)
            if not delta:
                continue
            out = _apply_pairs(delta, self._site_effect(u))
            n = cfg.nodes[u]
            calls = [e.dst for e in n.succ if e.kind == "call" and e.dst is not None]
            for e in thread_succ(cfg, u):
                s = out
                if e.kind == "ret" and calls:
                    s = set()
                    for ch in self._ret_choices(calls):
                        s |= _apply_pairs(out, ch)
                add(e.dst, s)
            for ev in n.events:
                if ev.service in SPAWN_SERVICES and ev.target is not None:
                    t = cfg.node_at(ev.target)
                    if t is not None and not in_layer(cfg, t):
                        add(t, out)
            i = fl.site_at.get(u)
            if i is not None:
                for loc in fl.relaunch.get(i, ()):
                    t = cfg.node_at(loc)
                    if t is not None and not in_layer(cfg, t):
                        add(t, out)

    def together(self, nid: NodeId, g1: int, g2: int) -> set[tuple]:
        """Token pairs (t1, t2) that groups g1 and g2 may hold together at nid."""
        if g1 > g2:
            return {(b, a) for a, b in self.together(nid, g2, g1)}
        return {(t1, t2) for a, b, t1, t2 in self.pairs.get(nid, ()) if a == g1 and b == g2}

    def stats(self) -> dict:
        sizes = [len(v) for v in self.pairs.values()]
        return {"nodes": len(sizes), "max_pairs": max(sizes, default=0),
                "mean_pairs": round(sum(sizes) / len(sizes), 1) if sizes else 0}


PAIRS = [(a, b) for a in range(1, 7) for b in range(a + 1, 7)]


def _apply_pairs(tuples: set, eff: dict[int, object]) -> set:
    if not eff:
        return tuples
    out = set()
    for a, b, t1, t2 in tuples:
        out.add((a, b, eff.get(a, t1), eff.get(b, t2)))
    return out
