"""Addresses as the YUL-family assemblers see them.

An address is either a constant or a memory location. Locations carry the
12-bit S-register value the hardware sees plus the bank needed to reach it.
The `value` field is the "pseudo-address", a single linear number:

    0000-1377   unbanked erasable (E0, E1, E2 part)
    1400-3777   banked erasable: EB*0400 + (S - 1400)
    4000-7777   fixed-fixed (banks 2 and 3)
    10000+      banked fixed: 10000 + FB*2000 + (S - 2000), superbank +20000

The arithmetic below reproduces yaYUL's behaviour (including how it flags bank
overflow), since the goal is a word-exact rope. The logic is reimplemented
from reading yaYUL; no code is copied.
"""

from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass
class Addr:
    invalid: bool = False
    constant: bool = False
    address: bool = False
    sreg: int = 0
    erasable: bool = False
    fixed: bool = False
    unbanked: bool = False
    banked: bool = False
    eb: int = 0
    fb: int = 0
    super_: bool = False
    overflow: bool = False
    value: int = 0

    def copy(self) -> "Addr":
        return replace(self)

    # Where this lands in the rope (physical bank 0..043, offset 0..1777), or None.
    def rope_slot(self) -> tuple[int, int] | None:
        if self.invalid or not self.address or not self.fixed:
            return None
        if self.banked:
            bank = self.fb
            if bank >= 0o20 and self.super_:
                bank += 0o10
        else:
            bank = self.sreg // 0o2000
        return bank, self.sreg & 0o1777

    def __str__(self) -> str:  # listing-style
        if self.invalid:
            return "???????"
        if self.constant and not self.address:
            return "%07o" % (self.value & 0o7777777)
        if self.unbanked:
            return "   %04o" % self.sreg
        if self.banked and self.erasable:
            return "E%o,%04o" % (self.eb, self.sreg)
        if self.banked and self.fixed:
            return "%02o,%04o" % (self.fb + (0o10 if self.super_ else 0), self.sreg)
        return "int-err"


INVALID = Addr(invalid=True)


def reg(n: int) -> Addr:
    return Addr(address=True, sreg=n, erasable=True, unbanked=True, value=n)


def constant(v: int) -> Addr:
    return Addr(constant=True, value=v)


def pseudo_to_struct(value: int) -> Addr:
    """Interpret a pseudo-address. Out of range gives an invalid address."""
    if value < 0 or value > 0o117777:
        return Addr(invalid=True)
    a = Addr(address=True, value=value)
    if value <= 0o1377:
        a.erasable, a.unbanked, a.sreg = True, True, value
    elif value <= 0o3777:
        a.erasable, a.banked = True, True
        a.sreg = 0o1400 + (value & 0o377)
        a.eb = value // 0o400
    elif value <= 0o7777:
        a.fixed, a.unbanked, a.sreg = True, True, value
    else:
        a.fixed, a.banked = True, True
        a.sreg = 0o2000 + (value & 0o1777)
        if value < 0o110000:
            a.fb = (value - 0o10000) // 0o2000
        else:
            a.super_ = True
            a.fb = (value - 0o30000) // 0o2000
    return a


def inc_pc(old: Addr, increment: int) -> Addr:
    """Advance an address by `increment` words, staying in its bank.

    Leaving the bank clamps S and sets `overflow`. Constants below 1400 turn
    into unbanked erasable addresses, as in yaYUL.
    """
    if increment >= 0:
        bank_inc = 7 & (increment >> 12)
        increment &= 0o7777
    else:
        increment = -increment
        bank_inc = -(7 & (increment >> 12))
        increment = -(0o7777 & increment)
    new = old.copy()
    if new.invalid:
        return new
    if new.constant:
        if new.value < 0:
            return new
        if new.value < 0o1400:
            new.constant = False
            new.address = True
            new.erasable, new.fixed = True, False
            new.banked, new.unbanked = False, True
            new.eb = new.fb = 0
            new.super_ = False
            new.sreg = new.value
        else:
            return new
    if new.overflow:
        return new
    i = new.sreg + increment
    new.sreg = i
    if new.erasable and new.banked:
        new.eb += bank_inc
    elif new.fixed and new.banked:
        new.fb += bank_inc
    if new.fixed and bank_inc != 0 and new.fb == 0:
        new.constant = False
        new.address = True
        new.erasable, new.fixed = True, False
        new.banked, new.unbanked = False, True
        new.eb = new.fb = 0
        new.super_ = False
    if new.erasable:
        if new.unbanked:
            lo, hi = 0, 0o1377
        elif new.banked:
            lo, hi = 0o1400, 0o1777
            new.eb += bank_inc
        else:
            new.invalid = True
            return new
    elif new.fixed:
        if new.banked:
            lo, hi = 0o2000, 0o3777
            new.fb += bank_inc
        elif new.unbanked:
            lo, hi = 0o4000, 0o7777
        else:
            new.invalid = True
            return new
    else:
        new.invalid = True
        return new
    if i < lo:
        new.overflow, new.sreg = True, lo
    elif i > hi:
        new.overflow, new.sreg = True, hi
    if new.unbanked:
        new.value = new.sreg
    elif new.erasable:
        new.value = (new.sreg - 0o1400) + 0o400 * new.eb
    elif new.fixed:
        new.value = 0o10000 + (new.sreg - 0o2000) + 0o2000 * new.fb
        if new.super_ and new.fb >= 0o30:
            new.value += 0o10 * 0o2000
    return new


def get_oct_or_dec(s: str) -> int | None:
    """Parse a YUL number: octal by default, decimal with a D suffix or an 8/9.

    Returns None for anything that isn't a number (symbols, empty strings).
    """
    if not s:
        return None
    body = s[1:] if s[0] in "+-" else s
    if not body or body[0] == "D":
        return None
    neg = s[0] == "-"
    if all(c in "01234567" for c in body):
        v = int(body, 8)
        return -v if neg else v
    digits = body[:-1] if body.endswith("D") else body
    if digits and all(c.isdigit() for c in digits):
        if body.endswith("D") or any(c in "89" for c in digits):
            v = int(digits, 10)
            return -v if neg else v
    return None
