"""Check the executable definition (machine) against the flight interpreter on yaAGC.

Every interpretive instruction word of a rope is run as it stands, with its real
operand words, from random states: once by `Machine`, once by the program's own
INTERPRETER code on yaAGC. Afterwards all of erasable memory must agree:

- words the definition writes exactly must be equal (+0 and -0 count as equal);
- an arithmetic result must be within the definition's tolerance of the exact mathematical value;
- no other word may have changed, except the interpreter's own scratch words;
- the next instruction (location and left-over right-hand opcode) must be the same.
"""

from __future__ import annotations

import random
from collections import defaultdict
from fractions import Fraction

from ..asm import tables as T
from ..lift.cfg import CFG
from ..lift.program import BANK_WORDS
from ..sim import Sim
from . import machine as M

# (name, words): the interpreter's temporaries, defined only inside one instruction
SCRATCH = [("INTBIT15", 1), ("ADDRWD", 1), ("POLISH", 1), ("VBUF", 6), ("BUF", 3), ("BUF2", 2), ("MPTEMP", 1),
           ("DOTINC", 1), ("DOTRET", 1), ("MATINC", 1), ("TEM1", 1), ("LOC", 1), ("BANKSET", 1), ("NEWJOB", 1)]

VECTOR_OPS = {"VXV", "DOT", "MXV", "VXM", "VAD", "VSU", "BVSU", "VPROJ", "UNIT", "VSQ", "ABVAL", "VCOMP"}
SCALAR_OPS = {"DAD", "DSU", "BDSU", "TAD", "DMP", "DMPR", "DDV", "BDDV", "NORM", "SQRT", "SIN", "SINE", "COS",
              "COSINE", "ARCSIN", "ASIN", "ARCCOS", "ACOS", "DSQ", "ROUND", "ABS", "DCOMP", "VDEF",
              "SL", "SR", "SLR", "SRR"}


def modes_for(op: str) -> list[int]:
    base = op.rstrip("*")
    if base in VECTOR_OPS or (base.startswith("VS") and base[2:3] in "LR"):
        return [M.VEC]
    if base in SCALAR_OPS or base[:2] in ("SL", "SR") and base[2:3].isdigit():
        return [M.DP, M.TP]
    return [M.VEC, M.DP, M.TP]


def instructions(cfg: CFG):
    """(node, start location, left-over opcode) for every interpretive instruction."""
    prog = cfg.prog
    for nid, n in sorted(cfg.nodes.items()):
        if n.kind != "interp":
            continue
        w = prog.value(n.loc)
        if prog.word(n.loc).kind == "store":
            if not w & 0o40000:                     # else read through the STADR before it
                yield n, n.loc, 0
        elif nid[1] == 0:
            yield n, n.loc, 0
        else:
            yield n, n.loc + len(cfg.nodes[(n.loc, 0)].operands), (M.neg(w) - 1) >> 7


class Checker:
    def __init__(self, cfg: CFG, seed: int = 1):
        self.cfg, self.prog = cfg, cfg.prog
        self.S = S = cfg.prog.erasable_symbols
        self.sim = Sim(self.prog)
        self.sim.power_up(2.0)
        self.sim.clear_log()
        self.sim.lib.sim_mask_interrupts(0)
        self.sim.lib.sim_alarms(1, 0)
        self.rng = random.Random(seed)
        self.scratch = {S[n] + i for n, k in SCRATCH for i in range(k)}
        self.work = S["VAC1USE"] + 1
        L = self.prog.loc
        self.stops = [L("NOIBNKSW"), L("NEWOPS")]
        self.worst: dict[str, Fraction] = {}
        self.where: dict[str, str] = {}

    def close(self) -> None:
        self.sim.lib.sim_mask_interrupts(-1)
        self.sim.lib.sim_alarms(0, 0)

    # --- random states -----------------------------------------------------------
    def number(self, mixed: bool, bits: int | None = None) -> list[int]:
        r = self.rng
        v = r.randrange(1 << (28 if bits is None else max(bits, 1)))
        if bits is None and r.random() < 0.5:
            v >>= r.randrange(27)
        w = [v >> 14, v & 0o37777]
        if mixed:
            return [M.neg(x) if r.random() < 0.5 else x for x in w]
        return [M.neg(x) for x in w] if r.random() < 0.5 else w

    def state(self, op: str, mode: int, node) -> list[int]:
        r, S, F = self.rng, self.S, self.work
        mixed = r.random() < 0.2 and op.rstrip("*") not in (
            "DDV", "BDDV", "V/SC", "NORM", "SQRT", "UNIT", "SIN", "SINE", "COS", "COSINE", "ASIN", "ARCSIN",
            "ACOS", "ARCCOS", "ROUND")
        # vectors in range: every component below 1/2 so that lengths stay below 1
        bits = 27 - r.randrange(10) if op.rstrip("*") in VECTOR_OPS | {"V/SC"} and r.random() < 0.9 else None
        mem = self.sim.dump()
        for a in range(0o61, 0o3777, 2):
            mem[a:a + 2] = self.number(mixed, bits)
        base = self.S["MPAC"]
        for d in (0, 3, 5):
            mem[base + d:base + d + 2] = self.number(mixed, bits)
        mem[base + 2] = mem[base + 2] & 0o37777 | (mem[base + 1] & 0o40000 if mode != M.VEC else 0)
        if mode == M.DP and r.random() < 0.8:
            mem[base + 2] = 0
        mem[S["NEWJOB"]] = 0
        mem[S["FIXLOC"]] = F
        mem[S["MODE"]] = M.W.from_int(mode)
        mem[S["OVFIND"]] = 0 if op not in ("BOV", "BOVB") else r.randrange(2)
        mem[S["PUSHLOC"]] = F + 2 * r.randrange(6, 13)
        for i in range(4):
            mem[F + M.X1 + i] = M.W.from_int(r.randrange(-20, 21))
        # a return address: some interpretive instruction in the same half of the rope
        mem[F + M.QPRET] = self.fcadr(node.loc)
        if op.rstrip("*").replace("AR", "A").replace("INE", "IN") in ("ASIN", "ACOS", "ARCCOS", "ARCSIN", "ACCOS", "ACSIN"):
            mem[base] = M.neg(mem[base] & 0o17777) if mem[base] & 0o40000 else mem[base] & 0o17777
            if mem[base + 1] & 0o40000 and not mem[base] & 0o40000:
                mem[base + 1] = M.neg(mem[base + 1])
        if op == "SQRT":
            for d in range(3):
                mem[base + d] &= 0o37777
        return mem

    @staticmethod
    def fcadr(loc: int) -> int:
        b = loc // BANK_WORDS
        return (b - 8 if b >= 0o40 else b) * BANK_WORDS + loc % BANK_WORDS

    def aim(self, mem: list[int], node, loc: int, second: int) -> None:
        """Choose index registers, indirect addresses and operand signs that make sense."""
        r, S, F, prog = self.rng, self.S, self.work, self.prog
        if node.op.rstrip("*") in ("CGOTO", "CCALL"):      # a small index into the table
            w = prog.word(node.operands[0])
            mem[M.Machine(prog, mem, loc).polish_erasable(w.value - 1)] = r.randrange(0, 4)
        for t in range(40):
            m = M.Machine(prog, list(mem), loc, second)
            try:
                s = m.step()
            except (M.Undefined, IndexError):
                s = None
            bad = s is None or not self.fair(s)
            if not bad:
                return
            for o in node.operands or [loc]:
                w = prog.word(o)
                if w is None:
                    continue
                if w.argtype:                       # indexed: aim it somewhere harmless
                    a = (M.neg(w.value) if w.value & 0o40000 else w.value) - 1
                    if a < 0o4000:
                        to = r.choice([r.randrange(0, 24), r.randrange(0o2000, 0o3700)])
                        mem[F + M.X1 + w.argtype - 1] = M.W.from_int(a - to)
                    else:
                        mem[F + M.X1 + w.argtype - 1] = M.W.from_int(r.randrange(-6, 7))
                if w.kind == "interp_operand" and w.value < 0o4000:
                    a = M.Machine(prog, mem, loc).polish_erasable(w.value)
                    if node.op in ("GOTO", "CALL", "STCALL", "BZE", "BPL", "BMN", "BHIZ", "BOV") or \
                            node.op.startswith("TIX") or "GO" in node.op or node.op.startswith("BO"):
                        mem[a] = self.fcadr(node.loc)
            if node.kind == "interp" and prog.word(node.loc).kind == "store" and prog.word(node.loc).argtype:
                w = prog.word(node.loc)
                mem[F + M.X1 + w.argtype - 1] = M.W.from_int(((w.value - 1) & 0o3777) - r.randrange(0o2000, 0o3700))
            if t > 5:                               # numbers out of range: draw them again
                mem[F:F + 24] = [w for _ in range(12) for w in self.number(False, r.randrange(18, 27))]
                b = S["MPAC"]
                k = r.randrange(20, 28)
                for d in (0, 3, 5):
                    mem[b + d:b + d + 2] = self.number(False, k)
                if s is not None and s.ea is not None or s is None:
                    e = m.s.ea
                    if e is not None and e >= 0o100 and not set(range(e, e + 18)) & self.vital():
                        k = r.randrange(14, 28)
                        for i in range(0, 18, 2):
                            mem[e + i:e + i + 2] = self.number(False, k)

    def vital(self) -> set[int]:
        S, F = self.S, self.work
        return {S[n] for n in ("NEWJOB", "FIXLOC", "MODE", "PUSHLOC", "LOC", "BANKSET")} | set(range(F + 38, F + 43))

    def fair(self, s: M.Step) -> bool:
        """The instruction leaves the interpreter's own words alone (a random index may not)."""
        own = {self.S[n] for n in ("NEWJOB", "FIXLOC", "LOC", "BANKSET")}
        if s.op[-1:] == "*" and s.ea is not None and any(s.ea <= self.S[n] < s.ea + 18 for n in ("PUSHLOC", "MODE", "OVFIND")):
            return False
        return not any(a in own or a < 0o61 or a > 0o3777 for a in s.writes | s.reads) and \
            not ((s.reads | s.writes) & (self.scratch - own))

    def in_cfg(self, node, out) -> bool:
        """The lifter's graph has an edge for this transfer (or knows it is computed)."""
        if out[0] == "return":
            return any(e.kind == "return" for e in node.succ)
        if self.prog.word(node.loc).operator == "STADR" or node.op == "STADR":
            return out[0] in ("goto", "call") or any(True for _ in node.succ)      # the store is a node of its own
        if out[0] == "next" and out[2]:
            dst = (node.loc, 1)
        else:
            dst = (out[1], 0)
        if any(nid == node.id and e.dst == dst for nid, e in self.cfg.pruned):
            return True                               # into a word that is no instruction: `stray_jumps`
        return any(e.dst == dst or e.kind == "computed" or (e.dst is None and out[0] != "next") for e in node.succ)

    # --- one comparison ------------------------------------------------------------------
    def run(self, node, loc: int, second: int, mode: int) -> str | None:
        """None if both agree; "skipped: ..." if no defined state was found; else the difference."""
        S, sim, prog = self.S, self.sim.clone(), self.prog
        mem = self.state(node.op, mode, node)
        self.aim(mem, node, loc, second)
        m = M.Machine(prog, list(mem), loc, second)
        try:
            s = m.step()
        except (M.Undefined, IndexError) as ex:
            return f"skipped: {ex}"
        if not self.fair(s):
            return "skipped: operand overlaps the interpreter's own words"
        bank = loc // BANK_WORDS
        fb = self.fcadr(bank * BANK_WORDS)
        mem[S["LOC"]] = (loc % BANK_WORDS) + (0o2000 if bank not in (2, 3) else bank * 0o2000)
        mem[S["BANKSET"]] = fb
        mem[S["INTBIT15"]] = fb & 0o40000
        # a jump into a bank sets the superbank bit of channel 7
        sim.jump(node.loc if m.sup is None else (0o40 if m.sup else 0o30) * BANK_WORDS, 0)
        sim.jump(self.stops[1] if second == 0 else self.stops[0], 0)
        sim.load(mem)
        sim.set(0o23, second)                       # EDOP as its editing leaves it
        sim.set(6, fb)
        sim.set(4, fb)
        sim.set(3, 0)
        want = s.out
        if not self.in_cfg(node, want):
            return f"{s.op}: goes to {want}, which is no edge of the control-flow graph"
        got = sim.run_stops(self.stops + ([want[1]] if want[0] == "basic" else []), 60000)
        if got is None:
            return f"{s.op}: the flight interpreter did not finish"
        after = sim.dump()
        # where next
        if want[0] == "basic":
            if got != want[1]:
                return f"{s.op}: expected to go to basic code"
        else:
            left = after[0o23] if got == self.stops[0] else 0
            l = after[S["LOC"]]
            at = self.rope_loc(l, after[S["BANKSET"]], bool(want[1] >= 0o40 * BANK_WORDS))
            if got == self.stops[0] and not left:
                at += 1
            exp = want[1]
            if (at, left) != (exp, want[2]):
                return f"{s.op}: next is {prog.where(at)} ({left}), expected {prog.where(exp)} ({want[2]})"
        loose = set(s.junk)
        for a, n, x, tol in s.approx:
            if a in s.junk or any(m.mem[a + i] != w for i, w in enumerate(M.enc(self.clip(x, n), n))):
                continue                                  # overwritten later in the instruction
            loose.update(range(a, a + n))
            err = abs(M.dec(after[a:a + n]) - x)
            if n == 3:
                err /= M.HALFW                      # quote errors in DP units
            key = s.op.split()[0].rstrip("*")
            if err > self.worst.get(key, -1):
                self.worst[key], self.where[key] = err, prog.where(node.loc)
            if err > tol:
                return f"{s.op}: {float(M.dec(after[a:a + n]))} for {float(x)} (last-word units)"
        for a in range(0o61, 0o4000):
            if a in loose or a in self.scratch:
                continue
            if a == S["OVFIND"] and after[a] and m.mem[a]:
                continue                                  # set: +1 or -1, only "not zero" matters
            if after[a] != m.mem[a] and not (a in s.writes and {after[a], m.mem[a]} == {0, M.M15}):
                if a in s.writes and self.same_number(a, after, m.mem, s):
                    continue
                nm = prog.erasable_names.get(a, oct(a))
                return f"{s.op}: {nm} is {after[a]:05o}, expected {m.mem[a]:05o}" + \
                    ("" if a in s.writes else " (not written by the definition)")
        return None

    def same_number(self, a, x, y, s) -> bool:
        """Sums and NORM fix the value of MPAC's pairs, not how its words share the sign."""
        b = self.S["MPAC"]
        for at, n in ((b, 3), (b, 2), (b + 3, 2), (b + 5, 2)):
            if at <= a < at + n and M.dec(x[at:at + n]) == M.dec(y[at:at + n]):
                return True
        return False

    @staticmethod
    def clip(x, n):
        lim = M.HALFW ** n
        return max(-lim + 1, min(lim - 1, M.rnd(x)))

    @staticmethod
    def rope_loc(l: int, bankset: int, sup: bool) -> int:
        if l >= 0o4000:
            return l
        b = bankset >> 10
        return (b + (8 if b >= 0o30 and sup else 0)) * BANK_WORDS + (l & 0o1777)


def stray_jumps(cfg: CFG) -> list[dict]:
    """Interpretive transfers to a word the source does not mean as an instruction, and what
    the interpreter makes of that word."""
    out = []
    for nid, e in cfg.pruned:
        n, prog = cfg.nodes[nid], cfg.prog
        w = prog.word(e.dst[0])
        if n.kind != "interp" or e.kind == "ret" or w is None:
            continue
        S, mem = prog.erasable_symbols, [0] * 0o4000
        mem[S["FIXLOC"]] = mem[S["PUSHLOC"]] = S["VAC1USE"] + 1
        mem[S["PUSHLOC"]] += 12
        m = M.Machine(prog, mem, e.dst[0])
        try:
            runs = m.step().op
        except (M.Undefined, IndexError):
            runs = m.s.op if m.s is not None else "?"
        out.append({"where": prog.where(n.loc), "op": n.op, "to": prog.where(e.dst[0]), "loc": e.dst[0],
                    "word": f"{w.value:05o}", "source": f"{w.operator} {w.operand}".strip(), "runs_as": runs})
    return out


def check(cfg: CFG, trials: int = 3, seed: int = 1, only=None) -> dict:
    """Run every interpretive instruction `trials` times in each mode it can sensibly be in."""
    c = Checker(cfg, seed)
    ops: dict[str, dict] = defaultdict(lambda: {"instructions": 0, "runs": 0, "skipped": 0})
    failed, untested = [], []
    try:
        for node, loc, second in instructions(cfg):
            if only and node.op not in only:
                continue
            row = ops[node.op]
            row["instructions"] += 1
            ran = 0
            for mode in modes_for(node.op):
                for _ in range(trials):
                    r = c.run(node, loc, second, mode)
                    if r is None:
                        ran += 1
                    elif r.startswith("skipped"):
                        row["skipped"] += 1
                        why = r
                    else:
                        ran += 1
                        failed.append({"where": cfg.prog.where(node.loc), "op": node.op, "mode": mode, "why": r})
            row["runs"] += ran
            if not ran:
                untested.append({"where": cfg.prog.where(node.loc), "op": node.op, "why": why})
    finally:
        c.close()
    return {"program": cfg.prog.name, "instructions": sum(r["instructions"] for r in ops.values()),
            "runs": sum(r["runs"] for r in ops.values()), "ops": dict(sorted(ops.items())),
            "failed": failed, "untested": untested,
            "error": {k: {"worst": round(float(v), 3), "where": c.where[k]} for k, v in sorted(c.worst.items())}}
