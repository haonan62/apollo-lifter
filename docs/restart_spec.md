# Restart semantics spec (Luminary 099)

This spec says what an AGC restart does, so the lifter can model it as an edge in
the IR and check properties R0–R9 against the lifted code. File references are
to Luminary 099 sources unless they name `agc_engine.c` (yaAGC).

**Key:** ✔ read in the source · Ⓔ confirmed in yaAGC · Ⓥ confirmed on the
gate-level Verilog replica · **?** still open.

## 1. State

**Machine state:**
- Erasable memory (8 banks × 256 words) and the read-only rope.
- Central registers: `A` and `Q` (16 bits), `L`, `Z`, `EB`/`FB`/`BB`, and the
  interrupt save registers `ARUPT`, `BRUPT`, `ZRUPT`.
- Control flags: interrupts allowed, inside an interrupt handler, after
  `EXTEND`, pending `INDEX` value.
- I/O channels, hardware counters, pending interrupt requests.

**Restart state** (all in erasable memory):

| Name | Meaning |
|---|---|
| `-PHASEg`, `PHASEg` (g = 1…6) | Phase pair per group, complement first ✔. `NUMGRPS = FIVE` counts 5 down to 0. |
| `TBASEg` | Time base per group, stored as `−TIME1` ✔ |
| `LONGBASE` | One shared two-word time base for long calls ✔ |
| `PHSNAMEg`, `PHSPRDTg` | Variable restarts: restart address (two words) and its priority or delay |
| Executive | 8 core sets (`PRIORITY` +0 … +84), `VAC1USE`–`VAC5USE`, `NEWJOB` |
| Waitlist | `LST1[0..7]` (delays), `LST2[0..8]` (task addresses), one long-call slot `LONGCADR`/`LONGTIME` |
| Other | `REDOCTR`, `FAILREG[0..2]`, `MODREG`, flag words, device locks (`LGYRO`, `IMUCADR`, `OPTCADR`, `RADCADR`, `ATTCADR`, `DSPLOCK`, …) |

## 2. Phase encoding

- **Consistent(g):** `-PHASEg` is the bitwise complement of `PHASEg`. `GOPROG3`
  checks this with `RXOR`, expecting −0 ✔. A mismatch gives alarm 1107 and a
  fresh start.
- **Cleared:** `DCA NEG0` / `DXCH -PHASEg` writes (−0, +0); `NEG0` sits directly
  before `ZERO` in `FIXED-FIXED_CONSTANT_POOL.agc` ✔.
- **Phase values:** 0 inactive, 1 redisplay, odd ≥ 3 one table entry, even ≥ 2
  two table entries.

`PHSCHNG2` computes group = `W & 7` and stored phase p = `(W & 17770) >> 3`
(the shift is `MP BIT12`) ✔:

| Type | Parameter word W | Stored `PHASEg` |
|---|---|---|
| A | `TL0 00P PPP PPP GGG` | Phase in bits 7..1 |
| B | `TL1 DAP PPP PPP GGG` | `OCT1000` set, D = `OCT400`, A = `OCT200`, phase in bits 7..1 |
| C | `TL0 1AD XXX CJW GGG` | `OCT400` set, A = `OCT200`, D = `OCT100`, CJW in bits 3..1 (C = 4 long call, J = 2 job, W = 1 task) |

T = set `TBASEg`; L = set `LONGBASE`; D = a priority/delay word follows; A = a
two-word address follows. `PHASCHNG` consumes 1 + D + 2·A inline words.

**Negative phases can't occur** (R9): every writer stores a non-negative value,
so `GOPROG3`'s negative-phase branch is dead code.

## 3. Writers

**`PHASCHNG` (`PHASE_TABLE_MAINTENANCE.agc`)** runs under `INHINT`, which does
not block `GOJAM`. Write order ✔:
1. `PHASEg`
2. types B and C: `PHSPRDTg`, then `PHSNAMEg` (two words, by `DXCH`)
3. optionally `TBASEg ← −TIME1`, `LONGBASE ← TIME2:TIME1`
4. `-PHASEg`

**`-PHASEg` is a commit only when the stored value changes.** Same-group type C
updates store identical flag/CJW values, so the pair stays consistent throughout
and every field takes effect as soon as it is written.

**Other writers:** `2PHSCHNG` (first group by one `DXCH`); direct
`DXCH -PHASEg` in `POODOO` (4.35), `GOTOPOOH` (4.33), and the clears in
`MR.KLEAN`/`P00KLEAN`/`V37KLEAN` ✔. `NEWPHASE` (phase in A, group inline).

## 4. Triggers

| Trigger | Path |
|---|---|
| Hardware `GOJAM` Ⓔ (parity, night watchman, rupt lock, TC trap, standby) | `Q←Z`, `Z←4000`, interrupts enabled, not in a handler, pending requests cleared, channels 5, 6, 10–14 cleared, erasable untouched (`agc_engine.c`). Then `GOPROG`. |
| `BAILOUT1` (1201, 1202 in `EXECUTIVE.agc`; 1203 in `WAITLIST.agc`) | `WHIMPER` → `ENEMA` |
| `POODOO` | sets 4.35 → `GOPOODOO` → `WHIMPER` → `ENEMA` |
| `GOPROG2` | V37 program change: every program change is a software restart |
| `ENEMA` | also called directly by P70/P71 |
| Fresh start | V36 (`SLAP1`), invalid `ERESTORE`, or alarm 1107 during restart |

Address 4000 runs `INHINT; CAF GOBB; XCH BBANK; TCF GOPROG`. Interrupts can't be
taken right before `INHINT` and `GOJAM` clears pending requests, so the restart
entry is atomic.

## 5. Procedure

`STARTSUB` → `STARTSB1` → `STARTSB2` fall through, ending `TC Q` ✔. Entry:
hardware restart `GOPROG` → `STARTSUB`; `ENEMA` → `STARTSB1`; `GOPROG2` →
`STARTSB2`.

- **`STARTSUB`:** restart downlink, reset radar modes.
- **`STARTSB1`:** push `TIME3`–`TIME5` far out, disable T6, DAP idle.
- **`STARTSB2`:** keeps engine and ISS-warning bits, `CH12` IMU bits, `CH13`
  telemetry bits, `CH14` gyro enable; **kills every task** (`LST1 ← NEG1/2`,
  `LST2 ← ENDTASK`), **kills every job** and frees the VACs; clears `LGYRO`,
  `IMUCADR`, `OPTCADR`, `RADCADR`, `ATTCADR`, `DSPLOCK`, `MONSAVE`, `FLAGWRD4`.
- **Hardware restart only:** `REDOCTR++`, save bank and `Z` in `RSBBQ`,
  `LIGHTSET`, erasable-test recovery via `ERESTORE`, `SETINFL` (re-sends engine
  ON/OFF from `ENGONBIT`).
- **Then (`GOPROG2A` → `GOPROG3`):** validate g = 6…1 (1107 on mismatch);
  `MMDSPLAY`; clear `DIDFLAG`, `RODFLAG`, `P21FLAG`; for g = 6…1 with
  `PHASEg ≠ +0` run `RESTARTS(g, |φ|)`; if none active and `MODREG ≠ −0` go to
  `GOTOPOOH`, else `ENDRSTRT`.

## 6. `RESTARTS(g, φ)`

- φ = 1: `FINDVAC(PRIO14, INITDSP)`.
- Type C: CJW selects job (`FINDVAC` if `PHSPRDTg > 0`, `NOVAC` if < 0), task
  (`WAITLIST`) or long call (`LONGCALL`). The dispatch computes `kind − 2` and
  branches with `CCS`; for J = 2 that is **−0**.
- Type B: a variable job plus the first table entry for `φ & 177`.
- Table entries (`RESTART_TABLES.agc`): `SIZETAB` holds base offsets; entries are
  `PRDTTAB` + `CADRTAB` (two words). Odd phases: offset `P + (P >> 1)` (via `SR`);
  even: `SIZETAB + 3P`; odd/even test via `CYR` and `CCS`.

| `CADRTAB` | `BBCON` | Kind | `PRDTTAB` |
|---|---|---|---|
| > 0 | — | job | priority (> 0 `FINDVAC`, < 0 `NOVAC`) |
| < 0 | < 0 (bit 10) | task | delay, `−GENADR` of a delay word, or −0 = now |
| < 0 | > 0 | long call | `GENADR` of a two-word delay (2.3's is a constant in the target's fixed bank) |

- Tasks start after delay − (`TIME1` + `TBASEg`) mod 2¹⁴ (≤ 0 → 1 cs); long
  calls after delay − (`TIME2:TIME1` − `LONGBASE`).
- The relaunch is done by code built in erasable at `GOLOC −1 … +2`
  (`VAC5 +20D`) and entered with `TC GOLOC −1`: **the IR must model code
  executed from erasable.**
- Reading an indirect delay passes the `BBCON` through `BBANK`, which drops its
  superbank bits. A timed entry of that form in banks 40–43 would restart in
  the wrong bank; no build has one.
- Relaunched work sees erasable memory as it was at the restart.

## 7. Restart timing (hardware)

yaAGC restarts only between instructions. The gate-level replica disagrees Ⓥ
(`experiments/gojam_pilot/`, `reports/replica_instructions.md`):
- `GOJAM` aborts the instruction in progress. A two-word `DXCH` can be left
  half-written: X+1 new, X old.
- A `GOJAM` between an erasable word's destructive read (T05–T06) and its
  rewrite (T10–T11) leaves the word `000000` with bad parity.
- This holds for every instruction with an erasable operand, reads included.
  Words are handled one per memory cycle, second word first.
- Voltage-fail, parity-fail, TC-trap and RUPT-lock alarms land at T12, so they
  can tear pairs but not erase. Standby and the night watchman enter the same
  T12 gate in the netlist (not run). Oscillator fail (`STRT2`) acts at once, at
  any time pulse, and is the only source that can erase.
- Erasable parity is checked on read. Any instruction that touches an erased
  word, a store included, raises a parity alarm and a second `GOJAM` at T12. The
  word is then `00000` with good parity, or what the instruction stored.
- The clock survives any T12 alarm: a count request outlives the `GOJAM`. An
  oscillator failure during the count zeroes `TIME1` or `TIME2`.
- `A` and `L` after a mid-instruction `GOJAM` can be old, new or zero. The
  restart code does not rely on them.

Measured on yaAGC for Luminary 099 (`agclift timing`; 1 MCT = 11.72 µs): a phase
change takes 79–188 MCT, `GOJAM` to `ENDRSTRT` 1132 MCT, and each `TBASE` written
after the commit is late by 8 MCT.

**Restart edges in the IR therefore go between memory cycles**, and
asynchronous sources may also zero the word being accessed.

## 8. Properties

| ID | Property |
|---|---|
| **R0** commit discipline | Writers write `PHASEg` first and `-PHASEg` last with restart data between. List silent-tear sites: (a) job class flip (priority written, address not yet); (b) T-bit sites: `TBASE` written after `PHSNAME`; (c) half-written `PHSNAME` (real per §7). |
| **R1** valid targets | Every reachable (g, φ) has an entry within `SIZETAB` bounds, of a sensible kind, with `BBCON` matching the target's bank. Flag `1.2SPOT` if reachable. |
| **R2** safe re-execution | Variables written between a phase change and the restart point that the relaunched code reads as inputs. |
| **R3** lost or duplicated work | A service call at s is protected iff some group active at s relaunches code that reaches s again or reproduces its effect. Report unprotected `WAITLIST`/`NOVAC`/`FINDVAC`/`LONGCALL`/`TWIDDLE`/`FIXDELAY`, and work two groups both relaunch. Name matching is not enough (only 23 of 146 named sites match). |
| **R4** locks | Locks cleared by `STARTSB2` are re-acquired consistently or idle. Open: `LGYRO` cleared while `CH14` gyro enable kept. |
| **R5** single `LONGBASE` | At most one active group depends on `LONGBASE`. Only 4.25 (`BURN,_BABY,_BURN`) and 2.3 (`INTEGRATION_INITIALIZATION`) set it; the Waitlist has one long-call slot. |
| **R6** time-base range | A T-bit phase stays active less than the `TIME1` wrap (~163 s); delays ≤ 16250 cs. |
| **R7** restarts during restarts | `GOJAM` inside `GOPROG3`, `GOPOODOO`, or the erasable-test window still converges. |
| **R8** I/O re-issued | Windows where `ENGONBIT` and the engine channel disagree. |
| **R9** no negative phases | Every writer stores a non-negative `PHASEg`. |
| **R10** protection until started | A restart clears the Waitlist and Executive, so requested work must stay protected from the request until it starts, through the requester's later phase changes, and a job's remaining work must stay protected when a task it scheduled moves the job's group on. |
| **R11** no lost updates | A job does not read a word and overwrite it with interrupts enabled in between when interrupt-context code (tasks, handlers) writes the same word. |

## 8a. Status of each property (agclift, Luminary 099)

| ID | Checked by | Result |
|---|---|---|
| R0 | emulated PHASCHNG + phase dataflow; model checked (z3) and replayed on yaAGC and on the gate-level replica | proved safe when the stored phase changes; 26 cross-bank PHSNAME tears; 5 same-bank tears that restart with the wrong EBANK; 5 `2PHSCHNG` TBASE-after-commit windows; an oscillator failure can also erase `PHSNAME`, `PHSBB` or `PHSPRDT` unseen at 70 of 130 sites |
| R1 | table decode + emulated RESTARTS; RESTARTS model checked | all entries consistent; every setting relaunched as stored, with the time it had left |
| R2 | must-write dataflow with callee summaries | 67 candidate sites, 2564 data words (flag words listed apart) |
| R3 | phase flow (with resolved direct writes and pruned CCS/TS edges), pairwise joint flow, phase guards; cross-checked in Datalog; replayed on yaAGC | 12 unprotected state-changing requests (yaAGC: 11 lost, 1 inconclusive), 1 window (`ENGOFTSK`, 119 MCT), 5 duplicates (yaAGC: 2 reproduce) |
| R4 | emulated STARTSB2 | locks cleared; CH14 keeps only gyro enable (bit 6); after each LGYRO writer some active restart point redoes the gyro work |
| R5 | phase dataflow | no conflict found |
| R6 | constant delays + relaunched tasks | all within 1..16250 cs; activity duration not checked |
| R7 | GOJAM injected at every instruction boundary (emulator and yaAGC) and inside every instruction of the hardware restart (emulator); restart path proved never to write the restart table | hardware restart converges for every T12 alarm, but not if an oscillator failure erases a restart word `RESTARTS` is reading; POODOO abort lost if hit in its first 27 instructions (same window on yaAGC) |
| R8 | engine-command sites | flag always updated first |
| R9 | emulated writes + direct writers | no negative or inconsistent pairs (12 computed writers unchecked) |
| R10 | thread contexts + requester walk; replayed on yaAGC | `P63ZOOM` (landing throttle-up and guidance hookup) and `P40ZOOM` not redone by 3.3 (`ZOOM = P40ZOOMA`; on yaAGC `THRUST` stays 0, while Luminary 116+ throttles up); `ENGOFF1` after P12's 4.2 (lost on yaAGC) |
| R11 | thread contexts, inhibit flow, same-symbol interrupt writers; replayed on yaAGC with an interrupt at every instruction boundary | 33 candidates: 13 lose the interrupt's write (windows of 2–7 MCT, and two interpretive ones of 130 MCT that `V82FLAGS` guards), 4 more if interrupts are enabled, 12 closed, 1 harmless, 3 not replayed |

## 9. Site statistics (Luminary 099)

140 `PHASCHNG`/`2PHSCHNG` call sites: 86 type C (82 jobs, 4 tasks), 51 type A,
3 type B. By group: 4 → 71, 2 → 37, 6 → 12, 3 → 9, 5 → 9, 1 → 2. 13 set the T
bit. These are regression facts for the lifter.

## 10. Open

- When a real core plane, rather than the replica's MRAM, loses a word.
- Night-watchman and standby restarts, by experiment rather than by netlist.
- A `T3RUPT` still pending after `GOPROG2` (which leaves `TIME3` alone).
