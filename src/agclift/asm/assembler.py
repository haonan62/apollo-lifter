"""A Block II YUL assembler that keeps full provenance for every rope word.

The goal is a rope that matches the published listings word for word, so the
line-by-line behaviour reproduces yaYUL's (including its multi-pass symbol
resolution and its quirks). Each emitted word records the source line, what
kind of word it is (basic instruction, interpretive opcode pair, interpretive
operand, store code, constant, address constant, checksum) and the operator.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .. import words as W
from . import tables as T
from .address import Addr, constant, get_oct_or_dec, inc_pc, pseudo_to_struct, reg
from .source import SourceLine, read_program, split_line

NBANKS = 0o44
BANK_WORDS = 0o2000


# --- provenance -----------------------------------------------------------------

@dataclass
class WordInfo:
    value: int
    kind: str                 # basic | interp_op | interp_operand | store | const | adrcon | downlink | bugger
    line: SourceLine | None
    operator: str = ""
    operand: str = ""
    index_in_line: int = 0    # 0 or 1 for two-word emissions
    extend: bool = False      # basic: preceded by EXTEND
    indexed: bool = False     # basic: preceded by INDEX
    interp: tuple[str, ...] = ()   # interp_op: the opcode names (1 or 2)
    slot: int = -1            # interp_operand: which operand of the pending opcode word
    ebank: int = 0            # EBANK= setting in force (for erasable operands)
    sbank: int = 0
    target: int | None = None # pseudo-address the operand resolved to, if any
    argtype: int = 0          # interpretive index register (,1 or ,2) used by the operand


@dataclass
class Diagnostic:
    line: SourceLine
    level: str
    message: str

    def __str__(self) -> str:
        return f"{self.line.where}: {self.level}: {self.message}"


@dataclass
class Symbol:
    name: str
    value: Addr
    line: SourceLine | None
    kind: str = "label"   # label | variable | constant


@dataclass
class EBank:
    oneshot: bool = False
    current: Addr = field(default_factory=lambda: Addr(invalid=True))
    last: Addr = field(default_factory=lambda: Addr(invalid=True))

    def copy(self) -> "EBank":
        return EBank(self.oneshot, self.current.copy(), self.last.copy())


@dataclass
class SBank:
    oneshot: bool = False
    current: int = 0
    last: int = 0

    def copy(self) -> "SBank":
        return SBank(self.oneshot, self.current, self.last)


@dataclass
class In:
    pc: Addr
    label: str = ""
    false_label: str = ""
    operator: str = ""
    operand: str = ""
    mod1: str = ""
    mod2: str = ""
    extra: str = ""
    alias: str = ""
    extend: int = 0
    index_valid: bool = False
    ebank: EBank = field(default_factory=EBank)
    sbank: SBank = field(default_factory=SBank)


@dataclass
class Out:
    pc: Addr
    words: list[int] = field(default_factory=lambda: [0, 0])
    nwords: int = 0
    label_value: Addr | None = None
    extend: int = 0
    index_valid: bool = False
    ebank: EBank = field(default_factory=EBank)
    sbank: SBank = field(default_factory=SBank)
    equals: bool = False
    target: int | None = None


ILLEGAL = 0


# --- number parsing helpers ------------------------------------------------------

_STRTOD = re.compile(r"^\s*[+-]?(\d+\.?\d*([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?)")


def strtod(s: str) -> float:
    m = _STRTOD.match(s)
    return float(m.group(0)) if m else 0.0


def scale_factor(s: str) -> float:
    if not s:
        return 1.0
    if s[0] in "EB":
        m = re.match(r"^[+-]?\d+", s[1:])
        n = int(m.group(0)) if m else 0
        return 10.0 ** n if s[0] == "E" else 2.0 ** n
    return 1.0


def fuzzed_is_int(x: float) -> bool:
    r = abs(math.fmod(x, 1.0))
    return r < 1e-10 or r > 1.0 - 1e-10


def c_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def c_mod(a: int, b: int) -> int:
    return a - b * c_div(a, b)


# --- the assembler ------------------------------------------------------------------

class Assembler:
    def __init__(self, main_path: str, max_passes: int = 10):
        self.lines = read_program(main_path)
        self.max_passes = max_passes
        self.symbols: dict[str, Symbol] = {}
        self.rope: dict[tuple[int, int], WordInfo] = {}
        self.diags: list[Diagnostic] = []
        self.used_in_bank = [0] * NBANKS
        self.prior_used = [0] * NBANKS
        self.passes_run = 0

    # ---- driver ----

    def assemble(self) -> "Assembler":
        self._predeclare()
        last_unresolved = self._unresolved()
        for i in range(1, self.max_passes + 1):
            changed = self._pass(final=False)
            k = self._unresolved()
            if (k == 0 or k >= last_unresolved) and changed == 0:
                self._pass(final=True)
                break
            last_unresolved = k
        else:
            self._pass(final=True)
        self._checksums()
        return self

    def _unresolved(self) -> int:
        return sum(1 for s in self.symbols.values() if s.value.invalid)

    def _predeclare(self) -> None:
        # Labels are known (unresolved) before pass 1, so forward references are
        # recognised as symbols rather than unknown names.
        for ln in self.lines:
            f = split_line(ln.text)
            if f.label and f.label not in self.symbols:
                self.symbols[f.label] = Symbol(f.label, Addr(invalid=True), ln)
        for name, a in (("$3", reg(3)), ("$4", reg(4)), ("$5", reg(5)), ("$6", reg(6)),
                        ("$7", reg(7)), ("$17", reg(0o17))):
            self.symbols[name] = Symbol(name, a, None, "register")

    def _define(self, name: str, value: Addr, line: SourceLine, kind: str) -> None:
        old = self.symbols.get(name)
        if old is not None and not old.value.invalid and old.value != value and self._pass_defined.get(name):
            # defined twice in one pass: keep the first, like a duplicate symbol
            self._diag(line, "warning", f"symbol {name} redefined")
            return
        if old is None or old.value != value:
            self._changed += 1
        self.symbols[name] = Symbol(name, value.copy(), line, kind)
        self._pass_defined[name] = True

    def _diag(self, line: SourceLine, level: str, msg: str) -> None:
        if self._final:
            self.diags.append(Diagnostic(line, level, msg))

    # ---- one pass ----

    def _pass(self, final: bool) -> int:
        self._final = final
        self._changed = 0
        self._pass_defined: dict[str, bool] = {}
        self.passes_run += 1
        self.prior_used = list(self.used_in_bank)
        self.used_in_bank = [0] * NBANKS
        if final:
            self.rope = {}
            self.diags = []
        self.num_iops = 0
        self.raw_iops = 0
        self.nnnn = [0, 0, 0, 0]
        self.switch_inc = [0, 0, 0, 0]
        self.pending_iops: tuple[str, ...] = ()
        self.stadr_invert = 0

        prev = Out(pc=Addr(invalid=True))
        prev.ebank = EBank(False, Addr(invalid=True), Addr(invalid=True))
        prev.sbank = SBank()
        for ln in self.lines:
            prev = self._line(ln, prev)
        return self._changed

    def _line(self, ln: SourceLine, prev: Out) -> Out:
        self.opcode_offset = 0
        self.argtype = 0
        pinch = False
        self._cur = ln
        self._kind, self._interp_names, self._slot = "", (), -1
        self._pinch_slot = -1
        inp = In(pc=prev.pc.copy(), extend=prev.extend, index_valid=prev.index_valid,
                 ebank=prev.ebank.copy(), sbank=prev.sbank.copy())
        out = Out(pc=Addr(invalid=True), ebank=inp.ebank.copy(), sbank=inp.sbank.copy())

        f = split_line(ln.text)
        toks = f.tokens
        inp.label, inp.false_label = f.label, f.false_label
        if f.first_col == -1:            # a lone "+n" offset: operand only
            inp.operand = toks[0]
        elif toks or f.label or f.false_label:
            i = 0
            tok = toks[0] if toks else ""
            no_operator = not (len(f.code) >= 16 and tok and f.code[16:].startswith(tok))
            imatch = None if (no_operator or not tok) else T.INTERP.get(tok)
            match = T.find_parser(tok) if tok else None
            if self.num_iops and not imatch and not match:
                inp.operator = ""
            elif match and self.num_iops and i + 1 >= len(toks):
                match = None
                inp.operator = ""
            elif match and T.is_pinch(match) and self.num_iops:
                self.num_iops -= 1
                pinch = True
                self._pinch_slot = self.raw_iops - self.num_iops - 1
                if i < len(toks):
                    inp.operator = toks[i]
                    i += 1
            else:
                self.num_iops = 0
                if i < len(toks):
                    inp.operator = toks[i]
                    i += 1
            rest = toks[i:] + ["", "", "", ""]
            inp.operand, inp.mod1, inp.mod2, inp.extra = rest[0], rest[1], rest[2], rest[3]

        if not inp.operand and inp.operator == "TC":
            inp.operand = "-0"

        if not inp.operator and not self.num_iops:
            out.pc = inp.pc
            out.extend = inp.extend
            out.index_valid = inp.index_valid
        else:
            out = self._dispatch(ln, inp, out, pinch)

        return self._write(ln, inp, out)

    def _dispatch(self, ln: SourceLine, inp: In, out: Out, pinch: bool) -> Out:
        if inp.operator == "NOOP" and not self.num_iops:
            if inp.operand:
                self._diag(ln, "warning", "extra fields in line")
            if inp.pc.erasable:
                inp.operator, inp.operand = "CA", "A"
            else:
                inp.operator, inp.operand = "TCF", "+1"
            inp.alias = "NOOP"
        while True:
            imatch = T.INTERP.get(inp.operator)
            if imatch:
                return self._interp_opcode(ln, inp, out, imatch)
            if self.num_iops and not pinch:
                if not inp.operator and not inp.operand:
                    out.pc = inp.pc
                    return out
                if not inp.operator:
                    out.nwords = 1
                    self._interp_operand(inp, out)
                    self.num_iops -= 1
                    out.pc = inc_pc(inp.pc, out.nwords)
                    return out
                self._diag(ln, "fatal", "missing interpretive operands")
                self.num_iops = 0
                out.nwords = 1
                out.words[0] = 0
                out.pc = inc_pc(inp.pc, 1)
                return out
            match = T.find_parser(inp.operator)
            if match is None:
                num = get_oct_or_dec(inp.operator)
                if num is not None:
                    return self._numeric_opcode(inp, out, num)
                self._diag(ln, "fatal", f'unrecognized opcode/pseudo-op "{inp.operator}"')
                out.pc = inc_pc(inp.pc, 1)
                return out
            kind, entry = match
            if kind == "alias":
                if inp.operand:
                    self._diag(ln, "warning", "extra fields are present")
                inp.alias = inp.operator
                inp.operator, inp.operand = entry
                inp.mod1 = inp.mod2 = ""
                continue
            if kind == "pseudo" and entry.parser is None:
                out.pc = inp.pc
                return out
            if kind == "basic":
                opcode, flags = entry
                self._general(inp, out, opcode, flags)
                adder = xmask = adder2 = xmask2 = 0
                pname = "BASIC"
            else:
                pname = entry.parser
                if pname.startswith("BASIC:"):
                    opcode, flags = T.BASIC[pname[6:]]
                    self._general(inp, out, opcode, flags)
                else:
                    getattr(self, "_p_" + pname.replace("=", "_eq").replace("*", "_star"))(inp, out)
                adder, xmask, adder2, xmask2 = entry.adder, entry.xmask, entry.adder2, entry.xmask2
            w0 = out.words[0]
            out.words[0] = (out.words[0] + self.opcode_offset) & W.MASK15
            if (out.words[0] & 0o40000) and not (w0 & 0o40000):
                out.words[0] -= 1
            out.words[0] = ((out.words[0] + adder) ^ xmask)
            out.words[1] = ((out.words[1] + adder2) ^ xmask2)
            if inp.ebank.oneshot and pname in ("BBCON", "BBCON*", "2CADR"):
                out.ebank.current = inp.ebank.last.copy()
            if inp.sbank.oneshot and pname in ("BBCON", "BBCON*", "2CADR"):
                out.sbank.current = inp.sbank.last
            if pname != "EBANK=":
                out.ebank.oneshot = False
            if pname != "SBANK=":
                out.sbank.oneshot = False
            return out

    def _write(self, ln: SourceLine, inp: In, out: Out) -> Out:
        if self.stadr_invert and out.nwords > 0:
            if self.stadr_invert == 1:
                out.words[0] = ~out.words[0] & W.MASK15
            self.stadr_invert -= 1
        self._update_bank_counts(out.pc)
        if 0o30 <= out.pc.fb <= 0o37 and out.nwords > 0 and not out.pc.invalid:
            out.sbank.current = 4 if out.pc.super_ else 3
        if inp.label and not out.equals and inp.operator not in ("MEMORY", "CHECK="):
            kind = "variable" if inp.operator in ("ERASE", "DEC", "DEC*", "2DEC", "2DEC*", "OCT") else "label"
            self._define(inp.label, inp.pc, ln, kind)
        if self._final and out.nwords > 0:
            slot = inp.pc.rope_slot()
            if slot is not None:
                bank, off = slot
                for k in range(out.nwords):
                    self.rope[(bank, (off + k) & 0o1777)] = self._info(ln, inp, out, k)
        return out

    def _info(self, ln: SourceLine, inp: In, out: Out, k: int) -> WordInfo:
        v = out.words[k] & W.MASK15
        op = inp.alias or inp.operator
        if self._kind == "interp_op":
            kind = "interp_op"
        elif self._pinch_slot >= 0:
            # a constant (CADR, DEC, OCT...) standing in for an interpretive operand
            kind = "interp_operand"
            self._slot, self._interp_names = self._pinch_slot, self.pending_iops
        elif self._kind == "interp_operand":
            kind = "interp_operand"
        elif op in T.INTERPRETER_STORES:
            kind = "store"
        elif op in T.PSEUDO and T.PSEUDO[op].downlink:
            kind = "downlink"
        elif op in T.BASIC or op in T.ALIASES or op in ("INDEX", "NDX", "NOOP", "-CCS") or self._kind == "basic":
            kind = "basic"
        elif op in ("OCT", "OCTAL", "2OCT", "DEC", "DEC*", "2DEC", "2DEC*", "MM", "VN", "NV"):
            kind = "const"
        else:
            kind = "adrcon"
        cur = inp.ebank.current
        eb = cur.sreg // 0o400 if (not cur.invalid and cur.sreg < 0o1400) else cur.eb
        return WordInfo(v, kind, ln, op, inp.operand, k, extend=bool(inp.extend),
                        indexed=inp.index_valid, interp=self._interp_names, slot=self._slot,
                        ebank=eb, sbank=inp.sbank.current, target=out.target,
                        argtype=self.argtype)

    def _update_bank_counts(self, pc: Addr) -> None:
        if pc.invalid or not pc.address or not pc.fixed or pc.overflow:
            return
        if pc.banked:
            count = pc.sreg - 0o2000
            bank = pc.fb + 0o10 * pc.super_
        elif pc.unbanked:
            if 0o4000 <= pc.sreg < 0o6000:
                count, bank = pc.sreg - 0o4000, 2
            elif 0o6000 <= pc.sreg < 0o10000:
                count, bank = pc.sreg - 0o6000, 3
            else:
                return
        else:
            return
        if 0 <= bank < NBANKS and count > self.used_in_bank[bank]:
            self.used_in_bank[bank] = count

    # ---- symbol lookup ----

    def _fetch(self, pc: Addr, operand: str, mod1: str) -> Addr | None:
        """Symbol plus optional numeric offset; a bare number is relative to pc."""
        if operand == "":
            return pc.copy()
        n = get_oct_or_dec(operand)
        if n is not None:
            return inc_pc(pc, n)
        sym = self.symbols.get(operand)
        if sym is None:
            return None
        v = sym.value.copy()
        off = get_oct_or_dec(mod1)
        if off is not None:
            v = pseudo_to_struct(sym.value.value + off)
        return v

    # ---- interpretive code ----

    _kind = ""
    _interp_names: tuple[str, ...] = ()
    _slot = -1

    def _interp_opcode(self, ln: SourceLine, inp: In, out: Out, imatch: T.Interp) -> Out:
        if inp.operator == "STADR" or inp.operand == "STADR":
            self.stadr_invert = 2
        self.num_iops = 0
        imatch2 = None
        names = (inp.operator,)
        if inp.operand:
            imatch2 = T.INTERP.get(inp.operand)
            if imatch2 is None:
                self._diag(ln, "fatal", f'unrecognized interpretive opcode "{inp.operand}"')
            else:
                names = (inp.operator, inp.operand)
        out.nwords = 1
        slots = []
        for m in (imatch, imatch2):
            if m and m.nops:
                slots.append((m.argtypes[0], m.nnnn))
                if m.nops > 1:
                    slots.append((m.argtypes[1], 0))
        for k, (inc, nn) in enumerate(slots):
            self.switch_inc[k] = inc
            self.nnnn[k] = nn
        self.num_iops = self.raw_iops = len(slots)
        self.pending_iops = names
        w = (imatch.code + 1) & 0o177
        if imatch2:
            w |= ((imatch2.code + 1) << 7) & 0o37600
        out.words[0] = ~w & W.MASK15
        out.pc = inc_pc(inp.pc, 1)
        self._kind, self._interp_names, self._slot = "interp_op", names, -1
        return out

    def _interp_operand(self, inp: In, out: Out) -> None:
        self.argtype = self._parse_comma(inp)
        self._kind, self._interp_names = "interp_operand", self.pending_iops
        slot = self.raw_iops - self.num_iops
        self._slot = slot
        out.words[0] = 0
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            k = inc_pc(inp.pc, n) if inp.operand[0] in "+-" else constant(n)
        else:
            k = self._fetch(inp.pc, inp.operand, "")
        if k is None or k.invalid:
            self._diag(self._cur, "fatal", f'operand "{inp.operand}" not resolved')
            return
        kmod = 0
        if inp.mod1:
            v = get_oct_or_dec(inp.mod1 + inp.mod2)
            if v is None:
                self._diag(self._cur, "fatal", f'modifier "{inp.mod1}" not resolved')
                return
            kmod = v
        self.opcode_offset = kmod
        while True:
            if k.constant:
                nn = self.nnnn[slot] if 0 <= slot < 4 else 0
                if nn & 3 == 1:
                    w = ((c_div(k.value, 15) & 0o77) << 8) | c_mod(k.value, 15)
                    w |= 0o360 & nn
                elif nn & 3 == 2:
                    w = k.value | (nn & ~3)
                else:
                    i = k.value + self.opcode_offset
                    if i < 0:
                        i -= 1
                    i &= W.MASK15
                    self.opcode_offset = 0
                    if i & 0o40000:
                        w = i
                    else:
                        k = pseudo_to_struct(i)
                        if k.invalid or not k.address:
                            self._diag(self._cur, "fatal", "incorrect operand type")
                            w = 0
                        else:
                            continue
                break
            if k.address and k.erasable:
                w = k.sreg if not k.banked else 0o400 * k.eb + (k.sreg - 0o1400)
            elif k.address and k.fixed:
                w = k.sreg if not k.banked else 0o2000 * k.fb + (k.sreg - 0o2000)
            else:
                self._diag(self._cur, "fatal", "incorrect operand type")
                w = 0
            out.target = k.value
            break
        w = w + self.opcode_offset
        if out.target is not None:          # "X +2" refers to X +2, not to X
            out.target += self.opcode_offset
        if 0 <= slot < 4 and self.switch_inc[slot]:
            w = (w + 1) & 0o37777
            if self.argtype == 2:
                w = ~w & W.MASK15
        out.words[0] = w
        self.opcode_offset = 0

    @staticmethod
    def _parse_comma(inp: In) -> int:
        def strip(s: str) -> tuple[str, int]:
            if len(s) >= 3 and s.endswith(",1"):
                return s[:-2], 1
            if len(s) >= 3 and s.endswith(",2"):
                return s[:-2], 2
            return s, 0
        if inp.mod1:
            inp.mod1, a = strip(inp.mod1)
            return a
        if inp.operand:
            inp.operand, a = strip(inp.operand)
            return a
        return 0

    def _store(self, inp: In, out: Out, opcode: int, kplus1: bool) -> None:
        opcode += 0o4000 * self.argtype
        out.pc = inc_pc(inp.pc, 1)
        out.nwords = 1
        out.words[0] = opcode
        n = get_oct_or_dec(inp.operand)
        if n is not None and inp.operand[0] not in "+-":
            k = pseudo_to_struct(n)
            off = get_oct_or_dec(inp.mod1)
            if off is not None:
                self.opcode_offset = off
        elif n is not None and not inp.mod1:
            k = inc_pc(inp.pc, n)
        else:
            k = self._fetch(inp.pc, inp.operand, inp.mod1)
            if k is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
                return
            if k.constant:
                k = pseudo_to_struct(k.value)
        if k.invalid:
            self._diag(self._cur, "fatal", "destination address not resolved")
        elif k.overflow:
            self._diag(self._cur, "fatal", "destination address out of range")
        elif not k.address:
            self._diag(self._cur, "fatal", "destination not an address")
        else:
            if k.constant:
                k = pseudo_to_struct(k.value)
            if kplus1:
                k = inc_pc(k, 1)
            if not k.erasable:
                i = 0
                self._diag(self._cur, "fatal", "the address is not in erasable memory")
            else:
                i = k.sreg if not k.banked else 0o400 * k.eb + (k.sreg - 0o1400)
            out.words[0] = opcode | i
            out.target = k.value
        out.extend = 0
        out.index_valid = False

    def _p_STCALL(self, inp, out):
        self.argtype = self._parse_comma(inp)
        self.switch_inc[0] = 0
        self.nnnn[0] = 0
        self.raw_iops = self.num_iops = 1
        self.pending_iops = ("STCALL",)
        self._store(inp, out, 0o34000, True)

    def _p_STODL(self, inp, out):
        self.argtype = self._parse_comma(inp)
        self.switch_inc[0] = 1
        self.nnnn[0] = 0
        self.raw_iops = self.num_iops = 1
        self.pending_iops = ("STODL",)
        self._store(inp, out, 0o14000, True)

    def _p_STOVL(self, inp, out):
        self.argtype = self._parse_comma(inp)
        self.switch_inc[0] = 1
        self.nnnn[0] = 0
        self.raw_iops = self.num_iops = 1
        self.pending_iops = ("STOVL",)
        self._store(inp, out, 0o24000, True)

    def _p_STORE(self, inp, out):
        self.argtype = self._parse_comma(inp)
        self.num_iops = 0
        self._store(inp, out, 0o00000, True)

    # ---- basic instructions ----

    def _general(self, inp: In, out: Out, opcode: int, flags: int) -> None:
        self._kind = "basic"
        args = inp.mod1 + inp.mod2
        out.pc = inc_pc(inp.pc, 1)
        out.nwords = 1
        for bit, val in T.PC_BITS.items():
            if flags & bit:
                opcode |= val
                break
        out.words[0] = opcode | (0o6000 if flags & T.QCNOT0 else 0)
        if inp.extend and not (flags & T.EXTENDED) and not inp.index_valid:
            if inp.extend != 2:
                self._diag(self._cur, "fatal", "illegally preceded by EXTEND")
            out.extend = 0
        elif not inp.extend and (flags & T.EXTENDED):
            self._diag(self._cur, "fatal", "required EXTEND is missing")
            out.extend = 0
        k: Addr | None
        n = get_oct_or_dec(inp.operand)
        if n is not None and (flags & T.ENUMBER) and inp.operand[0] not in "+-":
            k = pseudo_to_struct(n)
            off = get_oct_or_dec(args)
            if off is not None:
                self.opcode_offset = off
        elif n is not None:
            k = inc_pc(inp.pc, n) if inp.operand[0] in "+-" else pseudo_to_struct(n)
            if args:
                off = get_oct_or_dec(args)
                if off is not None:
                    self.opcode_offset = off
        else:
            k = self._fetch(inp.pc, inp.operand, args)
            if k is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
                k = Addr(invalid=True)
                self._finish_general(inp, out, opcode, flags, k)
                return
        if k.invalid:
            self._diag(self._cur, "fatal", "destination address not resolved")
        elif k.overflow:
            self._diag(self._cur, "fatal", "destination address out of range")
        elif not k.address and not k.constant:
            self._diag(self._cur, "fatal", "destination not an address")
        else:
            if k.constant:
                k = pseudo_to_struct(k.value)
            target = k.value          # the operand itself, before any K+1 encoding
            if flags & T.KPLUS1:
                k = inc_pc(k, 1)
            i = k.sreg
            if not inp.index_valid:
                if (flags & T.FIXED) and not k.fixed:
                    i &= ~0o7000
                    self._diag(self._cur, "fatal", "the address is not in fixed memory")
                elif (flags & T.ERASABLE) and not k.erasable:
                    i &= ~0o7600
                    self._diag(self._cur, "fatal", "the address is not in erasable memory")
                pcs = T.PC0 | T.PC1 | T.PC2 | T.PC3 | T.PC4 | T.PC5 | T.PC6 | T.PC7
                if flags & pcs:
                    if (i & 0o7000) != 0 and (i & 0o7000) != (opcode & 0o7000):
                        i &= ~0o7000
                        self._diag(self._cur, "fatal", "operand out of range")
                elif flags & (T.QC0 | T.QC1 | T.QC2 | T.QC3):
                    if (i & 0o6000) != 0 and (i & 0o6000) != (opcode & 0o6000):
                        i &= ~0o6000
                        self._diag(self._cur, "fatal", "operand out of range")
                elif flags & T.QCNOT0:
                    if (k.sreg & 0o6000) == 0:
                        i |= 0o6000
                        self._diag(self._cur, "fatal", "operand out of range")
            out.words[0] = opcode | i
            out.target = target
        self._finish_general(inp, out, opcode, flags, k)

    def _finish_general(self, inp, out, opcode, flags, k: Addr) -> None:
        out.extend = 0
        if (opcode == 0 and not (flags & T.EXTENDED) and not k.invalid
                and (k.constant or (k.erasable and k.unbanked)) and k.sreg == 0o6):
            out.extend = 1 if inp.alias else 2
        out.index_valid = False

    def _numeric_opcode(self, inp: In, out: Out, num: int) -> Out:
        value = get_oct_or_dec(inp.operand)
        if value is None:
            k = self._fetch(inp.pc, inp.operand, inp.mod1)
            if k is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
                k = Addr()
            value = k.sreg
        flags = 0
        if ((not inp.extend and num == 2 and (value & 0o6000) == 0)
                or (not inp.extend and num == 5 and (value & 0o6000) == 0o2000)
                or (inp.extend and num in (4, 5))):
            flags |= T.KPLUS1
        self._general(inp, out, num << 12, flags)
        out.words[0] = (out.words[0] + self.opcode_offset) & W.MASK15
        out.ebank.oneshot = False
        out.sbank.oneshot = False
        return out

    def _p_INDEX(self, inp: In, out: Out) -> None:
        self._kind = "basic"
        opcode = 0o50000
        out.extend = inp.extend
        out.pc = inc_pc(inp.pc, 1)
        out.nwords = 1
        out.index_valid = True
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            off = inc_pc(inp.pc, n) if inp.operand[0] in "+-" else pseudo_to_struct(n)
            if inp.mod1:
                v = get_oct_or_dec(inp.mod1)
                if v is not None:
                    self.opcode_offset = v
        else:
            off = self._fetch(inp.pc, inp.operand, inp.mod1)
            if off is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
                out.words[0] = opcode
                return
        sreg = off.sreg
        if not off.address and not off.constant:
            sreg = 0
        if (inp.extend and sreg > 0o7777) or (not inp.extend and sreg > 0o1777):
            sreg = 0
        out.words[0] = opcode + (off.value if off.constant else sreg)
        out.target = off.value
        if out.words[0] == 0o50017:
            out.index_valid = False

    # ---- location and bank control ----

    def _p_SETLOC(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        out.extend = inp.extend
        out.index_valid = False
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            out.pc = inc_pc(out.pc, n) if inp.operand[0] in "+-" else pseudo_to_struct(n)
        else:
            sym = self.symbols.get(inp.operand)
            if sym is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined')
                out.pc = Addr(invalid=True)
            else:
                out.pc = sym.value.copy()
        off = get_oct_or_dec(inp.mod1)
        if off is not None:
            out.pc = inc_pc(out.pc, off)
        inp.pc = out.pc.copy()
        if not out.pc.invalid and out.pc.erasable:
            out.ebank.current = out.pc.copy()
            out.ebank.last = out.pc.copy()
            out.ebank.oneshot = False

    def _p_BANK(self, inp: In, out: Out) -> None:
        out.extend = inp.extend
        if not inp.operand:
            out.pc = inp.pc.copy()
            pc = out.pc
            if pc.invalid or not pc.address or not pc.fixed:
                return
            if pc.banked:
                i = pc.fb + 0o10 * pc.super_
                pc.sreg = 0o2000 + self.used_in_bank[i]
                pc.value = 0o10000 + i * 0o2000 + self.used_in_bank[i]
            elif 0o4000 <= pc.value <= 0o5777:
                pc.sreg = 0o4000 + self.used_in_bank[2]
                pc.value = pc.sreg
            elif 0o6000 <= pc.value <= 0o7777:
                pc.sreg = 0o6000 + self.used_in_bank[3]
                pc.value = pc.sreg
            return
        n = get_oct_or_dec(inp.operand)
        if n is not None and 0 <= n <= 0o43:
            pc = Addr(address=True, sreg=0o2000, fixed=True, banked=True)
            if n >= 0o40:
                pc.super_, pc.fb = True, n - 0o10
            else:
                pc.fb = n
            pc.value = n * 0o2000 if n in (2, 3) else 0o10000 + n * 0o2000
            pc.value += self.used_in_bank[n]
            pc.sreg += self.used_in_bank[n]
            out.pc = pc
        else:
            self._diag(self._cur, "fatal", "bad BANK operand")
            out.pc = Addr(invalid=True)
        inp.pc = out.pc.copy()

    def _p_BLOCK(self, inp: In, out: Out) -> None:
        n = get_oct_or_dec(inp.operand)
        if n in (0, 2, 3):
            used = self.used_in_bank[n] + n * 0o2000
            pc = Addr(address=True, sreg=used, unbanked=True, value=used)
            if n == 0:
                pc.erasable = True
                out.ebank.current = pc.copy()
            else:
                pc.fixed = True
            out.pc = pc
        else:
            self._diag(self._cur, "fatal", "bad BLOCK operand")
            out.pc = Addr(invalid=True)
        inp.pc = out.pc.copy()

    def _p_SECSIZ(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        out.extend, out.index_valid = inp.extend, inp.index_valid

    def _p_EBANK_eq(self, inp: In, out: Out) -> None:
        out.extend, out.index_valid = inp.extend, inp.index_valid
        out.pc = inp.pc.copy()
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            if n < 0o10 or n > 0o3777:
                return
            a = pseudo_to_struct(n)
        else:
            a = self._fetch(inp.pc, inp.operand, "")
            if a is None:
                self._diag(self._cur, "warning", f'EBANK= symbol "{inp.operand}" undefined')
                return
            a = inc_pc(a, self.opcode_offset)
        if a.invalid or not a.erasable or not (0 <= a.sreg <= 0o1777):
            return
        out.ebank.last = out.ebank.current.copy()
        out.ebank.current = a.copy()
        out.ebank.oneshot = True
        out.label_value = a

    def _p_SBANK_eq(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        if not inp.operand:
            return
        if inp.extend and not inp.index_valid:
            out.extend = 0
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            a = pseudo_to_struct(n)
        else:
            a = self._fetch(inp.pc, inp.operand, "")
            if a is None:
                return
            a = inc_pc(a, self.opcode_offset)
        if a.invalid or not a.fixed or not (0o2000 <= a.sreg <= 0o3777):
            return
        if 0o30 <= a.fb <= 0o37:
            out.sbank.last = out.sbank.current
            out.sbank.current = 4 if a.super_ else 3
        else:
            out.sbank.current = 0
            return
        out.sbank.oneshot = True
        out.label_value = a

    # ---- symbol definitions ----

    def _p_EQUALS(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        out.nwords = 0
        out.equals = True
        if not inp.label:
            return
        if not inp.operand and not inp.mod1:
            self._define(inp.label, inp.pc, self._cur, "constant")
            out.label_value = inp.pc
            return
        n = get_oct_or_dec(inp.operand)
        if n is None:
            if inp.mod1 in ("+", "-"):
                if not inp.mod2:
                    self._diag(self._cur, "fatal", "invalid offset")
                    return
                v = self._fetch(inp.pc, inp.operand, inp.mod1 + inp.mod2)
            else:
                v = self._fetch(inp.pc, inp.operand, inp.mod1)
            if v is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
                return
            self._define(inp.label, v, self._cur, "constant")
        else:
            if inp.operand[0] in "+-":
                v = inc_pc(inp.pc, n)
            else:
                n = max(-16383, min(32767, n))
                v = constant(n)
                t = pseudo_to_struct(n)
                if not t.invalid:
                    v = t
                    v.constant = not (inp.operator == "ERASE" or (n >= 0o2000 and inp.operator == "EQUALS"))
            self._define(inp.label, v, self._cur, "constant")
        out.label_value = v

    def _p_EQMINUS(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        out.nwords = 0
        out.equals = True
        if not inp.label or not inp.operand:
            return
        v = self._fetch(inp.pc, inp.operand, inp.mod1)
        if v is None:
            self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined or offset bad')
            v = Addr(invalid=True)
        else:
            v = Addr(constant=True, value=v.sreg - inp.pc.sreg)
        self._define(inp.label, v, self._cur, "constant")

    def _p_NOP(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()

    def _p_ERASE(self, inp: In, out: Out) -> None:
        out.pc = inc_pc(inp.pc, 1)
        n = get_oct_or_dec(inp.operand)
        if n is not None:
            if n < 0:
                self._diag(self._cur, "warning", "address increment is negative")
            elif inp.mod1 == "-":
                self._p_EQUALS(inp, out)
            else:
                out.pc = inc_pc(inp.pc, 1 + n)
                if not out.pc.invalid and not out.pc.erasable:
                    self._diag(self._cur, "fatal", "not in erasable memory")
        elif inp.operand:
            self._diag(self._cur, "fatal", "illegal number")

    def _p_CHECK(self, inp: In, out: Out) -> None:
        out.pc = inp.pc.copy()
        sym = self.symbols.get(inp.label)
        if sym is None or sym.value.invalid:
            return
        n = get_oct_or_dec(inp.operand)
        if n is None:
            v = self._fetch(inp.pc, inp.operand, inp.mod1)
            if v is None:
                return
            rhs = v.value
        else:
            rhs = inc_pc(inp.pc, n).value if inp.operand[0] in "+-" else n
        if sym.value.value != rhs:
            self._diag(self._cur, "fatal", f"CHECK= failed for {inp.label}")

    # ---- constants ----

    def _start1(self, inp: In, out: Out, n: int = 1) -> None:
        out.pc = inc_pc(inp.pc, n)
        out.nwords = n
        out.words = [0, 0]
        self._kind = ""

    def _p_OCT(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        s = inp.operand
        body = s[1:] if s[:1] in "+-" else s
        if body and all(c in "01234567" for c in body):
            v = int(body, 8) & W.MASK15
            out.words[0] = (~v & W.MASK15) if s[0] == "-" else v
        else:
            self._diag(self._cur, "fatal", f'bad octal "{s}"')

    def _p_2OCT(self, inp: In, out: Out) -> None:
        self._start1(inp, out, 2)
        s = inp.operand
        body = s[1:] if s[:1] in "+-" else s
        if body and all(c in "01234567" for c in body):
            v1 = int(body, 8)
            m = re.match(r"^[0-7]+", inp.mod1)
            if m:
                v = ((v1 & W.MASK15) << 15) | (int(m.group(0), 8) & W.MASK15)
            else:
                v = v1 & 0o7777777777
            v &= 0o7777777777
            if s[0] == "-":
                v = ~v
            out.words[0] = (v >> 15) & W.MASK15
            out.words[1] = v & W.MASK15
        else:
            self._diag(self._cur, "fatal", f'bad octal "{s}"')

    def _p_DEC(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        if not inp.operand:
            return
        if inp.operand[0] in "EB":
            val, m1, m2 = 1.0, inp.operand, inp.mod1
        else:
            val, m1, m2 = strtod(inp.operand), inp.mod1, inp.mod2
        x = val * scale_factor(m1) * scale_factor(m2)
        sign = inp.operand[0] == "-"
        if sign:
            x = -x
        if fuzzed_is_int(x):
            value = int(x)
        else:
            if x >= 1.0:
                self._diag(self._cur, "fatal", "DEC value out of range")
                return
            value = 0
            for _ in range(14):
                value <<= 1
                if x >= 0.5:
                    value += 1
                    x -= 0.5
                x *= 2
            if x >= 0.5 and value < 0x3FFF:
                value += 1
        if sign:
            value = 0x7FFF & ~value
        out.words[0] = value & W.MASK15

    def _p_2DEC(self, inp: In, out: Out) -> None:
        self._start1(inp, out, 2)
        op = inp.operand
        if not op:
            return
        if op[0] in "EB":
            val, m1, m2 = 1.0, op, inp.mod1
        else:
            e, b = op.find("E"), op.find("B")
            if e >= 0 or b >= 0:
                cut = min(p for p in (e, b) if p >= 0)
                if e >= 0 and b >= 0:
                    m1, m2 = (op[e:b], op[b:]) if e < b else (op[e:], op[b:e])
                else:
                    m1, m2 = op[cut:], ""
                val = strtod(op[:cut])
            else:
                if inp.mod1 in ("E", "B"):
                    m1, m2 = inp.mod1 + inp.mod2, inp.extra
                else:
                    m1, m2 = inp.mod1, inp.mod2 + inp.extra
                val = strtod(op)
        x = val * scale_factor(m1) * scale_factor(m2)
        sign = op[0] == "-"
        if sign:
            x = -x
        if fuzzed_is_int(x):
            value = int(x)
        else:
            if x >= 1.0:
                self._diag(self._cur, "fatal", "2DEC value out of range")
                return
            value = 0
            for _ in range(28):
                value <<= 1
                if x >= 0.5:
                    value += 1
                    x -= 0.5
                x *= 2
            if x >= 0.5 and value < 0x0FFFFFFF:
                value += 1
        lo = value & 0x3FFF
        hi = (value >> 14) & 0x3FFF
        if sign:
            hi, lo = ~hi & 0x7FFF, ~lo & 0x7FFF
        out.words[0], out.words[1] = hi, lo

    def _p_VN(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        if inp.operand.isdigit():
            v = int(inp.operand, 10)
            out.words[0] = (v % 100) | ((v // 100) << 7)
        else:
            self._diag(self._cur, "fatal", f'bad VN operand "{inp.operand}"')

    # ---- address constants ----

    def _p_CADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        n = get_oct_or_dec(inp.operand)
        if n is not None and not inp.mod1:
            a = pseudo_to_struct(n)
        else:
            a = self._fetch(inp.pc, inp.operand, inp.mod1 + inp.mod2)
            if a is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined')
                return
        if a.invalid:
            self._diag(self._cur, "fatal", "destination address not resolved")
            return
        if not a.address:
            self._diag(self._cur, "fatal", "destination is not a memory address")
            return
        if not a.fixed or not a.banked:
            self._diag(self._cur, "fatal", "destination not in a fixed bank")
            return
        v = a.value
        if a.super_ and a.fb >= 0o30:
            v -= 0o10 * 0o2000
        if v < 0o10000 or v > 0o107777:
            self._diag(self._cur, "fatal", "destination address out of range")
            return
        out.words[0] = v - 0o10000
        out.target = a.value

    def _p_2CADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out, 2)
        a = self._fetch(inp.pc, inp.operand, inp.mod1)
        if a is None or a.invalid or not a.address:
            self._diag(self._cur, "fatal", f'2CADR operand "{inp.operand}" not resolved')
            return
        out.words[0] = a.sreg
        cur = inp.ebank.current
        out.words[1] = cur.sreg // 0o400 if (0 <= cur.sreg < 0o1400) else cur.eb
        if a.sreg < 0o2000:
            pass
        elif a.sreg <= 0o7777:
            out.words[1] |= (a.fb << 10) if a.sreg < 0o4000 else ((a.sreg // 0o2000) << 10)
        else:
            self._diag(self._cur, "fatal", "2CADR address out of range")
            return
        if 0o30 <= a.fb <= 0o37:
            out.words[1] |= (4 if a.super_ else 3) << 4
        else:
            out.words[1] |= inp.sbank.current << 4
        out.target = a.value

    def _p_2FCADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out, 2)
        a = self._fetch(inp.pc, inp.operand, inp.mod1)
        if a is None or a.invalid or not a.address or not a.fixed:
            self._diag(self._cur, "fatal", "2FCADR operand not resolved")
            return
        if 0o2000 <= a.sreg <= 0o3777:
            out.words[0] = (a.fb << 10) | (a.sreg - 0o2000)
            out.words[1] = a.sreg
        elif 0o4000 <= a.sreg <= 0o7777:
            out.words[0] = out.words[1] = a.sreg
        out.target = a.value

    def _bbcon(self, inp: In, out: Out, star: bool) -> None:
        self._start1(inp, out)
        n = get_oct_or_dec(inp.operand)
        if (n is not None and not inp.mod1) or star:
            a = inc_pc(inp.pc, n or 0)
            if star:
                bank, hi = 0, 0
                for bank in range(0o43, -1, -1):
                    hi = self.prior_used[bank]
                    if hi > 0:
                        break
                a = Addr(address=True, banked=True, fixed=True,
                         fb=bank - 0o10 if bank >= 0o40 else bank, super_=bank >= 0o40,
                         sreg=0o4000 + hi)
                a.value = 0o10000 + (a.sreg - 0o2000) + 0o2000 * a.fb
                if a.super_ and a.fb >= 0o30:
                    a.value += 0o10 * 0o2000
        else:
            a = self._fetch(inp.pc, inp.operand, inp.mod1)
            if a is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined')
                return
        if a.invalid or not a.address or not a.fixed or not (0o2000 <= a.sreg <= 0o7777):
            self._diag(self._cur, "fatal", "BBCON operand not a fixed address")
            return
        v = a.fb if a.banked else a.sreg // 0o2000
        cur = inp.ebank.current
        eb = cur.sreg // 0o400 if (0 <= cur.sreg < 0o1400) else cur.eb
        v = (v << 10) | eb
        if 0o30 <= a.fb <= 0o37:
            v |= (4 if a.super_ else 3) << 4
        else:
            v |= inp.sbank.current << 4
        out.words[0] = v
        out.target = a.value

    def _p_BBCON(self, inp, out):
        self._bbcon(inp, out, False)

    def _p_BBCON_star(self, inp, out):
        self._bbcon(inp, out, True)

    def _p_ECADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        n = get_oct_or_dec(inp.operand)
        if n is not None and not inp.mod1:
            a = inc_pc(inp.pc, n)
        else:
            a = self._fetch(inp.pc, inp.operand, inp.mod1)
            if a is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined')
                return
        if a.invalid:
            self._diag(self._cur, "fatal", "ECADR operand not resolved")
            return
        if a.constant and not a.address:
            if a.value < 0o1400:
                a = Addr(address=True, erasable=True, sreg=a.value, value=a.value)
            elif a.value < 0o4000:
                a = Addr(address=True, erasable=True, banked=True, eb=a.value // 0o400,
                         sreg=(a.value % 0o400) + 0o1400, value=a.value)
        if not a.address or not a.erasable or not (0 <= a.value <= 0o3777):
            self._diag(self._cur, "fatal", "ECADR operand not erasable")
            return
        out.words[0] = a.value
        out.target = a.value

    def _p_GENADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        n = get_oct_or_dec(inp.operand)
        if n is not None and not inp.mod1:
            a = inc_pc(inp.pc, n)
        else:
            a = self._fetch(inp.pc, inp.operand, inp.mod1)
            if a is None:
                self._diag(self._cur, "fatal", f'symbol "{inp.operand}" undefined')
                return
        if a.invalid:
            self._diag(self._cur, "fatal", "GENADR operand not resolved")
            return
        if a.constant:
            a = pseudo_to_struct(a.value)
        if not a.address:
            self._diag(self._cur, "fatal", "GENADR operand not an address")
            return
        out.words[0] = a.sreg
        out.target = a.value

    def _p_XCADR(self, inp: In, out: Out) -> None:
        self._start1(inp, out)
        self._diag(self._cur, "fatal", "XCADR is Block I only")

    # ---- bank checksums ----

    def _checksums(self) -> None:
        for bank in range(NBANKS):
            base = 0o4000 if bank == 2 else 0o6000 if bank == 3 else 0o2000
            value = self.used_in_bank[bank]
            if value <= 0:
                continue

            def free(off):
                return (bank, off) not in self.rope

            for _ in range(2):
                if value < (0o1776 if _ == 0 else 0o1777):
                    if not free(value):
                        self.diags.append(Diagnostic(self.lines[-1], "fatal", f"bank {bank:o} full"))
                        break
                    self.rope[(bank, value)] = WordInfo(value + base, "bugger", None, "BNKSUM")
                    value += 1
            if value < 0o2000 and free(value):
                s = 0
                for off in range(value):
                    w = self.rope.get((bank, off))
                    s = W.checksum_add(s, w.value if w else 0)
                if not (s & 0o40000):
                    g = W.checksum_add(bank, ~s & W.MASK15)
                else:
                    g = W.checksum_add(~bank & W.MASK15, ~s & W.MASK15)
                self.rope[(bank, value)] = WordInfo(g, "bugger", None, "BNKSUM")

    # ---- results ----

    def image(self) -> list[list[int | None]]:
        """Rope as banks of words; None marks a word nothing was assembled into."""
        img: list[list[int | None]] = [[None] * BANK_WORDS for _ in range(NBANKS)]
        for (b, o), w in self.rope.items():
            img[b][o] = w.value
        return img

    def fatal_count(self) -> int:
        return sum(1 for d in self.diags if d.level == "fatal")


def assemble(main_path: str) -> Assembler:
    return Assembler(main_path).assemble()
