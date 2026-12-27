/*
 * agclift harness around the yaAGC CPU core (agc_engine.c, agc_engine_init.c
 * from github.com/virtualagc/virtualagc, GPL v2, compiled locally from
 * third_party/; nothing of yaAGC is distributed with agclift).
 *
 * The shim replaces yaAGC's socket/peripheral layer (NullAPI.c / SocketAPI.c)
 * and adds what restart experiments need:
 *   - per-location execution counts over the whole rope (bank*02000 + offset),
 *   - a log of output-channel writes with the cycle they happened at,
 *   - erasable and channel access,
 *   - a GOJAM that does what yaAGC does when a hardware alarm fires.
 * It is driven from Python through ctypes (agclift/sim/__init__.py).
 */


#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "yaAGC.h"
#include "agc_engine.h"

/* as in agc_engine.c */
#define c(Reg) State->Erasable[0][Reg]
#define AGC_P0 ((int16_t) 0)
void CpuWriteIO(agc_t *State, int Address, int Value);

#define NLOCS (36 * 02000)
#define LOGMAX 262144

typedef struct {
    agc_t agc;
    uint32_t counts[NLOCS];
    uint8_t rupt[NLOCS];        /* job code: 1 = seen with interrupts enabled, 2 = inhibited */
    int lastloc;
    int32_t log[LOGMAX][3];     /* cycle (low 31 bits), channel, value */
    int nlog;
    uint64_t lastcycle;
    uint64_t extra;             /* cycles yaAGC leaves out: untaken BZF/BZMF take 2, not 1 */
    int lastbz;                 /* lastloc holds a BZF or BZMF */
} sim_t;

static sim_t *current = NULL;

/* ---- yaAGC peripheral hooks ------------------------------------------- */

void ChannelOutput(agc_t *State, int Channel, int Value) {
    sim_t *s = (sim_t *)State->agc_clientdata;
    /* channel 7 (superbank bits) acts inside the CPU, as in SocketAPI.c */
    if (Channel == 7)
        State->InputChannel[7] = State->OutputChannel7 = (Value & 0160);
    if (s && s->nlog < LOGMAX) {
        s->log[s->nlog][0] = (int32_t)(State->CycleCounter & 0x7fffffff);
        s->log[s->nlog][1] = Channel;
        s->log[s->nlog][2] = Value & 077777;
        s->nlog++;
    }
}
int ChannelInput(agc_t *State) { (void)State; return 0; }
void ChannelRoutine(agc_t *State) { (void)State; }
void ShiftToDeda(agc_t *State, int Data) { (void)State; (void)Data; }
void RequestRadarData(agc_t *State) { (void)State; }
void UnblockSocket(int SocketNum) { (void)SocketNum; }
void BacktraceAdd(agc_t *State, int Cause) { (void)State; (void)Cause; }
FILE *rfopen(const char *Filename, const char *mode) { return fopen(Filename, mode); }

/* ---- helpers ------------------------------------------------------------ */

static int cur_loc(agc_t *State) {
    int z = c(RegZ) & 07777;
    int bank;
    if (z >= 04000) {
        bank = z / 02000;               /* fixed-fixed: banks 2, 3 */
    } else if (z >= 02000) {
        bank = (c(RegFB) >> 10) & 037;
        if (bank >= 030 && (State->OutputChannel7 & 0100))
            bank += 010;                /* superbank */
    } else {
        return -1;                      /* executing from erasable */
    }
    if (bank >= 36) return -1;
    return bank * 02000 + (z & 01777);
}

/* Z has moved from lastloc to loc: was that a BZF/BZMF falling through? */
static void moved(sim_t *s, int loc) {
    agc_t *State = &s->agc;
    if (s->lastbz && loc == s->lastloc + 1) s->extra++;
    s->lastbz = 0;
    if (loc >= 0 && State->ExtraCode) {
        int w = State->Fixed[loc / 02000][loc % 02000] & 077777;
        s->lastbz = ((w >> 12) == 1 || (w >> 12) == 6) && (w & 06000);
    }
    s->lastloc = loc;
}

/* ---- API ------------------------------------------------------------------ */

void *sim_new(const char *rom) {
    sim_t *s = (sim_t *)calloc(1, sizeof(sim_t));
    if (!s) return NULL;
    if (agc_engine_init(&s->agc, rom, NULL, 0) != 0) {
        free(s);
        return NULL;
    }
    s->agc.agc_clientdata = s;
    s->lastloc = -1;
    current = s;
    return s;
}

void sim_free(void *p) { free(p); }

/* Run n memory cycles; count each instruction location once when Z moves to it. */
uint64_t sim_run(void *p, uint64_t n) {
    sim_t *s = (sim_t *)p;
    agc_t *State = &s->agc;
    for (uint64_t i = 0; i < n; i++) {
        int loc = cur_loc(State);
        if (loc != s->lastloc) {
            if (loc >= 0) {
                s->counts[loc]++;
                if (!State->InIsr) s->rupt[loc] |= State->AllowInterrupt ? 1 : 2;
            }
            moved(s, loc);
        }
        agc_engine(State);
    }
    return State->CycleCounter;
}

/* Run until location `loc` is reached (or n cycles pass); returns cycles run. */
uint64_t sim_run_until(void *p, int loc, uint64_t n) {
    sim_t *s = (sim_t *)p;
    agc_t *State = &s->agc;
    for (uint64_t i = 0; i < n; i++) {
        int l = cur_loc(State);
        if (l != s->lastloc) {
            if (l >= 0) s->counts[l]++;
            moved(s, l);
            if (l == loc) return i;
        }
        agc_engine(State);
    }
    return n;
}

/* Take at least one step, then run until one of the locations is reached; returns it, or -1. */
int sim_run_stops(void *p, const int32_t *locs, int nlocs, uint64_t n) {
    sim_t *s = (sim_t *)p;
    agc_t *State = &s->agc;
    int prev = cur_loc(State);
    for (uint64_t i = 0; i < n; i++) {
        agc_engine(State);
        int l = cur_loc(State);
        if (l == prev) continue;
        prev = l;
        moved(s, l);
        for (int k = 0; k < nlocs; k++)
            if (l == locs[k]) return l;
    }
    return -1;
}

uint64_t sim_cycles(void *p) { return ((sim_t *)p)->agc.CycleCounter; }
/* as the hardware would count them; brings a transition not yet noted up to date */
uint64_t sim_mct(void *p) {
    sim_t *s = (sim_t *)p;
    int l = cur_loc(&s->agc);
    return s->agc.CycleCounter + s->extra + (s->lastbz && l == s->lastloc + 1);
}
int sim_loc(void *p) { return cur_loc(&((sim_t *)p)->agc); }

uint32_t *sim_counts(void *p) { return ((sim_t *)p)->counts; }
void sim_clear_counts(void *p) { memset(((sim_t *)p)->counts, 0, sizeof(((sim_t *)p)->counts)); }

int sim_log(void *p, int32_t *out, int max) {
    sim_t *s = (sim_t *)p;
    int n = s->nlog < max ? s->nlog : max;
    memcpy(out, s->log, sizeof(int32_t) * 3 * n);
    return n;
}
void sim_clear_log(void *p) { ((sim_t *)p)->nlog = 0; }

/* erasable pseudo-address: bank*0400 + offset (banks 0-7) */
int sim_get(void *p, int addr) {
    agc_t *State = &((sim_t *)p)->agc;
    return State->Erasable[(addr >> 8) & 7][addr & 0377] & 077777;
}
void sim_set(void *p, int addr, int value) {
    agc_t *State = &((sim_t *)p)->agc;
    value &= 077777;
    if (addr == RegA || addr == RegL || addr == RegQ)       /* 16-bit registers: repeat the sign, no overflow */
        value |= (value & 040000) << 1;
    State->Erasable[(addr >> 8) & 7][addr & 0377] = value;
}
int sim_get_channel(void *p, int ch) {
    agc_t *State = &((sim_t *)p)->agc;
    if (ch == 7) return State->OutputChannel7;
    return ReadIO(State, ch);
}
void sim_set_input(void *p, int ch, int value) {
    ((sim_t *)p)->agc.InputChannel[ch & 0777] = value;
}
/* ---- interrupts under the experiment's control ---- */
extern int DebuggerInterruptMasks[1 + NUM_INTERRUPT_TYPES];
/* let only interrupt `only` through (0: none, -1: all, the normal state). Global to the process. */
void sim_mask_interrupts(int only) {
    for (int i = 1; i <= NUM_INTERRUPT_TYPES; i++)
        DebuggerInterruptMasks[i] = only < 0 || i == only;
}
void sim_request_interrupt(void *p, int i) { ((sim_t *)p)->agc.InterruptRequests[i] = 1; }
void sim_set_allow(void *p, int v) { ((sim_t *)p)->agc.AllowInterrupt = v; }
uint8_t *sim_rupt_seen(void *p) { return ((sim_t *)p)->rupt; }
void sim_dump(void *p, int32_t *out) {
    for (int a = 0; a < 04000; a++) out[a] = sim_get(p, a);
}
void sim_load(void *p, const int32_t *in, int start) {
    for (int a = start; a < 04000; a++) sim_set(p, a, in[a]);
}
int sim_in_isr(void *p) { return ((sim_t *)p)->agc.InIsr; }
int sim_allow_interrupt(void *p) { return ((sim_t *)p)->agc.AllowInterrupt; }

/* What yaAGC does when an alarm triggers (agc_engine.c, "simulate a GOJAM"). */
void sim_gojam(void *p) {
    agc_t *State = &((sim_t *)p)->agc;
    int i;
    State->ExtraDelay += 2;
    c(RegQ) = c(RegZ);
    c(RegZ) = 04000;
    State->InIsr = 0;
    State->AllowInterrupt = 1;
    State->ParityFail = 0;
    State->Trap31A = 0;
    State->Trap31B = 0;
    State->Trap32 = 0;
    for (i = 1; i <= NUM_INTERRUPT_TYPES; i++)
        State->InterruptRequests[i] = 0;
    CpuWriteIO(State, 005, 0);
    CpuWriteIO(State, 006, 0);
    CpuWriteIO(State, 010, 0);
    CpuWriteIO(State, 011, 0);
    CpuWriteIO(State, 012, 0);
    CpuWriteIO(State, 013, 0);
    CpuWriteIO(State, 014, 0);
    State->InputChannel[033] |= 002000;
    CpuWriteIO(State, 034, 0);
    CpuWriteIO(State, 035, 0);
    State->DownruptTimeValid = 0;
    State->IndexValue = AGC_P0;
    State->ExtraCode = 0;
    State->SubstituteInstruction = 0;
    State->PendFlag = 0;
    State->PendDelay = 0;
    State->TookBZF = 0;
    State->TookBZMF = 0;
    State->RestartLight = 1;
}

/* Transfer control to a rope location with the given EBANK (-1: keep). */
void sim_jump(void *p, int loc, int ebank) {
    agc_t *State = &((sim_t *)p)->agc;
    if (ebank >= 0) {
        c(RegEB) = (ebank & 07) << 8;
        c(RegBB) = (c(RegBB) & 076000) | (ebank & 07);
    }
    int bank = loc / 02000, off = loc % 02000;
    if (bank == 2 || bank == 3) {
        c(RegZ) = bank * 02000 + off;
    } else {
        int b = bank;               /* banks 040-043 are FB 030-033 with superbank bit 0100 */
        if (b >= 040) { State->OutputChannel7 = 0100; b -= 010; }
        else if (b >= 030) { State->OutputChannel7 = 0; }
        State->InputChannel[7] = State->OutputChannel7;
        c(RegFB) = (b & 037) << 10;
        c(RegBB) = (c(RegBB) & 07) | c(RegFB);
        c(RegZ) = 02000 + off;
    }
    /* the engine sets Z = NextZ when an instruction completes: keep them equal,
       and drop any multi-cycle instruction in progress */
    State->NextZ = c(RegZ);
    State->PendFlag = 0;
    State->PendDelay = 0;
    State->ExtraDelay = 0;
    State->ExtraCode = 0;
    State->IndexValue = AGC_P0;
    State->SubstituteInstruction = 0;
}

int sim_fixed(void *p, int loc) {
    agc_t *State = &((sim_t *)p)->agc;
    return State->Fixed[loc / 02000][loc % 02000] & 077777;
}

extern int InhibitAlarms;
extern int ShowAlarms;
void sim_alarms(int inhibit, int show) { InhibitAlarms = inhibit; ShowAlarms = show; }

int sim_flags(void *p) {
    agc_t *State = &((sim_t *)p)->agc;
    return State->TCTrap | (State->NoTC << 1) | (State->PendFlag << 2) | (State->ExtraDelay << 3)
           | ((State->InputChannel[ChanSCALER1] & 037) << 8);
}

/* A copy of the whole simulator (CPU state, counts, log) to branch from. */
void *sim_clone(void *p) {
    sim_t *s = (sim_t *)malloc(sizeof(sim_t));
    if (!s) return NULL;
    memcpy(s, p, sizeof(sim_t));
    s->agc.agc_clientdata = s;
    return s;
}
