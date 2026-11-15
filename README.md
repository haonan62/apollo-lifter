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

**Milestone 4: concurrency and value signs** (`src/agclift/conc/`,
`src/agclift/restart/interference.py`)
- **Thread contexts** (`conc/threads.py`). Every node is tagged job,
  interrupt (handlers and Waitlist tasks) or restart context:
  - interrupt entries are the interrupt vectors, Waitlist targets, and
    `T5ADR` dispatch constants;
  - job entries are Executive targets;
  - roots with no predecessor are classified by their exits (`RESUME`,
    `TASKOVER`, `NOQRSM` versus `ENDOFJOB`, `JOBSLEEP`).

  For job code it tracks whether interrupts may be enabled after each node
  (`INHINT`/`RELINT`, with the inhibit state each OS service returns in, read
  from the source: `WAITLIST` and `NOVAC` return inhibited, `PHASCHNG` and
  `UPFLAG` do `RELINT`). It also marks where another job may run: `CHANG1`,
  every interpretive word, sleeps, display waits.
- **Value signs** (`conc/values.py`). At each `CCS X` in a thread:
  - the signs X can hold come from the writes that reach the `CCS` along
    sequential flow, plus every interrupt-context write;
  - each write's value comes from a short backward evaluation (constants,
    `CCS`'s diminished absolute value, `INCR`);
  - words the crew can load through a noun are left unknown.

  CCS branches no reaching value takes are pruned from the CFG, and so are
  `TS` overflow skips whose A was just loaded (846 on Luminary 099). This
  removes the `DVCNTR` −0 path behind milestone 3's known false-positive
  duplicate.
- **Direct phase writes resolved.** `CAF K; TS L; COM; DXCH -PHASEg` and
  `DCA` forms now give the phase they store (32 of 34 on Luminary 099), and
  their restart points are used like a site's: in the phase flow, R3, R10 and
  the Datalog export.
- **R10, protection across threads.**
  - **R10-pending.** Protection must hold until requested work starts, since a
    restart clears the Waitlist. Each Waitlist request R3 found protected is
    followed through the requester's own code. A later phase change after
    which no group's restart point redoes the request is reported.
  - **R10-handoff.** A job's task moves the job's group on while the job still
    has work that nothing else protects.
- **R11, lost updates.** A job reads a word and overwrites it (`TS`,
  interpretive `STORE`) with interrupts enabled in between, while interrupt
  code writes the same word under the same symbol. The symbol check matters
  because `EQUALS` overlays let programs that never coexist share a word.
  Findings are warnings when interrupts are certainly enabled and info when
  only possibly.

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
- **R3, lost or duplicated work.** 135 Waitlist/Executive requests outside the
  display layer:
  - 30 where no group's setting is known;
  - 48 protected directly, 3 protected by different groups in different
    contexts, and 17 protected later through work a restart point schedules;
  - **15 unprotected requests that change program state**, among them
    `TWIDDLE STARTP47` (nothing protects P47's start during the Waitlist
    delay);
  - 1 window: `TWIDDLE ENGOFTSK` in P40 is scheduled just before the
    `2PHSCHNG` that protects it;
  - 5 display-only, 6 crew-keyed and 6 ground-test losses, reported as info;
  - **4 duplicates.** Milestone 3's `LOTHRUST` false positive is gone, because
    the `DVCNTR` −0 branch is now pruned. `TWIDDLE TIG-5` is no longer
    unprotected: the `DXCH -PHASE4` that stores 4.2 is now resolved, and 4.2
    restarts at `TIG-5`.
- **R10, a lost throttle-up.**
  - At `BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc:486` P40 requests the
    `P40ZOOM` task (throttle up), and the next `2PHSCHNG` sets 3.3, "FOR ZOOM
    RESTART".
  - The 3.3 table entry relaunches `ZOOM`, but in Luminary 099
    `ZOOM = P40ZOOMA`, which only clears group 3 (`TC PHASCHNG; OCT 3`). A
    restart between ignition and the zoom therefore does not redo the
    throttle-up.
  - In Luminary 116, 131 and 210 `ZOOM` is a routine (`CHECKMM`, then
    `P40ZOOM` or `P63ZOOM`) that throttles up. R10 reports this request in
    Luminary 099 only.
  - The other R10 candidate, `TWIDDLE ENGOFF1` in ascent guidance (P12's
    later 4.2 phase change), is in every Luminary build.
- **R11.** 1 certain lost-update candidate: P70 clears `DAPBOOLS` bits with
  `CS`/`MASK`/`TS` while the DAP also writes it. Another 29 are info, where
  interrupts are only possibly enabled; 6 more pairs were dropped as `EQUALS`
  overlays.
- **R2.** 67 sites with 1185 candidate data words, down from 77 sites and
  3157 in milestone 2. Another 290 flag-word candidates are listed separately.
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

- **Concurrency is partly modelled.**
  - R10 and R11 model job versus interrupt context, interrupt inhibition and
    job switch points.
  - They don't model which programs can be active at once in a mission, or
    timing: a pending task with a short delay has usually run before the next
    phase change.
  - The phase flow behind R2/R3 is still sequential.
  - R10 does not follow calls, because without calling context returns join
    unrelated programs, and callee summaries include abort paths.
- **Value signs, not ranges.**
  - Only the sign of a word is tracked, and only at `CCS`.
  - Values before the first write, ground loads, and another job's writes are
    not modelled.
  - Flag bits are still per word.
- **File-based layers.** The service layers and the crew/ground-test
  categories are identified by source file name.
- **No interpretive mode tracking.** Interpretive store widths are
  approximate. The sign analysis assumes a store may write up to six words.
- **Unresolved transfers.** 207 transfers can't be resolved statically
  (computed jumps, code in erasable, push-down targets). The CFG lists them.
- **Partial emulator.** It covers basic instructions only: no interrupts,
  timing or interpreter.
- **R7 restarts only on instruction boundaries.** The R7 sweep injects
  restarts between instructions, as yaAGC does. Mid-instruction restarts,
  which the GOJAM pilot showed are possible, are covered only by R0's
  torn-`PHSNAME` check.
- **R6 bound only.** R6 doesn't check how long a T-bit phase stays active.
- **Not yet done.** Bounded model checking (z3), timing-aware interference,
  and confirmation on the gate-level replica or yaAGC (for example, injecting
  a restart between the `P40ZOOM` request and the zoom) are later milestones.
