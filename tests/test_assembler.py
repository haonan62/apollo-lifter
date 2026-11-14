import os
import textwrap

import pytest

from agclift.asm.assembler import assemble
from agclift.asm import rope

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TP = os.path.join(ROOT, "third_party")


def asm_snippet(tmp_path, body: str):
    # Lines are dedented, so each snippet starts with a label line to keep the
    # 4-space (= one tab) indentation of the other lines.
    src = textwrap.dedent(body).lstrip("\n").replace("    ", "\t")
    p = tmp_path / "MAIN.agc"
    p.write_text(src)
    return assemble(str(p))


def word(a, addr):
    """Word at a fixed-fixed address (4000-7777)."""
    bank = 2 if addr < 0o6000 else 3
    return a.rope[(bank, addr & 0o1777)].value


def test_basic_instructions(tmp_path):
    a = asm_snippet(tmp_path, """
    A    EQUALS    0
    L    EQUALS    1
    Q    EQUALS    2
    X    EQUALS    100
        SETLOC    4000
        INHINT
        CA    X
        TS    L
        EXTEND
        DCA    X
        DXCH    X
        TCF    4000
        RETURN
        CCS    A
        INDEX    A
        TC    4000
    """)
    assert a.fatal_count() == 0, [str(d) for d in a.diags]
    assert word(a, 0o4000) == 0o00004          # INHINT = TC 4
    assert word(a, 0o4001) == 0o30100          # CA X
    assert word(a, 0o4002) == 0o54001          # TS L
    assert word(a, 0o4003) == 0o00006          # EXTEND
    assert word(a, 0o4004) == 0o30101          # DCA encodes K+1
    assert word(a, 0o4005) == 0o52101          # DXCH encodes K+1
    assert word(a, 0o4006) == 0o14000
    assert word(a, 0o4007) == 0o00002          # RETURN = TC Q
    assert word(a, 0o4010) == 0o10000          # CCS A
    assert word(a, 0o4011) == 0o50000          # INDEX A
    assert a.rope[(2, 0o11)].kind == "basic"


def test_constants(tmp_path):
    a = asm_snippet(tmp_path, """
    A    EQUALS    0
        SETLOC    4000
        OCT    12345
        OCT    -1
        DEC    5
        DEC    -0
        DEC    .5
        2DEC    .25
        VN    1631
    """)
    assert a.fatal_count() == 0
    assert word(a, 0o4000) == 0o12345
    assert word(a, 0o4001) == 0o77776
    assert word(a, 0o4002) == 5
    assert word(a, 0o4003) == 0o77777
    assert word(a, 0o4004) == 0o20000
    assert (word(a, 0o4005), word(a, 0o4006)) == (0o10000, 0)
    assert word(a, 0o4007) == (16 << 7) | 31


def test_provenance_records_source_line(tmp_path):
    a = asm_snippet(tmp_path, """
    A    EQUALS    0
        SETLOC    4000
    START    CA    START
    """)
    w = a.rope[(2, 0)]
    assert w.line.lineno == 3 and w.operator == "CA" and w.kind == "basic"
    assert a.symbols["START"].value.sreg == 0o4000


GOLDEN = [
    ("Luminary099", "Luminary099.binsource", "Luminary099.v"),
    ("Comanche055", "Comanche055.binsource", "Comanche055.v"),
    ("Luminary116", "Luminary116.binsource", "Luminary116.v"),
    ("Luminary131", "Luminary131.binsource", "Luminary131.v"),
    ("Luminary210", "Luminary210.binsource", "Luminary210.v"),
]


@pytest.mark.slow
@pytest.mark.parametrize("prog,binsrc,vfile", GOLDEN)
def test_golden_rope(prog, binsrc, vfile):
    main = os.path.join(TP, "virtualagc", prog, "MAIN.agc")
    if not os.path.exists(main):
        pytest.skip("run scripts/fetch_sources.sh first")
    a = assemble(main)
    assert a.fatal_count() == 0, [str(d) for d in a.diags if d.level == "fatal"][:10]
    ref = rope.load_binsource(os.path.join(TP, "virtualagc", prog, binsrc))
    refv = rope.load_verilog(os.path.join(TP, "agc_simulation", "roms", vfile))
    assert list(rope.diff(ref, refv)) == []          # the two references agree
    ours = a.image()
    diffs = list(rope.diff(ours, ref))
    assert diffs == [], diffs[:10]
    # every word the listing marks as used is assembled, and nothing else
    used_ours = {(b, o) for b in range(rope.NBANKS) for o in range(rope.BANK_WORDS) if ours[b][o] is not None}
    used_ref = {(b, o) for b in range(rope.NBANKS) for o in range(rope.BANK_WORDS) if ref[b][o] is not None}
    assert used_ours == used_ref
