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

## What is in place (milestone 1)

- **Assembler** (`src/agclift/asm/`). Reproduces the published ropes of
  Luminary 099 and Comanche 055 word for word, bank checksums included,
  checked against both the Virtual AGC `.binsource` listings and the
  `agc_simulation` rope images. Every word keeps its source line, kind and
  operands.
- **Lifter** (`src/agclift/lift/`):
  - an instruction decoder, checked against the assembler on every code word;
  - calling conventions for the service routines (inline arguments, multiple
    returns);
  - a CFG over basic and interpretive code;
  - per-node erasable effects;
  - a concrete emulator for basic instructions.
- **Restart analysis** (`src/agclift/restart/`):
  - runs the program's own `PHASCHNG` and `RESTARTS` in the emulator to get
    write orders and relaunch targets;
  - propagates the active phase setting through the CFG and across job/task
    scheduling;
  - checks R0–R3 from the spec.

## Results on Luminary 099

These are from `reports/luminary099_restart.md`:

- **Spec confirmed by running the code.** The emulated `PHASCHNG` stores
  `(W & 17770) >> 3` at all 140 updates. Single-group updates write `PHASE`
  first and `-PHASE` last, and `PHSBB` is written before `PHSNAME`.
- **R0, torn `PHSNAME` across banks.** In 25 site/group cases a restart
  inside the `PHSNAME` `DXCH` would relaunch an unrelated address, and alarm
  1107 cannot catch it. Example: P12 and `BURNBABY` both write `OCT 04024`
  for group 4, from banks 24 and 36.
- **R0, `TBASE` set after the commit.** At 5 `2PHSCHNG` sites, `TBASE` is
  written after the phase pair is committed.
- **R1.** All restart-table entries decode to the code their source names,
  and every reachable table phase relaunches code of the right kind.
- **R2 and R3** give candidate lists for review:
  - 77 sites where relaunched code would re-read words written after the
    phase point;
  - 51 Executive/Waitlist requests no active group would redo after a restart;
  - 36 requests that several groups may redo.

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
- **Not yet done.** R4–R9, value dataflow for R2, Datalog export, bounded
  model checking, and fault-injection confirmation are later milestones.
