import pytest

from agclift.datalog.engine import Program


def test_recursion_negation_and_constraints():
    p = Program("""
.decl edge(a:number, b:number)
.decl node(a:number)
.decl path(a:number, b:number)
.decl unreach(a:number)
.decl label(n:number, s:symbol)
.decl named(s:symbol)
.input edge
node(1). node(2). node(3). node(4).
label(2, "two").
path(X, Y) :- edge(X, Y).
path(X, Z) :- path(X, Y), edge(Y, Z).   // transitive closure
unreach(Y) :- node(Y), !path(1, Y), Y != 1.
named(S) :- path(1, N), label(N, S).
""")
    r = p.run({"edge": {(1, 2), (2, 3), (3, 2)}})
    assert r["path"] == {(1, 2), (1, 3), (2, 2), (2, 3), (3, 2), (3, 3)}
    assert r["unreach"] == {(4,)}
    assert r["named"] == {("two",)}


def test_unstratified_negation_is_rejected():
    p = Program("""
.decl a(x:number)
.decl b(x:number)
a(1).
b(X) :- a(X), !b(X).
""")
    with pytest.raises(ValueError):
        p.run({})
