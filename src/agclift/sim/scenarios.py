"""Restart experiments on the yaAGC core.

`restart_after_site` reproduces "a restart right after this phase change":
power up into P00, preset some erasable, run the program's own PHASCHNG /
2PHSCHNG call from its call site (so every restart word, TBASE included, is
what the flight code writes), stop when it returns to the caller, inject a
GOJAM there, and run on. The outcome records what the restart ran.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..lift.cfg import CFG
from ..lift.program import Program
from ..restart.phases import Site, find_sites
from . import CYCLES_PER_SECOND, Sim


@dataclass
class Outcome:
    executed: dict[str, int]                 # watched label -> times entered
    words: dict[str, int]                    # watched erasable -> final value
    channel_writes: list[tuple[float, int, int]]   # (seconds after GOJAM, channel, value)
    restarts: int                            # further GOJAMs (REDOCTR increments)
    failreg: int
    phases_before: dict[int, int] = field(default_factory=dict)
    note: str = ""


def phase_sites(prog: Program, cfg: CFG | None = None) -> list[Site]:
    return find_sites(cfg or CFG(prog))


def restart_after_site(prog: Program, site: Site, *, preset: dict[str, int] | None = None,
                       keep_groups: set[int] | None = None, seconds: float = 10.0,
                       watch: tuple[str, ...] = (), words: tuple[str, ...] = (),
                       boot_seconds: float = 2.0) -> Outcome:
    sim = Sim(prog)
    sim.power_up(boot_seconds)
    for k, v in (preset or {}).items():
        sim.set(k, v)
    if not sim.run_phase_change(site):
        raise RuntimeError(f"phase change at {prog.where(site.loc)} did not return")
    if keep_groups is not None:              # isolate: deactivate the other groups
        for g in range(1, 7):
            if g not in keep_groups:
                sim.set(f"PHASE{g}", 0)
                sim.set(f"-PHASE{g}", 0o77777)
    before = {g: sim.get(f"PHASE{g}") for g in range(1, 7)}
    redo = sim.get("REDOCTR")
    sim.clear_counts()
    sim.clear_log()
    t0 = sim.cycles
    sim.gojam()
    sim.run_seconds(seconds)
    ex = {}
    for w in watch:
        try:
            ex[w] = sim.executed(w)
        except KeyError:
            ex[w] = -1
    return Outcome(
        executed=ex,
        words={w: sim.get(w) for w in words},
        channel_writes=[((c - (t0 & 0x7fffffff)) / CYCLES_PER_SECOND, ch, v) for c, ch, v in sim.channel_log()],
        restarts=sim.get("REDOCTR") - redo - 1,
        failreg=sim.get("FAILREG"),
        phases_before=before,
    )


@dataclass
class AbortSweep:
    call_site: str
    points: int
    completed: int                    # the abort still reaches P00 (GOTOPOOH)
    lost: list[int]                   # injection points (instruction index) where it does not
    lost_range: tuple[str, str] | None
    reference_completes: bool


def abort_sweep(prog: Program, call_loc: int, setup_sites: list[Site], *, max_points: int = 600,
                stride: int = 1, after_seconds: float = 3.0) -> AbortSweep:
    """GOJAM at every instruction boundary of an abort through POODOO (job code,
    outside interrupt service): does the abort still end in P00?

    Setup: power up, run the given phase-change sites in yaAGC (an active
    program's phase table), mark the mode as not P00, then branch from the
    POODOO call site."""
    base = Sim(prog)
    base.power_up(2.0)
    for s in setup_sites:
        if not base.run_phase_change(s):
            raise RuntimeError(f"setup phase change at {prog.where(s.loc)} did not return")
    base.set("MODREG", 76)
    base.jump(call_loc)
    base.clear_counts()
    gp = prog.loc("GOTOPOOH")

    def completes(sim: Sim) -> bool:
        sim.clear_counts()
        sim.run_seconds(after_seconds)
        return sim.executed(gp) > 0

    ref = base.clone()
    reference = completes(ref)
    lost: list[int] = []
    where: list[int] = []
    done = 0
    k = 0
    cur = base.clone()
    while k < max_points:
        trial = cur.clone()
        trial.gojam()
        if not completes(trial):
            lost.append(k)
            where.append(cur.loc)
        done += 1
        cur.step_instructions(stride)
        k += stride
        if cur.executed(gp) > 0:          # the uninterrupted abort has reached P00
            break
    rng = (prog.where(where[0]), prog.where(where[-1])) if where and where[0] >= 0 and where[-1] >= 0 else None
    return AbortSweep(prog.where(call_loc), done, done - len(lost), lost, rng, reference)


@dataclass
class RequestCheck:
    where: str
    request: str
    mode: str                          # each: one group setting at a time; pair: two together
    settings: list[dict]               # per run: setting(s), control ran, runs after restart
    verdict: str                       # lost | redone | duplicated | once | inconclusive | setup-failed
    delay_s: float = 0.0
    note: str = ""


def _start_of_request(prog: Program, loc: int) -> int:
    """The CA/CAF that loads A (delay or priority) for the call at loc, if any."""
    from ..lift.decode import decode
    for d in range(1, 5):
        w = prog.word(loc - d)
        if w is None or w.kind != "basic":
            break
        op = decode(w.value, w.extend).op
        if op in ("EXTEND", "INHINT", "RELINT"):
            continue
        if op == "CA":
            return loc - d
        break
    return loc


_booted: dict[str, Sim] = {}


def _boot(prog: Program) -> Sim:
    """A powered-up simulator in P00, cloned per experiment."""
    key = prog.name or str(id(prog))
    if key not in _booted:
        s = Sim(prog)
        s.power_up(2.0)
        _booted[key] = s
    return _booted[key].clone()


def _install(an, sim: Sim, settings: dict) -> str | None:
    """Put the given group settings (token per group) in force, others inactive."""
    prog = an.prog
    for g, t in settings.items():
        if isinstance(t, str):
            v = getattr(an, "dir_phase", {}).get(t, {}).get(g)
            if v is None:
                return f"direct write {t} with unknown value"
            sim.set(f"PHASE{g}", v)
            sim.set(f"-PHASE{g}", ~v & 0o77777)
        elif not sim.run_phase_change(an.sites[t]):
            return f"phase change at {prog.where(an.sites[t].loc)} did not return"
    # run_phase_change may set other groups too; keep exactly the requested ones
    final = {g: (sim.get(f"PHASE{g}"), sim.get(f"-PHASE{g}")) for g in settings}
    for g in range(1, 7):
        if g not in settings:
            sim.set(f"PHASE{g}", 0)
            sim.set(f"-PHASE{g}", 0o77777)
    for g, (p, m) in final.items():
        sim.set(f"PHASE{g}", p)
        sim.set(f"-PHASE{g}", m)
    return None


def check_request(an, req_loc: int, *, tokens: list[dict] | None = None, then_sites: list[Site] = (),
                  delay_default: float = 3.0) -> RequestCheck:
    """Is the Waitlist/Executive request at req_loc redone after a restart?

    For each group setting the static flow says may be in force at the request
    (mode "each"), or for each given pair of settings (mode "pair", R3
    duplicates): install it in yaAGC by running its phase change (other groups
    inactive), run the request from the instruction that loads its delay or
    priority, run `then_sites`, and branch: control (resume the idle job, no
    restart) and restart (GOJAM). The work runs if its entry executes within its
    delay plus two seconds; after the restart, how many times it starts is
    counted."""
    from ..restart.dataflow import SPAWN_SERVICES, TOP
    from ..lift.program import loc_of_fixed_pseudo
    from .. import words as W
    prog, cfg, flow = an.prog, an.cfg, an.flow
    nid = cfg.node_at(req_loc)
    n = cfg.nodes[nid]
    ev = next(e for e in n.events if e.service in SPAWN_SERVICES)
    target = ev.target
    what = f"{n.callee} {prog.name_at(target)}"
    ret = next((e.dst[0] for e in n.succ if e.kind == "ret" and e.dst is not None), None)
    start = _start_of_request(prog, req_loc)
    delay, note = (0.5 if ev.service in ("novac", "findvac") else delay_default), []
    preset_delay = None                        # erasable the delay is loaded from
    if start != req_loc and ev.service in ("waitlist", "twiddle", "longcall"):
        c = prog.word(start)
        cl = loc_of_fixed_pseudo(c.target) if c.target is not None and c.target >= 0o4000 else None
        if cl is not None and prog.value(cl) is not None:
            delay = W.to_int(prog.value(cl)) / 100
        elif c.target is not None and c.target < 0o4000 and ev.service != "longcall":
            preset_delay = c.target
            note.append(f"delay read from {prog.erasable_names.get(c.target, oct(c.target))}; {delay:g} s preset")
        else:
            note.append(f"delay computed at run time; {delay:g} s used")
    elif ev.service in ("waitlist", "twiddle"):
        note.append(f"delay computed at run time; {delay:g} s used")
    if tokens is not None:
        mode, runs = "pair", [dict(t) for t in tokens]
    else:
        mode, runs = "each", []
        for g in range(1, 7):
            for t in sorted(flow.at(nid, g), key=str):
                if t != TOP:
                    runs.append({g: t})
    window = max(delay, 0) + 2.0
    idle = prog.loc("DUMMYJOB") + 2          # RELINT, then ADVAN: keeps NEWJOB
    results = []
    for setting in runs:
        sim = _boot(prog)
        err = _install(an, sim, setting)
        if err is None:
            if start == req_loc and ev.service in ("waitlist", "twiddle"):
                sim.set(0, int(delay * 100))
            if preset_delay is not None:
                sim.set(preset_delay, int(delay * 100))
            sim.jump(start)
            if ret is None or not sim.run_until(ret, 200000):
                err = "the request did not return"
        for s in then_sites:
            if err is None and not sim.run_phase_change(s):
                err = f"phase change at {prog.where(s.loc)} did not return"
        desc = {g: (prog.where(int(t[4:])) if isinstance(t, str) else prog.where(an.sites[t].loc))
                for g, t in setting.items()}
        if err is not None:
            results.append({"setting": desc, "error": err})
            continue
        sim.clear_counts()
        control = sim.clone()
        control.jump(idle)
        control.run_seconds(window)
        restart = sim.clone()
        restart.gojam()
        restart.run_seconds(window)
        results.append({"setting": desc, "control": control.executed(target),
                        "after_restart": restart.executed(target)})
    ok = [r for r in results if "error" not in r and r["control"] > 0]
    if not results or all("error" in r for r in results):
        verdict = "setup-failed"
    elif not ok:
        verdict = "inconclusive"
    elif mode == "pair":
        # any pair that repeats the work confirms it; periodic work (CLOKTASK) runs
        # several times anyway, so compare with the control
        dup = [r for r in ok if r["after_restart"] >= 2 and r["after_restart"] > r["control"]]
        ok_after = max(r["after_restart"] for r in ok)
        verdict = "duplicated" if dup else "lost" if ok_after == 0 else "once"
        note.append(f"{len(dup)} of {len(ok)} pairs of settings repeat the work")
    else:
        verdict = "redone" if any(r["after_restart"] > 0 for r in ok) else "lost"
    return RequestCheck(prog.where(req_loc), what, mode, results, verdict, delay, "; ".join(note))
