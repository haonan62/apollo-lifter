# GOJAM pilot: does a hardware restart respect instruction boundaries?

**Answer: no.** A hardware restart (`GOJAM`) that lands during a `DXCH` on the
gate-level AGC replica can leave a half-written double word, and in one window
it erases the word being accessed. A real hardware alarm (not an injected pulse)
tore the `DXCH` in 2 of 6 runs.

yaAGC models restarts only between instructions (`agc_engine.c`, the `GOJAM`
handling around line 2240). That model is optimistic, so the restart semantics
spec for the lifter has to change (see "Spec changes").

Run on 2026-11-09 with Icarus Verilog 13 against
[`virtualagc/agc_simulation`](https://github.com/virtualagc/agc_simulation).

## Setup

- **Model:** the gate-level `agc_simulation` netlist, unchanged except that a
  `$display` is added to the erasable memory model
  (`MR0A16A-memw-log.patch`), so every erasable write is logged.
- **Program:** `mkrope.py` hand-assembles a 12-word rope, because yaYUL wasn't
  built. The word format was checked against Luminary 099's words at 4000.

  ```
  4000  INHINT
        CAF OLD0 ; TS X       X   = 012345
        CAF OLD1 ; TS X+1     X+1 = 023456
        CAF NEW1 ; TS L       L   = 005432
        CAF MK   ; TS MARK    trigger word for the test bench
        CAF NEW0              A   = 034567
  4012  DXCH X                target: (A,L) <-> (X,X+1)
  4013  TCF 4013
  ```
  With a second argument, `mkrope.py` instead builds a loop: `DXCH X`, then N ×
  `CA A`, then `TCF 4012`.
- **Test bench (`tb.v`):** derived from `test_agc.v`. It waits for `MARK` to be
  written, counts T01–T12 pulses, and pulses `STRT2` (or `VFAIL`) at the
  requested memory cycle (`+mct`) and time pulse (`+tp`). When `GOJAM` falls, it
  prints `SNAP X=… X1=… MARK=…`. `+natural=1` disables injection and waits for
  the hardware's own alarm.
- **Snapshot values are hardware words**: data with the parity bit in hw bit 15.
  Old pair = `012345 / 063456`, new pair = `074567 / 045432`.

## Results

### Baseline (`results/base.log`)

- The `DXCH` takes three memory cycles after the `MARK` write:
  cycle 3 no erasable write, cycle 4 writes X+1, cycle 5 writes X.
- Each erasable access **clears the word between T05 and T06 and rewrites it
  between T10 and T11**. This is how the replica emulates core memory's
  destructive read.

### Injection sweep (`results/sweep.tsv`, `STRT2`, 100 ns pulse)

Columns: memory cycle, time pulse, snapshot.

| Class | Count | Where |
|---|---|---|
| N: no effect | 28 | Cycles 2–3; cycle 4 at T01–T03 and T05 |
| X: word cleared | 10 | T06–T10 of cycle 4 (X+1 = `000000`) and cycle 5 (X = `000000`). No data, invalid parity |
| P: half-written pair | 6 | Cycle 4 T11–T12, cycle 5 T01–T03 and T05: X old, X+1 new |
| U: undefined | 2 | T04 of cycles 4 and 5: read and write strobes assert together and the MRAM model calls `$finish` |
| C: complete | 14 | Cycle 5 T11–T12, all of cycle 6 |

Pulse widths from 20 ns to 20 µs give the same classes.

### Natural alarm (`results/natural.txt`)

A `DXCH` loop under `INHINT`, padded with 0–5 `CA A`, with no injection. A
hardware alarm fired at about 60 ms; which alarm it was isn't identified yet.

| Pad | GOJAM at | X | X+1 | Outcome |
|---|---|---|---|---|
| 0 | T12 | old | new | **torn** |
| 1 | T12 | old | old | consistent |
| 2 | T12 | old | new | **torn** |
| 3 | T12 | old | old | consistent |
| 4 | T12 | new | new | consistent |
| 5 | T12 | new | new | consistent |

The alarm always starts `GOJAM` at T12, so it can tear a pair but falls outside
the T06–T10 erasure window.

## Spec changes

1. **Restart edges go between memory cycles, not between instructions.**
   Scaler-timed alarms land at T12 of any memory cycle, so two-word writes
   to erasable (`DXCH`, `DAS`) can tear. Confirmed for `DXCH`.
2. **Phase pairs are mostly safe.** `DXCH` writes K+1 (`PHASEg`) before K, so a
   torn phase write leaves the complement check failing, and alarm 1107 catches
   it.
3. **R0(c) is real.** A torn `PHSNAME` (two-word restart address) during a type C
   update that keeps the same phase is **not** detected. The restart can jump to
   a mixed old/new address.
4. **New hazard: erasure by an asynchronous restart.** A `GOJAM` between a
   word's destructive read and its rewrite leaves the word zeroed with bad
   parity. This applies to reads as well as writes. Only sources that can
   assert in T06–T10 matter, and those aren't characterised yet.
5. **yaAGC needs a patch before it can serve as the fault-injection oracle.** It
   must restart at memory-cycle granularity and model the
   clear-without-rewrite window.

## Later results

Milestone 8 (`agclift replica`, [measurements](../../reports/replica_instructions.md))
answers most of the questions below:

- All instructions with erasable operands behave as `DXCH` does.
- The natural alarm at about 60 ms was RUPT lock (5097 cycles with interrupts
  inhibited).
- `VFAIL` was filtered out: it must last a few hundred microseconds. It then
  raises `GOJAM`, at T12, as the parity and TC-trap alarms do.
- Parity is checked on read, so an erased word causes a second restart.
- The 100 ns pulse used here is shorter than a time pulse and can make the
  replica write to stray addresses after the `GOJAM`. The table above also holds
  with a 2 us pulse.

## Caveats and open questions

- Erasure depends on the replica's clear-then-rewrite emulation of core. It is
  the replica designer's model, not measured core behaviour.
- Only `DXCH` has been swept.
- `VFAIL` injection never raised `GOJAM` in this harness.
- Not yet tested:
  - Timing of the parity-fail, voltage-fail and standby alarms.
  - Whether erasable parity is checked on read, which decides whether a zeroed
    word triggers a second restart.
  - `Q` and the central registers after a mid-instruction `GOJAM`.
- The T04 cases need a more permissive memory model or a reading of the
  schematics.

## Reproduce

Requires Icarus Verilog (`brew install icarus-verilog`) and a checkout of
`agc_simulation`. The scripts overwrite `$AGC_SIM/roms/rom.v`, so use a scratch
checkout.

```bash
export AGC_SIM=/path/to/agc_simulation
```

```bash
sh sweep.sh
```

```bash
sh natural.sh
```

For a single point: `vvp -n sim +mct=4 +tp=7 +width=100`. Add `+src=1` to pulse
`VFAIL` instead of `STRT2`.

`build.sh` copies `MR0A16A.v` into `inst/` and applies the patch on first run.
The scripts were adapted from the ones that produced these results, to drop
absolute paths; the adapted versions haven't been re-run.
