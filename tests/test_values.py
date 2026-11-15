from agclift.conc.values import M, N, P, Z, sign_of


def test_sign_of_ones_complement():
    assert sign_of(0) == Z
    assert sign_of(0o77777) == M
    assert sign_of(4) == P
    assert sign_of(0o77773) == N          # -4
    assert sign_of(0o37777) == P and sign_of(0o40000) == N
