"""How long each restart finding stays vulnerable, in memory cycles.

Everything here is measured on yaAGC, with other interrupts masked so that they
do not stretch the interval (they can in flight). Delays come from the constant
the request loads; a delay kept in erasable or computed is only named.
"""

from __future__ import annotations

from .. import words as W
from ..lift.program import loc_of_fixed_pseudo
from ..sim import CYCLES_PER_SECOND, Sim
from ..sim.scenarios import _boot, _start_of_request

CS = CYCLES_PER_SECOND / 100          # memory cycles per centisecond


def _ready(prog) -> Sim:
    s = _boot(prog)
    for _ in range(100000):
        if not s.lib.sim_in_isr(s.h):
            return s
        s.run(1)
    raise RuntimeError("interrupt service did not end")


def _until(s: Sim, done, limit: int) -> int | None:
    t0 = s.mct
    for _ in range(limit):
        if done():
            return s.mct - t0
        s.run(1)
    return None


def phase_change_times(an) -> list[dict]:
    """Run every phase-change site; when is each restart word written?"""
    prog, out = an.prog, []
    s0 = _ready(prog)
    s0.lib.sim_mask_interrupts(0)
    try:
        for site in an.sites:
            if site.ret is None:
                continue
            s = s0.clone()
            words = {}
            for up in site.updates:
                g = up.param.group
                for n in (f"PHASE{g}", f"-PHASE{g}", f"TBASE{g}"):
                    if n in prog.erasable_symbols:
                        # different from what the site writes, so that a write shows
                        s.set(n, {"P": 0o17, "-": 0o77760, "T": 0o12345}[n[0]])
                        words[n] = s.get(n)
            s.jump(site.loc)
            t0, when = s.mct, {}
            for _ in range(5000):
                if s.loc == site.ret:
                    break
                s.run(1)
                for n, v in words.items():
                    if n not in when and s.get(n) != v:
                        when[n] = s.mct - t0
            else:
                continue
            out.append({"where": prog.where(site.loc), "loc": site.loc, "total": s.mct - t0, "when": when})
    finally:
        s0.lib.sim_mask_interrupts(-1)
    return out


def request_delay(prog, loc: int, service: str) -> tuple[int | None, str]:
    """(delay in centiseconds or None, what is known about it)."""
    if service in ("NOVAC", "FINDVAC"):
        return 0, "job: until the Executive starts it"
    start = _start_of_request(prog, loc)
    w = prog.word(start)
    if start == loc or w.target is None or service == "LONGCALL":
        return None, "computed at run time"
    if w.target < 0o4000:
        return None, f"read from {prog.erasable_names.get(w.target, oct(w.target))}"
    v = prog.value(loc_of_fixed_pseudo(w.target))
    return (W.to_int(v), "constant") if v is not None else (None, "computed at run time")


def request_windows(an) -> list[dict]:
    """R3 and R10 findings: how long is the requested work unprotected?"""
    prog, out = an.prog, []
    by_where = {prog.where(x.loc): x for x in an.sites}
    for f in an.findings:
        if f.code not in ("R3-unprotected", "R3-window", "R10-pending"):
            continue
        n = an.cfg.nodes[an.cfg.node_at(f.loc)]
        cs, known = request_delay(prog, f.loc, n.callee or "")
        row = {"code": f.code, "where": prog.where(f.loc), "request": f.message.split(":")[0].split(" (delay")[0],
               "delay_cs": cs, "delay": known, "gap_mct": None}
        site = by_where.get(f.detail.get("site") or f.detail.get("dropped_at"))
        ret = next((e.dst[0] for e in n.succ if e.kind == "ret" and e.dst), None)
        if site is not None and ret is not None and site.ret is not None \
                and not f.detail.get("job_switch_between"):
            row["gap_mct"] = _gap(prog, f.loc, ret, site)
        out.append(row)
    return out


def _gap(prog, req: int, ret: int, site) -> int | None:
    """Cycles from the request's return to the end of the phase change after it."""
    s = _ready(prog)
    s.lib.sim_mask_interrupts(0)
    try:
        s.jump(req)
        s.set(0, 100)                          # a one-second delay
        if not s.run_until(ret, 5000):
            return None
        t0 = s.mct
        return s.mct - t0 if s.run_until(site.ret, 5000) else None
    finally:
        s.lib.sim_mask_interrupts(-1)


def abort_window(an) -> dict | None:
    """R7: from the POODOO call to phase 4.35 being in force."""
    prog = an.prog
    ab = an.facts.get("r7", {}).get("abort")
    if not ab:
        return None
    loc = next((l for l, w in prog.words.items() if w.line is not None and w.line.where == ab["from"]), None)
    if loc is None:
        return None
    s = _ready(prog)
    s.lib.sim_mask_interrupts(0)
    try:
        s.set("PHASE4", 0)
        s.set("-PHASE4", 0o77777)
        s.jump(loc)
        t = _until(s, lambda: s.get("PHASE4") == 0o35 and s.get("-PHASE4") == 0o77742, 20000)
    finally:
        s.lib.sim_mask_interrupts(-1)
    return {"from": ab["from"], "mct": t}


def restart_time(an) -> dict:
    """How long a hardware restart takes from the idle P00 state, up to the end of the
    restart code (ENDRSTRT)."""
    prog = an.prog
    s = _boot(prog)
    s.gojam()
    t0 = s.mct
    ok = s.run_until("ENDRSTRT", 10 ** 6) if "ENDRSTRT" in prog.fixed_symbols else False
    if ok:
        return {"mct": s.mct - t0, "to": "ENDRSTRT"}
    s = _boot(prog)
    s.gojam()
    t0 = s.mct
    ok = s.run_until("GOPROG3", 10 ** 6)
    return {"mct": s.mct - t0 if ok else None, "to": "GOPROG3"}


def exposure(an) -> dict:
    times = phase_change_times(an)
    late = {(an.prog.where(f.loc), f.detail["group"]) for f in an.findings if f.code == "R0b-tbase-after-commit"}
    tb = []
    for t in times:
        for where, g in sorted(late):
            if where == t["where"] and f"TBASE{g}" in t["when"] and f"-PHASE{g}" in t["when"]:
                tb.append({"where": where, "group": g, "mct": t["when"][f"TBASE{g}"] - t["when"][f"-PHASE{g}"]})
    tot = sorted(t["total"] for t in times)
    return {"phase_changes": {"timed": len(times), "sites": len(an.sites),
                              "min": tot[0] if tot else None, "median": tot[len(tot) // 2] if tot else None,
                              "max": tot[-1] if tot else None},
            "tbase_late": tb, "tbase_late_found": len(late),
            "torn_name_sites": sum(f.code == "R0c-torn-name" for f in an.findings),
            "requests": request_windows(an), "abort": abort_window(an), "restart": restart_time(an)}
