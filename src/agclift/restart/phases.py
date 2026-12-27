"""Phase-change sites and their parameter words.

Parameter word layouts (Luminary/Comanche PHASE_TABLE_MAINTENANCE):

    type A   TL0 00P PPP PPP GGG
    type B   TL1 DAP PPP PPP GGG
    type C   TL0 1AD XXX CJW GGG

T: set TBASEg; L: set LONGBASE; D: a priority/delay word follows; A: a 2CADR
follows; P: phase; CJW: long call / job / waitlist task; G: group.
PHSCHNG2 stores (W & 17770) >> 3 as the phase.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..lift.cfg import CFG, Node

KINDS = {4: "longcall", 2: "job", 1: "task"}


@dataclass(frozen=True)
class Param:
    word: int
    type: str            # A | B | C
    group: int
    t: bool              # set TBASE
    l: bool              # set LONGBASE
    d: bool              # priority/delay word follows
    a: bool              # 2CADR follows
    phase: int           # table phase (types A and B)
    kind: str | None     # type C: longcall | job | task

    @property
    def stored(self) -> int:
        """Value PHSCHNG2 stores in PHASEg."""
        return (self.word & 0o17770) >> 3


def decode_param(w: int) -> Param:
    g = w & 7
    t = bool((w >> 14) & 1)
    l = bool((w >> 13) & 1)
    if (w >> 12) & 1:
        return Param(w, "B", g, t, l, bool((w >> 11) & 1), bool((w >> 10) & 1), (w >> 3) & 0o177, None)
    if (w >> 11) & 1:
        cjw = (w >> 3) & 7
        return Param(w, "C", g, t, l, bool((w >> 9) & 1), bool((w >> 10) & 1), 0,
                     KINDS.get(cjw, f"?{cjw:o}"))
    return Param(w, "A", g, t, l, False, False, (w >> 3) & 0o177, None)


@dataclass
class PhaseUpdate:
    """One group's update at a site."""
    param: Param
    prdt: int | None = None          # inline priority/delay word (D)
    name: int | None = None          # inline 2CADR target loc (A); else the return point
    name_inline: bool = False


@dataclass
class Site:
    node: Node
    call: str                        # PHASCHNG | 2PHSCHNG
    updates: list[PhaseUpdate]
    ret: int | None                  # loc control returns to
    inline_locs: tuple[int, ...] = ()
    inline_name: tuple[int, int] | None = None     # the inline 2CADR's two words, if any

    @property
    def loc(self) -> int:
        return self.node.loc


def find_sites(cfg: CFG) -> list[Site]:
    prog = cfg.prog
    out: list[Site] = []
    for n in sorted(cfg.nodes.values(), key=lambda n: n.id):
        if n.callee not in ("PHASCHNG", "2PHSCHNG") or not n.events:
            continue
        ev = n.events[0]
        args = list(ev.args)
        rets = [e.dst[0] for e in n.succ if e.kind == "ret" and e.dst is not None]
        ret = rets[0] if rets else None
        updates: list[PhaseUpdate] = []
        if n.callee == "2PHSCHNG":
            # first word: a plain group update, second word: a full PHASCHNG parameter
            updates.append(PhaseUpdate(decode_param(args[0])))
            args = args[1:]
            base = 2
        else:
            base = 1
        p = decode_param(args[0])
        u = PhaseUpdate(p)
        j = 1
        if p.d:
            u.prdt = args[j]
            j += 1
        if p.a:
            u.name = cfg._const_target(n.loc + base + j)
            u.name_inline = True
        elif p.type in ("B", "C"):
            u.name = ret
        updates.append(u)
        name = (args[j], args[j + 1]) if p.a else None
        out.append(Site(n, n.callee, updates, ret, ev.inline_locs, name))
    return out
