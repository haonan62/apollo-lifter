"""Which mode (DP, TP or vector) MPAC may be in at each interpretive instruction.

A STORE writes 2, 3 or 6 words and a push-down takes as many, depending on the mode, so
exact effects need it. This is a may-analysis over the lifter's graph: a word's set holds
every mode it can be reached in. Calls are matched with returns, and a subroutine's exit
modes are kept per entry mode. Anything may precede code that starts a job or is reached
through an address constant, and follows a call the graph does not descend into.

MODE belongs to the job, and the Executive saves it over job switches, so concurrency does
not matter.
"""

from __future__ import annotations

import random
from collections import Counter, deque

from ..lift.cfg import CFG, NodeId
from ..lift.program import loc_of_fixed_pseudo
from . import machine as M

ALL = frozenset((M.VEC, M.DP, M.TP))
WIDTH = M.WIDTH

TO_VEC = {"VLOAD", "PDVL", "VXSC", "V/SC", "VPROJ", "VDEF", "STOVL"}
TO_DP = {"DLOAD", "SLOAD", "PDDL", "STODL", "DOT", "VSQ", "DMPR", "ROUND"}
# basic code that ends in the interpreter: where it jumps to says the mode
ENTRY_MODE = {"DMODE": M.DP, "TMODE": M.TP, "VMODE": M.VEC, "DLOAD": M.DP, "SLOAD2": M.DP, "TLOAD": M.TP,
              "VLOAD": M.VEC, "DANZIG": None, "INTPRET": None}


def after(op: str, m: int) -> int:
    """Mode after an instruction (by its source name) that starts in mode m."""
    op = op.rstrip("*")
    if op in TO_VEC:
        return M.VEC
    if op in TO_DP or op == "TLOAD":
        return M.TP if op == "TLOAD" else M.DP
    if m == M.VEC:
        return M.DP if op in ("ABVAL", "ABS") else m
    rounded = op in ("SLR", "SRR", "VSL1", "VSR1", "VSL3", "VSR3", "VSL5", "VSR5", "VSL7", "VSR7") or \
        op[:2] in ("SL", "SR") and op[2:3].isdigit() and op[-1] == "R"
    return M.DP if rounded else m


class Modes:
    def __init__(self, cfg: CFG):
        from ..restart.dataflow import SPAWN_SERVICES, in_layer
        self.cfg, prog = cfg, cfg.prog
        self.at: dict[NodeId, set[int]] = {}
        self.mode_a = prog.erasable("MODE")
        self.layer = {nid for nid in cfg.nodes if in_layer(cfg, nid)}
        self.entry_mode = {prog.fixed_symbols[n]: m for n, m in ENTRY_MODE.items() if n in prog.fixed_symbols}
        seeds = set(cfg.nodes) - self.layer
        for n in cfg.nodes.values():
            if n.id not in self.layer:
                seeds -= {e.dst for e in n.succ}
            seeds |= {cfg.node_at(ev.target) for ev in n.events
                      if ev.service in SPAWN_SERVICES and ev.target is not None}
        for w in prog.words.values():
            if w.kind == "adrcon" and w.target is not None:
                l = loc_of_fixed_pseudo(w.target)
                seeds.add(cfg.node_at(l) if l is not None else None)
        self.seeds = {s for s in seeds if s is not None and s not in self.layer}
        self._solve()

    def _solve(self) -> None:
        cfg = self.cfg
        seen: set[tuple] = set()                   # (node, mode, context); context = (entry, mode at entry)
        todo: deque = deque()
        exits: dict[tuple, set[int]] = {}
        waiting: dict[tuple, set[tuple]] = {}      # context -> (return node, caller's context)

        def go(nid, m, ctx):
            if nid in cfg.nodes and (nid, m, ctx) not in seen:
                seen.add((nid, m, ctx))
                todo.append((nid, m, ctx))

        def leave(ctx, m):
            if ctx is not None and m not in exits.setdefault(ctx, set()):
                exits[ctx].add(m)
                for r, c in list(waiting.get(ctx, ())):
                    go(r, m, c)

        for s in self.seeds:
            for m in ALL:
                go(s, m, None)
        while True:
            while todo:
                nid, m, ctx = todo.popleft()
                self.at.setdefault(nid, set()).add(m)
                n = cfg.nodes[nid]
                out = [after(n.op, m)] if n.kind == "interp" else [m]
                if n.kind == "basic" and n.instr.k == self.mode_a and n.op in ("TS", "XCH", "LXCH", "DXCH"):
                    out = list(ALL)
                rets = [e.dst for e in n.succ if e.kind == "ret"]
                calls = [e for e in n.succ if e.kind in ("call", "rtb")]
                for e in n.succ:
                    if e.kind in ("ret", "call", "rtb"):
                        continue
                    if e.dst is None:
                        for x in out:                     # RVQ, TC Q, GOTO through a saved QPRET
                            leave(ctx, x)
                    elif e.dst in self.layer:
                        for x in self.enter(e.dst, out):
                            leave(ctx, x)
                    else:
                        for x in out:
                            go(e.dst, x, ctx)
                if not calls:
                    for r in rets:
                        for x in ALL:
                            go(r, x, ctx)
                for e in calls:
                    if e.dst is None or e.dst in self.layer:
                        for x in (ALL if e.dst is None else self.enter(e.dst, out)):
                            for r in rets:
                                go(r, x, ctx)
                        continue
                    for x in out:
                        c = (e.dst, x)
                        go(e.dst, x, c)
                        for r in rets:
                            if (r, ctx) not in waiting.setdefault(c, set()):
                                waiting[c].add((r, ctx))
                                for y in exits.get(c, ()):
                                    go(r, y, ctx)
            lost = [c for c in waiting if not exits.get(c)]
            if not lost:
                return
            for c in lost:                                # no way back found: assume any
                for m in ALL:
                    leave(c, m)

    def enter(self, dst: NodeId, out) -> list[int]:
        m = self.entry_mode.get(dst[0], "?")
        return list(ALL) if m == "?" else list(out) if m is None else [m]

    def of(self, nid: NodeId) -> frozenset:
        return frozenset(self.at.get(nid, ALL))

    def attach(self) -> None:
        """Give every interpretive node its modes, for `effects`."""
        for nid, n in self.cfg.nodes.items():
            if n.kind == "interp":
                n.modes = self.of(nid)

    def stats(self) -> dict:
        from .check import SCALAR_OPS, VECTOR_OPS
        c, bad = Counter(), []
        for nid, n in self.cfg.nodes.items():
            if n.kind != "interp":
                continue
            s = self.of(nid)
            c["instructions"] += 1
            c["one mode"] += len(s) == 1
            if n.op in ("STORE", "STODL", "STOVL", "STCALL"):
                c["stores"] += 1
                c["stores, one mode"] += len(s) == 1
            op = n.op.rstrip("*")
            if op in VECTOR_OPS and M.VEC not in s or op in SCALAR_OPS and s == {M.VEC}:
                bad.append(f"{n.op} at {self.cfg.prog.where(n.loc)}")
        return {**c, "contradictions": bad}


def walk(modes: Modes, steps: int = 400, seed: int = 1) -> dict:
    """Test the analysis: run interpretive code from every entry with random data, on the
    checked `Machine`, and see that MPAC's mode is always one the analysis allows."""
    cfg, prog, rng = modes.cfg, modes.cfg.prog, random.Random(seed)
    S = prog.erasable_symbols
    work = S["VAC1USE"] + 1
    entries = sorted({e.dst for n in cfg.nodes.values() for e in n.succ
                      if e.dst in cfg.nodes and cfg.nodes[e.dst].kind == "interp" and (n.kind == "basic" or e.kind == "call")})
    out = {"entries": len(entries), "steps": 0, "visited": set(), "wrong": []}
    for entry in entries:
        for mode in modes.of(entry):
            mem = [0] * 0o4000
            for a in range(0o61, 0o4000):
                mem[a] = rng.randrange(0o100000)
            mem[S["FIXLOC"]], mem[S["PUSHLOC"]] = work, work
            for i in range(4):
                mem[work + M.X1 + i] = M.W.from_int(rng.randrange(-6, 7))
            mem[work + M.QPRET] = 0
            mem[S["MODE"]] = M.W.from_int(mode)
            m, nid, stack = M.Machine(prog, mem, entry[0]), entry, []
            for _ in range(steps):
                n = cfg.nodes.get(nid)
                if n is None or n.kind != "interp":
                    break
                out["steps"] += 1
                out["visited"].add(nid)
                if m.mode not in modes.of(nid):
                    out["wrong"].append(f"mode {m.mode} at {prog.where(nid[0])} from {prog.where(entry[0])}")
                    break
                was, sec = m.mode, m.second
                try:
                    s = m.step()
                    t = s.out
                except (M.Undefined, IndexError):         # no defined value: go on with the next word
                    nx = next((e.dst for e in n.succ if e.kind in ("fall", "ret") and e.dst), None)
                    if nx is None:
                        break
                    if nx[1]:
                        m.loc, m.second = nid[0] + len(n.operands), (M.neg(prog.value(nid[0])) - 1) >> 7
                    else:
                        m.loc, m.second = nx[0], 0
                    mem[S["MODE"]] = M.W.from_int(after(n.op, was))
                    mem[S["PUSHLOC"]] = work
                    nid = nx
                    continue
                if t[0] == "basic":
                    break
                # keep to the program's paths: random data may have overwritten a return address
                if any(e.dst == (t[1], 0) for e in n.succ) or t[0] == "next":
                    if t[0] == "call":
                        stack.append(next((e.dst[0] for e in n.succ if e.kind == "ret"), None))
                elif not (any(e.kind == "return" for e in n.succ) and stack and stack.pop() == t[1]):
                    break
                m.loc, m.second = t[1], t[2]
                if not work <= mem[S["PUSHLOC"]] < work + 38:
                    mem[S["PUSHLOC"]] = work
                nid = (nid[0], 1) if t[2] and t[0] == "next" else (t[1], 0)
                if t[0] != "next":
                    m.bank = t[1] // M.BANK_WORDS
    out["visited"] = len(out["visited"])
    return out
