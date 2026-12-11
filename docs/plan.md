# Plan

Owner: supervisor role. Breaks the milestones in chip-spec §4 into tasks. Date changes to a
milestone are proposed to verification, which owns chip-spec. Replaces the old plan in
`docs/superpowers/plans/` (kept for its task designs).

Status as of **2026-12-10**. Dates marked * are the supervisor's proposal, not yet agreed by the
owning role.

## 1. Milestones and gates

| Milestone | By | Done when (chip-spec §4) | Status |
|---|---|---|---|
| M1 first end-to-end chip | Nov 29 | one engine, host SPI and the program SRAM run a UART program; hardened, precheck and GL clean; co-sim passes on UART | **Met 12-05** (6 days late): gate-level co-sim on `main`'s netlist passes 133 of 134 (A12, #46). Tagged `m1-first-chip` at 0c490e8 (12-10), the latest `main` with every check green, which is well past M1: two engines, capture and the fuzz unit |
| M2 Core complete | Dec 13 | Core passes on the FPGA (verification.md §4, rows F1–F10, 100 in a row) | **At risk** (3 days): F1 (layers 2–5) and F2 (LOOPBACK, 15 cases both ways) pass. F3–F10 need a microcontroller on Pmod JB: the Arduino peer (#124) and the F9/F10 layers (#123, open) are ready, but none has run on a board |
| **Gate** | **Dec 15** | Core on the FPGA, **and** the fuzzer model beats the baseline; it decides whether the submitted build **enables** the fuzz unit (chip-spec §4, revised 12-02 in #99) | Model half **met**: 5/5 against 0/5 at the chip's 32 slots (bus-fuzzer §7.3). FPGA half = M2. The unit is built and passes on the FPGA (F12, 200 of 200) and in a whole on-chip campaign (#121, open). Draft report in §6 |
| Improvement rounds | Jan 10 | the fuzz unit enabled if the gate is met; then Plus, then Stretch; each round ends submittable | — |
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
| V6 | Core on the FPGA: F3–F10 against a microcontroller or real devices | verification | V5, D7 | Dec 13 | **At risk**: layers in `bringup.py` and `fpga/sim` (#118, #123); the Arduino peer (#124) untested on an AVR; needs the board session |
| V7 | fuzzer instructions (FZ) in isa.md, the model and the compiler | verification | — | Dec 1 | Done (#57) |
| V8 | host software (`host/`) | verification | D2 | Nov 27 | Done (#46, #117) |
| V9 | random programs, the rule cross-check, mutation testing | verification | V3b | — | Done so far (#58–#79, #84, #107, #114); open items in isa §5 |
| V10 | library breadth: PS/2, 1-Wire, DMX512, LIN, JTAG, MDIO, WS2812, HD44780, UART options | verification | V3b | — | Done (#103, #109) |
| V11 | held-out oracles, both directions | verification | V10 | — | Done (#109, #112, #113) |
| V12 | formal: host SPI, fetch, bus detector, host FIFOs, fuzz budgets | verification | — | — | Done (#88, #96, #98, #111); fuzz budgets in review (#126) |
| D1–D6 | CI filter, SRAM, bring-up layers 1–4, engine 0, FIFOs, first PnR | devOps | — | Nov 21 | Done (#9–#14, #36, #38) |
| D7 | clocked lanes, bus detector, engine 1 (layer 6) | devOps | D5 | Dec 5 | Done (#48, #50, #51, #91) |
| D8 | capture log, DBG_HALT and readback | devOps | D7 | Dec 9 | Done (#91, #92); DBG_HALT's let-go in review (#125) |
| D9 | area and timing verdict at engine 1's harden | devOps | D7 | Nov 18 | Done 12-02 (#91): two engines fit at 55%, +1.53 ns |
| D10 | fuzzer model (`toolchain/emu/fuzz/`) and the baseline comparison | devOps | V7 | Dec 12 | Done (#34, #41); rerun at 32 slots (bus-fuzzer §7.3) |
| D11 | CI on TT's `ttihp27a` flow (LibreLane dev4), co-sim and formal in CI | devOps | — | Dec 1 | Done (#82, #85, #119, #120) |
| D12 | the on-chip fuzz unit (Novel) in RTL, behind `FUZZ` | devOps | D10 | — | Done (#100, #105, #108); a host-free campaign in review (#121) |
| S1–S3 | `challenge.md`, `plan.md`, `info.md`, `info.yaml`, writeup and demo skeletons | supervisor | — | Nov 20 | Done (#20, #21, #26, #80) |
| S4 | M1 evidence and the `m1-first-chip` tag | supervisor | V4b, D6 | Nov 29 | Done 12-10 (tag at 0c490e8) |
| S5 | Dec 15 gate report: met or not, with evidence and the cut order | supervisor | V6, D10 | Dec 14 | Draft in §6; final on Dec 14 |
| S6 | writeup filled from `main` | supervisor | — | Jan 17 | Draft 12-10: every section filled; results, gate and limits to finish |
| S7 | `info.yaml` description to the current scope (triggers gds, so after the gate) | supervisor | — | Dec 18* | Open |
| S8 | A short demo video from the FPGA runs (the brief: "not required, but we'll look at it"): role switching under LOOPBACK, a device row, the fuzzer's campaign | supervisor (script), verification (recording) | M2 | Jan 10* | Proposed |

## 3. Risks

Each risk names the role that decides it and the date it's decided by.

| # | Risk | Effect | Mitigation | Decides | By |
|---|---|---|---|---|---|
| 1 | **Room for Plus.** `main` is at 60.5% with both engines, capture and the fuzz unit (#108). `GRT_ADJUSTMENT` is already at 0.05, so "the next growth is paid for in area" (decisions 12-05). Other 8x4 CMOS5L entries route at 64–66% | Plus (CRC, DBG_STEP/EXEC, standalone and REPORT, PROF) may not fit beside the fuzz unit | chip-spec §4's cut order already puts PROF and standalone/REPORT first; each Plus block is behind a parameter. devOps measures each block before its PR | devOps (area), verification (scope) | each Plus PR |
| 2 | Timing at 40 MHz: slow corner +4.09 ns, fast hold +0.10 ns on `main` (#108) | hold is the tighter margin | devOps reports both corners in each hardware PR | devOps | each PR |
| 3 | **M2's device rows haven't run on a board.** F3–F10 need a microcontroller and the Arduino sketch, which has never been compiled for an AVR | M2 (Dec 13) and the gate's FPGA half slip together | the layers already pass in `fpga/sim` against device models, so a board session is mostly wiring; book it for Dec 11–12 | verification | Dec 13 |
| 4 | `cosim` isn't a required check (#120). A red co-sim no longer blocks a merge | an RTL change could merge past a co-sim failure | add `cosim` (and `formal`) to `main`'s required checks; needs a repo admin | repo owner | Dec 12* |
| 5 | **The flow moved under us.** TT's `ttihp27a` is 4 commits past our pin (an IHP PDK and LibreLane 3.1.0rc1 bump, 12-03 to 12-08), and the brief says to use the latest. A new LibreLane can change area, timing and the macro power grid | a late surprise at the freeze, when there's no time to fix it | move the pin now, while there's slack (A22), with a full harden and both corners | devOps | Dec 20* |

Closed since 11-21: area (old risk 1, by D9 and #100), timing (old risk 2, by #82), devOps's pause
(old risk 5: work resumed 12-02).

## 4. Weekly status

| Week of | Done | Next | Risks | Gate |
|---|---|---|---|---|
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
| A15 | Apache 2.0 rules (challenge §6) into the role files: only Apache/MIT/BSD/ISC files come in, each with a `NOTICE` line in the same PR | supervisor | the team's humans | 11-21 | Open (followed so far: #46 added Digilent's line) |
| A18 | Add `cosim` (and `formal`) to `main`'s required checks (risk 4) | devOps (#120) | repo owner | 12-07 | Open: this account has no admin rights |
| A19 | `decisions.md` has the 12-03 rows for UART options, DMX512 and LIN twice (old and revised text, lines 200–205); #109 meant to drop the old ones. Likely cause: `.gitattributes` merges this file with `union`, which keeps both sides, so a deleted row comes back on merge. Rows should be revised by a new row, never deleted (the log's own rule) | supervisor | verification | 12-10 | Open |
| A20 | PR description lines: #123 needs an `Interface change:` line, #125 both lines, #126 a `Spec change:` line (it edits devOps's `bus-fuzzer.md`, as #125 edits `src/engine.v`); devOps should see both | supervisor | verification | 12-10 | Open (review comments posted) |
| A21 | Demo step 15 (proposed): the library's JTAG, MDIO, LIN, DMX512 and WS2812 on the board under LOOPBACK, and one against a real part. The brief judges "protocols it wasn't designed for" first, and #115's co-sim cases already exist for `bringup.py library` | supervisor | verification | 12-10 | Open; after M2 |
| A22 | Move CI's tt-gds-action pin from `df73a1e7` (11-24) to the current `ttihp27a` (`715292c3`, 12-08: IHP PDK and LibreLane 3.1.0rc1); report area and both corners (risk 5) | supervisor | devOps | 12-10 | Open; Dec 20* |

Closed since 11-21: A1, co-sim in CI (#82, #120); A3, the D9 verdict (#91); A7, `uart_tx.v`
(#83); A12, gate-level co-sim on `main` (#46); A14, `test/` follow-ups (#83); A16, Digilent's
NOTICE line (#46); A17, the 512x32 comments (#91). Earlier: A2, A4–A6, A8–A11 (#45, #47, #52,
#80, the board).

## 6. Dec 15 gate report (draft, 12-10)

chip-spec §4: the gate decides whether the submitted build **enables** the fuzz unit. Both
conditions must hold. The verification role makes the call on this evidence.

| Condition | Evidence | Status |
|---|---|---|
| Core passes on the FPGA (M2: verification.md §4, F1–F10, 100 in a row, from `main` at 40 MHz) | F1 layers 2–5 and F2 LOOPBACK pass, 100 in a row (#46); F11 beyond Core passes (1,000 random programs). F3–F10 pass in `fpga/sim` only | **Not yet met** |
| The fuzzer model beats the baseline | bus-fuzzer §7.3 at 32 slots: unlock, leak and hang 5/5 against 0/5; ~3–6× the coverage | **Met** |
| (Supporting) the unit works on the chip | F12: 200 of 200 fuzz programs on the board with #108's fixes; a whole campaign on the chip's loop matches the model cell for cell (#121, open) | strong |

**If the FPGA half isn't met by Dec 15:** the cut order (chip-spec §4) says the fuzz unit's
parameter goes off and the host-driven fuzzer ships (same algorithm). The supervisor's
recommendation, for verification to decide: if F1–F10 are close, a short dated extension (to Dec
20*) instead. The unit is built, fits at 60.5% and passes everywhere it has run, and it is our
most distinctive feature (the 12-02 survey found no active entry with an on-chip fuzzer).

**Cut order:** Stretch → PROF → standalone/REPORT → Plus debug → CRC → fuzz-unit RTL
(host-driven fuzzing stays) → never Core.
