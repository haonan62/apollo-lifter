"""AGC word arithmetic.

Memory words are 15 bits in one's complement: bit 15 is the sign and both +0
(00000) and -0 (77777) exist. The A and Q registers (and L for some
instructions) hold 16 bits: the extra top bit (S2, bit 16) catches overflow,
so a 16-bit value with S2 != S1 holds an overflowed result.

All functions take and return plain non-negative ints holding the raw bit
pattern. `to_int`/`from_int` convert to and from Python integers.
"""

from __future__ import annotations

MASK14 = 0o37777
MASK15 = 0o77777
MASK16 = 0o177777
POS0 = 0
NEG0 = MASK15
BIT15 = 0o40000
BIT16 = 0o100000


# --- 15-bit memory words -----------------------------------------------------

def to_int(w: int) -> int:
    """Signed value of a 15-bit word (-0 maps to 0)."""
    w &= MASK15
    return -(~w & MASK15) if w & BIT15 else w


def from_int(v: int) -> int:
    """15-bit word for a Python int in [-16383, 16383]. 0 gives +0."""
    if not -MASK14 <= v <= MASK14:
        raise ValueError(f"{v} does not fit in a 15-bit one's-complement word")
    return v if v >= 0 else (~(-v)) & MASK15


def complement(w: int, bits: int = 15) -> int:
    return ~w & ((1 << bits) - 1)


def is_neg(w: int) -> bool:
    """Sign bit set (includes -0)."""
    return bool(w & BIT15)


def is_neg0(w: int) -> bool:
    return (w & MASK15) == NEG0


def is_pos0(w: int) -> bool:
    return (w & MASK15) == POS0


def is_zero(w: int) -> bool:
    return is_pos0(w) or is_neg0(w)


def add15(a: int, b: int) -> int:
    """One's-complement 15-bit add with end-around carry (no overflow kept).

    This is the adder used for bank checksums and for pure 15-bit sums.
    2 + (-2) gives -0, which matters for the RESTARTS kind dispatch.
    """
    s = (a & MASK15) + (b & MASK15)
    if s > MASK15:
        s = (s + 1) & MASK15
    return s


def checksum_add(a: int, b: int) -> int:
    """The adder used for bank checksums ("bugger words").

    Signed one's-complement add where overflow past +-16383 wraps around with
    the carry added back in, and a zero result is always +0.
    """
    s = to_int(a) + to_int(b)
    if s > MASK14:
        s = s - 16384 + 1
    elif s < -MASK14:
        s = s + 16384 - 1
    return s if s >= 0 else (~(-s)) & MASK15


def neg15(w: int) -> int:
    return complement(w, 15)


def sub15(a: int, b: int) -> int:
    return add15(a, neg15(b))


# --- 16-bit register values -----------------------------------------------------

def sign_extend(w: int) -> int:
    """Copy bit 15 into bit 16: how a memory word enters A or Q."""
    w &= MASK15
    return w | BIT16 if w & BIT15 else w


def add16(a: int, b: int) -> int:
    """One's-complement 16-bit add with end-around carry (the AGC adder)."""
    s = (a & MASK16) + (b & MASK16)
    if s > MASK16:
        s = (s + 1) & MASK16
    return s


def overflow(a16: int) -> int:
    """+1 for positive overflow, -1 for negative overflow, 0 for none."""
    s2 = bool(a16 & BIT16)
    s1 = bool(a16 & BIT15)
    if s2 == s1:
        return 0
    return -1 if s2 else 1


def correct(a16: int) -> int:
    """Overflow-corrected 15-bit value: S2 becomes the sign (as TS writes it)."""
    return ((a16 >> 1) & BIT15) | (a16 & MASK14)


def to_int16(a16: int) -> int:
    a16 &= MASK16
    return -(~a16 & MASK16) if a16 & BIT16 else a16


# --- editing registers (CYR 20, SR 21, CYL 22, EDOP 23) -----------------------

def cyr(w: int) -> int:
    """Cycle right by one bit, 15 bits."""
    w &= MASK15
    return ((w >> 1) | ((w & 1) << 14)) & MASK15


def sr(w: int) -> int:
    """Shift right by one bit, sign bit retained."""
    w &= MASK15
    return (w >> 1) | (w & BIT15)


def cyl(w: int) -> int:
    """Cycle left by one bit, 15 bits."""
    w &= MASK15
    return ((w << 1) | (w >> 14)) & MASK15


def edop(w: int) -> int:
    """Shift right 7: bits 14..8 move to 7..1, the rest are cleared."""
    return (w >> 7) & 0o177


# --- CCS ----------------------------------------------------------------------

def ccs(w: int) -> tuple[int, int]:
    """Count, compare and skip on a 15-bit word.

    Returns (skip, dabs): skip is 0 for >+0, 1 for +0, 2 for <-0, 3 for -0, and
    dabs is the diminished absolute value |x|-1 (or +0) that CCS loads into A.
    """
    w &= MASK15
    if w == POS0:
        return 1, POS0
    if w == NEG0:
        return 3, POS0
    if w & BIT15:
        return 2, (complement(w) - 1) & MASK15
    return 0, (w - 1) & MASK15


def ccs16(a: int) -> tuple[int, int]:
    """CCS on a 16-bit register (A or Q): as `ccs`, on the full 16-bit value."""
    a &= MASK16
    if a == 0:
        return 1, 0
    if a == MASK16:
        return 3, 0
    if a & BIT16:
        return 2, (~a & MASK16) - 1
    return 0, a - 1


def parity_bit(w: int) -> int:
    """Odd-parity bit for a 15-bit word (the extra rope bit)."""
    return 1 if bin(w & MASK15).count("1") % 2 == 0 else 0
