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
PYTHONPATH=src python3 -m agclift datalog third_party/virtualagc/Luminary099 -o out/datalog
```

```bash
python3 -m pytest -q
```

`restart` writes `reports/<program>_restart.md` and `.json`, and runs the
Datalog cross-check unless given `--no-datalog`. `datalog` writes the fact
files and `restart.dl`; with Soufflé installed they also run as
`souffle -F out/datalog/facts -D out/datalog out/datalog/restart.dl`.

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

**Milestone 3: precise R2/R3 and Datalog**
- **Service layers.** Phase flow and reachability no longer descend into the
  display layer (Pinball, display interface), the interpreter, or alarm/abort
  code. Which way those go depends on values, such as the verb requested or the
  key pressed. Following them joined unrelated programs: `NVSUB` reached the
  extended verbs through `ENTER`/`VERBFAN`.
- **Pairwise joint phase flow** (`src/agclift/restart/joint.py`). For every
  pair of groups, the phase settings they may hold *together*, with relational
  callee summaries. R3 reports a duplicate only when both groups' restart
  points lead back to the request in the same context.
- **Phase guards.** The duplicate check prunes `CCS PHASEg` branches that
  disagree with the context. That's how the code itself avoids re-requesting
  protected work.
- **R3 categories.**
  - protected later: a restart point schedules work that requests it again;
  - window: protected once a phase change a few instructions later commits;
  - display-only loss;
  - crew-keyed extended verbs;
  - ground-test programs.
- **R2.**
  - Callee must-write summaries: a callee's writes count for the caller that
    called it.
  - Flag words are reported apart from data words, because R2 works on whole
    words, not bits.
- **CFG.** `TC` through a cell that `QXCH` saved `Q` into is a return. This cut
  unresolved transfers from 271 to 207.
- **Datalog** (`src/agclift/datalog/`).
  - Fact export, and `restart.dl` in Soufflé syntax, which recomputes the
    phase-in-force relation and R3's protection test.
  - A small built-in engine (stratified negation, semi-naive) to run it.
  - The Datalog and Python results agree exactly on all five builds, for
    example all 699,162 in-force facts on Luminary 099. The cross-check also
    found a leak in the Python return summaries, now fixed.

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
- **R3, lost or duplicated work.** 133 Waitlist/Executive requests outside the
  display layer:
  - 30 where no group's setting is known;
  - 41 protected directly, 2 protected by different groups in different
    contexts, and 22 protected later through work a restart point schedules;
  - **15 unprotected requests that change program state**, among them
    `TWIDDLE STARTP47` (nothing protects P47's start during the Waitlist
    delay) and `TWIDDLE TIG-5`;
  - 1 window: `TWIDDLE ENGOFTSK` in P40 is scheduled just before the
    `2PHSCHNG` that protects it;
  - 5 display-only, 6 crew-keyed and 6 ground-test losses, reported as info;
  - **5 duplicates**, down from 36. One is a known false positive:
    `LOTHRUST`'s `NOVAC COMFAIL` is reachable without its `CCS PHASE4` guard
    only if `DVCNTR` is −0, which a down-counter never is.
- **R2.** 67 sites with 1202 candidate data words, down from 77 sites and
  3157 words. Another 290 flag-word candidates are listed separately.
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

- **Sequential flows only.** The phase flow does not model one job or task
  changing a group while another runs, so R2 and R3 findings are candidates,
  not proofs.
- **No value ranges.** The flow only knows values through phase tokens. A
  counter that is never −0 (`DVCNTR`), or which flag bit a word holds, is not
  tracked. R2 works on whole words and tracks flag words only per word.
- **File-based layers.** The service layers and the crew/ground-test
  categories are identified by source file name.
- **No interpretive mode tracking.** Interpretive store widths are
  approximate.
- **Unresolved transfers.** 207 transfers can't be resolved statically
  (computed jumps, code in erasable, push-down targets). The CFG lists them.
- **Partial emulator.** It covers basic instructions only: no interrupts,
  timing or interpreter.
- **R7 restarts only on instruction boundaries.** The R7 sweep injects
  restarts between instructions, as yaAGC does. Mid-instruction restarts,
  which the GOJAM pilot showed are possible, are covered only by R0's
  torn-`PHSNAME` check.
- **R6 bound only.** R6 doesn't check how long a T-bit phase stays active.
- **Not yet done.** Value-range and bit-level dataflow, bounded model checking
  (z3), and confirmation on the gate-level replica are later milestones.
