"""Erasable-memory effects of each CFG node.

Addresses are erasable pseudo-addresses (EB*0400 + offset for banked
erasable). Banked operands use the EBANK= setting the source declared at
that line. INDEX-modified accesses and indexed interpretive operands are
recorded as `ranged`: the base is known, the offset is not.

An interpretive store's width depends on the interpreter's mode, which
`interp.modes` puts on the nodes. Words a store writes in every mode it can be in
are `writes`; words it writes only in some are `maybe_writes`. Without mode
information a node may be in any mode. The interpreter's own registers and the
job's work area (operand addresses below 45, relative to the VAC area) belong to
the job and are not recorded. tests/test_interp.py compares these sets with what
each instruction does in yaAGC.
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

I_STORES = {"STORE", "STODL", "STOVL", "STCALL"}
MODE_WORDS = {-1: 6, 0: 2, 1: 3}     # words of MPAC in vector, DP and TP mode
WORK_AREA = 45
# words read at the operand address
I_READS = {"VLOAD": 6, "PDVL": 6, "VAD": 6, "VSU": 6, "BVSU": 6, "DOT": 6, "VXV": 6, "VPROJ": 6,
           "MXV": 18, "VXM": 18, "DLOAD": 2, "PDDL": 2, "DAD": 2, "DSU": 2, "BDSU": 2, "DMP": 2, "DMPR": 2,
           "DDV": 2, "BDDV": 2, "SIGN": 2, "TLOAD": 3, "TAD": 3, "SLOAD": 1, "CGOTO": 1, "CCALL": 1,
           "LXA": 1, "LXC": 1, "XAD": 1, "XSU": 1, "XCHX": 1}
# jumps: an address in erasable holds the real one (GOTO QSAVE)
I_JUMPS = {"GOTO", "CALL", "CALRB", "BPL", "BMN", "BZE", "BHIZ", "BOV", "BOVB", "TIX"}
I_WRITES = {"SSP", "NORM", "STQ", "ITA", "SXA", "XCHX"}       # one word


@dataclass
class Effects:
    reads: set[int] = field(default_factory=set)
    writes: set[int] = field(default_factory=set)
    maybe_writes: set[int] = field(default_factory=set)
    ranged_reads: set[int] = field(default_factory=set)
    ranged_writes: set[int] = field(default_factory=set)
    channels_written: set[int] = field(default_factory=set)
    approx: bool = False            # the width depends on a mode that is not known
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
    """(erasable address, indexed); None for fixed memory and the job's work area."""
    w = prog.word(oloc)
    if w is None or w.target is None or not WORK_AREA <= w.target < 0o4000:
        return None, False
    return w.target, w.argtype != 0


FLAG_READ_ONLY = {"BON", "BOFF", "BOF"}


def _interp(prog: Program, n: Node, e: Effects) -> None:
    op = n.op.rstrip("*")
    w = prog.word(n.loc)
    modes = n.modes or frozenset(MODE_WORDS)

    def read(oloc, k: int) -> None:
        a, idx = _operand_erasable(prog, oloc)
        if a is not None:
            (e.ranged_reads if idx else e.reads).update(range(a, a + k))

    if op in I_STORES:
        # the store word itself holds the destination (assembled as address + 1)
        if w is not None and w.target is not None and WORK_AREA < w.target <= 0o4000:
            base = w.target - 1
            sure, most = min(MODE_WORDS[m] for m in modes), max(MODE_WORDS[m] for m in modes)
            if w.argtype:
                e.ranged_writes.update(range(base, base + most))
            else:
                e.writes.update(range(base, base + sure))
                e.maybe_writes.update(range(base + sure, base + most))
            e.approx = sure != most
        if op in ("STODL", "STOVL") and n.operands:
            read(n.operands[0], 2 if op == "STODL" else 6)
        elif op == "STCALL":
            read(n.loc + 1, 1)
        return
    if not n.operands:
        return
    if op in I_FLAGOPS:
        ow = prog.word(n.operands[0])
        base = prog.erasable_symbols.get("FLAGWRD0", prog.erasable_symbols.get("STATE"))
        if ow is not None and base is not None:
            flagword = base + ((ow.value >> 8) & 0o77)
            e.reads.add(flagword)
            if op not in FLAG_READ_ONLY:
                e.writes.add(flagword)
        for o in n.operands[1:]:
            read(o, 1)
        return
    op = op.split(",")[0]
    if op in ("VXSC", "V/SC"):               # a vector takes a scalar operand and the other way round
        read(n.operands[0], 2 if modes == {-1} else 6)
        e.approx = len(modes) > 1 and -1 in modes
    elif op in I_READS:
        read(n.operands[0], I_READS[op])
    elif op in I_JUMPS:
        read(n.operands[0], 1)
    if op in I_WRITES:
        a, idx = _operand_erasable(prog, n.operands[0])
        if a is not None:
            (e.ranged_writes if idx else e.writes).add(a)


def all_effects(cfg: CFG) -> dict:
    return {nid: node_effects(cfg.prog, n) for nid, n in cfg.nodes.items()}
