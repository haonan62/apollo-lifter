from agclift import words as W


def test_roundtrip_all_values():
    for v in range(-W.MASK14, W.MASK14 + 1):
        assert W.to_int(W.from_int(v)) == v
    assert W.to_int(W.NEG0) == 0


def test_add15_matches_integer_add_when_no_overflow():
    for a in range(-300, 301, 7):
        for b in range(-300, 301, 11):
            r = W.add15(W.from_int(a), W.from_int(b))
            assert W.to_int(r) == a + b


def test_minus_zero_results():
    # RESTARTS dispatch: kind J = 2, minus 2, gives -0, not +0.
    assert W.add15(W.from_int(2), W.from_int(-2)) == W.NEG0
    assert W.add15(W.NEG0, W.NEG0) == W.NEG0
    assert W.add15(W.POS0, W.NEG0) == W.NEG0
    assert W.add15(W.POS0, W.POS0) == W.POS0
    assert W.sub15(W.from_int(5), W.from_int(5)) == W.NEG0


def test_add16_overflow():
    a = W.sign_extend(W.from_int(16383))
    s = W.add16(a, W.sign_extend(W.from_int(1)))
    assert W.overflow(s) == 1
    n = W.add16(W.sign_extend(W.from_int(-16383)), W.sign_extend(W.from_int(-1)))
    assert W.overflow(n) == -1
    assert W.overflow(W.add16(W.sign_extend(5), W.sign_extend(6))) == 0


def test_correct_takes_sign_from_s2():
    s = W.add16(W.sign_extend(W.from_int(16383)), W.sign_extend(W.from_int(1)))
    assert W.correct(s) & W.BIT15 == 0          # positive overflow keeps + sign
    n = W.add16(W.sign_extend(W.from_int(-16383)), W.sign_extend(W.from_int(-1)))
    assert W.correct(n) & W.BIT15               # negative overflow keeps - sign


def test_ccs_four_way():
    assert W.ccs(W.from_int(5)) == (0, 4)
    assert W.ccs(W.POS0) == (1, 0)
    assert W.ccs(W.from_int(-5)) == (2, 4)
    assert W.ccs(W.NEG0) == (3, 0)
    assert W.ccs(W.from_int(1)) == (0, 0)


def test_editing_registers():
    assert W.cyr(0o1) == 0o40000
    assert W.cyl(0o40000) == 0o1
    assert W.sr(0o40002) == 0o60001
    assert W.sr(0o2) == 0o1
    assert W.edop(0o37600) == 0o177
    for w in (0, 1, 0o12345, 0o77777, 0o40000):
        assert W.cyl(W.cyr(w)) == w


def test_parity():
    assert W.parity_bit(0) == 1
    assert W.parity_bit(1) == 0
    assert W.parity_bit(0o3) == 1
