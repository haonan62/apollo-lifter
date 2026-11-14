"""Reference rope images and comparison."""

from __future__ import annotations

import re

from .. import words as W

NBANKS = 0o44
BANK_WORDS = 0o2000

Image = list[list["int | None"]]


def empty_image() -> Image:
    return [[None] * BANK_WORDS for _ in range(NBANKS)]


def load_binsource(path: str) -> Image:
    """Read a Virtual AGC .binsource file (octal listing transcription).

    Words are 5-digit octal; `@` marks an unused word. `BANK=n` starts bank n.
    After `PARITY=1`, words are 6 digits: the 5-digit word, then its parity bit.
    """
    img = empty_image()
    bank = None
    off = 0
    parity = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.split(";")[0].strip()
            if not line:
                continue
            if line.startswith("PARITY="):
                parity = line.split("=")[1].strip() == "1"
                continue
            m = re.match(r"BANK=([0-7]+)", line)
            if m:
                bank, off = int(m.group(1), 8), 0
                continue
            if bank is None:
                continue
            for tok in line.split():
                if tok == "@":
                    off += 1
                elif not parity and re.fullmatch(r"[0-7]{5}", tok):
                    img[bank][off] = int(tok, 8)
                    off += 1
                elif parity and re.fullmatch(r"[0-7]{6}", tok):
                    img[bank][off] = int(tok[:5], 8)     # sixth digit is the parity bit
                    off += 1
    return img


def load_verilog(path: str) -> Image:
    """Read an agc_simulation roms/*.v file (hardware word format).

    Hardware word: bit 16 = data bit 15, bit 15 = odd parity, bits 14..1 = data.
    A word of 0 (with no parity bit) is treated as unused.
    """
    img = empty_image()
    pat = re.compile(r"^\s*(\d+)\s*:\s*data\s*=\s*16'o([0-7]+)")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.match(line)
            if not m:
                continue
            idx, hw = int(m.group(1)), int(m.group(2), 8)
            bank, off = divmod(idx, BANK_WORDS)
            if bank >= NBANKS:
                continue
            if hw == 0:
                continue
            data = ((hw >> 1) & 0o40000) | (hw & 0o37777)
            img[bank][off] = data
    return img


def parity_errors(path: str) -> int:
    """Count words in a .v rope whose parity bit is wrong (sanity check)."""
    bad = 0
    pat = re.compile(r"^\s*(\d+)\s*:\s*data\s*=\s*16'o([0-7]+)")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.match(line)
            if not m:
                continue
            hw = int(m.group(2), 8)
            if hw == 0:
                continue
            data = ((hw >> 1) & 0o40000) | (hw & 0o37777)
            if ((hw >> 14) & 1) != W.parity_bit(data):
                bad += 1
    return bad


def fmt_addr(bank: int, off: int) -> str:
    if bank == 2:
        return "%04o" % (0o4000 + off)
    if bank == 3:
        return "%04o" % (0o6000 + off)
    return "%02o,%04o" % (bank, 0o2000 + off)


def diff(ours: Image, ref: Image, unused_as_zero: bool = True):
    """Yield (bank, offset, ours, ref) for every differing word."""
    for b in range(NBANKS):
        for o in range(BANK_WORDS):
            a, r = ours[b][o], ref[b][o]
            if unused_as_zero:
                a = a or 0
                r = r or 0
            if a != r:
                yield b, o, a, r
