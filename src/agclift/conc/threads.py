"""Thread contexts, interrupt inhibition and preemption points.

The AGC runs two kinds of code:

- **interrupt context**: interrupt handlers and the Waitlist tasks that T3RUPT
  dispatches. The hardware takes no further interrupt until RESUME, so this code
  is atomic with respect to every other thread (GOJAM aside).
- **job context**: Executive jobs. Interrupts are taken at any instruction
  boundary unless the job has done INHINT (and never right after EXTEND or
  INDEX). Another job runs only where the job gives up the processor: CHANG1 /
  CHANG2 (`CCS NEWJOB; TC CHANG1`), every interpretive instruction word (DANZIG
  tests NEWJOB), the delay and sleep services, and display calls that wait for
  the crew.

`Threads` tags every node with the contexts it may run in, found by following
thread edges (and calls) from the entries of each kind:

- interrupt entries: the interrupt vectors, every Waitlist/LONGCALL/TWIDDLE
  target (requested or relaunched by a restart), T5RUPT handlers stored into
  T5ADR from a 2CADR constant, and code with no predecessor whose only exits
  are interrupt exits (RESUME, TASKOVER, NOQRSM ...);
- job entries: every NOVAC/FINDVAC target (requested or relaunched), and code
  with no predecessor whose only exits are job exits (ENDOFJOB, JOBSLEEP,
  delays, display waits), and the code Pinball branches to (V37, extended
  verbs).

For job-context nodes it also computes whether interrupts may be enabled after
the node (a may-analysis: INHINT/RELINT, with a call adding whatever its callee
may do).
"""

from __future__ import annotations

from collections import deque

from ..lift.cfg import CFG, INTERRUPT_VECTORS, NodeId
from ..lift.conventions import CONVENTIONS
from ..restart.dataflow import in_layer, in_os, in_ui, thread_succ

JOB, RUPT, RESTART = "job", "rupt", "restart"

# Restart code: entered from the GOJAM vector (INHINT at 4000), from a fresh
# start (V36: SLAP1 "COMES HERE FROM PINBALL", INHINT first) or a software
# restart (ENEMA). It runs inhibited until it hands over to the Executive.
RESTART_LABELS = ("GOPROG", "SLAP1", "ENEMA")

TASK_SERVICES = {"waitlist", "longcall", "twiddle"}
JOB_SERVICES = {"novac", "findvac"}
SLEEP_SERVICES = {"jobsleep", "priochng"}
JOB_EXIT_SERVICES = {"endjob"} | SLEEP_SERVICES
# FIXDELAY/VARDELAY "MUST BE CALLED UNDER WAITLIST CONTROL AND TERMINATE THE
# TASK IN WHICH THEY WERE CALLED": a task exit (the code after runs as a new task)
TASK_EXIT_SERVICES = {"endtask", "fixdelay", "vardelay"}
JOB_SWITCH_ROUTINES = {"CHANG1", "CHANG2", "DELAYJOB"}

# Inhibit state the OS services return with (they return through computed
# transfers, so flow cannot find it): read from the Luminary/Comanche source.
# X = unchanged, I = inhibited, E = enabled.
SERVICE_INHIBIT = {
    "WAITLIST": {"I"}, "TWIDDLE": {"I"}, "LONGCALL": {"I"},   # "TASKS CALLED UNDER INTERRUPT INHIBITED"
    "NOVAC": {"I"}, "FINDVAC": {"I"}, "SPVAC": {"X"},         # INHINT ... TCF Q+2
    "PHASCHNG": {"E"}, "2PHSCHNG": {"E"},                     # RELINT; DTCB
    "UPFLAG": {"E"}, "DOWNFLAG": {"E"}, "INVFLAG": {"E"},     # RELINT; TC L
    "PRIOCHNG": {"E"}, "DELAYJOB": {"E"}, "CHANG1": {"E"}, "CHANG2": {"E"},  # redispatched: ENDPRCHG RELINT
    "JOBWAKE": {"I", "E"}, "KILLTASK": {"I"},                 # KILLTASK: INHINT ... DTCB, no RELINT
    "BANKCALL": {"X", "I", "E"}, "IBNKCALL": {"X", "I", "E"},
}
RAW_LOCAL = {"fall", "branch", "skip", "table"}


def is_display_wait(n) -> bool:
    c = CONVENTIONS.get(n.callee or "")
    return c is not None and c.returns is not None and len(c.returns) >= 3


class Threads:
    def __init__(self, cfg: CFG, relaunch_actions=()):
        """relaunch_actions: restart-table Actions (service, target) that a
        restart may start; their targets are entries like requested work."""
        self.cfg = cfg
        prog = cfg.prog
        self.entries: dict[NodeId, set[str]] = {}
        self.entry_why: dict[NodeId, str] = {}

        def entry(loc, kind, why):
            nid = cfg.node_at(loc) if loc is not None else None
            if nid is None or in_layer(cfg, nid):
                return
            self.entries.setdefault(nid, set()).add(kind)
            self.entry_why.setdefault(nid, why)

        # interrupt exits: RESUME, and OS code that reaches RESUME on local edges
        self._rupt_exit_os = self._os_reaching_resume()

        for nid, n in cfg.nodes.items():
            for ev in n.events:
                if ev.target is None:
                    continue
                if ev.service in TASK_SERVICES:
                    entry(ev.target, RUPT, "task")
                elif ev.service in JOB_SERVICES:
                    entry(ev.target, JOB, "job")
        for a in relaunch_actions:
            if a.target is None:
                continue
            entry(a.target, RUPT if a.service in ("WAITLIST", "LONGCALL") else JOB, "relaunch")
        for vec, name in INTERRUPT_VECTORS.items():
            if name == "GOJAM":
                continue
            for d in range(4):
                nid = (vec + d, 0)
                if nid in cfg.nodes:
                    for e in cfg.nodes[nid].succ:
                        if e.dst is not None and e.kind == "branch":
                            entry(e.dst[0], RUPT, f"vector {name}")
        # Pinball runs as a job (CHARIN); flow does not descend into it, so what it
        # hands over to (V37, the extended verbs) is entered from there
        for nid in cfg.nodes:
            if in_ui(cfg, nid):
                for e in self._succ(nid):
                    if e.dst is not None and e.kind in ("branch", "call", "table"):
                        entry(e.dst[0], JOB, "display")
        for nm in RESTART_LABELS:
            if nm in prog.fixed_symbols:
                entry(prog.loc(nm), RESTART, "restart")
        t5 = prog.erasable_symbols.get("T5ADR")
        for nid, n in cfg.nodes.items():
            if n.kind == "basic" and n.op == "DXCH" and n.instr is not None and n.instr.k == t5:
                src = cfg._a_source(nid[0])
                tgt = cfg._const_target(src) if src is not None else None
                if tgt is not None:
                    entry(tgt, RUPT, "T5ADR")

        # what follows a call that only one kind of code may make is of that kind
        for nid, n in cfg.nodes.items():
            if in_layer(cfg, nid):
                continue
            for kind in (JOB, RUPT):
                if self._only_for(n) == kind:
                    for e in n.succ:
                        if e.kind == "ret" and e.dst is not None:
                            entry(e.dst[0], kind, "wait")

        # code with no predecessor: classify by its exits
        preds: dict[NodeId, int] = {}
        for nid in cfg.nodes:
            if in_layer(cfg, nid):
                continue
            for e in thread_succ(cfg, nid):
                preds[e.dst] = preds.get(e.dst, 0) + 1
        self.unclassified = 0
        for nid in cfg.nodes:
            if in_layer(cfg, nid) or preds.get(nid, 0) or nid in self.entries:
                continue
            if cfg.nodes[nid].kind != "basic" and cfg.nodes[nid].kind != "interp":
                continue
            ex = self._exits(nid)
            if ex == {RUPT}:
                entry(nid[0], RUPT, "exits")
            elif ex == {JOB}:
                entry(nid[0], JOB, "exits")
            else:
                self.unclassified += 1

        # propagate contexts
        self.kinds: dict[NodeId, set[str]] = {}
        for kind in (JOB, RUPT, RESTART):
            start = [nid for nid, ks in self.entries.items() if kind in ks]
            seen = set(start)
            dq = deque(start)
            while dq:
                u = dq.popleft()
                self.kinds.setdefault(u, set()).add(kind)
                if self._only_for(cfg.nodes[u]) not in (None, kind):
                    continue
                for e in thread_succ(cfg, u):
                    if e.dst not in seen:
                        seen.add(e.dst)
                        dq.append(e.dst)

        self._inh_eff: dict[NodeId, set[str]] = {}
        self.inh_bounded: set[NodeId] = set()     # callees whose effect is a bound, not a flow result
        self.enabled_out: dict[NodeId, frozenset] = {}
        self._inhint_flow()

    def _succ(self, nid: NodeId):
        """Edges of a node, less those conc.values proved infeasible."""
        inf = getattr(self.cfg, "infeasible", ())
        return [e for i, e in enumerate(self.cfg.nodes[nid].succ) if (nid, i) not in inf]

    # --- exits -----------------------------------------------------------
    def _only_for(self, n) -> str | None:
        """The one kind of code that may make this call: only a job can sleep, wait for
        the crew or change its priority; only a task can use FIXDELAY/VARDELAY."""
        if any(ev.service in ("fixdelay", "vardelay") for ev in n.events):
            return RUPT
        if is_display_wait(n) or n.callee in JOB_SWITCH_ROUTINES or self._calls_named(n, JOB_SWITCH_ROUTINES) \
                or any(ev.service in SLEEP_SERVICES for ev in n.events):
            return JOB
        return None

    def _os_reaching_resume(self) -> set[NodeId]:
        cfg = self.cfg
        out = set()
        for nid, n in cfg.nodes.items():
            if not in_os(cfg, nid):
                continue
            seen = {nid}
            dq = deque([(nid, 0)])
            while dq:
                u, d = dq.popleft()
                if cfg.nodes[u].op == "RESUME":
                    out.add(nid)
                    break
                if d >= 15:
                    continue
                for e in self._succ(u):
                    if e.dst is not None and e.kind in RAW_LOCAL and e.dst in cfg.nodes and e.dst not in seen:
                        seen.add(e.dst)
                        dq.append((e.dst, d + 1))
        return out

    def is_rupt_exit(self, nid: NodeId) -> bool:
        n = self.cfg.nodes[nid]
        if n.op == "RESUME" or any(ev.service in TASK_EXIT_SERVICES for ev in n.events):
            return True
        return any(e.dst in self._rupt_exit_os for e in n.succ if e.dst is not None)

    def is_job_exit(self, nid: NodeId) -> bool:
        n = self.cfg.nodes[nid]
        return any(ev.service in JOB_EXIT_SERVICES for ev in n.events) or is_display_wait(n) \
            or n.callee in JOB_SWITCH_ROUTINES or self._calls_named(n, JOB_SWITCH_ROUTINES)

    def _exits(self, start: NodeId, limit: int = 20000) -> set[str]:
        out = set()
        seen = {start}
        dq = deque([start])
        while dq and len(seen) < limit:
            u = dq.popleft()
            if self.is_rupt_exit(u):
                out.add(RUPT)
            if self.is_job_exit(u):
                out.add(JOB)
            if len(out) == 2:
                break
            for e in thread_succ(self.cfg, u):
                if e.dst not in seen:
                    seen.add(e.dst)
                    dq.append(e.dst)
        return out

    def _calls_named(self, n, names) -> bool:
        labels = self.cfg.prog.labels_at
        return any(e.kind == "call" and e.dst is not None and set(labels.get(e.dst[0], ())) & names
                   for e in n.succ)

    def call_effect(self, n) -> set[str]:
        """Inhibit states a call node's callee(s) may return with."""
        labels = self.cfg.prog.labels_at
        if n.callee in SERVICE_INHIBIT and n.callee not in ("BANKCALL", "IBNKCALL"):
            return SERVICE_INHIBIT[n.callee]
        if n.callee is not None and is_display_wait(n):
            return {"E"}                      # the job slept; it is redispatched enabled
        out: set[str] = set()
        calls = [e.dst for e in n.succ if e.kind == "call" and e.dst in self.cfg.nodes]
        if not calls:
            return {"X", "I", "E"}
        for c in calls:
            named = [SERVICE_INHIBIT[x] for x in labels.get(c[0], ()) if x in SERVICE_INHIBIT]
            out |= named[0] if named else self.callee_inhibit_effect(c)
        return out

    # --- interrupt inhibition in job context -----------------------------
    def callee_inhibit_effect(self, entry: NodeId, depth: int = 0) -> set[str]:
        """The inhibit states a callee may return with: "X" unchanged (the caller's),
        "I" inhibited, "E" enabled. Found by flowing the callee's body (local
        edges, nested calls by their own effect) to its RETURN points. If no
        return is found, or the body is too large, the answer is {X, I, E}."""
        if entry in self._inh_eff:
            return self._inh_eff[entry]
        cfg = self.cfg
        unknown = self._scan_bound(entry)
        self._inh_eff[entry] = unknown          # recursion: unknown
        self.inh_bounded.add(entry)
        bounded = False
        state: dict[NodeId, set[str]] = {entry: {"X"}}
        dq = deque([entry])
        exits: set[str] = set()
        steps = 0
        while dq:
            steps += 1
            if steps > 3000:
                return unknown
            u = dq.popleft()
            n = cfg.nodes[u]
            s = state[u]
            out = {"I"} if n.op == "INHINT" else {"E"} if n.op == "RELINT" else set(s)
            if any(e.kind in ("return", "rupt_return") for e in n.succ):
                exits |= out
            calls = [e.dst for e in n.succ if e.kind == "call" and e.dst in cfg.nodes]
            for e in self._succ(u):
                if e.dst is None or e.dst not in cfg.nodes:
                    continue
                if e.kind in RAW_LOCAL:
                    s2 = out
                elif e.kind == "ret":
                    eff = self.call_effect(n) if depth < 6 else unknown
                    bounded |= not self.effect_known(n)
                    s2 = (out if "X" in eff else set()) | (eff - {"X"})
                else:
                    continue
                cur = state.setdefault(e.dst, set())
                if not s2 <= cur:
                    cur |= s2
                    dq.append(e.dst)
        res = exits or unknown
        self._inh_eff[entry] = res
        if exits and not bounded:
            self.inh_bounded.discard(entry)
        return res

    def effect_known(self, n) -> bool:
        """Did call_effect(n) come from a service's documented state or from the
        callee's own returns, rather than from a bound for unresolved code?"""
        definite = {k for k, v in SERVICE_INHIBIT.items() if len(v) == 1}
        if n.callee in definite or (n.callee is not None and is_display_wait(n)):
            return True
        calls = [e.dst for e in n.succ if e.kind == "call" and e.dst in self.cfg.nodes]
        labels = self.cfg.prog.labels_at
        return bool(calls) and all(any(x in definite for x in labels.get(c[0], ()))
                                   or c not in self.inh_bounded for c in calls)

    def _scan_bound(self, entry: NodeId) -> set[str]:
        """Sound bound when the returns cannot be found: a callee whose reachable
        code has no RELINT cannot return enabled (nor inhibited without INHINT).
        Job switches and the OS's own entries count as RELINT."""
        cfg = self.cfg
        out = {"X"}
        seen = {entry}
        dq = deque([entry])
        while dq:
            if len(seen) > 5000:
                return {"X", "I", "E"}
            u = dq.popleft()
            n = cfg.nodes[u]
            if n.op == "INHINT":
                out.add("I")
            elif n.op == "RELINT":
                out.add("E")
            if n.callee in SERVICE_INHIBIT and n.callee not in ("BANKCALL", "IBNKCALL"):
                out |= SERVICE_INHIBIT[n.callee] - {"X"}
            elif is_display_wait(n) or n.callee in JOB_SWITCH_ROUTINES:
                out.add("E")
            for e in self._succ(u):
                if e.dst is None:
                    if e.kind not in ("return", "rupt_return"):
                        return {"X", "I", "E"}      # computed transfer
                    continue
                if e.dst in cfg.nodes and e.dst not in seen:
                    seen.add(e.dst)
                    dq.append(e.dst)
        return out

    def _inhint_flow(self) -> None:
        cfg = self.cfg
        state: dict[NodeId, frozenset] = {}
        work = deque()
        for nid, ks in self.entries.items():
            if JOB in ks or RESTART in ks:
                state[nid] = frozenset(("E" if JOB in ks else "") + ("I" if RESTART in ks else ""))
                work.append(nid)
        while work:
            u = work.popleft()
            n = cfg.nodes[u]
            s = state[u]
            if n.op == "INHINT":
                out = frozenset("I")
            elif n.op == "RELINT":
                out = frozenset("E")
            else:
                out = s
            self.enabled_out[u] = out
            calls = [e.dst for e in n.succ if e.kind == "call" and e.dst is not None]
            if self._only_for(n) == RUPT:
                continue
            for e in thread_succ(cfg, u):
                s2 = out
                if e.kind == "ret" and (calls or n.callee):
                    eff = self.call_effect(n)
                    s2 = frozenset((set(out) if "X" in eff else set()) | (eff - {"X"}))
                cur = state.get(e.dst, frozenset())
                if not s2 <= cur:
                    state[e.dst] = cur | s2
                    work.append(e.dst)
        self.enabled_in = state

    # --- queries -----------------------------------------------------------
    def in_job(self, nid: NodeId) -> bool:
        return JOB in self.kinds.get(nid, ())

    def in_restart(self, nid: NodeId) -> bool:
        return RESTART in self.kinds.get(nid, ())

    def in_rupt(self, nid: NodeId) -> bool:
        return RUPT in self.kinds.get(nid, ())

    def interruptible_after(self, nid: NodeId, must: bool = False) -> bool:
        """May (must=True: must) an interrupt be possible right after this
        job-context node? Never right after EXTEND or INDEX."""
        n = self.cfg.nodes[nid]
        if n.kind == "basic" and n.op in ("EXTEND", "INDEX"):
            return False
        s = self.enabled_out.get(nid, frozenset())
        return s == frozenset("E") if must else "E" in s

    def preempt_point(self, nid: NodeId) -> bool:
        """May another job run between this job-context node and the next?"""
        n = self.cfg.nodes[nid]
        return n.kind == "interp" or n.callee in JOB_SWITCH_ROUTINES or is_display_wait(n) or \
            any(ev.service in SLEEP_SERVICES for ev in n.events) or self._calls_named(n, JOB_SWITCH_ROUTINES)

    def stats(self) -> dict:
        from collections import Counter
        kinds = Counter("+".join(sorted(k)) for k in self.kinds.values())
        why = Counter(self.entry_why.values())
        return {"nodes_by_context": dict(kinds), "entries": dict(why),
                "unclassified_roots": self.unclassified,
                "job_nodes_maybe_enabled": sum(1 for u, s in self.enabled_out.items() if "E" in s),
                "job_nodes_inhibited": sum(1 for u, s in self.enabled_out.items() if s == frozenset("I"))}
