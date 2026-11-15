"""A small bottom-up Datalog engine for the Soufflé subset agclift's rules use.

Supported: `.decl`, `.input`, `.output`, facts, rules with positive and negated
(`!`) body atoms, `_`, integer and string constants, and `X != Y` / `X = Y`
constraints. Negation must be stratified. Evaluation is semi-naive with hash
indexes on the bound argument positions.

This lets the rules in `restart.dl` run without Soufflé installed; the same
file and fact directory can be given to `souffle -F facts -D out restart.dl`.
"""

from __future__ import annotations

import csv
import os
import re
from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class Var:
    name: str


@dataclass(frozen=True)
class Atom:
    rel: str
    args: tuple
    neg: bool = False


@dataclass(frozen=True)
class Cmp:
    op: str
    a: object
    b: object


@dataclass
class Rule:
    head: Atom
    body: list


class Program:
    def __init__(self, text: str):
        self.decls: dict[str, list[str]] = {}       # relation -> column types
        self.inputs: list[str] = []
        self.outputs: list[str] = []
        self.rules: list[Rule] = []
        self.facts: dict[str, set] = defaultdict(set)
        self._parse(text)

    # --- parsing ----------------------------------------------------------
    def _parse(self, text: str) -> None:
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        text = re.sub(r"//[^\n]*", "", text)
        for stmt in _statements(text):
            if stmt.startswith(".decl"):
                m = re.match(r"\.decl\s+(\w+)\s*\((.*)\)\s*$", stmt, re.S)
                cols = [c.split(":")[1].strip() for c in m.group(2).split(",") if c.strip()]
                self.decls[m.group(1)] = cols
            elif stmt.startswith(".input"):
                self.inputs += stmt.split()[1:]
            elif stmt.startswith(".output"):
                self.outputs += stmt.split()[1:]
            elif ":-" in stmt:
                head, body = stmt.split(":-", 1)
                self.rules.append(Rule(_atom(head), [_literal(x) for x in _split_top(body)]))
            else:
                a = _atom(stmt)
                self.facts[a.rel].add(a.args)

    # --- evaluation -------------------------------------------------------
    def run(self, edb: dict[str, set]) -> dict[str, set]:
        db = _DB()
        for rel in self.decls:
            db.ensure(rel)
        for rel, ts in self.facts.items():
            db.add_all(rel, ts)
        for rel, ts in edb.items():
            db.add_all(rel, ts)
        for stratum in self._strata():
            rules = [r for r in self.rules if r.head.rel in stratum]
            self._fixpoint(db, rules, stratum)
        return db.rels

    def _strata(self) -> list[set[str]]:
        idb = {r.head.rel for r in self.rules}
        deps: dict[str, set[tuple[str, bool]]] = defaultdict(set)
        for r in self.rules:
            for lit in r.body:
                if isinstance(lit, Atom) and lit.rel in idb:
                    deps[r.head.rel].add((lit.rel, lit.neg))
        # stratum number: longest path counting negative edges; fail on negative cycles
        level = {p: 0 for p in idb}
        for _ in range(len(idb) + 1):
            changed = False
            for p in idb:
                for q, neg in deps[p]:
                    need = level[q] + (1 if neg else 0)
                    if level[p] < need:
                        level[p] = need
                        changed = True
            if not changed:
                break
        else:
            raise ValueError("negation is not stratified")
        if any(level[p] > len(idb) for p in idb):
            raise ValueError("negation is not stratified")
        out: dict[int, set[str]] = defaultdict(set)
        for p, lv in level.items():
            out[lv].add(p)
        return [out[k] for k in sorted(out)]

    def _fixpoint(self, db: "_DB", rules: list[Rule], stratum: set[str]) -> None:
        # first round: everything is new
        delta = {rel: set() for rel in stratum}
        for r in rules:
            for t in self._eval(db, r, None, None):
                if db.add(r.head.rel, t):
                    delta[r.head.rel].add(t)
        while any(delta.values()):
            new = {rel: set() for rel in stratum}
            for r in rules:
                positions = [i for i, lit in enumerate(r.body)
                             if isinstance(lit, Atom) and not lit.neg and lit.rel in stratum]
                for i in positions:
                    d = delta[r.body[i].rel]
                    if not d:
                        continue
                    for t in self._eval(db, r, i, d):
                        if not db.has(r.head.rel, t):
                            new[r.head.rel].add(t)
            for rel, ts in new.items():
                db.add_all(rel, ts)
            delta = new

    def _eval(self, db: "_DB", rule: Rule, delta_pos, delta_set):
        # order: positive atoms first (delta first), then constraints/negations when bound
        body = list(enumerate(rule.body))
        pos = [(i, l) for i, l in body if isinstance(l, Atom) and not l.neg]
        if delta_pos is not None:
            pos.sort(key=lambda x: x[0] != delta_pos)
        rest = [(i, l) for i, l in body if not (isinstance(l, Atom) and not l.neg)]
        results = []

        def extend(k: int, env: dict):
            if k == len(pos):
                for _, l in rest:
                    if isinstance(l, Cmp):
                        a, b = _val(l.a, env), _val(l.b, env)
                        if (a == b) != (l.op == "="):
                            return
                    else:
                        if db.has(l.rel, tuple(_val(x, env) for x in l.args)):
                            return
                results.append(tuple(_val(x, env) for x in rule.head.args))
                return
            i, atom = pos[k]
            bound = [(j, _val(x, env)) for j, x in enumerate(atom.args)
                     if not (isinstance(x, Var) and (x.name == "_" or x.name not in env))]
            if i == delta_pos:
                cands = [t for t in delta_set if all(t[j] == v for j, v in bound)]
            else:
                cands = db.lookup(atom.rel, bound)
            for t in cands:
                e2 = env
                ok = True
                for j, x in enumerate(atom.args):
                    if isinstance(x, Var) and x.name != "_":
                        if x.name in e2:
                            if e2[x.name] != t[j]:
                                ok = False
                                break
                        else:
                            if e2 is env:
                                e2 = dict(env)
                            e2[x.name] = t[j]
                if ok:
                    extend(k + 1, e2)

        extend(0, {})
        return results


class _DB:
    def __init__(self):
        self.rels: dict[str, set] = {}
        self.idx: dict[tuple, dict] = {}       # (rel, positions) -> key -> list

    def ensure(self, rel):
        self.rels.setdefault(rel, set())

    def has(self, rel, t) -> bool:
        return t in self.rels.get(rel, ())

    def add(self, rel, t) -> bool:
        s = self.rels.setdefault(rel, set())
        if t in s:
            return False
        s.add(t)
        for (r, ps), ix in self.idx.items():
            if r == rel:
                ix.setdefault(tuple(t[p] for p in ps), []).append(t)
        return True

    def add_all(self, rel, ts) -> None:
        for t in ts:
            self.add(rel, t)

    def lookup(self, rel, bound):
        if not bound:
            return list(self.rels.get(rel, ()))
        ps = tuple(j for j, _ in bound)
        key = tuple(v for _, v in bound)
        ix = self.idx.get((rel, ps))
        if ix is None:
            ix = {}
            for t in self.rels.get(rel, ()):
                ix.setdefault(tuple(t[p] for p in ps), []).append(t)
            self.idx[(rel, ps)] = ix
        return ix.get(key, ())


# --- parsing helpers --------------------------------------------------------

def _statements(text: str):
    """Directives (.decl/.input/.output) are one line each; rules and facts end
    with a "." outside parentheses and strings."""
    buf: list[str] = []
    depth, in_str = 0, False
    for line in text.splitlines():
        if not "".join(buf).strip() and line.strip().startswith("."):
            buf = []
            yield line.strip()
            continue
        for ch in line + "\n":
            if ch == '"':
                in_str = not in_str
            elif not in_str and ch == "(":
                depth += 1
            elif not in_str and ch == ")":
                depth -= 1
            elif ch == "." and not in_str and depth == 0:
                stmt = "".join(buf).strip()
                if stmt:
                    yield stmt
                buf = []
                continue
            buf.append(ch)
    if "".join(buf).strip():
        raise ValueError(f"unterminated statement: {''.join(buf).strip()[:60]!r}")


def _split_top(s: str) -> list[str]:
    out, buf, depth, in_str = [], [], 0, False
    for ch in s:
        if ch == '"':
            in_str = not in_str
        if not in_str and ch == "(":
            depth += 1
        if not in_str and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not in_str:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf).strip())
    return out


def _term(s: str):
    s = s.strip()
    if s.startswith('"'):
        return s[1:-1]
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return Var(s)


def _atom(s: str) -> Atom:
    s = s.strip()
    neg = s.startswith("!")
    if neg:
        s = s[1:].strip()
    m = re.match(r"(\w+)\s*\((.*)\)\s*$", s, re.S)
    if not m:
        raise ValueError(f"bad atom: {s!r}")
    return Atom(m.group(1), tuple(_term(x) for x in _split_top(m.group(2))), neg)


def _literal(s: str):
    m = re.fullmatch(r"\s*([\w\"]+|\"[^\"]*\")\s*(!=|=)\s*([\w\"]+|\"[^\"]*\")\s*", s)
    if m and "(" not in s:
        return Cmp(m.group(2), _term(m.group(1)), _term(m.group(3)))
    return _atom(s)


def _val(x, env):
    return env[x.name] if isinstance(x, Var) else x


# --- fact files ---------------------------------------------------------------

def write_facts(directory: str, facts: dict[str, set]) -> None:
    os.makedirs(directory, exist_ok=True)
    for rel, ts in facts.items():
        with open(os.path.join(directory, f"{rel}.facts"), "w", newline="") as f:
            w = csv.writer(f, delimiter="\t", lineterminator="\n")
            for t in sorted(ts, key=lambda t: tuple(str(x) for x in t)):
                w.writerow(t)


def read_facts(directory: str, prog: Program) -> dict[str, set]:
    out: dict[str, set] = {}
    for rel in prog.inputs:
        path = os.path.join(directory, f"{rel}.facts")
        types = prog.decls[rel]
        ts = set()
        if os.path.exists(path):
            with open(path, newline="") as f:
                for row in csv.reader(f, delimiter="\t"):
                    ts.add(tuple(int(v) if t == "number" else v for v, t in zip(row, types)))
        out[rel] = ts
    return out
