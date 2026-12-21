# Plan

Owner: supervisor role. Breaks the milestones in chip-spec §4 into tasks. Date changes to a
milestone are proposed to verification, which owns chip-spec. Replaces the old plan in
`docs/superpowers/plans/` (kept for its task designs).

Status as of **2026-12-20**. Dates marked * are the supervisor's proposal, not yet agreed by the
owning role.

## 1. Milestones and gates

| Milestone | By | Done when (chip-spec §4) | Status |
|---|---|---|---|
| M1 first end-to-end chip | Nov 29 | one engine, host SPI and the program SRAM run a UART program; hardened, precheck and GL clean; co-sim passes on UART | **Met 12-05** (6 days late): gate-level co-sim on `main`'s netlist passes 133 of 134 (A12, #46). Tagged `m1-first-chip` at 0c490e8 (12-10), the latest `main` with every check green, which is well past M1: two engines, capture and the fuzz unit |
| M2 Core complete | Dec 13 | Core passes on the FPGA (verification.md §4, rows F1–F10, 100 in a row) | **Met 12-15** (2 days late), with the I2C rows (F4, F5, F8's I2C) waived for want of a 5 V to 3.3 V shifter; I2C stays covered by co-sim at RTL and gate level and by `fpga/sim` (decisions 12-15, #162). F9's latency awaits a 100-run rerun. Tagged `m2-core` at 79eb1a7, the bitstream the gate ran on |
| **Gate** | **Dec 15** | Core on the FPGA, **and** the fuzzer model beats the baseline; it decides whether the submitted build **enables** the fuzz unit (chip-spec §4, revised 12-02 in #99) | **Passed 12-15**: the fuzz unit stays in the submitted build (§6) |
| Improvement rounds | Jan 10 | the fuzz unit enabled if the gate is met; then Plus, then Stretch; each round ends submittable | **Started 12-15, no Plus RTL yet.** Field review (§7) proposes CRC → CODEC lane (USB-LS) first, an RTL feature freeze on Jan 3*, and a breadth and evidence round |
| Freeze, submit | Jan 11–17 | final harden, full GL regression, final docs; hard deadline Jan 18 | — |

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
| V13 | RTL mutation testing, nightly co-sim, co-sim at every tick | verification | V4b | — | Done (#142, #143, #147, #150, #156, #158, #160, #164); #180 in review |
| D1–D6 | CI filter, SRAM, bring-up layers 1–4, engine 0, FIFOs, first PnR | devOps | — | Nov 21 | Done (#9–#14, #36, #38) |
| D7 | clocked lanes, bus detector, engine 1 (layer 6) | devOps | D5 | Dec 5 | Done (#48, #50, #51, #91) |
| D8 | capture log, DBG_HALT and readback | devOps | D7 | Dec 9 | Done (#91, #92, #125) |
| D9 | area and timing verdict at engine 1's harden | devOps | D7 | Nov 18 | Done 12-02 (#91): two engines fit at 55%, +1.53 ns |
| D10 | fuzzer model (`toolchain/emu/fuzz/`) and the baseline comparison | devOps | V7 | Dec 12 | Done (#34, #41); rerun at 32 slots (bus-fuzzer §7.3) |
| D11 | CI on TT's `ttihp27a` flow, co-sim and formal in CI; the shuttle's tt-support-tools (#170); the current `ttihp27a` tag (A22) | devOps | — | Dec 1 | Done (#82, #85, #119, #120, #170); the tag move is #171, stacked behind #174 and #169 |
| D12 | the on-chip fuzz unit (Novel) in RTL, behind `FUZZ`; ring4 seed pick | devOps | D10 | — | Done (#100, #105, #108, #121, #139, #148) |
| D13 | sign-off closure: slew on the SRAM pins and the strip above them | devOps | — | — | Done (#149, #157, #173): `main`'s gds green, 55.7 % |
| S1–S3 | `challenge.md`, `plan.md`, `info.md`, `info.yaml`, writeup and demo skeletons | supervisor | — | Nov 20 | Done (#20, #21, #26, #80) |
| S4 | M1 evidence and the `m1-first-chip` tag | supervisor | V4b, D6 | Nov 29 | Done 12-10 (tag at 0c490e8) |
| S5 | Dec 15 gate report: met or not, with evidence and the cut order | supervisor | V6, D10 | Dec 14 | Done: passed (§6, decisions 12-15) |
| S6 | writeup filled from `main` | supervisor | — | Jan 17 | Draft 12-10; gate and M2 results in 12-20; the round's results and limits to finish |
| S7 | `info.yaml` description to the current scope (triggers gds) | supervisor | — | Jan 3* | Open: lands with the RTL freeze's harden, so it costs no extra gds |
| S8 | A short demo video from the FPGA runs (the brief: "not required, but we'll look at it") | supervisor (script), verification (recording) | §7 B1–B3 | Jan 10* | Proposed; script by Jan 3* |
| S9 | Field review: Codex's 12-13 review re-checked, the public field re-surveyed (team-private, outside the repo) | supervisor | — | Dec 20 | Done; its work is §7 |
| S10 | Blind trial rules, protocol pool and the sealed draw's hash (§7 A3) | supervisor | — | Dec 28* | Open |

## 3. Risks

Each risk names the role that decides it and the date it's decided by.

| # | Risk | Effect | Mitigation | Decides | By |
|---|---|---|---|---|---|
| 1 | **Room for Plus.** `main` is at 60.5% with both engines, capture and the fuzz unit (#108). `GRT_ADJUSTMENT` is already at 0.05, so "the next growth is paid for in area" (decisions 12-05). Other 8x4 CMOS5L entries route at 64–66% | Plus (CRC, DBG_STEP/EXEC, standalone and REPORT, PROF) may not fit beside the fuzz unit | chip-spec §4's cut order already puts PROF and standalone/REPORT first; each Plus block is behind a parameter. devOps measures each block before its PR | devOps (area), verification (scope) | each Plus PR |
| 2 | Timing at 40 MHz: slow corner +4.09 ns, fast hold +0.10 ns on `main` (#108) | hold is the tighter margin | devOps reports both corners in each hardware PR | devOps | each PR |
| 3 | **Breadth.** We show 11 protocols and no Stretch goal. Most leading public entries show 40–127 protocols, a USB or Ethernet result and a blind trial on frozen RTL (§7). Flexibility is the brief's first criterion | judged below entries with weaker verification | §7's breadth and evidence round: firmware first (no silicon risk), CRC and the CODEC lane as the only RTL | verification (scope), devOps (area) | Dec 23* |
| 4 | `cosim` isn't a required check (#120). A red co-sim no longer blocks a merge | an RTL change could merge past a co-sim failure | add `cosim` (and `formal`) to `main`'s required checks; needs a repo admin | repo owner | Dec 23* |
| 5 | **The flow moved under us.** TT's `ttihp27a` is 4 commits past our pin, and the brief says to use the latest | a late surprise at the freeze | #171 moves it, green; merge order #174 → #169 → #171 | devOps | Dec 22* |
| 6 | **Late RTL.** CRC and the CODEC lane land after 12-20 with three weeks left | a red gds or a co-sim gap near the freeze | each behind its parameter (a cut is one line); RTL feature freeze Jan 3*; cut either if it isn't green by then | devOps, verification | Jan 3* |

Closed since 12-10: M2's device rows (old risk 3, by #162); slew at sign-off (by #157, #173).
Earlier: area (by D9 and #100), timing (by #82), devOps's pause (work resumed 12-02).

## 4. Weekly status

| Week of | Done | Next | Risks | Gate |
|---|---|---|---|---|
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
| A13 | architecture §8 still lists "any pad pull-ups" to verify: TT answered none (11-21, challenge Q3); §6 could cite the flash margin (challenge §5) | supervisor | verification | 11-21 | Open |
| A23 | Decide §7's round: the Plus reorder (CRC, then the CODEC lane for USB-LS, ahead of Plus debug, standalone and PROF), the RTL freeze date, and a table jump (`BR` sub 5) | supervisor | verification | 12-20 | Open; by Dec 23* |
| A24 | Area and timing estimates for the CRC unit (isa §4.4) and a CODEC lane (isa §4.10), each behind its parameter | supervisor | devOps | 12-20 | Open; by Dec 23* |
| A25 | `formal/README.md:229` still lists `SRAM_STORE = 0` (#175) | devOps | verification | 12-20 | Done (#185) |
| A15 | Apache 2.0 rules (challenge §6) into the role files: only Apache/MIT/BSD/ISC files come in, each with a `NOTICE` line in the same PR | supervisor | the team's humans | 11-21 | Open (followed so far: #46 added Digilent's line) |
| A18 | Add `cosim` (and `formal`) to `main`'s required checks (risk 4) | devOps (#120) | repo owner | 12-07 | Open: this account has no admin rights |
| A19 | `decisions.md` has the 12-03 rows for UART options, DMX512 and LIN twice (old and revised text, lines 200–205); #109 meant to drop the old ones. Likely cause: `.gitattributes` merges this file with `union`, which keeps both sides, so a deleted row comes back on merge. Rows should be revised by a new row, never deleted (the log's own rule) | supervisor | verification | 12-10 | Open |
| A21 | Demo step 15 (proposed): the library's JTAG, MDIO, LIN, DMX512 and WS2812 on the board under LOOPBACK, and one against a real part. The brief judges "protocols it wasn't designed for" first, and #115's co-sim cases already exist for `bringup.py library` | supervisor | verification | 12-10 | Open; after M2 |
| A22 | Move CI's tt-gds-action pin from `df73a1e7` (11-24) to the current `ttihp27a` (`715292c3`, 12-08: IHP PDK and LibreLane 3.1.0rc1); report area and both corners (risk 5) | supervisor | devOps | 12-10 | In review: #171, green |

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

**Cut order** (unchanged until A23 is decided): Stretch → PROF → standalone/REPORT → Plus debug →
CRC → fuzz-unit RTL (host-driven fuzzing stays) → never Core.

## 7. Breadth and evidence round (proposed 12-20, from the field review)

The supervisor re-checked Codex's 12-13 review of our design and re-surveyed the public field on
12-20 (S9; team-private, outside the repo, as it names other entries). The design holds up: no
other public entry has an on-chip learning fuzzer, and our verification depth is near the top.
But the leading entries now show far more of what the brief judges first:
- 40–127 protocols, most checked by an outside decoder (sigrok);
- USB-LS or 10BASE-T, usually through a small hardware line coder and CRC;
- a pre-registered blind trial on frozen RTL;
- runs against real parts;
- a judges' site or playground, and a video.

We show 11 protocols, no Stretch goal and no blind trial. The gaps are firmware, toolchain and
evidence, not architecture, so **no re-architecture**: two contained RTL blocks that our ISA
already specifies, and the rest in software. Each line below is a proposal until its owner
agrees; dates marked * are the supervisor's.

| # | Work | Owner | Date | Why |
|---|---|---|---|---|
| A1 | **Breadth sprint**: the library from 11 to ≥40 protocols, each with an outside decoder where one exists (sigrok), in the order the ISA can do them today (SWD, NEC IR, RC5, SENT, Wiegand, DShot, PWM/servo, Microwire, SMBus, I2S, MIDI, DALI, CEC, Manchester, quadrature, flash and EEPROM commands, 1-Wire search ROM; CAN once CRC lands) | verification (fresh sessions can write them in parallel) | Jan 7* | "protocols it wasn't designed for" is the first criterion; firmware carries no silicon risk |
| A2 | **RTL freeze** for features, tagged `r1-…` | verification, devOps | Jan 3* | A3 runs on frozen RTL; Jan 4–17 is bug fixes, harden and docs |
| A3 | **Blind trial on frozen RTL**: rules, a pool of 24 protocols (by timing, direction and state) and the draw's hash published first (S10); fresh sessions get only the public docs and the toolchain; every attempt reported, full, partial or failed | supervisor (rules, S10), verification (runs) | Jan 4–9* | judges can read flexibility straight off it; most leaders have one |
| B1 | **Device stand-in**: `i2c_reg` serves a value per register (a compare chain fits: 47 → 63 words, checked on the model 12-20); a monitor run → register map → compiled target; on the board, the chip replaces a real I2C part | verification | Jan 7* | shows role switching doing what the brief describes: monitor, then emulate |
| B2 | **The chip fuzzes real firmware**: `campaign-external` (#130) on the board against the Mega's `fuzz_target`, with the finding replayed in capture mode (stop, read the finding, MEM2_MODE 1, reset the peer, replay) | verification | Jan 7* | our most distinctive feature, shown on code nobody wrote for the chip |
| B3 | **Learning under adversarial review**: new fixtures by a session that never saw the fuzzer, 20 paired seeds, a blind random baseline, confidence intervals, negative results reported | verification, devOps (fuzzer algorithm) | Jan 7* | makes the learning claim hold up for a skeptical reader |
| C1 | **CRC unit** (isa §4.4; Plus item 1, specced, the model ready) behind a parameter | devOps (RTL), verification (model, co-sim) | estimate Dec 23*, `main` Dec 30* | SMBus PEC, 1-Wire, Modbus, CAN, USB all need it |
| C2 | **CODEC lane** (isa §4.10: NRZI, bit stuffing, complement) and the SE0 bus kind, behind a parameter; USB-LS sniffer, then a device answering on the FPGA | devOps (RTL), verification (model, library) | estimate Dec 23*, `main` Jan 3* | our only route to a Stretch goal; 10BASE-T at 40 MHz is out of reach |
| C3 | A table jump (`BR` sub 5: to `target + ra`), if A23 agrees | verification decides, devOps builds | Jan 3* | register maps and state tables in O(1) words |
| D1 | **Proofs**: a UART transaction with three instances (the receiver's byte equals the monitor's; the monitor never drives); pin and engine permutations on RTL | verification | Jan 9* | whole-protocol evidence, not block-level only |
| E1 | **Presentation**: a judges' section at the top of the README; the write-up's results; the video script (S8); a browser playground of the compiler and model, if the team wants it | supervisor | Jan 10* | the brief weighs the write-up heavily; several leaders have one |

**Paused** while this round runs (proposed): size-only refactors and new mutation rounds, unless
they fix a bug a layer found. Our verification lead is already wide, and breadth is now where
the gap is.
