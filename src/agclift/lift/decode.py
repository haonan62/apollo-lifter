"""Decode Block II basic instruction words.

The decoder works from the word alone (plus whether EXTEND preceded it), so it
can be checked against the assembler's record of what was written.
"""

from __future__ import annotations

from dataclasses import dataclass

# Central and special registers (erasable 0..60).
REG_NAMES = {
    0o0: "A", 0o1: "L", 0o2: "Q", 0o3: "EBANK", 0o4: "FBANK", 0o5: "Z", 0o6: "BBANK", 0o7: "ZERO",
    0o10: "ARUPT", 0o11: "LRUPT", 0o12: "QRUPT", 0o15: "ZRUPT", 0o16: "BBRUPT", 0o17: "BRUPT",
    0o20: "CYR", 0o21: "SR", 0o22: "CYL", 0o23: "EDOP",
    0o24: "TIME2", 0o25: "TIME1", 0o26: "TIME3", 0o27: "TIME4", 0o30: "TIME5", 0o31: "TIME6",
}
A, L, Q, EB, FB, Z, BB, ZERO = 0, 1, 2, 3, 4, 5, 6, 7
CYR, SR, CYL, EDOP = 0o20, 0o21, 0o22, 0o23


@dataclass(frozen=True)
class Instr:
    op: str            # canonical mnemonic
    k: int             # address field as encoded (for DXCH/DCA/DCS/DAS: the operand K, not K+1)
    extended: bool
    raw: int

    @property
    def is_double(self) -> bool:
        return self.op in ("DXCH", "DCA", "DCS", "DAS")

    def __str__(self) -> str:
        if self.op in ("INHINT", "RELINT", "EXTEND", "RESUME", "RETURN"):
            return self.op
        return f"{self.op} {self.k:04o}"


def decode(word: int, extended: bool) -> Instr:
    w = word & 0o77777
    op = (w >> 12) & 7
    qc = (w >> 10) & 3
    k12 = w & 0o7777
    k10 = w & 0o1777
    if not extended:
        if op == 0:
            special = {3: "RELINT", 4: "INHINT", 6: "EXTEND"}.get(k12)
            if special:
                return Instr(special, k12, False, w)
            if k12 == Q:
                return Instr("RETURN", Q, False, w)
            return Instr("TC", k12, False, w)
        if op == 1:
            return Instr("CCS", k10, False, w) if qc == 0 else Instr("TCF", k12, False, w)
        if op == 2:
            return [Instr("DAS", (k10 - 1) & 0o1777, False, w), Instr("LXCH", k10, False, w),
                    Instr("INCR", k10, False, w), Instr("ADS", k10, False, w)][qc]
        if op == 3:
            return Instr("CA", k12, False, w)
        if op == 4:
            return Instr("CS", k12, False, w)
        if op == 5:
            if qc == 0:
                if k10 == 0o17:
                    return Instr("RESUME", k10, False, w)
                return Instr("INDEX", k10, False, w)
            return [None, Instr("DXCH", (k10 - 1) & 0o1777, False, w), Instr("TS", k10, False, w),
                    Instr("XCH", k10, False, w)][qc]
        if op == 6:
            return Instr("AD", k12, False, w)
        return Instr("MASK", k12, False, w)
    if op == 0:
        pc = (w >> 9) & 7
        ch = w & 0o777
        return Instr(["READ", "WRITE", "RAND", "WAND", "ROR", "WOR", "RXOR", "EDRUPT"][pc], ch, True, w)
    if op == 1:
        return Instr("DV", k10, True, w) if qc == 0 else Instr("BZF", k12, True, w)
    if op == 2:
        return [Instr("MSU", k10, True, w), Instr("QXCH", k10, True, w),
                Instr("AUG", k10, True, w), Instr("DIM", k10, True, w)][qc]
    if op == 3:
        return Instr("DCA", (k12 - 1) & 0o7777, True, w)
    if op == 4:
        return Instr("DCS", (k12 - 1) & 0o7777, True, w)
    if op == 5:
        return Instr("INDEX", k12, True, w)
    if op == 6:
        return Instr("SU", k10, True, w) if qc == 0 else Instr("BZMF", k12, True, w)
    return Instr("MP", k12, True, w)


# Source operators (after alias expansion) that each canonical mnemonic may come from.
SOURCE_OPS = {
    "TC": {"TC", "TCR", "XLQ", "XXALQ"},
    "RETURN": {"TC", "RETURN"},
    "INHINT": {"INHINT", "TC"},
    "RELINT": {"RELINT", "TC"},
    "EXTEND": {"EXTEND", "TC"},
    "CCS": {"CCS", "-CCS"},
    "TCF": {"TCF", "NOOP"},
    "DAS": {"DAS", "DDOUBL"},
    "LXCH": {"LXCH", "ZL"},
    "INCR": {"INCR"},
    "ADS": {"ADS"},
    "CA": {"CA", "CAE", "CAF", "NOOP"},
    "CS": {"CS", "COM"},
    "INDEX": {"INDEX", "NDX"},
    "RESUME": {"RESUME", "INDEX", "NDX"},
    "DXCH": {"DXCH", "DTCB", "DTCF"},
    "TS": {"TS", "OVSK", "TCAA"},
    "XCH": {"XCH"},
    "AD": {"AD", "DOUBLE"},
    "MASK": {"MASK", "MSK"},
    "READ": {"READ"}, "WRITE": {"WRITE"}, "RAND": {"RAND"}, "WAND": {"WAND"},
    "ROR": {"ROR"}, "WOR": {"WOR"}, "RXOR": {"RXOR"}, "EDRUPT": {"EDRUPT"},
    "DV": {"DV"}, "BZF": {"BZF"}, "MSU": {"MSU"}, "QXCH": {"QXCH", "ZQ"},
    "AUG": {"AUG"}, "DIM": {"DIM"}, "DCA": {"DCA"}, "DCS": {"DCS", "DCOM"},
    "SU": {"SU"}, "BZMF": {"BZMF"}, "MP": {"MP", "SQUARE"},
}


def agrees(instr: Instr, source_op: str) -> bool:
    """Does a decoded instruction match the operator the source used?"""
    return source_op in SOURCE_OPS.get(instr.op, {instr.op})
