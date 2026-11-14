"""Reading YUL source: includes, tab expansion, and field splitting."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class SourceLine:
    file: str       # path relative to the program directory
    lineno: int
    text: str       # tabs expanded, newline stripped
    raw: str

    @property
    def where(self) -> str:
        return f"{self.file}:{self.lineno}"


def expand_tabs(s: str) -> str:
    out = []
    col = 0
    for ch in s:
        if ch == "\t":
            stop = (col + 8) & ~7
            out.append(" " * (stop - col))
            col = stop
        else:
            out.append(ch)
            col += 1
    return "".join(out)


def read_program(main_path: str) -> list[SourceLine]:
    """Flatten MAIN.agc and its `$file` includes into one list of lines.

    Include lines themselves are dropped, as in yaYUL. Paths are resolved
    relative to the directory of the main file.
    """
    root = os.path.dirname(os.path.abspath(main_path))
    out: list[SourceLine] = []

    def walk(path: str, depth: int) -> None:
        if depth > 5:
            raise RuntimeError(f"too many include levels at {path}")
        rel = os.path.relpath(path, root)
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, raw in enumerate(f, 1):
                raw = raw.rstrip("\n").rstrip("\r")
                if raw.startswith("$"):
                    name = raw[1:].split()[0] if raw[1:].split() else ""
                    if not name:
                        raise RuntimeError(f"{rel}:{n}: include without a file name")
                    walk(os.path.join(root, name), depth + 1)
                    continue
                out.append(SourceLine(rel, n, expand_tabs(raw), raw))

    walk(os.path.abspath(main_path), 0)
    return out


def is_false_label(s: str) -> bool:
    """`+n`, `-n`, `+nD` or `-nD` in the label area (listing offsets, ignored)."""
    if len(s) < 2 or s[0] not in "+-" or not s[1].isdigit():
        return False
    body = s[1:]
    if body.endswith("D"):
        body = body[:-1]
    return body.isdigit()


@dataclass
class Fields:
    label: str = ""
    false_label: str = ""
    tokens: list[str] = None   # remaining whitespace-separated fields
    first_col: int = 0         # column of the first token after the label
    code: str = ""             # line text before the comment
    comment: str = ""


def split_line(text: str, simulation: bool = False) -> Fields:
    """Split a source line into label and fields, the way yaYUL does."""
    if not text.startswith("#"):
        if (simulation and "-SIMULATION" in text) or (not simulation and "+SIMULATION" in text):
            text = "#" + text
    code, _, comment = text.partition("#")
    toks = code.split()[:6]
    f = Fields(tokens=[], code=code, comment=comment)
    if not toks:
        return f
    i = 0
    col = code.find(toks[0])
    if col == 0:
        f.label = toks[0]
        i = 1
    elif is_false_label(toks[0]) and col < 8:
        if len(toks) == 1:
            f.tokens = [toks[0]]
            f.first_col = -1   # the lone offset becomes the operand
            return f
        f.false_label = toks[0]
        i = 1
    elif col < 8:
        i = 1
    f.tokens = toks[i:]
    if f.tokens:
        f.first_col = code.find(f.tokens[0], col + (len(toks[0]) if i else 0))
    return f
