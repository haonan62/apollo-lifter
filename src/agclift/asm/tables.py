"""Opcode tables for Block II YUL source.

Values follow the Block II instruction set and interpretive opcode list as
yaYUL assembles them.
"""

from __future__ import annotations

from dataclasses import dataclass

# Parse flags (as in yaYUL).
KPLUS1 = 0x1
EXTENDED = 0x2
PC0, QC0, PC1, PC2, QC1 = 0x4, 0x8, 0x10, 0x20, 0x40
PC3, PC4, QC2, PC5, PC6, QC3, PC7 = 0x80, 0x100, 0x200, 0x400, 0x800, 0x1000, 0x2000
QCNOT0 = 0x4000
FIXED = 0x8000
ERASABLE = 0x10000
ENUMBER = 0x20000

PC_BITS = {PC1: 0o1000, PC2: 0o2000, PC3: 0o3000, PC4: 0o4000, PC5: 0o5000,
           PC6: 0o6000, PC7: 0o7000, QC1: 0o2000, QC2: 0o4000, QC3: 0o6000}

# Basic instructions: name -> (opcode bits, flags).
BASIC: dict[str, tuple[int, int]] = {
    "AD": (0o60000, ENUMBER),
    "ADS": (0o20000, QC3),
    "AUG": (0o20000, EXTENDED | QC2),
    "BZMF": (0o60000, EXTENDED | QCNOT0),
    "BZF": (0o10000, EXTENDED | QCNOT0),
    "CA": (0o30000, ENUMBER),
    "CAE": (0o30000, ERASABLE | ENUMBER),
    "CAF": (0o30000, FIXED | ENUMBER),
    "CCS": (0o10000, QC0 | ENUMBER),
    "CS": (0o40000, ENUMBER),
    "DAS": (0o20000, QC0 | KPLUS1),
    "DCA": (0o30000, EXTENDED | KPLUS1 | ENUMBER),
    "DCS": (0o40000, EXTENDED | KPLUS1 | ENUMBER),
    "DIM": (0o20000, EXTENDED | QC3),
    "DNCHAN": (0o34000, PC0 | ENUMBER),
    "DV": (0o10000, EXTENDED | QC0),
    "DXCH": (0o50000, QC1 | KPLUS1 | ENUMBER),
    "EDRUPT": (0o00000, EXTENDED | PC7),
    "LXCH": (0o20000, QC1 | ENUMBER),
    "INCR": (0o20000, QC2),
    "MASK": (0o70000, 0),
    "MSK": (0o70000, 0),
    "MP": (0o70000, EXTENDED),
    "MSU": (0o20000, EXTENDED | QC0 | ENUMBER),
    "QXCH": (0o20000, EXTENDED | QC1 | ENUMBER),
    "RAND": (0o00000, EXTENDED | PC2 | ENUMBER),
    "READ": (0o00000, EXTENDED | PC0 | ENUMBER),
    "ROR": (0o00000, EXTENDED | PC4 | ENUMBER),
    "RXOR": (0o00000, EXTENDED | PC6 | ENUMBER),
    "SU": (0o60000, EXTENDED | QC0 | ENUMBER),
    "TC": (0o00000, ENUMBER),
    "TCR": (0o00000, ENUMBER),
    "TCF": (0o10000, QCNOT0 | ENUMBER),
    "TS": (0o50000, QC2 | ENUMBER),
    "WAND": (0o00000, EXTENDED | PC3 | ENUMBER),
    "WOR": (0o00000, EXTENDED | PC5 | ENUMBER),
    "WRITE": (0o00000, EXTENDED | PC1 | ENUMBER),
    "XCH": (0o50000, QC3 | ENUMBER),
}

# Implied-address aliases: name -> (operator, operand).
ALIASES: dict[str, tuple[str, str]] = {
    "COM": ("CS", "A"),
    "DCOM": ("DCS", "A"),
    "DDOUBL": ("DAS", "A"),
    "DOUBLE": ("AD", "A"),
    "DTCB": ("DXCH", "Z"),
    "DTCF": ("DXCH", "$4"),
    "EXTEND": ("TC", "$6"),
    "INHINT": ("TC", "$4"),
    "OVSK": ("TS", "A"),
    "RELINT": ("TC", "$3"),
    "RESUME": ("INDEX", "$17"),
    "RETURN": ("TC", "Q"),
    "SQUARE": ("MP", "A"),
    "TCAA": ("TS", "Z"),
    "XLQ": ("TC", "L"),
    "XXALQ": ("TC", "A"),
    "ZL": ("LXCH", "$7"),
    "ZQ": ("QXCH", "$7"),
}


@dataclass(frozen=True)
class Pseudo:
    parser: str | None          # handler name in the assembler, None = no words
    adder: int = 0
    xmask: int = 0
    adder2: int = 0
    xmask2: int = 0
    pinch: bool = False         # may stand in for an interpretive operand
    downlink: bool = False


PSEUDO: dict[str, Pseudo] = {
    "-1DNADR": Pseudo("ECADR", 0, 0o77777, downlink=True),
    "-2CADR": Pseudo("2CADR", 0, 0o77777, 0, 0o77777),
    "-2DNADR": Pseudo("ECADR", 0o4000, 0o77777, downlink=True),
    "-3DNADR": Pseudo("ECADR", 0o10000, 0o77777, downlink=True),
    "-4DNADR": Pseudo("ECADR", 0o14000, 0o77777, downlink=True),
    "-5DNADR": Pseudo("ECADR", 0o20000, 0o77777, downlink=True),
    "-6DNADR": Pseudo("ECADR", 0o24000, 0o77777, downlink=True),
    "-CCS": Pseudo("BASIC:CCS", 0, 0o77777),
    "-DNCHAN": Pseudo("BASIC:DNCHAN", 0, 0o77777, downlink=True),
    "-DNPTR": Pseudo("GENADR", 0o30000, 0o77777, downlink=True),
    "-GENADR": Pseudo("GENADR", 0, 0o77777),
    "=": Pseudo("EQUALS"),
    "=ECADR": Pseudo("NOP"),
    "=MINUS": Pseudo("EQMINUS"),
    "1DNADR": Pseudo("ECADR", downlink=True),
    "2BCADR": Pseudo("2CADR"),
    "2CADR": Pseudo("2CADR"),
    "2DEC": Pseudo("2DEC"),
    "2DEC*": Pseudo("2DEC"),
    "2DNADR": Pseudo("ECADR", 0o4000, downlink=True),
    "2FCADR": Pseudo("2FCADR"),
    "2OCT": Pseudo("2OCT"),
    "3DNADR": Pseudo("ECADR", 0o10000, downlink=True),
    "4DNADR": Pseudo("ECADR", 0o14000, downlink=True),
    "5DNADR": Pseudo("ECADR", 0o20000, downlink=True),
    "6DNADR": Pseudo("ECADR", 0o24000, downlink=True),
    "ADRES": Pseudo("GENADR"),
    "BANK": Pseudo("BANK"),
    "BLOCK": Pseudo("BLOCK"),
    "BBCON": Pseudo("BBCON"),
    "BBCON*": Pseudo("BBCON*"),
    "BNKSUM": Pseudo(None),
    "CADR": Pseudo("CADR", pinch=True),
    "CHECK=": Pseudo("CHECK"),
    "COUNT": Pseudo(None),
    "COUNT*": Pseudo(None),
    "DEC": Pseudo("DEC", pinch=True),
    "DEC*": Pseudo("DEC"),
    "DNCHAN": Pseudo("BASIC:DNCHAN", downlink=True),
    "DNPTR": Pseudo("GENADR", 0o30000, downlink=True),
    "EBANK=": Pseudo("EBANK="),
    "ECADR": Pseudo("ECADR", pinch=True),
    "EQUALS": Pseudo("EQUALS"),
    "ERASE": Pseudo("ERASE"),
    "FCADR": Pseudo("CADR", pinch=True),
    "GENADR": Pseudo("GENADR"),
    "INDEX": Pseudo("INDEX"),
    "NDX": Pseudo("INDEX"),
    "LOC": Pseudo("SETLOC"),
    "MEMORY": Pseudo(None),
    "MM": Pseudo("DEC"),
    "NV": Pseudo("VN", pinch=True),
    "OCT": Pseudo("OCT", pinch=True),
    "OCTAL": Pseudo("OCT", pinch=True),
    "REMADR": Pseudo("GENADR"),
    "SBANK=": Pseudo("SBANK="),
    "SECSIZ": Pseudo("SECSIZ"),
    "SETLOC": Pseudo("SETLOC"),
    "STCALL": Pseudo("STCALL"),
    "STODL": Pseudo("STODL"),
    "STODL*": Pseudo("STODL", 0o4000),
    "STORE": Pseudo("STORE"),
    "STOVL": Pseudo("STOVL"),
    "STOVL*": Pseudo("STOVL", 0o4000),
    "SUBRO": Pseudo(None),
    "VN": Pseudo("VN", pinch=True),
    "XCADR": Pseudo("XCADR", pinch=True),
}

INTERPRETER_STORES = {"STCALL", "STODL", "STODL*", "STORE", "STOVL", "STOVL*"}


@dataclass(frozen=True)
class Interp:
    code: int
    nops: int
    switch: int = 0         # 0 normal, 1 switch (bit) op, 2 shift op
    nnnn: int = 0
    argtypes: tuple[int, int] = (0, 0)


_I = Interp
_M = (1, 0)  # memory-reference operand: the assembler adds 1 to the address

INTERP: dict[str, Interp] = {
    "ABS": _I(0o130, 0), "ABVAL": _I(0o130, 0),
    "ARCCOS": _I(0o050, 0), "ACOS": _I(0o050, 0),
    "ARCSIN": _I(0o040, 0), "ASIN": _I(0o040, 0),
    "AXC,1": _I(0o016, 1), "AXC,2": _I(0o012, 1),
    "AXT,1": _I(0o006, 1), "AXT,2": _I(0o002, 1),
    "BDDV": _I(0o111, 1, 0, 0, _M), "BDDV*": _I(0o113, 1, 0, 0, _M),
    "BDSU": _I(0o155, 1, 0, 0, _M), "BDSU*": _I(0o157, 1, 0, 0, _M),
    "BHIZ": _I(0o146, 1), "BMN": _I(0o136, 1),
    "BOFCLR": _I(0o162, 2, 1, 0o241), "BOF": _I(0o162, 2, 1, 0o341),
    "BOFF": _I(0o162, 2, 1, 0o341), "BOFINV": _I(0o162, 2, 1, 0o141),
    "BOFSET": _I(0o162, 2, 1, 0o041), "BON": _I(0o162, 2, 1, 0o301),
    "BONCLR": _I(0o162, 2, 1, 0o201), "BONINV": _I(0o162, 2, 1, 0o101),
    "BONSET": _I(0o162, 2, 1, 0o001),
    "BOV": _I(0o176, 1), "BOVB": _I(0o172, 1), "BPL": _I(0o132, 1),
    "BVSU": _I(0o131, 1, 0, 0, _M), "BVSU*": _I(0o133, 1, 0, 0, _M),
    "BZE": _I(0o122, 1), "CALL": _I(0o152, 1), "CALRB": _I(0o152, 1),
    "CCALL": _I(0o065, 2, 0, 0, _M), "CCALL*": _I(0o067, 2, 0, 0, _M),
    "CGOTO": _I(0o021, 2, 0, 0, _M), "CGOTO*": _I(0o023, 2, 0, 0, _M),
    "CLEAR": _I(0o162, 1, 1, 0o261), "CLR": _I(0o162, 1, 1, 0o261),
    "CLRGO": _I(0o162, 2, 1, 0o221),
    "COS": _I(0o030, 0), "COSINE": _I(0o030, 0),
    "DAD": _I(0o161, 1, 0, 0, _M), "DAD*": _I(0o163, 1, 0, 0, _M),
    "DCOMP": _I(0o100, 0),
    "DDV": _I(0o105, 1, 0, 0, _M), "DDV*": _I(0o107, 1, 0, 0, _M),
    "DLOAD": _I(0o031, 1, 0, 0, _M), "DLOAD*": _I(0o033, 1, 0, 0, _M),
    "DMP": _I(0o171, 1, 0, 0, _M), "DMP*": _I(0o173, 1, 0, 0, _M),
    "DMPR": _I(0o101, 1, 0, 0, _M), "DMPR*": _I(0o103, 1, 0, 0, _M),
    "DOT": _I(0o135, 1, 0, 0, _M), "DOT*": _I(0o137, 1, 0, 0, _M),
    "DSQ": _I(0o060, 0),
    "DSU": _I(0o151, 1, 0, 0, _M), "DSU*": _I(0o153, 1, 0, 0, _M),
    "EXIT": _I(0o000, 0), "GOTO": _I(0o126, 1),
    "INCR,1": _I(0o066, 1), "INCR,2": _I(0o062, 1),
    "INVERT": _I(0o162, 1, 1, 0o161), "INVGO": _I(0o162, 2, 1, 0o121),
    "ITA": _I(0o156, 1), "ITCQ": _I(0o160, 0),
    "LXA,1": _I(0o026, 1), "LXA,2": _I(0o022, 1),
    "LXC,1": _I(0o036, 1), "LXC,2": _I(0o032, 1),
    "MXV": _I(0o055, 1, 0, 0, _M), "MXV*": _I(0o057, 1, 0, 0, _M),
    "NORM": _I(0o075, 1, 0, 0, _M), "NORM*": _I(0o077, 1, 0, 0, _M),
    "PDDL": _I(0o051, 1, 0, 0, _M), "PDDL*": _I(0o053, 1, 0, 0, _M),
    "PDVL": _I(0o061, 1, 0, 0, _M), "PDVL*": _I(0o063, 1, 0, 0, _M),
    "PUSH": _I(0o170, 0), "ROUND": _I(0o070, 0), "RTB": _I(0o142, 1),
    "RVQ": _I(0o160, 0),
    "SET": _I(0o162, 1, 1, 0o061), "SETGO": _I(0o162, 2, 1, 0o021),
    "SETPD": _I(0o175, 1, 0, 0, _M),
    "SIGN": _I(0o011, 1, 0, 0, _M), "SIGN*": _I(0o013, 1, 0, 0, _M),
    "SIN": _I(0o020, 0), "SINE": _I(0o020, 0),
    "SL": _I(0o115, 1, 2, 0o20202, _M), "SL*": _I(0o117, 1, 2, 0o20202, _M),
    "SLOAD": _I(0o041, 1, 0, 0, _M), "SLOAD*": _I(0o043, 1, 0, 0, _M),
    "SL1": _I(0o024, 0, 0, 0, _M), "SL1R": _I(0o004, 0, 0, 0, _M),
    "SL2": _I(0o064, 0, 0, 0, _M), "SL2R": _I(0o044, 0, 0, 0, _M),
    "SL3": _I(0o124, 0, 0, 0, _M), "SL3R": _I(0o104, 0, 0, 0, _M),
    "SL4": _I(0o164, 0, 0, 0, _M), "SL4R": _I(0o144, 0, 0, 0, _M),
    "SLR": _I(0o115, 1, 2, 0o21202, _M), "SLR*": _I(0o117, 1, 2, 0o21202, _M),
    "SQRT": _I(0o010, 0),
    "SR": _I(0o115, 1, 2, 0o20602, _M), "SR*": _I(0o117, 1, 2, 0o20602, _M),
    "SR1": _I(0o034, 0, 0, 0, _M), "SR1R": _I(0o014, 0, 0, 0, _M),
    "SR2": _I(0o074, 0, 0, 0, _M), "SR2R": _I(0o054, 0, 0, 0, _M),
    "SR3": _I(0o134, 0, 0, 0, _M), "SR3R": _I(0o114, 0, 0, 0, _M),
    "SR4": _I(0o174, 0, 0, 0, _M), "SR4R": _I(0o154, 0, 0, 0, _M),
    "SRR": _I(0o115, 1, 2, 0o21602, _M), "SRR*": _I(0o117, 1, 2, 0o21602, _M),
    "SSP": _I(0o045, 2, 0, 0, _M), "SSP*": _I(0o047, 1, 0, 0, _M),
    "STADR": _I(0o150, 0), "STQ": _I(0o156, 1),
    "SXA,1": _I(0o046, 1), "SXA,2": _I(0o042, 1),
    "TAD": _I(0o005, 1, 0, 0, _M), "TAD*": _I(0o007, 1, 0, 0, _M),
    "TIX,1": _I(0o076, 1), "TIX,2": _I(0o072, 1),
    "TLOAD": _I(0o025, 1, 0, 0, _M), "TLOAD*": _I(0o027, 1, 0, 0, _M),
    "UNIT": _I(0o120, 0),
    "V/SC": _I(0o035, 1, 0, 0, _M), "V/SC*": _I(0o037, 1, 0, 0, _M),
    "VAD": _I(0o121, 1, 0, 0, _M), "VAD*": _I(0o123, 1, 0, 0, _M),
    "VCOMP": _I(0o100, 0), "VDEF": _I(0o110, 0),
    "VLOAD": _I(0o001, 1, 0, 0, _M), "VLOAD*": _I(0o003, 1, 0, 0, _M),
    "VPROJ": _I(0o145, 1, 0, 0, _M), "VPROJ*": _I(0o147, 1, 0, 0, _M),
    "VSL": _I(0o115, 1, 2, 0o20202, _M), "VSL*": _I(0o117, 1, 2, 0o20202, _M),
    "VSL1": _I(0o004, 0, 0, 0, _M), "VSL2": _I(0o024, 0, 0, 0, _M),
    "VSL3": _I(0o044, 0, 0, 0, _M), "VSL4": _I(0o064, 0, 0, 0, _M),
    "VSL5": _I(0o104, 0, 0, 0, _M), "VSL6": _I(0o124, 0, 0, 0, _M),
    "VSL7": _I(0o144, 0, 0, 0, _M), "VSL8": _I(0o164, 0, 0, 0, _M),
    "VSQ": _I(0o140, 0),
    "VSR": _I(0o115, 1, 2, 0o20602, _M), "VSR*": _I(0o117, 1, 2, 0o20602, _M),
    "VSR1": _I(0o014, 0, 0, 0, _M), "VSR2": _I(0o034, 0, 0, 0, _M),
    "VSR3": _I(0o054, 0, 0, 0, _M), "VSR4": _I(0o074, 0, 0, 0, _M),
    "VSR5": _I(0o114, 0, 0, 0, _M), "VSR6": _I(0o134, 0, 0, 0, _M),
    "VSR7": _I(0o154, 0, 0, 0, _M), "VSR8": _I(0o174, 0, 0, 0, _M),
    "VSU": _I(0o125, 1, 0, 0, _M), "VSU*": _I(0o127, 1, 0, 0, _M),
    "VXM": _I(0o071, 1, 0, 0, _M), "VXM*": _I(0o073, 1, 0, 0, _M),
    "VXSC": _I(0o015, 1, 0, 0, _M), "VXSC*": _I(0o017, 1, 0, 0, _M),
    "VXV": _I(0o141, 1, 0, 0, _M), "VXV*": _I(0o143, 1, 0, 0, _M),
    "XAD,1": _I(0o106, 1), "XAD,2": _I(0o102, 1),
    "XCHX,1": _I(0o056, 1), "XCHX,2": _I(0o052, 1),
    "XSU,1": _I(0o116, 1), "XSU,2": _I(0o112, 1),
}


def find_parser(name: str):
    """Pseudo-op, basic instruction or alias entry for an operator, or None."""
    if name in PSEUDO:
        return ("pseudo", PSEUDO[name])
    if name in BASIC:
        return ("basic", BASIC[name])
    if name in ALIASES:
        return ("alias", ALIASES[name])
    return None


def is_pinch(entry) -> bool:
    return entry is not None and entry[0] == "pseudo" and entry[1].pinch
