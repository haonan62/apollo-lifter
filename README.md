# agclift: lifting Apollo Guidance Computer code for restart analysis

`agclift` assembles AGC Block II source (Luminary, Comanche), lifts it into a
control-flow graph with memory effects, and checks restart safety: what the
phase tables protect, and where a hardware restart could relaunch the wrong
code or lose work.

The proposal is in `assembly_lifter_agc.pdf` and the slide deck; the restart
semantics this tool checks are in [docs/restart_spec.md](docs/restart_spec.md);
the hardware evidence that restarts can tear two-word writes is in
[experiments/gojam_pilot/](experiments/gojam_pilot/README.md).

## Setup

Python 3.11+ and git. Third-party inputs are fetched into `third_party/`
(gitignored):

```bash
sh scripts/fetch_sources.sh
```

```bash
python3 -m pip install pytest
```

## Commands

Run from the repo root with `PYTHONPATH=src` (or `pip install -e .`, which
adds an `agclift` command).

```bash
PYTHONPATH=src python3 -m agclift diff third_party/virtualagc/Luminary099 third_party/virtualagc/Luminary099/Luminary099.binsource
```

```bash
PYTHONPATH=src python3 -m agclift lift third_party/virtualagc/Luminary099
```

```bash
PYTHONPATH=src python3 -m agclift restart third_party/virtualagc/Luminary099
```

```bash
python3 -m pytest -q
```

`restart` writes `reports/<program>_restart.md` and `.json`.

## What is in place

**Milestone 1**
- **Assembler** (`src/agclift/asm/`). Reproduces the published ropes word for
  word, bank checksums included, for Luminary 099, 116, 131 and 210 and
  Comanche 055. Checked against both the Virtual AGC `.binsource` listings and
  the `agc_simulation` rope images. Every word keeps its source line, kind and
  operands.
- **Lifter** (`src/agclift/lift/`):
  - an instruction decoder, checked against the assembler on every code word;
  - calling conventions for the service routines;
  - a CFG over basic and interpretive code;
  - per-node erasable effects;
  - a concrete emulator for basic instructions, including the `TC` prefetch
    that makes `RETURN` work, `RESUME`, and `GOJAM`.
- **Restart analysis, R0–R3** (`src/agclift/restart/rules.py`):
  - runs the program's own `PHASCHNG` and `RESTARTS` in the emulator;
  - propagates the active phase setting through the CFG and across job/task
    scheduling.

**Milestone 2: R4–R9** (`src/agclift/restart/properties.py`, `nested.py`)
- **R4.** Emulates `STARTSB2` to find what a restart clears, and checks whether
  each cleared lock is taken again by an active group's restart point.
- **R5.** No two groups depend on the single `LONGBASE`.
- **R6.** Waitlist and `FIXDELAY` delays are within 1..16250 cs.
- **R7.** Injects a second `GOJAM` at every instruction boundary of a full
  hardware restart, and of a `POODOO` abort, and compares the outcomes.
- **R8.** `ENGONFLG` is updated before every engine on/off write.
- **R9.** No negative phases or broken pairs.

## Results on Luminary 099

These are from `reports/luminary099_restart.md`; the other four builds have
their own reports.

- **Spec confirmed by running the code.** The emulated `PHASCHNG` stores
  `(W & 17770) >> 3` at all 140 updates. Single-group updates write `PHASE`
  first and `-PHASE` last, and `PHSBB` is written before `PHSNAME`.
- **R0, torn `PHSNAME` across banks.** In 25 site/group cases a restart
  inside the `PHSNAME` `DXCH` would relaunch an unrelated address, and alarm
  1107 cannot catch it. Example: P12 and `BURNBABY` both write `OCT 04024`
  for group 4, from banks 24 and 36.
- **R0, `TBASE` set after the commit.** At 5 `2PHSCHNG` sites, `TBASE` is
  written after the phase pair is committed.
- **R1.** All restart-table entries decode to the code their source names.
- **R2 and R3** give candidate lists for review:
  - 77 sites where relaunched code would re-read words written after the
    phase point;
  - 51 requests no active group would redo after a restart;
  - 36 requests several groups may redo.
- **R4.** `STARTSB2` clears `IMUCADR`, `OPTCADR`, `RADCADR`, `ATTCADR`,
  `LGYRO` and `DSPLOCK`, and leaves only bit 6 (gyro enable) set in channel
  14. No active group's restart point retakes `LGYRO` after any of its 4
  writers.
- **R5, R6, R8, R9.** No violations:
  - 58 delays are in range;
  - all 4 engine commands follow their flag update;
  - no negative or inconsistent phase pairs, though 12 direct writes compute
    their value and aren't checked.
- **R7.**
  - A second restart at any of 502 instruction boundaries of a hardware
    restart gives the same result.
  - During a `POODOO` abort, a restart in the first 27 instructions, before
    phase 4.35 is set, relaunches the aborting program, so **the abort is
    lost**. A later restart resumes the abort through `GOPOODOO`, which still
    reaches P00. Luminary 116, 131 and 210 have the same window (29, 29 and
    30 instructions).

## Limitations

- **Imprecise dataflow.** The phase dataflow does not track calling context
  and does not model concurrency between jobs and tasks. R2 and R3 findings
  are therefore candidates, not proofs.
- **No interpretive mode tracking.** Interpretive store widths are
  approximate.
- **Unresolved transfers.** 271 transfers can't be resolved statically
  (computed jumps, code in erasable, push-down targets). The CFG lists them.
- **Partial emulator.** It covers basic instructions only: no interrupts,
  timing or interpreter.
- **R7 restarts only on instruction boundaries.** The R7 sweep injects
  restarts between instructions, as yaAGC does. Mid-instruction restarts,
  which the GOJAM pilot showed are possible, are covered only by R0's
  torn-`PHSNAME` check.
- **R6 bound only.** R6 doesn't check how long a T-bit phase stays active.
- **Not yet done.** Context-sensitive phase flow for R2 and R3, value
  dataflow, Datalog export, bounded model checking, and confirmation on the
  gate-level replica are later milestones.
