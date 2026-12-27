"""Command line: agclift asm | diff | lift | restart | datalog | confirm | model | timing | replica | interp."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter


def _main_path(p: str) -> str:
    return os.path.join(p, "MAIN.agc") if os.path.isdir(p) else p


def cmd_asm(args) -> int:
    from .asm.assembler import assemble
    a = assemble(_main_path(args.source))
    for d in a.diags:
        if d.level == "fatal" or args.verbose:
            print(d, file=sys.stderr)
    print(f"{len(a.rope)} words, {a.fatal_count()} fatal errors, {a.passes_run} passes")
    if args.out:
        with open(args.out, "w") as f:
            img = a.image()
            for b, bank in enumerate(img):
                f.write(f"BANK={b:o}\n")
                for i in range(0, len(bank), 8):
                    f.write(" ".join("@    " if w is None else f"{w:05o}" for w in bank[i:i + 8]) + "\n")
        print(f"wrote {args.out}")
    return 1 if a.fatal_count() else 0


def cmd_diff(args) -> int:
    from .asm import rope
    from .asm.assembler import assemble
    a = assemble(_main_path(args.source))
    ref = rope.load_verilog(args.ref) if args.ref.endswith(".v") else rope.load_binsource(args.ref)
    diffs = list(rope.diff(a.image(), ref))
    banks = Counter(b for b, *_ in diffs)
    print(f"{len(diffs)} differing words")
    shown = set()
    for b, o, ours, theirs in diffs:
        if b in shown and not args.all:
            continue
        shown.add(b)
        w = a.rope.get((b, o))
        src = w.line.where if w and w.line else "-"
        print(f"bank {b:02o}: {banks[b]} diffs; first at {rope.fmt_addr(b, o)} ours {ours:05o} ref {theirs:05o}  {src}")
    return 1 if diffs else 0


def cmd_lift(args) -> int:
    from .lift.cfg import CFG
    from .lift.program import Program
    prog = Program.from_source(_main_path(args.source), os.path.basename(os.path.normpath(args.source)))
    cfg = CFG(prog)
    print(json.dumps(cfg.stats(), indent=1))
    return 0


def cmd_confirm(args) -> int:
    from .lift.program import Program
    from .restart.rules import analyze
    from .sim import confirm
    name = os.path.basename(os.path.normpath(args.source))
    an = analyze(Program.from_source(_main_path(args.source), name))
    res = confirm.confirm(an, abort=not args.no_abort)
    os.makedirs(args.out, exist_ok=True)
    md = os.path.join(args.out, f"{name.lower()}_confirm.md")
    js = os.path.join(args.out, f"{name.lower()}_confirm.json")
    confirm.write(res, md, js)
    print(f"checks: {res['summary']}")
    if res.get("abort"):
        print(f"abort: {res['abort']}")
    print(f"wrote {md} and {js}")
    return 0


def cmd_model(args) -> int:
    try:
        import z3  # noqa: F401
    except ImportError:
        print("agclift model needs z3: pip install z3-solver", file=sys.stderr)
        return 2
    from .lift.program import Program
    from .restart.rules import analyze
    from .smt import report
    name = os.path.basename(os.path.normpath(args.source))
    an = analyze(Program.from_source(_main_path(args.source), name), properties=False)
    res = report.model(an, checks=not args.tears_only, yaagc=not args.no_yaagc)
    os.makedirs(args.out, exist_ok=True)
    md = os.path.join(args.out, f"{name.lower()}_model.md")
    js = os.path.join(args.out, f"{name.lower()}_model.json")
    report.write(res, md, js)
    for c in res["checks"]:
        print(f"{c['id']:4} {c['status']:8} {c['title']}")
    print(f"tears: {dict(Counter(r['kind'] for r in res['tears']))}")
    print(f"wrote {md} and {js}")
    return 0


def cmd_timing(args) -> int:
    from .lift.program import Program
    from .restart.rules import analyze
    from .timing import report
    name = os.path.basename(os.path.normpath(args.source))
    an = analyze(Program.from_source(_main_path(args.source), name))
    res = report.timing(an)
    os.makedirs(args.out, exist_ok=True)
    md = os.path.join(args.out, f"{name.lower()}_timing.md")
    js = os.path.join(args.out, f"{name.lower()}_timing.json")
    report.write(res, md, js)
    print(f"races: {dict(Counter(r['verdict'] for r in res['races']))}")
    print(f"wrote {md} and {js}")
    return 0


def cmd_replica(args) -> int:
    from .replica import available, report
    os.makedirs(args.out, exist_ok=True)
    if not args.source:
        if not available():
            print("agclift replica needs Icarus Verilog and scripts/fetch_sources.sh", file=sys.stderr)
            return 2
        name, res = "replica_instructions", report.hardware()
        text = report.hardware_markdown(res)
    else:
        from .lift.program import Program
        from .restart.rules import analyze
        base = os.path.basename(os.path.normpath(args.source))
        an = analyze(Program.from_source(_main_path(args.source), base), properties=False)
        name, res = f"{base.lower()}_replica", report.rope(an, stride=args.stride, gates=not args.no_gates)
        text = report.rope_markdown(res)
        print(f"phase changes: {res['phase_changes']['counts']}")
    md, js = (os.path.join(args.out, name + x) for x in (".md", ".json"))
    report.write(res, text, md, js)
    print(f"wrote {md} and {js}")
    return 0


def cmd_interp(args) -> int:
    from .interp import report
    from .lift.cfg import CFG
    from .lift.program import Program
    name = os.path.basename(os.path.normpath(args.source))
    res = report.interp(CFG(Program.from_source(_main_path(args.source), name)), args.trials)
    os.makedirs(args.out, exist_ok=True)
    md, js = (os.path.join(args.out, f"{name.lower()}_interp{x}") for x in (".md", ".json"))
    report.write(res, md, js)
    c = res["check"]
    print(f"{c['instructions']} interpretive instructions, {c['runs']} runs: {len(c['failed'])} disagree")
    print(f"wrote {md} and {js}")
    return 1 if c["failed"] else 0


def cmd_restart(args) -> int:
    from .lift.program import Program
    from .restart import report
    from .restart.rules import analyze
    name = os.path.basename(os.path.normpath(args.source))
    prog = Program.from_source(_main_path(args.source), name)
    an = analyze(prog)
    if not args.no_datalog:
        from .datalog.export import crosscheck, run
        an.facts["datalog"] = crosscheck(an, run(an))
    os.makedirs(args.out, exist_ok=True)
    md = os.path.join(args.out, f"{name.lower()}_restart.md")
    js = os.path.join(args.out, f"{name.lower()}_restart.json")
    report.write(an, md, js)
    c = Counter(x.code for x in an.findings)
    print(f"{len(an.sites)} phase-change sites; findings: {dict(c)}")
    print(f"wrote {md} and {js}")
    return 0


def cmd_datalog(args) -> int:
    import shutil
    from .datalog.export import RULES, crosscheck, run
    from .lift.program import Program
    from .restart.rules import analyze
    name = os.path.basename(os.path.normpath(args.source))
    an = analyze(Program.from_source(_main_path(args.source), name), properties=False)
    facts = os.path.join(args.out, "facts")
    out = run(an, facts)
    shutil.copy(RULES, os.path.join(args.out, "restart.dl"))
    print(f"wrote facts to {facts} and rules to {os.path.join(args.out, 'restart.dl')}")
    print(f"souffle: souffle -F {facts} -D {args.out} {os.path.join(args.out, 'restart.dl')}")
    for k, v in crosscheck(an, out).items():
        print(f"  {k}: {v}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agclift", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("asm", help="assemble a program (directory with MAIN.agc, or a .agc file)")
    p.add_argument("source")
    p.add_argument("-o", "--out", help="write the rope as a .binsource-style listing")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_asm)
    p = sub.add_parser("diff", help="assemble and compare with a reference rope (.binsource or .v)")
    p.add_argument("source")
    p.add_argument("ref")
    p.add_argument("--all", action="store_true", help="show every differing word")
    p.set_defaults(fn=cmd_diff)
    p = sub.add_parser("lift", help="build the CFG and print statistics")
    p.add_argument("source")
    p.set_defaults(fn=cmd_lift)
    p = sub.add_parser("restart", help="run the restart-safety analysis and write reports")
    p.add_argument("source")
    p.add_argument("-o", "--out", default="reports")
    p.add_argument("--no-datalog", action="store_true", help="skip the Datalog cross-check")
    p.set_defaults(fn=cmd_restart)
    p = sub.add_parser("confirm", help="replay restart findings on the yaAGC core (needs yaAGC sources)")
    p.add_argument("source")
    p.add_argument("-o", "--out", default="reports")
    p.add_argument("--no-abort", action="store_true", help="skip the R7 abort sweep")
    p.set_defaults(fn=cmd_confirm)
    p = sub.add_parser("model", help="model-check the restart code with z3 (needs z3-solver; takes minutes)")
    p.add_argument("source")
    p.add_argument("-o", "--out", default="reports")
    p.add_argument("--tears-only", action="store_true", help="only the per-site tear search (seconds)")
    p.add_argument("--no-yaagc", action="store_true", help="skip the yaAGC replay")
    p.set_defaults(fn=cmd_model)
    p = sub.add_parser("timing", help="time the race windows and restart exposure on yaAGC (needs yaAGC sources)")
    p.add_argument("source")
    p.add_argument("-o", "--out", default="reports")
    p.set_defaults(fn=cmd_timing)
    p = sub.add_parser("replica", help="restarts inside an instruction, on the gate-level replica (needs Icarus "
                       "Verilog); without a source, measure the instructions and alarms")
    p.add_argument("source", nargs="?")
    p.add_argument("-o", "--out", default="reports")
    p.add_argument("--stride", type=int, default=1, help="try every nth time pulse of the replica's phase change")
    p.add_argument("--no-gates", action="store_true", help="only the emulator sweeps")
    p.set_defaults(fn=cmd_replica)
    p = sub.add_parser("interp", help="check the interpretive language's definition against the program's own "
                       "interpreter on yaAGC, and report the mode analysis (needs yaAGC sources)")
    p.add_argument("source")
    p.add_argument("-o", "--out", default="reports")
    p.add_argument("--trials", type=int, default=4, help="random states per instruction and mode")
    p.set_defaults(fn=cmd_interp)
    p = sub.add_parser("datalog", help="export restart facts, run restart.dl, cross-check with the Python analysis")
    p.add_argument("source")
    p.add_argument("-o", "--out", required=True, help="directory for facts/ and restart.dl")
    p.set_defaults(fn=cmd_datalog)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
