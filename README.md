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

`agclift confirm` also needs a C compiler. It builds the yaAGC CPU core
(`third_party/virtualagc/yaAGC`, GPL v2, fetched by the same script) into
`build/agcsim/` on first use. Nothing of yaAGC is committed or distributed.

`agclift model` needs z3 (without it, only that command and its tests are
unavailable):

```bash
python3 -m pip install z3-solver
```

`agclift replica` needs Icarus Verilog (`brew install icarus-verilog`). It
compiles the gate-level AGC netlist (`third_party/agc_simulation`, MIT, fetched
by the same script) into `build/replica/`.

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
PYTHONPATH=src python3 -m agclift confirm third_party/virtualagc/Luminary099
```

```bash
PYTHONPATH=src python3 -m agclift model third_party/virtualagc/Luminary099
```

```bash
PYTHONPATH=src python3 -m agclift timing third_party/virtualagc/Luminary099
```

```bash
PYTHONPATH=src python3 -m agclift replica third_party/virtualagc/Luminary099
```

```bash
python3 -m pytest -q
```

`replica` sweeps restarts inside instructions and writes
`reports/<program>_replica.md` and `.json`. With a full sweep of the gate-level
phase change it takes about 15 minutes; `--stride 7` samples that part and
`--no-gates` skips the netlist. Without a source it measures the instructions
and alarms (`reports/replica_instructions.md`).
`timing` replays each R11 race on yaAGC with a real interrupt at every
instruction boundary, measures how long each restart finding stays open, and
writes `reports/<program>_timing.md` and `.json` (about a minute).
`model` proves or refutes contracts of the restart code with z3 and writes
`reports/<program>_model.md` and `.json`. It takes several minutes;
`--tears-only` runs just the per-site tear search, in seconds. `confirm` replays the R3, R10 and R7 findings on yaAGC and writes
`reports/<program>_confirm.md` and `.json`. `restart` writes `reports/<program>_restart.md` and `.json`, and runs the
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

**Milestone 5: findings replayed on yaAGC** (`src/agclift/sim/`)
- **Harness.**
  - `agcshim.c` links yaAGC's CPU core (`agc_engine.c`) in place of its socket
    layer and adds the instrumentation the experiments need: per-location
    execution counts, output-channel logging, erasable access, state cloning,
    and the same `GOJAM` yaAGC performs on a hardware alarm.
  - `Sim` (ctypes) loads the rope agclift itself assembled, and checks it word
    for word against what yaAGC loaded.
  - Two pieces of setup took debugging. Channel 7's superbank bits must be
    latched in `ChannelOutput`, as yaAGC's `SocketAPI.c` does; without that,
    Pinball in banks 40–43 is unreachable and the computer TC-traps every
    40 ms. Power-up needs consistent phase pairs, otherwise all-zero erasable
    sends `GOPROG` into an infinite interpretive `GOTO`.

    All five builds then power up into P00 and idle with no restarts.
- **Experiments** (`sim/scenarios.py`). Phase tables are never written by
  hand: they come from running the program's own `PHASCHNG`/`2PHSCHNG` call
  sites in yaAGC.
  - **`check_request`:** for each group setting the static flow says may be in
    force, install it, perform the request from the instruction that loads its
    delay or priority, then compare a control run (back to the idle job) with
    a `GOJAM`.
  - **`restart_after_site`:** a restart right after a given phase change.
  - **`abort_sweep`:** a `GOJAM` at every instruction boundary of an abort
    through `POODOO`.
- **`agclift confirm`** runs these for every R3-unprotected, R3-duplicate and
  R10-pending finding, plus the R7 abort window, and reports agreement.
- **Static fix found by the replay.** yaAGC redid `FINDVAC DYNMDISP`:
  `REDO6.7` doesn't request it again but falls into `DYNMDISP`'s own code. R3,
  and its Datalog rule, now count relaunched code that runs the requested
  work's code as protection.

**Milestone 6: bounded model checking with z3** (`src/agclift/smt/`)
- **Symbolic executor** (`symex.py`). Runs lifted basic code with any word,
  channel or register unknown, and follows every path z3 finds possible. A
  limit that is hit is reported as "bound", never as proved.
- **Contracts** (`checks.py`, M1–M15). The program's own `PHASCHNG`,
  `2PHSCHNG`, `GOPROG3`, `RESTARTS` and `LONGCALL` run from arbitrary memory
  against what the spec says they do.
- **Per-site tears** (`tears.py`). A restart after every single write of every
  phase change, for each setting the phase flow allows before it. Each
  `PHSNAME` tear is then performed on yaAGC, next to an untorn control.
- **Duplicate replays now try every pair.** `confirm` used to replay one pair
  of settings per R3 duplicate, picked in hash order, so its verdicts could
  change between runs. It now replays all of them, in a fixed order.
- **The executors are checked against each other.** Every instruction form is
  fuzzed, symbolic against emulator and emulator against yaAGC. That found five
  errors in the emulator, now fixed, none of which changed an earlier result:
  `DAS` normalised signs, `INCR`/`AUG` did not wrap 37777 to +0, `MASK` and
  `CCS A` mishandled an overflowed A, and `MP` got signs of zero wrong.

**Milestone 7: timing-aware interference** (`src/agclift/timing/`)
- **Races replayed with real interrupts** (`races.py`). For each R11 candidate:
  - a witness for how interrupts come to be enabled there: a `RELINT`, a call
    that returns enabled, or a known job entry. A guessed entry doesn't count;
  - a yaAGC run of the job's own path from the read to the write-back, with an
    interrupt requested at each instruction boundary. The interrupt applies the
    effect of the program's own writer;
  - a verdict. *Lost*: the result matches neither running order. *Lost if
    enabled*: the same, but the inhibit state is unresolved. Otherwise
    *harmless*, *closed* (inhibited throughout) or *not replayed*.
- **Exposure times** (`exposure.py`): how long a phase change, a late `TBASE`
  write, an abort, a restart and each unprotected request stay vulnerable.
- **Cycle counts.** Times are in memory cycles (1 MCT = 11.72 us). yaAGC charges
  a `BZF`/`BZMF` that isn't taken one cycle instead of two; `Sim.mct` corrects
  that. `tests/test_timing.py` checks the cost table against yaAGC.
- **The lifter's flow was wrong in several places.** Checking the races against
  the source and yaAGC turned these up; all are fixed, and every report was
  regenerated:
  - **missing returns.** `IMUSTALL`, `RADSTALL`, `AOTSTALL`, `OPTSTALL`,
    `CHECKMM`, `MAGSUB`, `RRLIMCHK`, `RRLIMNB`, `BRANCH`, `ALTCHK`, `PRIOLARM`,
    `CLOCPLAY` and routines that skip with `INCR Q` or `INDEX Q; TC n` answer
    by *where* they return. Only the first return was modelled, so the code
    after a successful IMU or radar wait looked like a separate program;
  - **misread jumps.** `INDEX WHICH; TCF 13` decodes as `CCS 13`; the burn
    programs' jump tables are now followed;
  - **impossible branches.** `TS` overflow skips are now ruled out by a
    may-overflow analysis over the whole CFG (1754 on Luminary 099, was 846).
    In 5 million instructions per build on yaAGC, no skip ruled out this way
    was taken. The value-based `CCS` pruning was contradicted once each in two
    builds, by runs started mid-program on memory the program hadn't set up;
  - **contexts.** `TC RESUME` doesn't return, and code after a crew wait is a
    job's, while code after `FIXDELAY` is a task's.

**Milestone 8: restarts inside an instruction** (`src/agclift/replica/`,
`src/agclift/restart/midinstr.py`)
- **Bench** (`tb.v`, `__init__.py`). Starts any instruction of any rope on the
  gate-level replica with chosen registers and memory, raises `GOJAM` at a
  chosen time pulse, and reports memory, the alarm line that fired and the rope
  words read afterwards.
- **Measurements** (`instructions.py`). All 23 basic instructions that use an
  erasable operand (X or X, X+1) follow one rule: words are handled one per
  memory cycle, second word first, and each is erased from T06 to T10 of its
  cycle, reads included.
- **Two kinds of fault.**
  - *Torn pair*: a `GOJAM` between the two words. Any alarm can cause it.
  - *Erased word*: only an oscillator failure (`STRT2`) can cause it. Voltage,
    parity, TC-trap and RUPT-lock alarms all land at T12. The next instruction
    that touches the word fails the parity check and restarts once more; the
    word is then 0, or what that instruction stored.
- **Sweeps with those faults** (`midinstr.py`), in the emulator: a second
  restart inside a restart, and an oscillator failure inside every phase change.
- **z3** (M14, M15): the same faults inside `PHASCHNG` and `2PHSCHNG`, and in
  the phase table check.
- **Confirmed on the gates** (`confirm.py`), with the flight rope: every memory
  state left inside a real phase change, and the `PHSNAME` tears followed to the
  relaunch.

## Results on Luminary 099

These are from `reports/luminary099_restart.md`; the other four builds have
their own reports.

- **Spec confirmed by running the code.** The emulated `PHASCHNG` stores
  `(W & 17770) >> 3` at all 140 updates. Single-group updates write `PHASE`
  first and `-PHASE` last, and `PHSBB` is written before `PHSNAME`.
- **R0, torn `PHSNAME` across banks.** In 26 site/group cases a restart
  inside the `PHSNAME` `DXCH` would relaunch an unrelated address, and alarm
  1107 cannot catch it. Example: P12 and `BURNBABY` both write `OCT 04024`
  for group 4, from banks 24 and 36.
- **R0, `TBASE` set after the commit.** At 5 `2PHSCHNG` sites, `TBASE` is
  written after the phase pair is committed.
- **R1.** All restart-table entries decode to the code their source names.
- **R3, lost or duplicated work.** 135 Waitlist/Executive requests outside the
  display layer:
  - 25 where no group's setting is known;
  - 53 protected directly, 3 protected by different groups in different
    contexts, and 19 protected later through work a restart point schedules;
  - **12 unprotected requests that change program state**, among them
    `TWIDDLE STARTP47` (nothing protects P47's start during the Waitlist
    delay);
  - 1 window: `TWIDDLE ENGOFTSK` in P40 is scheduled just before the
    `2PHSCHNG` that protects it;
  - 5 display-only, 6 crew-keyed and 6 ground-test losses, reported as info;
  - **5 duplicates.** Milestone 3's `LOTHRUST` false positive is gone, because
    the `DVCNTR` −0 branch is now pruned. The `TWIDDLE TIG-5` at line 302 is no
    longer unprotected: the `DXCH -PHASE4` that stores 4.2 is now resolved, and
    4.2 restarts at `TIG-5`. The one at line 652 is now unknown: the earlier
    verdict carried phase settings over a misread jump.
- **R10, a lost throttle-up in the landing.** At
  `BURN,_BABY,_BURN_--_MASTER_IGNITION_ROUTINE.agc:407`, P63 requests `P63ZOOM`
  after TIG-0, and the next `2PHSCHNG` sets 3.3. As for P40 below, 3.3 restarts
  `ZOOM = P40ZOOMA`, which only clears group 3. `P63ZOOM` throttles the descent
  engine up *and* is the only place that connects the landing guidance
  (`LUNLAND`) to `AVEGEXIT`. So a restart between TIG-0 and throttle-up loses
  both. On yaAGC, `P63ZOOM` never runs after that restart in Luminary 099; in
  116 and 131 it does. Found only once `CHECKMM`'s second return was modelled.
- **R10, a lost throttle-up in P40.**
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
- **R11 and timing** (`reports/luminary099_timing.md`). 33 candidates, 4 of
  them with interrupts certainly enabled in the static flow:
  - **11 lose an interrupt's write on yaAGC.** The windows are 2 to 7 MCT (23 to
    82 us). Among them: P70 clearing `DAPBOOLS` bits while the DAP writes them;
    `RODCOUNT`, where a rate-of-descent click during the landing guidance's read
    and reset is lost (6 MCT); the AOT mark counters `MARKSTAT` and `MARKCNTR`;
    and `RADMODES`, when `RRANGLES` overflows into `LUNDESCH`, which calls
    `RMODINV` without the `INHINT` the normal path has;
  - 4 would lose it, but whether interrupts are enabled is unresolved;
  - 12 are closed: interrupts are inhibited from the read to the write;
  - 1 is harmless, and 5 weren't replayed (4 run interpretive code).
  - **All five builds:** 40 lost, 15 lost if enabled, 51 closed, 5 harmless, 25
    not replayed.
- **Exposure.** A phase change takes 79 to 188 MCT (median 144, 1.7 ms), a
  restart 1132 MCT (13.3 ms) up to `ENDRSTRT`, and an abort can be lost for
  51 MCT (0.6 ms). Each late `TBASE` write leaves 8 MCT, `ENGOFTSK` 119 MCT.
  Unprotected requests are exposed far longer, for their whole delay: 4.9 s for
  `TIG-30.1`.
- **Replayed on yaAGC** (`reports/luminary099_confirm.md`):
  - **R3 unprotected:** yaAGC agrees on 11 of 12. With every possible group
    setting in turn, the work starts without a restart and never after one.
    The other request (a `LONGCALL`) is inconclusive.
  - **R3 duplicates:** 2 of 5 reproduce. `NOVAC 1/ACCJOB` starts 3 times
    after the restart, against once without it.
  - **R10:** all 3 agree. `P40ZOOM` is lost in Luminary 099. Run directly, the
    3.3 restart point schedules `ZOOM = P40ZOOMA`, `P40ZOOM` never runs and
    `THRUST` stays 0. In Luminary 116, 131 and 210 the same restart runs
    `P40ZOOM` 5.0 s later (`ZOOMTIME` after `TBASE3`), sets `THRUST` to
    `BIT13` and writes channel 14 bit 4.
  - **R7:** a `GOJAM` at each of 542 boundaries of the `POODOO` abort loses it
    at the call and the first 27 instructions, up to the `DXCH -PHASE4` that
    sets 4.35 (`ALARM_AND_ABORT.agc:166`). That is the static result.
  - **Other builds:** R3 unprotected agrees on 34 requests and is inconclusive
    on 3; R10 agrees on 3, and 2 in Comanche 055 are inconclusive. Over all five
    builds duplicates reproduce in only 9 of 39, trying every pair of settings each finding allows, so R3's duplicate check
    over-reports. The abort window matches R7 on all four
    Luminary builds.
- **Model checked** (`reports/luminary099_model.md`), for every input:
  - **Proved.** `PHASCHNG` and `2PHSCHNG` store what their parameter words
    say. When the stored phase changes, a restart after any single write sees
    the old setting, the new one, or a pair that alarm 1107 catches (for
    `2PHSCHNG`, its second group). `GOPROG3` raises 1107 exactly for
    inconsistent tables and restarts exactly the active groups. `RESTARTS`
    requests exactly the stored or listed work, and tasks and long calls get
    the time they had left. `LONGCALL` loses no time. The restart path never
    writes the restart table, so repeated restarts act like one.
  - **Refuted, as R0 says.** An update that keeps the same phase value, and
    the first group of a `2PHSCHNG` that sets `TBASE`, can be torn unseen.
  - **Other builds.** The same contracts are proved and refuted on all five
    builds (Comanche 055 has no indirect variable tasks, so M8b is vacuous).
  - **Per site:** the same 26 cross-bank `PHSNAME` tears as the static check,
    found independently, and the same 5 late `TBASE` writes.
  - **New: 5 wrong-`EBANK` tears.** The static check called a tear harmless
    when both restart points share a bank. But `PHSBB` also holds `EBANK`, so
    the old restart point can come back with the new one's. In two of the
    five, relaunched code then uses switched erasable before setting `EBANK`:
    a restart inside `FAZA`'s phase change can make R61 read its counter
    `R65CNTR` from the wrong bank, and one inside `INTWAKUP`'s can make the P27
    clock update work on the wrong words.
  - **On yaAGC** all 185 `PHSNAME` tears start the predicted code with the
    predicted `EBANK`, and every untorn control starts the old one. Across all
    builds 879 of 881 are confirmed; the other 2 are inconclusive, because the
    untorn control does not start either.
- **R2.** 67 sites with 1107 candidate data words, down from 77 sites and
  3157 in milestone 2. Another 280 flag-word candidates are listed separately.
- **R4.** `STARTSB2` clears `IMUCADR`, `OPTCADR`, `RADCADR`, `ATTCADR`,
  `LGYRO` and `DSPLOCK`, and leaves only bit 6 (gyro enable) set in channel
  14. Some active group's restart point redoes the gyro work after each of
  `LGYRO`'s 4 writers. (Earlier reports said none did: they missed P51/P52's
  phase changes, which come after `IMUSTALL`'s good return.)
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

- **Restarts inside an instruction** ([report](reports/luminary099_replica.md),
  [hardware measurements](reports/replica_instructions.md)).
  - **Ordinary alarms add nothing new to a restart in progress.** They land at
    T12, so all they can do is split a two-word instruction. None of the 11
    splits inside a hardware restart changes its outcome. In a phase change,
    they cause the `PHSNAME` tears already listed under R0.
  - **The model matches the gates.** A real phase change was restarted at all
    1788 of its time pulses. Every memory state left was one of the 49 the
    emulator predicts, and all 49 occurred.
  - **The tears are real on the gates too.** 31 of 31 on Luminary 099 relaunch
    the predicted wrong code or `EBANK`; 178 of 178 across the five builds, one
    per site and kind.
  - **An oscillator failure can erase a word unseen.** Erased phase words are
    always caught (alarm 1107). The rest of the restart table has no check: an
    erased `PHSNAME` relaunches address 0, `PHSBB` the wrong bank, and
    `PHSPRDT` the wrong priority or kind of job. This can happen while
    `RESTARTS` reads the table, and in phase changes at 70 of 130 sites.
  - **z3** proves erasure harmless inside `PHASCHNG` and `2PHSCHNG` when the
    stored phase changes (M14), except where a type B or C word reuses the old
    priority: the routine reads it before it marks the table as changing.
  - Other exposed words: `TIME1`/`TIME2` while they count, and the self-check's
    saved words, whose loss leaves the memory under test unrestored.

## Limitations

- **Concurrency is partly modelled.**
  - R10 and R11 model job versus interrupt context, interrupt inhibition and
    job switch points.
  - They don't model which programs can be active at once in a mission, so a
    race that `timing` calls lost is possible, not certain to occur.
  - R10 ignores timing: a pending task with a short delay has usually run
    before the next phase change.
- **Race replays are partial.** One path per race is run, on otherwise idle
  state. The interrupt applies the writer's effect to the word rather than
  running the whole handler; where the effect can't be derived it is taken as
  any one-bit change. Windows that run interpretive code aren't replayed, and
  some context entry points are still guessed from how code exits.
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
- **Unresolved transfers.** 208 transfers can't be resolved statically
  (computed jumps, code in erasable, push-down targets). The CFG lists them.
- **Partial emulator.** It covers basic instructions only: no interrupts,
  timing or interpreter.
- **Mid-instruction coverage.** The `POODOO` abort sweep and the R3/R10 replays
  still restart only between instructions. The mid-instruction sweeps cover the
  hardware restart and the phase changes, not other program data (R2) that a
  restart might find erased.
- **Erasure is the replica's.** It replaces core memory with MRAM timed like the
  original. When a real core plane loses a word is not measured here, and T04,
  where the strobes meet, is undefined on the replica.
- **R6 bound only.** R6 doesn't check how long a T-bit phase stays active.
- **Replays start from P00.** `confirm` installs the phase table and performs
  the request, but the rest of the program state is that of an idle computer
  after power-up, and restarts land between instructions (as in yaAGC). A
  verdict says what the restart logic does with that phase table. It doesn't
  replay a mission: a 2PHSCHNG's other group may run its restart point on
  unset state, as Luminary 210's P40 group 4 does, which loops on restarts.
- **What "proved" covers.** M1–M15 hold for the routines they name, with
  interrupts inhibited, the clock still during a run, and the assumptions the
  report lists. In particular:
  - in M3–M5 one restart cuts between writes and a write is atomic. M14 adds
    erased words, for one group at a time and one failure per run;
  - elapsed time is known only modulo 163.84 s, so a `TBASE` older than that is
    still misread (R6).

  Per-site tears depend on the static phase flow for what was set before, and
  on the source's `EBANK=` for the caller's bank. The search for code that uses
  a wrong `EBANK` stops at the interpreter.
