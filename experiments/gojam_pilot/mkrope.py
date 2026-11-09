"""Hand-assemble a tiny AGC test rope for the GOJAM pilot and emit roms/rom.v.

Word format (checked against Luminary099.v at 4000..4002):
  hw bit16 = data bit15, hw bit15 = odd-parity bit, hw bits14..1 = data bits14..1.
Rope index = physical bank * 1024 + offset; fixed-fixed 04000-05777 is bank 2.
"""
import os, sys

def hw(w):
    w &= 0o77777
    p = 1 if bin(w).count("1") % 2 == 0 else 0
    return ((w & 0o40000) << 1) | (p << 14) | (w & 0o37777)

X, X1, MARK = 0o400, 0o401, 0o403
CONST = 0o4040
OLD0, OLD1, NEW0, NEW1, MK = 0o12345, 0o23456, 0o34567, 0o05432, 0o07070

def CAF(k): return 0o30000 | k            # CA with fixed address
def TS(k): return 0o54000 | k
def DXCH(k): return 0o52000 | (k + 1)     # double-precision ops encode K+1
def TCF(k): return 0o10000 | k

prog = {
    0o4000: 0o00004,          # INHINT
    0o4001: CAF(CONST + 0),   # A = OLD0
    0o4002: TS(X),
    0o4003: CAF(CONST + 1),   # A = OLD1
    0o4004: TS(X1),
    0o4005: CAF(CONST + 3),   # A = NEW1
    0o4006: TS(0o1),          # L = NEW1
    0o4007: CAF(CONST + 4),   # A = MK
    0o4010: TS(MARK),         # trigger for the test bench
    0o4011: CAF(CONST + 2),   # A = NEW0
    0o4012: DXCH(X),          # target: (A,L) <-> (X,X+1)
    0o4013: TCF(0o4013),      # park (overridden in loop mode)
    CONST + 0: OLD0, CONST + 1: OLD1, CONST + 2: NEW0, CONST + 3: NEW1, CONST + 4: MK,
}

if len(sys.argv) > 2:                 # loop mode: DXCH X, PAD x (CA A), TCF back
    pad = int(sys.argv[2])
    a = 0o4012
    prog[a] = DXCH(X); a += 1
    for _ in range(pad):
        prog[a] = 0o30000; a += 1     # CA A (2 MCT, no memory side effect)
    prog[a] = TCF(0o4012)
words = [hw(0)] * (36 * 1024)
for addr, w in prog.items():
    words[2 * 1024 + (addr - 0o4000)] = hw(w)

out = sys.argv[1]
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w") as f:
    for i, w in enumerate(words):
        f.write("    %-5u: data = 16'o%06o;\n" % (i, w))
print("wrote", out, "| hw(OLD0..MK) =", [oct(hw(v)) for v in (OLD0, OLD1, NEW0, NEW1, MK)])
