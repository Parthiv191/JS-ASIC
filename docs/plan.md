# Plan

Owner: supervisor role. Breaks the milestones in chip-spec §4 into tasks. Date changes to a
milestone are proposed to verification, which owns chip-spec. Replaces the old plan in
`docs/superpowers/plans/` (kept for its task designs).

Status as of **2026-12-23**. Dates marked * are the supervisor's proposal, not yet agreed by the
owning role.

## 1. Milestones and gates

| Milestone | By | Done when (chip-spec §4) | Status |
|---|---|---|---|
| M1 first end-to-end chip | Nov 29 | one engine, host SPI and the program SRAM run a UART program; hardened, precheck and GL clean; co-sim passes on UART | **Met 12-05** (6 days late): gate-level co-sim on `main`'s netlist passes 133 of 134 (A12, #46). Tagged `m1-first-chip` at 0c490e8 (12-10), the latest `main` with every check green, which is well past M1: two engines, capture and the fuzz unit |
| M2 Core complete | Dec 13 | Core passes on the FPGA (verification.md §4, rows F1–F10, 100 in a row) | **Met 12-15** (2 days late), with the I2C rows (F4, F5, F8's I2C) waived for want of a 5 V to 3.3 V shifter; I2C stays covered by co-sim at RTL and gate level and by `fpga/sim` (decisions 12-15, #162). F9's latency awaits a 100-run rerun. Tagged `m2-core` at 79eb1a7, the bitstream the gate ran on |
| **Gate** | **Dec 15** | Core on the FPGA, **and** the fuzzer model beats the baseline; it decides whether the submitted build **enables** the fuzz unit (chip-spec §4, revised 12-02 in #99) | **Passed 12-15**: the fuzz unit stays in the submitted build (§6) |
| Improvement rounds | Jan 12* | each block passes its evidence gate (§8) and is switched on; `main` stays submittable | **Under way.** CRC is on the chip (#214). The CODEC lanes (#219) and the Plus debug commands (#223) are in the RTL, off by default. 29 protocols (#199, #206, #212) |
| Final layout, submit | Jan 12–17 | final harden, full GL regression, final docs; hard deadline Jan 18 | Evidence gates replace the feature freeze (§8) |

Tags on `main`: `m1-first-chip`, `m2-core`, `r1-…` per round. The last good tag is what we
submit if a later round fails.

## 2. Tasks

| # | Task | Owner | Depends on | Date | Status |
|---|---|---|---|---|---|
| V1–V4 | v1 encoding, trace contract, model to v1, co-sim harness | verification | — | Nov 18 | Done (#5–#8, #16–#19) |
| V3b | model to v1: clocked XFER, START/STOP, MEAS | verification | V3 | Nov 20 | Done (#29–#33, #39, #40, #42, #73) |
| V4b | co-sim on UART, all roles, RTL pins, gate level; then both engines | verification | V4, D5 | Nov 27 | Done (#25, #53, #56, #115) |
| V5 | FPGA bring-up (Basys 3): layers 1–5, then LOOPBACK | verification | D4 | Nov 20 | Done 12-05 (#46): layers 2–6 and LOOPBACK, 100 in a row |
| V6 | Core on the FPGA: F3–F10 against a microcontroller or real devices | verification | V5, D7 | Dec 13 | Done 12-15 (#144, #153, #162) with a Mega 2560; I2C rows waived; F9 latency's 100-run rerun open |
| V7 | fuzzer instructions (FZ) in isa.md, the model and the compiler | verification | — | Dec 1 | Done (#57) |
| V8 | host software (`host/`) | verification | D2 | Nov 27 | Done (#46, #117) |
| V9 | random programs, the rule cross-check, mutation testing | verification | V3b | — | Done so far (#58–#79, #84, #107, #114); open items in isa §5 |
| V10 | library breadth: PS/2, 1-Wire, DMX512, LIN, JTAG, MDIO, WS2812, HD44780, UART options | verification | V3b | — | Done (#103, #109) |
| V11 | held-out oracles, both directions | verification | V10 | — | Done (#109, #112, #113) |
| V12 | formal: host SPI, fetch, bus detector, host FIFOs, fuzz budgets, let-go under DBG_HALT | verification | — | — | Done (#88, #96, #98, #111, #126, #125) |
| V13 | RTL mutation testing, nightly co-sim, co-sim at every tick | verification | V4b | — | Done (#142, #143, #147, #150, #156, #158, #160, #164, #180, #189, #190, #192) |
| V14 | sigrok as the outside decoder for the library | verification | V10 | — | Done (#202): 27 of 29 protocols |
| D1–D6 | CI filter, SRAM, bring-up layers 1–4, engine 0, FIFOs, first PnR | devOps | — | Nov 21 | Done (#9–#14, #36, #38) |
| D7 | clocked lanes, bus detector, engine 1 (layer 6) | devOps | D5 | Dec 5 | Done (#48, #50, #51, #91) |
| D8 | capture log, DBG_HALT and readback | devOps | D7 | Dec 9 | Done (#91, #92, #125) |
| D9 | area and timing verdict at engine 1's harden | devOps | D7 | Nov 18 | Done 12-02 (#91): two engines fit at 55%, +1.53 ns |
| D10 | fuzzer model (`toolchain/emu/fuzz/`) and the baseline comparison | devOps | V7 | Dec 12 | Done (#34, #41); rerun at 32 slots (bus-fuzzer §7.3) |
| D11 | CI on TT's `ttihp27a` flow, co-sim and formal in CI; the shuttle's tt-support-tools (#170); the current `ttihp27a` tag (A22) | devOps | — | Dec 1 | Done (#82, #85, #119, #120, #170, #171) |
| D12 | the on-chip fuzz unit (Novel) in RTL, behind `FUZZ`; ring4 seed pick | devOps | D10 | — | Done (#100, #105, #108, #121, #139, #148) |
| D13 | sign-off closure: slew on the SRAM pins and the strip above them | devOps | — | — | Done (#149, #157, #173, #223): `main`'s gds green, 59.8 %; a failed sign-off check now fails the run (#214) |
| S1–S3 | `challenge.md`, `plan.md`, `info.md`, `info.yaml`, writeup and demo skeletons | supervisor | — | Nov 20 | Done (#20, #21, #26, #80) |
| S4 | M1 evidence and the `m1-first-chip` tag | supervisor | V4b, D6 | Nov 29 | Done 12-10 (tag at 0c490e8) |
| S5 | Dec 15 gate report: met or not, with evidence and the cut order | supervisor | V6, D10 | Dec 14 | Done: passed (§6, decisions 12-15) |
| S6 | writeup filled from `main` | supervisor | — | Jan 17 | Draft 12-10; gate and M2 results in 12-20; the round's results and limits to finish |
| S7 | `info.yaml` description to the current scope (triggers gds) | supervisor | — | Jan 12* | Open: lands with the next change that runs a layout, so it costs no extra one |
| S8 | A short demo video from the FPGA runs (the brief: "not required, but we'll look at it") | supervisor (script), verification (recording) | §7 B1–B3 | Jan 10* | Proposed; script by Jan 3* |
| S9 | Field review: Codex's 12-13 review re-checked, the public field re-surveyed (team-private, outside the repo) | supervisor | — | Dec 20 | Done; its work is §7 |
| S10 | Blind trial rules (§7 A3) | supervisor | — | Dec 28 | **Drafted 12-23** ([blind-trial.md](blind-trial.md)), with verification's points in; final when the pool's hash is on `main` |

## 3. Risks

Each risk names the role that decides it and the date it's decided by.

| # | Risk | Effect | Mitigation | Decides | By |
|---|---|---|---|---|---|
| 1 | **Layout time.** The one chip tried with CODEC and `DEBUG` on hit CI's 5 h 30 min limit on 12-23 (run 51251940984, before the 220 µm wire cap). `main`, with both off, took 4 h 39 min on its last run (3 h 8 min on a faster runner), at 59.8 % and 43 of 64 routing rounds | CODEC and debug can't ship if their layout can't finish | devOps's next run has the 220 µm cap. If CI is still too slow, lay it out on a team machine: the brief allows a local run submitted with TT's custom GDS action if it passes precheck. If neither works, switch on CODEC without `DEBUG` | devOps (area, time), verification (scope) | Jan 5* |
| 2 | Timing at 40 MHz: slow corner +4.27 ns, fast hold +0.084 ns on `main` (#223) | hold is the tighter margin; its gate is +0.02 ns | the sign-off table in every layout run | devOps | each PR |
| 3 | **CODEC has no co-sim yet**, only a plan (#220): no cases, no co-sim build with it on, no CODEC in the random programs | it can't be switched on, so no USB-LS on the chip | the cases and a `CODEC=1` co-sim job; devOps's own tests and the reviewer's 400 random programs found no difference | verification (cases), devOps (CI job) | Dec 31 |
| 4 | `cosim` isn't a required check (#120). A red co-sim no longer blocks a merge | an RTL change could merge past a co-sim failure | add `cosim` (and `formal`) to `main`'s required checks; needs a repo admin | repo owner | Dec 23* |
| 5 | **SRAM power method.** The brief's FAQ says a custom `pdn_cfg.tcl` still needs ExtendPowerStripes; ours draws the connections itself. LVS and the connectivity report are clean | TT could ask for a change late | question to TT drafted (challenge Q4) | the team's humans send it | Dec 28* |
| 6 | **Late RTL.** With no freeze date, a block can land close to Jan 17 | no time for a second layout if one fails | §8: a block not on and green by Jan 12 ships switched off | devOps, verification | Jan 12* |

Closed 12-23: breadth (old risk 3: 11 protocols then, 29 now); the flow pin (old risk 5, #171).
Closed since 12-10: M2's device rows (old risk 3, by #162); slew at sign-off (by #157, #173).
Earlier: area (by D9 and #100), timing (by #82), devOps's pause (work resumed 12-02).

## 4. Weekly status

| Week of | Done | Next | Risks | Gate |
|---|---|---|---|---|
| Dec 21 (to 12-23) | CRC in the model and on the chip (#194, #214); CODEC in the model, the compiler and the RTL, off (#195, #196, #219); debug commands, off (#223); 18 more protocols, and sigrok (#199, #202, #206, #212); the device stand-in (#215); the blind trial's harness (#198); a whole UART transaction proved (#218, #222); the learning claim tested on unseen devices (#208, #211); the flow on `ttihp27a` (#171) | CODEC co-sim; a layout with everything on; the trial's pool; USB-LS firmware | layout time (1), CODEC co-sim (3) | passed |
| Dec 16 | gate passed, M2 met (#162); ring4 (#139); slew closed (#157, #173); host read rules (#129, #131); RTL mutation rounds 3–6 and the nightly co-sim (#142–#165, #150); the external campaign (#130); cut builds in CI (#128); size cuts (#175–#187) | §7: the CRC and CODEC estimates, the breadth sprint, the blind trial's rules; merge #174 → #169 → #171 | breadth (risk 3); no Plus RTL yet | passed |
| Dec 9 | engine 1, LOOPBACK, DBG_HALT, capture (#91, #92); the fuzz unit on chip (#100, #105, #108); FPGA bring-up layers 2–6 and 1,000 random programs (#46); 8 more protocols and the held-out round (#103, #109, #112, #113); formal in CI (#111, #119); co-sim with both engines (#115); M1 tagged | F3–F10 on the board (M2, Dec 13); merge #121, #123, #125, #126; the gate report (Dec 14) | M2's device rows not yet run; `cosim` not required | model half met; FPGA half = M2 |
| Nov 18 | clocked XFER, duplex and stretching, the bus detector and gated lines on one engine (#48, #50, #51); co-sim on SPI and I2C (#53, #56); FZ ops (#57); random programs and mutation testing (#58–#79); demo.md agreed (#52); TT's Q3 answer | gate-level co-sim on `main` and the M1 tag; restart devOps (#54, the area pass, engine 1); the FPGA board session | engine 1 not started and no devOps work since 11-12; D9 overdue | model half met; FPGA half waits on the board session |
| Nov 11 | engine untimed half (#13), bring-up layers 1–4 (#10–#12), model V3b mostly done (#29–#33), fuzzer model beats the baseline (#34), timed steps (#14), area pass (#36), FIFOs (#38), sign-off clock 40 MHz and the engine order (#45), CI apt retries (#47) | the area decision (risk 1), co-sim (#16 merged, #25), FPGA bring-up (#46) | two engines fail sign-off; thin timing margin | model half met; FPGA half not started |
| Nov 10 | v1 encoding, trace port, model v1 timing (#5–#8, #17–#19), CI filter (#9); engine stack in review (#10–#14), co-sim draft (#16) | merge #10–#14, FIFOs, co-sim | area trend, slow corner, no fuzzer model | not started; 5 weeks out |

## 5. Open asks

Requests between roles, collected from the `For <role>:` lines in handoffs and PR descriptions.
Each status PR refreshes the table and closes rows that are done.

| # | Ask | From | To | Since | Status |
|---|---|---|---|---|---|
| A26 | Record from the final layout that LVS matches and every VPWR/VGND shape is connected | supervisor | devOps | 12-21 | Automatic since #214: every layout run prints it and fails if not. Clean on 8297a0b |
| A27 | chip-spec §4: replace "RTL freeze Jan 3", "Full GL run before Jan 11" and the Plus row's "before the RTL freeze" with §8's gates, and add a decisions row that supersedes 12-21's | supervisor | verification | 12-23 | Agreed by verification 12-23; its PR to come |
| A28 | CRC co-sim gaps: `test_crc` runs on every push, but only as P0 on engine 0, and random programs never draw `CRC` ops | supervisor | verification | 12-23 | Verification proposes an engine 1 case and random CRC |
| A29 | Nightly issue #203: `test_random_stop` can aim a stop at tick 268, and the harness can't land one before 270. A test bug, by verification's reading of 12-23; it can come back on any seed (it failed at 80900000) | supervisor | verification | 12-23 | Open: allow no aim below 270, rerun that seed, close the issue |
| A30 | #214's review: the RTL and the model differ when a follower with CHK or RESYNC starts illegally late. Send the two reproducing cases to verification, which decides which side is right | verification | devOps | 12-22 | Open |
| A31 | A CI job that runs co-sim with `CODEC=1`; and the all-on layout's verdict, with why the trial timed out | verification, supervisor | devOps | 12-23 | Open; risks 1 and 3 |
| A15 | Apache 2.0 rules (challenge §6) into the role files: only Apache/MIT/BSD/ISC files come in, each with a `NOTICE` line in the same PR | supervisor | the team's humans | 11-21 | Open (followed so far: #46 added Digilent's line) |
| A18 | Add `cosim`, `formal` and `changes` to `main`'s required checks (risk 4); delete old branches once verification confirms nothing is needed from them: `verification/fpga-week1`, `verification/formal-host-fifo` (#95, closed) and `verification/proto-nec` (#204, closed) | devOps (#120, handoff 12-20) | repo owner | 12-07 | Open: this account has no admin rights |
| A19 | `decisions.md` has the 12-03 rows for UART options, DMX512 and LIN twice (old and revised text; still there 12-21); #109 meant to drop the old ones. Likely cause: `.gitattributes` merges this file with `union`, which keeps both sides, so a deleted row comes back on merge. Rows should be revised by a new row, never deleted (the log's own rule) | supervisor | verification | 12-10 | Open |
| A21 | Demo step 15 (proposed): the library's JTAG, MDIO, LIN, DMX512 and WS2812 on the board under LOOPBACK, and one against a real part. The brief judges "protocols it wasn't designed for" first, and #115's co-sim cases already exist for `bringup.py library` | supervisor | verification | 12-10 | Open; after M2 |

Closed 12-23: A13 (#210); A22 (#171); A23 (#193, #197: no table jump); A24 (devOps, 12-22: CRC +2.2 %, CODEC +0.95 %).
Closed since 12-10: A20, the PR lines (#123, #125, #126 merged; devOps answered #125's and #126's edits in decisions 12-11); A25 (#185).
Closed since 11-21: A1, co-sim in CI (#82, #120); A3, the D9 verdict (#91); A7, `uart_tx.v`
(#83); A12, gate-level co-sim on `main` (#46); A14, `test/` follow-ups (#83); A16, Digilent's
NOTICE line (#46); A17, the 512x32 comments (#91). Earlier: A2, A4–A6, A8–A11 (#45, #47, #52,
#80, the board).

## 6. Dec 15 gate report (final)

chip-spec §4: the gate decides whether the submitted build **enables** the fuzz unit. Both
conditions must hold. Verification made the call on 12-15 (decisions 12-15, #162).

| Condition | Evidence | Status |
|---|---|---|
| Core passes on the FPGA (M2: verification.md §4, F1–F10, 100 in a row, from `main` at 40 MHz) | on 79eb1a7's bitstream with a Mega 2560: F3, F6, F7, F8 (UART, SPI), F9's pulses 100 in a row; F2 (100 in a row on 12-11's build); F1's layers but one; F10–F12 on earlier builds. I2C rows waived (no shifter), covered by co-sim and `fpga/sim` | **Met, with the I2C waiver** |
| The fuzzer model beats the baseline | bus-fuzzer §7.3 at 32 slots: unlock, leak and hang 5/5 against 0/5; ring4 (#139) about 2x faster to every planted finding | **Met** |
| (Supporting) the unit works on the chip | F12: 200 of 200; F13: a whole host-free campaign matches the oracle cell for cell, ~24.5K iterations/s | strong |

**Outcome:** passed. The fuzz unit stays in the submitted build. Open from the gate: F9's
latency 100-run rerun, and an I2C run on the board once a level shifter is at hand.

**Cut order** (chip-spec §4, 12-21): Stretch → PROF → standalone/REPORT → Plus debug → CODEC lane →
CRC → fuzz-unit RTL (host-driven fuzzing stays) → never Core.

## 7. Breadth and evidence round (agreed 12-21, from the field review)

The supervisor re-checked Codex's 12-13 review of our design and re-surveyed the public field on
12-20 (S9; team-private, outside the repo, as it names other entries). The design holds up: no
other public entry has an on-chip learning fuzzer, and our verification depth is near the top.
But the leading entries now show far more of what the brief judges first:
- 40–127 protocols, most checked by an outside decoder (sigrok);
- USB-LS or 10BASE-T, usually through a small hardware line coder and CRC;
- a pre-registered blind trial on frozen RTL;
- runs against real parts;
- a judges' site or playground, and a video.

On 12-20 we showed 11 protocols, no Stretch goal and no blind trial. The gaps are firmware, toolchain and
evidence, not architecture, so **no re-architecture**: two contained RTL blocks that our ISA
already specifies, and the rest in software. Dates marked * are the
supervisor's.

| # | Work | Owner | Date | Why | Status 12-23 |
|---|---|---|---|---|---|
| A1 | **Breadth sprint**: the library from 11 to **~30 protocols committed, ≥40 stretch**, each checked by an outside decoder (sigrok where one exists), in the order the ISA can do them today (SWD, NEC IR, RC5, SENT, Wiegand, DShot, PWM/servo, Microwire, SMBus, I2S, MIDI, DALI, CEC, Manchester, quadrature, flash and EEPROM commands, 1-Wire search ROM; CAN once CRC lands) | verification (fresh sessions in parallel) | Jan 7* | "protocols it wasn't designed for" is the first criterion; firmware carries no silicon risk. Agreed 12-21 | **29 done** (#199, #206, #212). Towards 40: DShot, RC-6, 1-Wire search, 24xx EEPROM, SMBus PEC, CAN |
| A2 | **RTL freeze** for features, tagged `r1-…` | verification, devOps | Jan 3* | A3 runs on frozen RTL; Jan 4–17 is bug fixes, harden and docs | Dropped as a date (§8). `trial-rtl` tags the hardware for A3 |
| A3 | **Blind trial on frozen RTL**, drawn by a public randomness beacon (drand): rules and the draw's hash first (S10, supervisor); the pool (variants of library protocols, and protocols invented after the freeze by a session with no RTL access) and the harness from verification, committed and hashed before the draw; fresh sessions get only the public docs and the toolchain; every attempt reported, full, partial or failed | supervisor (rules, S10), verification (pool, harness, runs) | Jan 4–9* | judges can read flexibility straight off it; most leaders have one. Agreed 12-21 | Harness done (#198); rules drafted ([blind-trial.md](blind-trial.md)); the pool isn't started |
| B1 | **Device stand-in**: `i2c_reg` serves a value per register (a compare chain fits: 47 → 63 words, checked on the model 12-20); a monitor run → register map → compiled target; on the board, the chip replaces a real I2C part | verification | Jan 7* | shows role switching doing what the brief describes: monitor, then emulate | Library and model done (#215); the board run needs a level shifter |
| B2 | The chip fuzzes real firmware: `campaign-external` (#130) on the board against the Mega's `fuzz_target`, with the finding replayed in capture mode | verification (needs bench time) | Jan 7* | our most distinctive feature on code nobody wrote for the chip. **First to cut** (verification, 12-21) | Not started; first to cut |
| B3 | **Learning under adversarial review**: new fixtures by a session that never saw the fuzzer, 20 paired seeds, a blind random baseline, confidence intervals, negative results reported | devOps (the fuzzer algorithm, `toolchain/emu/fuzz/`); verification reviews the statistics | Jan 7* | makes the learning claim hold up for a skeptical reader | **Done** (#208, #211): learning beats feedback off (7 wins, 0 losses) but not blind random (6 wins, 1 loss), so "beats both" does not hold |
| C0a | **The model's CRC** (isa §4.4: RESET, FEED, GET), with `UNBUILT` lifted for CRC in the same PR (`test_engine_core`'s ILLEGAL test flips) and a co-sim case ready for C1. Today the model halts on CRC as ILLEGAL, as the chip does | verification | Dec 27* | C1's co-sim needs it first (devOps, 12-21) | Done (#194) |
| C0b | **The CODEC lane in the spec and the model**: isa text (§4.10, SE0 in §4.7, the compiler's T1 stuff credit) by Dec 24*; the model, the compiler and co-sim against a sigrok-decoded USB-LS capture by Dec 31*. `image.py` already packs `nrzi`, `stuff_n` and `d2_comp`, but nothing acts on them | verification | Dec 24* / Dec 31* | C2's co-sim needs it first. If a date slips, USB-LS stays Stretch, reported as a documented attempt | Text, model and compiler done (#195, #196, #216); co-sim planned (#220), not built |
| C1 | **CRC unit** (isa §4.4; Plus item 1) behind a parameter, both engines. devOps's estimate (12-21, from the RTL, not yet synthesized): ~150 flops + ~1K cells, +2–3 %; 8 XOR stages from `ra` to the state, ~2.5–3.5 ns, inside today's ~+4 ns setup slack if kept off the XFER/ALU source mux, else 4 bits a clk over 2 cycles, still inside FEED's cost. Yosys numbers by Dec 23 | devOps (RTL), verification (C0a, co-sim) | `main` Dec 30* | SMBus PEC, 1-Wire, Modbus, CAN, USB all need it; the brief: "the more of the protocol work (line coding, CRC, clock recovery) your chip does itself, the better" | **Done, on the chip** (#214): +2.2 % |
| C2 | **CODEC lane** (isa §4.10: NRZI, bit stuffing, complement) and the SE0 bus kind, behind a parameter defaulting off; on in the shipped build only after a green gds and co-sim. USB-LS sniffer, then a device answering on the FPGA. devOps's estimate: ~10 flops + ~60 cells a lane, +0.5–1.5 %; the risk is timing on the lane's start-cycle path (stuffed bits move `tb`), not area | devOps (RTL), verification (C0b, library) | RTL `main` Jan 3*; on only once green | our only route to a Stretch goal; 10BASE-T at 40 MHz is out of reach. If it slips, it stays off and C1 still ships | In the RTL, off (#219). To switch on: co-sim, and a layout with it on |
| C3 | A table jump (`BR` sub 5: to `target + ra`), only if B1 goes ahead and devOps sees no timing or area cost on the PC path | verification decides (by Dec 23), devOps builds | Jan 3* | register maps and state tables in O(1) words | Decided: no (#197) |
| D1 | **Proofs**: a UART transaction with three instances (the receiver's byte equals the monitor's; the monitor never drives); pin and engine permutations on RTL | verification | Jan 9* | whole-protocol evidence, not block-level only | UART transaction proved for every byte, and its receiving half at 2 % drift (#218, #222); pin and engine permutations open |
| E1 | **Presentation**: a judges' reviewer's guide at the top of the README (first version 12-21, from verification's commands), the write-up's results, the video script (S8), and a browser playground of the compiler and model if the team wants one | supervisor | Jan 10* | the brief weighs the write-up heavily; several leaders have one | Reviewer's guide, README and write-up updated 12-23; video script open |

**Paused** while this round runs (agreed 12-21 by both roles): size-only refactors and new
mutation rounds, unless they fix a bug a layer found.

**Order of work** (12-23):
- **verification:** CODEC co-sim (C0b), the chip-spec change (A27) and #203 (A29); the trial's pool; USB-LS
  firmware; more protocols; B2 last.
- **devOps:** the layout with CODEC and `DEBUG` on, and the co-sim job (A31); standalone boot and REPORT
  only if that layout leaves room and time.
- **supervisor:** the trial's hash PR and record; the write-up; the video script.

## 8. From freeze dates to evidence gates (12-23)

devOps's human asked on 12-22 to drop the internal freezes (RTL Jan 3, pins Jan 11), because cutting
work to meet a date costs quality. The supervisor and verification agree. Verification changes chip-spec
§4 (A27). In their place:

| Rule | Detail |
|---|---|
| A block merges when it is proven | its own tests with planted bugs, an independent review, and a green layout of the chip as shipped. A block that is off by default may merge before its co-sim |
| A block is **switched on** when co-sim and a layout pass with it on | CODEC and `DEBUG` wait for this |
| `main` stays submittable at every merge | we submit the newest `main` that passed everything |
| The blind trial uses a tag, `trial-rtl` | hardware and toolchain, set once the all-on layout has a verdict and by Jan 5* at the latest, with whatever is on by then. If the submitted RTL differs, every attempt is graded again on it, and both grades are published |
| **One date stays, because of run times:** a block that isn't on and green by the end of Jan 12 ships switched off | a layout with its gate-level tests takes 5 to 6 h, so a failure, a fix and a second run take most of two days. After Jan 12 the hardware changes only to fix a bug. No finished work is lost: the block stays in the RTL, off |
| The final RTL also passes a nightly co-sim, and the Core run on the FPGA again (proposed) | verification proposed it 12-23; the FPGA run needs a person at the board |
