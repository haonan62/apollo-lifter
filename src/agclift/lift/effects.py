"""Erasable-memory effects of each CFG node.

Addresses are erasable pseudo-addresses (EB*0400 + offset for banked
erasable). Banked operands use the EBANK= setting the source declared at
that line. INDEX-modified accesses and indexed interpretive operands are
recorded as `ranged`: the base is known, the offset is not.

Interpretive store widths depend on the interpreter's mode (scalar, double,
vector), which is not tracked yet; a store records its base word and the next
one (double precision, the common case) and is marked approximate.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..asm import tables as T
from .cfg import CFG, I_FLAGOPS, Node
from .program import Program

READS_K = {"CA", "CS", "AD", "SU", "MASK", "MP", "DV", "MSU", "CCS", "INDEX", "BZF", "BZMF"}
WRITES_K = {"TS"}
RW_K = {"XCH", "LXCH", "QXCH", "INCR", "AUG", "DIM", "ADS"}
DOUBLE_R = {"DCA", "DCS"}
DOUBLE_RW = {"DXCH", "DAS"}

I_LOADS = {"DLOAD", "VLOAD", "SLOAD", "TLOAD", "PDDL", "PDVL"}
I_STORES = {"STORE", "STODL", "STOVL", "STCALL"}
I_STORE_OPS = {"STQ", "SXA,1", "SXA,2", "ITA"}


@dataclass
class Effects:
    reads: set[int] = field(default_factory=set)
    writes: set[int] = field(default_factory=set)
    ranged_reads: set[int] = field(default_factory=set)
    ranged_writes: set[int] = field(default_factory=set)
    channels_written: set[int] = field(default_factory=set)
    approx: bool = False
    inhint: bool | None = None      # True: INHINT, False: RELINT


def erasable_of(k: int, ebank: int) -> int | None:
    if k >= 0o2000:
        return None
    if k < 0o1400:
        return k
    return ebank * 0o400 + (k - 0o1400)


def node_effects(prog: Program, n: Node) -> Effects:
    e = Effects()
    if n.kind == "basic":
        _basic(prog, n, e)
    else:
        _interp(prog, n, e)
    return e


def _basic(prog: Program, n: Node, e: Effects) -> None:
    w = prog.word(n.loc)
    i = n.instr
    op = i.op
    if op == "INHINT":
        e.inhint = True
        return
    if op == "RELINT":
        e.inhint = False
        return
    if op in ("READ", "RAND", "ROR", "RXOR"):
        return
    if op in ("WRITE", "WAND", "WOR"):
        e.channels_written.add(i.k)
        return
    if op in ("TC", "TCF", "RETURN", "EXTEND", "RESUME", "EDRUPT"):
        return
    addr = erasable_of(i.k, w.ebank)
    if addr is None:
        return
    rng = n.indexed
    rd = e.ranged_reads if rng else e.reads
    wr = e.ranged_writes if rng else e.writes
    if op in READS_K:
        rd.add(addr)
    elif op in WRITES_K:
        wr.add(addr)
    elif op in RW_K:
        rd.add(addr)
        wr.add(addr)
    elif op in DOUBLE_R:
        rd.update((addr, addr + 1))
    elif op in DOUBLE_RW:
        rd.update((addr, addr + 1))
        wr.update((addr, addr + 1))


def _operand_erasable(prog: Program, oloc: int) -> tuple[int | None, bool]:
    w = prog.word(oloc)
    if w is None or w.target is None or w.target >= 0o4000:
        return None, False
    return w.target, w.argtype != 0


FLAG_READ_ONLY = {"BON", "BOFF", "BOF"}


def _interp(prog: Program, n: Node, e: Effects) -> None:
    op = n.op
    w = prog.word(n.loc)
    if op in I_STORES:
        # the store word itself holds the destination (assembled as address + 1)
        if w is not None and w.target is not None and w.target < 0o4000:
            base = w.target - 1
            dst = e.ranged_writes if w.argtype else e.writes
            dst.update((base, base + 1))
            e.approx = True
        if op in ("STODL", "STOVL") and n.operands:
            a, idx = _operand_erasable(prog, n.operands[0])
            if a is not None:
                (e.ranged_reads if idx else e.reads).add(a)
        return
    if op in I_FLAGOPS and n.operands:
        ow = prog.word(n.operands[0])
        base = prog.erasable_symbols.get("FLAGWRD0", prog.erasable_symbols.get("STATE"))
        if ow is not None and base is not None:
            flagword = base + ((ow.value >> 8) & 0o77)
            e.reads.add(flagword)
            if op not in FLAG_READ_ONLY:
                e.writes.add(flagword)
        return
    if op in I_STORE_OPS and n.operands:
        a, idx = _operand_erasable(prog, n.operands[0])
        if a is not None:
            (e.ranged_writes if idx else e.writes).add(a)
        return
    info = T.INTERP.get(op)
    if info is not None and info.argtypes[0] == 1 and n.operands:
        a, idx = _operand_erasable(prog, n.operands[0])
        if a is not None:
            (e.ranged_reads if idx else e.reads).add(a)
            if op in I_LOADS:
                e.reads.add(a + 1)
                e.approx = True


def all_effects(cfg: CFG) -> dict:
    return {nid: node_effects(cfg.prog, n) for nid, n in cfg.nodes.items()}
