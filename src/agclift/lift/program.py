"""The assembled program, indexed for lifting.

Locations in fixed memory are rope indices: loc = bank * 1024 + offset, with
bank the physical bank (0..043). Erasable locations are pseudo-addresses
0..3777 (EB * 0400 + offset for banked erasable).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..asm.assembler import Assembler, WordInfo, assemble

BANK_WORDS = 0o2000


def loc_of_fixed_pseudo(v: int) -> int | None:
    """Rope location for a yaYUL fixed pseudo-address, or None if not fixed."""
    if 0o4000 <= v <= 0o7777:
        return (v // 0o2000) * BANK_WORDS + (v % 0o2000)
    if v >= 0o10000:
        bank = (v - 0o10000) // 0o2000
        return bank * BANK_WORDS + (v % 0o2000)
    return None


def bank_of(loc: int) -> int:
    return loc // BANK_WORDS


def fmt_loc(loc: int) -> str:
    b, o = divmod(loc, BANK_WORDS)
    if b == 2:
        return "%04o" % (0o4000 + o)
    if b == 3:
        return "%04o" % (0o6000 + o)
    return "%02o,%04o" % (b, 0o2000 + o)


def fmt_erasable(e: int) -> str:
    if e < 0o1400:
        return "%04o" % e
    return "E%o,%04o" % (e // 0o400, 0o1400 + (e % 0o400))


@dataclass
class Label:
    name: str
    loc: int


class Program:
    def __init__(self, asm: Assembler, name: str = ""):
        self.asm = asm
        self.name = name
        self.words: dict[int, WordInfo] = {b * BANK_WORDS + o: w for (b, o), w in asm.rope.items()}
        self.labels_at: dict[int, list[str]] = {}
        self.fixed_symbols: dict[str, int] = {}
        self.erasable_symbols: dict[str, int] = {}
        for name_, sym in asm.symbols.items():
            a = sym.value
            if a.invalid or name_.startswith("$"):
                continue
            if a.address and a.fixed and not a.constant:
                loc = loc_of_fixed_pseudo(a.value) if a.banked else (a.sreg // 0o2000) * BANK_WORDS + (a.sreg % 0o2000)
                if loc is not None:
                    self.fixed_symbols[name_] = loc
                    if sym.kind in ("label", "variable") or loc in self.words:
                        self.labels_at.setdefault(loc, []).append(name_)
            elif a.address and a.erasable:
                self.erasable_symbols[name_] = a.value
        for v in self.labels_at.values():
            v.sort()
        self.erasable_names: dict[int, str] = {}
        for n, e in sorted(self.erasable_symbols.items()):
            self.erasable_names.setdefault(e, n)

    @classmethod
    def from_source(cls, main_path: str, name: str = "") -> "Program":
        return cls(assemble(main_path), name)

    def word(self, loc: int) -> WordInfo | None:
        return self.words.get(loc)

    def value(self, loc: int) -> int | None:
        w = self.words.get(loc)
        return None if w is None else w.value

    def loc(self, name: str) -> int:
        return self.fixed_symbols[name]

    def erasable(self, name: str) -> int:
        return self.erasable_symbols[name]

    def name_at(self, loc: int) -> str:
        """Nearest preceding label in the same bank, as NAME or NAME +n."""
        b = bank_of(loc)
        for d in range(0, 0o2000):
            l = loc - d
            if bank_of(l) != b:
                break
            if l in self.labels_at:
                n = self.labels_at[l][0]
                return n if d == 0 else f"{n} +{d}"
        return fmt_loc(loc)

    def where(self, loc: int) -> str:
        w = self.words.get(loc)
        return w.line.where if w is not None and w.line is not None else fmt_loc(loc)

    def is_code(self, loc: int) -> bool:
        w = self.words.get(loc)
        return w is not None and w.kind in ("basic", "interp_op", "interp_operand", "store")
