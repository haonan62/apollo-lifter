"""Decide the R11 candidates: can an interrupt really land in the window, and
does the interrupt's write then get lost?

1. Can interrupts be enabled there (`witness`)? R11 says "possibly" when the
   static flow finds both states. Walking back from the read, either a path from
   a RELINT, a job entry or a call known to return enabled is found (the
   witness), or the only source is a call whose return could not be resolved.
2. Does it lose the write (`replay`)? The job's own instructions run on yaAGC
   from just before the read to just after the write-back, calls included. An
   interrupt is requested at every instruction boundary; one requested while
   the job is inhibited lands when it is enabled again, so a window can be hit
   from further away than its own length. When yaAGC takes it, the effect
   of the program's own interrupt-side writer is applied to the word and the
   interrupt resumes. The update is lost if the final state equals neither
   serial order: writer first and then the job, or the job and then the writer.
   Comparing whole states also catches a job that acts on the old value and then
   clears the word (a lost RODCOUNT click), where the word alone looks right.
   Interpretive windows run the same way (`replay_interp`), by the program's own
   interpreter, from the dispatch of the reading instruction to the dispatch of
   the one after the write.

The writer's effect is its straight-line code (`CS X; MASK BIT; ADS X`) run in
the emulator. When that depends on other state, single-bit changes stand in for
it, and the result is marked generic.
"""

from __future__ import annotations

import random
from collections import deque

from ..conc.threads import JOB
from ..lift.decode import decode
from ..lift.emu import EB, Emu
from ..restart.dataflow import thread_succ
from ..sim import NLOCS
from ..sim.scenarios import _boot

CONTROL = {"TC", "TCF", "CCS", "BZF", "BZMF", "RETURN", "RESUME", "INDEX", "EDRUPT"}
RUPT = 10                    # HANDRUPT: nothing else requests it here
# registers, interrupt save words and hardware counters are not program state
IGNORE = set(range(3, 0o20)) | set(range(0o24, 0o61))


# --- 1. interrupts enabled? ----------------------------------------------------

def witness(an, th, r) -> dict:
    """How interrupts come to be enabled at job node r."""
    cfg, prog = an.cfg, an.prog
    if not hasattr(th, "_epreds"):
        th._epreds = {}
        for u, out in th.enabled_out.items():
            for e in thread_succ(cfg, u):
                th._epreds.setdefault(e.dst, []).append((u, e.kind))
    seen, dq, unresolved = {r}, deque([(r, 0)]), None
    while dq:
        v, d = dq.popleft()
        if JOB in th.entries.get(v, ()):
            if th.entry_why.get(v) == "exits":        # a guess: nothing says how it is entered
                unresolved = unresolved or f"no caller found for {prog.name_at(v[0])}"
                continue
            return {"enabled": "yes", "steps": d, "how": f"runs from job entry {prog.name_at(v[0])}"}
        for u, kind in th._epreds.get(v, ()):
            n = cfg.nodes[u]
            if n.op == "RELINT":
                return {"enabled": "yes", "how": f"RELINT at {prog.where(u[0])}", "steps": d + 1}
            passes = "E" in th.enabled_out[u] and n.op != "INHINT"
            calls = any(e.kind == "call" for e in n.succ)
            if kind == "ret" and (calls or n.callee):
                eff = th.call_effect(n)
                if "E" in eff:
                    if th.effect_known(n):
                        return {"enabled": "yes", "steps": d + 1,
                                "how": f"{n.callee or 'call'} at {prog.where(u[0])} returns enabled"}
                    unresolved = unresolved or f"unresolved return of the call at {prog.where(u[0])}"
                passes = passes and "X" in eff
            if passes and u not in seen:
                seen.add(u)
                dq.append((u, d + 1))
    return {"enabled": "unresolved", "how": unresolved or "no source found"}


def observed(prog) -> list[int]:
    """Which rope locations yaAGC executes in job context with interrupts enabled
    (1) or inhibited (2), over power-up, idling, a hardware restart, a fresh start
    (V36) and a software restart (GOPROG2, a program change)."""
    out = [0] * NLOCS
    for how in ("GOJAM", "SLAP1", "GOPROG2", "ENEMA"):       # GOPROG2: its callers inhibit first
        s = _boot(prog)
        if how == "GOJAM":
            s.gojam()
        elif how in prog.fixed_symbols:
            s.jump(how)
            if how == "GOPROG2":
                s.lib.sim_set_allow(s.h, 0)
        s.run_seconds(3)
        seen = s.lib.sim_rupt_seen(s.h)
        out = [a | seen[i] for i, a in enumerate(out)]
    return out


# --- the interrupt side's effect -------------------------------------------------

def _straight_back(prog, loc: int, n: int) -> list[int]:
    """Up to n instructions right before loc that always fall through to it, nearest first."""
    out = []
    for d in range(1, n + 1):
        w = prog.word(loc - d)
        if w is None or w.kind != "basic" or decode(w.value, w.extend).op in CONTROL:
            break
        out.append(loc - d)
    return out


def writer_effect(prog, loc: int, x: int):
    """The writer at loc as a function of the old word, or None if its value
    depends on anything but constants and the word itself."""
    k = x if x < 0o1400 else 0o1400 + (x & 0o377)
    for s in [loc, *_straight_back(prog, loc, 6)]:
        w = prog.word(s)
        if w is None or w.kind != "basic" or w.extend:
            continue
        ok = True
        for l in range(s, loc + 1):
            i = decode(prog.word(l).value, prog.word(l).extend)
            if i.op in ("READ", "RAND", "ROR", "RXOR") or i.op in CONTROL or \
                    (i.k is not None and i.k < 0o2000 and i.k not in (0, 1, 7, k)
                     and i.op not in ("EXTEND", "INHINT", "RELINT")):
                ok = False
        if not ok:
            return None

        def run(v, a, l, s=s):
            e = Emu(prog)
            e.start_at(s)
            e._wreg(EB, x & 0o3400)
            e.poke(x, v)
            e.reg16[0] = a
            e.write(1, l)
            for _ in range(loc - s + 1):
                e.step()
            return e.peek(x)
        rng = random.Random(loc)
        vs = [0, 0o77777, 1, *(rng.randrange(0o100000) for _ in range(4))]
        try:
            if all(run(v, 0, 0) == run(v, 0o12345, 0o54321) == run(v, 0o65432, 0o777) for v in vs):
                return lambda v: run(v, 0, 0)
        except Exception:
            return None
    return None


# --- 2. does the write get lost? --------------------------------------------------

def _resume_loc(prog) -> int:
    for l in range(2 * 1024, 4 * 1024):
        w = prog.word(l)
        if w is not None and w.kind == "basic" and decode(w.value, w.extend).op == "RESUME":
            return l
    raise LookupError("no RESUME in fixed-fixed memory")


def _run(sim, route, calls, resume, x, inject=None, effect=None):
    """Run the route on yaAGC, calls included. An interrupt is requested when the
    `inject`th instruction is about to start. Returns (state, or None if the run
    leaves the route; index of the instruction the interrupt came before, or
    None; [(loc, cycle, on route)] per instruction)."""
    lib, i, at, trace = sim.lib, 0, None, [(route[0], sim.mct, True)]
    if inject == 0:
        lib.sim_request_interrupt(sim.h, RUPT)
    last = route[0]
    for _ in range(20000):
        sim.run(1)
        if lib.sim_in_isr(sim.h):
            if at is None:
                at = len(trace) - 1
                sim.set(x, effect(sim.get(x)))
                lib.sim_jump(sim.h, resume, -1)
            continue
        l = sim.loc
        if l == last or (l == resume and at is not None):
            continue
        if i == len(route) - 1:
            trace.append((l, sim.mct, False))
            return tuple(v for a, v in enumerate(sim.dump()) if a not in IGNORE), at, trace
        last = l
        if l == route[i + 1]:
            i += 1
        elif route[i] not in calls:
            return None, at, trace
        trace.append((l, sim.mct, l == route[i]))
        if len(trace) - 1 == inject:
            lib.sim_request_interrupt(sim.h, RUPT)
    return None, at, trace


def _lead_in(an, th, path) -> list[int]:
    """Instructions to run before the read, so that the registers it needs are
    loaded and an INHINT the job relies on is in effect. An INHINT that some
    other way in bypasses is left out."""
    cfg, prog = an.cfg, an.prog
    out = _straight_back(prog, path[0][0], 6)
    for k, l in enumerate(out):
        nxt = (l + 1, 0)
        if cfg.nodes[(l, 0)].op == "INHINT":
            out = out[:k + ("E" not in th.enabled_in.get(nxt, ()))]
            break
    else:
        # an INHINT further back, with calls in between
        chain, l = [], path[0][0] - 1
        while len(chain) < 12:
            for _ in range(2):                      # inline words of a call
                l -= (l, 0) not in cfg.nodes
            if (l, 0) not in cfg.nodes:
                break
            n = cfg.nodes[(l, 0)]
            falls = [e for e in n.succ if e.kind in ("fall", "ret") and e.dst is not None]
            if n.kind != "basic" or len(falls) != 1 or any(e.kind in ("branch", "skip") for e in n.succ) \
                    or falls[0].dst != (path[0][0] if not chain else chain[-1], 0):
                break
            chain.append(l)
            if n.op == "INHINT":
                out = chain
                break
            l -= 1
    while out and prog.word(out[-1]).extend:
        out.pop()
    return out[::-1]


def _writer_effects(an, race) -> tuple[dict, bool]:
    effects = {}
    for v in race["writers"]:
        f = writer_effect(an.prog, v[0], race["addr"]) if an.cfg.nodes[v].kind == "basic" else None
        if f is not None:
            effects.setdefault(an.prog.where(v[0]), f)
    if effects:
        return effects, False
    return {f"bit {b + 1}": (lambda v, b=b: v ^ (1 << b)) for b in range(15)}, True


def _run_interp(sim, path, dispatch, resume, x, inject=None, effect=None, skip=frozenset()):
    """Run the interpretive path from its first instruction, already set up in `sim`, until the
    interpreter asks for the one after the last. As `_run`: (state or None, landing, trace),
    with trace [(rope location, cycle, index of the interpretive instruction)]."""
    lib, i, at = sim.lib, 0, None
    trace = [(sim.loc, sim.mct, 0)]
    if inject == 0:
        lib.sim_request_interrupt(sim.h, RUPT)
    last = sim.loc
    for _ in range(60000):
        sim.run(1)
        if lib.sim_in_isr(sim.h):
            if at is None:
                at = len(trace) - 1
                sim.set(x, effect(sim.get(x)))
                lib.sim_jump(sim.h, resume, -1)
            continue
        l = sim.loc
        if l == last or (l == resume and at is not None):
            continue
        last = l
        if l in dispatch and l != trace[-1][0]:
            pos = dispatch[l](sim)
            if pos is not None:                       # about to decode another instruction
                i += 1
                if i == len(path):
                    trace.append((l, sim.mct, i))
                    return tuple(v for a, v in enumerate(sim.dump()) if a not in IGNORE and a not in skip), at, trace
                if pos != path[i]:
                    return None, at, trace
        trace.append((l, sim.mct, i))
        if len(trace) - 1 == inject:
            lib.sim_request_interrupt(sim.h, RUPT)
    return None, at, trace


def replay_interp(an, race) -> dict:
    """`replay` for a window of interpretive code: the flight interpreter runs it."""
    from ..interp.check import SCRATCH, Checker
    from ..interp.machine import neg
    from ..lift.effects import node_effects
    cfg, prog, x, path = an.cfg, an.prog, race["addr"], race["path"]
    S, F = prog.erasable_symbols, prog.erasable_symbols["VAC1USE"] + 1
    skip = {S[n] + i for n, k in SCRATCH for i in range(k)}

    def start_of(nid):
        """(LOC, EDOP) with which the interpreter begins this instruction."""
        if nid[1] == 0:
            return nid[0], 0
        return nid[0] + len(cfg.nodes[(nid[0], 0)].operands), (neg(prog.value(nid[0])) - 1) >> 7
    if start_of(path[0])[1] or prog.word(path[0][0]).extend:
        path = [(path[0][0], 0), *path]               # begin with the word's first instruction
    begin = {start_of(u): u for u in cfg.nodes if u in set(path)}
    left_stop, new_stop = prog.loc("NOIBNKSW"), prog.loc("NEWOPS")
    sup = path[0][0] >= 0o40 * 1024
    here = lambda s: Checker.rope_loc(s.get("LOC"), s.get("BANKSET"), sup)

    def at_left(s):                                   # a right-hand opcode is left, or a new word follows
        return begin.get((here(s), s.get("EDOP")), "elsewhere") if s.get("EDOP") else None

    def at_new(s):
        return begin.get((here(s), 0), "elsewhere")
    dispatch = {left_stop: at_left, new_stop: at_new}
    effects, generic = _writer_effects(an, race)
    resume, base = _resume_loc(prog), _boot(prog)
    for _ in range(100000):
        if not base.lib.sim_in_isr(base.h):
            break
        base.run(1)
    loc = path[0][0]
    fb = Checker.fcadr(loc // 1024 * 1024)
    reads = set().union(*(node_effects(prog, cfg.nodes[u]).reads for u in path)) - {x}
    modes = sorted(cfg.nodes[path[0]].modes or (0,))
    rng = random.Random(loc)
    order = [a for a in range(0o4000) if a not in IGNORE and a not in skip]
    xi = order.index(x)

    def start(v, others):
        s = base.clone()
        s.lib.sim_jump(s.h, (0o40 if sup else 0o30) * 1024, 0)       # sets the superbank bit
        s.lib.sim_jump(s.h, new_stop, 0)
        s.lib.sim_set_allow(s.h, 1)
        for a, o in others.items():
            s.set(a, o)
        s.set(x, v)
        for a, o in ((S["FIXLOC"], F), (S["PUSHLOC"], F + 12), (S["NEWJOB"], 0), (S["OVFIND"], 0),
                     (S["LOC"], loc % 1024 + (0o2000 if loc // 1024 not in (2, 3) else loc // 1024 * 0o2000)),
                     (S["BANKSET"], fb), (S["INTBIT15"], fb & 0o40000), (0o23, 0), (6, fb), (4, fb), (3, 0)):
            s.set(a, o)
        return s
    lost: dict[str, set] = {}
    landed, trace, tried = set(), None, False
    base.lib.sim_mask_interrupts(RUPT)
    base.lib.sim_alarms(1, 0)
    try:
        for t in range(12):
            v = (0, 1, 0o77777, 0o76543)[t] if t < 4 else rng.randrange(0o100000)
            m = S["MPAC"]
            others = {a: rng.randrange(0o20000) for a in [*reads, *range(m, m + 7), *range(F, F + 36)]}
            others[S["MODE"]] = modes[t % len(modes)] % 0o77777
            alone, _, tr = _run_interp(start(v, others), path, dispatch, resume, x, skip=skip)
            if alone is None or trace is not None and len(tr) != len(trace):
                continue
            trace = trace or tr
            for name, g in effects.items():
                if g(v) == v or name in lost:
                    continue
                first, _, _ = _run_interp(start(g(v), others), path, dispatch, resume, x, skip=skip)
                job_first = list(alone)
                job_first[xi] = g(alone[xi])
                tried = True
                for k in range(len(tr) - 1):
                    got, at, _ = _run_interp(start(v, others), path, dispatch, resume, x, k, g, skip)
                    if at is None or not 0 < at < len(tr) - 1:
                        continue
                    landed.add(k)
                    if got is not None and got != first and got != tuple(job_first):
                        lost.setdefault(name, set()).add(k)
    finally:
        base.lib.sim_mask_interrupts(-1)
        base.lib.sim_alarms(0, 0)
    if trace is None:
        return {"verdict": "not replayed", "note": "no tried state follows the path to the write"}
    if not tried:
        return {"verdict": "not replayed", "note": "the writers change nothing in the states tried"}
    anyk = set().union(*lost.values()) if lost else set()
    return {"verdict": "lost" if lost else "harmless" if landed else "closed", "generic_writer": generic,
            "writers_lost": sorted(lost), "writers_tried": len(effects),
            "read_to_write_mct": trace[-1][1] - trace[0][1],
            "exposed_mct": sum(trace[k + 1][1] - trace[k][1] for k in anyk or landed), "deferred": False,
            "starts_at": prog.where(loc), "calls": [], "only_if": "", "own_inhint": False,
            "note": "", "interpretive": True}


def replay(an, th, race) -> dict:
    cfg, prog, x, path = an.cfg, an.prog, race["addr"], race["path"]
    if all(cfg.nodes[u].kind == "interp" for u in path):
        return replay_interp(an, race)
    if any(cfg.nodes[u].kind != "basic" for u in path):
        return {"verdict": "not replayed", "note": "the window mixes basic and interpretive code"}
    lead = _lead_in(an, th, path)
    route = lead + [u[0] for u in path]
    if prog.word(route[0]).extend:
        return {"verdict": "not replayed", "note": "the read cannot be started on its own"}
    calls = {l for l in route[:-1] if cfg.nodes[(l, 0)].op == "TC"}
    effects, generic = _writer_effects(an, race)
    resume = _resume_loc(prog)
    base = _boot(prog)
    for _ in range(100000):
        if not base.lib.sim_in_isr(base.h):
            break
        base.run(1)
    ebank = x >> 8 if x >= 0o1400 else (prog.word(route[0]).ebank or 0)
    rng = random.Random(route[0])
    reads = {a for l in route for a in _operand(prog, l, ebank)} - {x}
    xi = x - sum(a < x for a in IGNORE)

    def start(v, others):
        s = base.clone()
        s.lib.sim_jump(s.h, route[0], ebank)
        s.lib.sim_set_allow(s.h, 1)
        for a, o in others.items():
            s.set(a, o)
        s.set(x, v)
        return s
    lost: dict[str, set] = {}
    landed: set[int] = set()       # request points whose interrupt lands inside the window
    tried = False
    trace = None
    follow = set()             # initial values of the word that take this path
    base.lib.sim_mask_interrupts(RUPT)
    try:
        for t in range(40):
            v = (0, 1, 0o77777, 0o76543)[t % 4] if t < 12 else rng.randrange(0o100000)
            others = {} if t < 4 else {0: rng.randrange(0o100000), 1: rng.choice((0, 0o77777, rng.randrange(0o100000)))}
            if t >= 8:
                others |= {a: rng.randrange(0o100000) for a in reads}
            alone, _, tr = _run(start(v, others), route, calls, resume, x)
            if alone is None:
                continue
            follow.add(v)
            trace = trace or tr
            if len(tr) != len(trace):
                continue
            r_at = next(k for k, (l, _, on) in enumerate(tr) if on and l == path[0][0])
            for name, g in effects.items():
                if g(v) == v or len(lost.get(name, ())) and t >= 4:
                    continue
                writer_first, _, _ = _run(start(g(v), others), route, calls, resume, x)
                job_first = list(alone)
                job_first[xi] = g(alone[xi])
                tried = True
                by_landing: dict[int, bool] = {}
                for k in range(len(tr) - 1):
                    got, at, _ = _run(start(v, others), route, calls, resume, x, k, g)
                    if at is None or not r_at < at < len(tr) - 1:
                        continue
                    landed.add(k)
                    if got is not None and got != writer_first and got != tuple(job_first):
                        lost.setdefault(name, set()).add(k)
    finally:
        base.lib.sim_mask_interrupts(-1)
    if trace is None:
        return {"verdict": "not replayed", "note": "no tried state follows the path to the write"}
    if not tried:
        return {"verdict": "not replayed", "note": "the writers change nothing in the states tried"}
    span = lambda ks: sum(trace[k + 1][1] - trace[k][1] for k in ks)
    r_at = next(k for k, (l, _, on) in enumerate(trace) if on and l == path[0][0])
    anyk = set().union(*lost.values()) if lost else set()
    return {"verdict": "lost" if lost else "harmless" if landed else "closed", "generic_writer": generic,
            "writers_lost": sorted(lost), "writers_tried": len(effects),
            "read_to_write_mct": trace[-1][1] - trace[r_at][1], "exposed_mct": span(anyk or landed),
            "deferred": any(k <= r_at for k in anyk), "starts_at": prog.where(route[0]),
            "calls": [prog.where(l) for l in sorted(calls)], "only_if": {(0,): "+0", (0o77777,): "-0"}.get(tuple(follow), ""),
            "own_inhint": any(
                cfg.nodes[(l, 0)].op == "INHINT" for l in lead), "note": ""}


def _operand(prog, loc: int, ebank: int) -> list[int]:
    w = prog.word(loc)
    i = decode(w.value, w.extend)
    if i.op in CONTROL and i.op != "CCS" or i.op in ("EXTEND", "INHINT", "RELINT", "READ", "WRITE", "RAND",
                                                     "WAND", "ROR", "WOR", "RXOR"):
        return []
    if not 0o61 <= i.k < 0o2000:
        return []
    return [i.k if i.k < 0o1400 else ebank * 0o400 + i.k - 0o1400]


def _rupt_origins(an, th) -> dict:
    """For each interrupt-context node, one interrupt entry it is reached from."""
    org = {u: u for u, ks in th.entries.items() if "rupt" in ks}
    dq = deque(org)
    while dq:
        u = dq.popleft()
        for e in thread_succ(an.cfg, u):
            if e.dst not in org:
                org[e.dst] = org[u]
                dq.append(e.dst)
    return org


def check_races(an, th) -> list[dict]:
    prog = an.prog
    seen, org = observed(prog), _rupt_origins(an, th)
    out = []
    for race in an.races:
        path = race["path"]
        r, w = path[0][0], path[-1][0]
        wit = {"enabled": "yes", "how": "certain in the static flow"} if race["certain"] else \
            witness(an, th, path[0])
        rep = replay(an, th, race)
        restart = th.in_restart(path[0])
        obs = {0: "not run", 1: "enabled", 2: "inhibited", 3: "both"}[seen[r]]
        verdict = rep["verdict"]
        if rep.get("own_inhint") and verdict in ("lost", "harmless"):
            wit = {"enabled": "yes", "how": "the job's INHINT is undone inside the window (seen on yaAGC)"}
        if verdict == "closed":
            wit = {"enabled": "no", "how": "inhibited on yaAGC from the read to the write"}
        elif th.in_restart(path[0]) and obs == "inhibited" and wit["enabled"] != "yes":
            verdict, wit = "closed", {"enabled": "no", "how": "inhibited in every restart run on yaAGC"}
        elif verdict == "lost" and wit["enabled"] != "yes":
            verdict = "lost if enabled"
        out.append({
            "word": race["name"], "kind": race["kind"], "read": prog.where(r), "label": prog.name_at(r),
            "write": prog.where(w), "certain": race["certain"], "enabled": wit["enabled"], "how": wit["how"],
            "observed": obs, "restart_code": restart, "verdict": verdict, "replay": rep,
            "writers": [{"where": prog.where(v[0]), "from": prog.name_at(org[v][0]) if v in org else "?"}
                        for v in race["writers"]]})
    return out
