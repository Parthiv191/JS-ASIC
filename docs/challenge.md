# Challenge compliance

Owner: supervisor role. Maps every requirement in the brief and every Tiny Tapeout (TT) and IHP
submission rule to where the repo meets it. Re-checked against `main` weekly.

Brief: https://blog.janestreet.com/protocol-emulator-asic-competition/ (posted Sep 10, 2026;
"Update November 9th" read on 2026-11-10; re-checked 2026-12-30: no change since 12-28). Status: **Met**, **Partial**, **Not yet**, **Open**
(a question to ask).

## 1. Facts from the brief

| Fact | Source |
|---|---|
| 8x4 tiles is the limit, confirmed Nov 9 for the March 2027 CMOS5L shuttle; tile sizes are final | update of Nov 9 |
| Submissions close **11:59 pm AoE, Jan 18, 2027**; we submit by Jan 17 (chip-spec §4) | rules |
| The submission form was emailed to those who signed up for updates; anyone without it writes to asic-competition@janestreet.com (read 12-28). What it asks and our draft answers: [submission.md](submission.md) | latest update |
| The chip must be reprogrammable after fabrication, within its timing and I/O limits | challenge |
| Start with UART, SPI, I2C. Stretch goals: low-speed USB and 10 Mbit Ethernet | challenge |
| Novel verification is valued: formal, constrained random and AI-assisted are named; any tools, described in the write-up | verification |
| Judging has no fixed weights: flexibility first (protocols it wasn't designed for), then protocols shown, what the architecture uniquely enables, how it was designed and verified. The write-up weighs heavily | judging |
| Selected designs announced early February 2027; tapeout on the March 2027 shuttle | dates |
| After the deadline only small non-functional fixes (e.g. a re-harden) are allowed | rules |
| What to submit: a link to the public repo with RTL, tests and a passing GDS and precheck; docs of the architecture and ISA; the toolchain with example programs; a write-up of the verification approach | FAQ, submission |
| A video or demo isn't required, but they'll look at one | FAQ |
| Tests on open-source tools (like the template's cocotb tests) help them run them; AI use and own tools are described in the write-up | FAQ |
| The write-up is weighed heavily: how easy it is to read, and how clearly it explains new techniques or flows | FAQ, judging |
| About four designs will be taped out | dates |

## 2. Requirements

| # | Requirement | Where we meet it | Status |
|---|---|---|---|
| R1 | Open-source, general-purpose protocol emulator | timing-engine ISA; no protocol's message format is in silicon, only helper blocks a program sets up (chip-spec §1); Apache 2.0 `LICENSE` | Met: both engines on `main` with every Core feature (#48–#51, #91, #92); the Novel fuzz unit too (#100) |
| R2 | Reprogrammable after fabrication | programs load over host SPI into the program SRAM (architecture §4) | Met: the host loads the program SRAM and tables over SPI (`host/`, #46), on the FPGA 100 times in a row; standalone boot from flash is not in v1 (cut 12-26, #234) |
| R3 | UART, SPI, I2C | all three in every role (chip-spec §5) | Met in simulation, partly on the FPGA: every role at RTL, a subset at gate level (#25, #53, #56, #115); on the board both ways under LOOPBACK (F2, #46). Against a microcontroller (M2, 12-15): UART both ways, SPI both roles, the monitor on UART and SPI, 100 in a row; I2C waived on the board (no level shifter) |
| R4 | Stretch: low-speed USB, 10 Mbit Ethernet | USB-LS sniffer is Stretch (chip-spec §4); Ethernet not planned | Partial (12-30): the CRC unit (#214) and the CODEC lane USB-LS needs (isa §4.10) are on in both engines (#232). The library's `usb_ls` sends and sniffs data packets, and a raw image makes the chip a USB mouse that enumerates and reports (#254), all on the RTL in simulation. Not yet: a real computer (`host/usb_device.md` has the bench steps). 10BASE-T at 40 MHz is out of reach (a 10 Mbit/s half-bit is 2 clk) |
| R5 | Controller and target roles (a plus) | role switching: one description, every role | Met: every library protocol runs as controller, target and monitor from one description (#109, #115) |
| R6 | IHP 130 nm CMOS5L through the TT IHP Verilog template | decisions 11-02; CI on the CMOS5L template | Met |
| R7 | At most 8x4 tiles | `info.yaml` `tiles: "8x4"` | Met |
| R8 | Program loading is part of the design; any documented host | host SPI (architecture §4); host software in `host/` | Met: `host/emu_host.py` (driver) and `host/bringup.py` (#46), from a PC through the FPGA bridge; a port to the demo board's RP2350 is optional |
| R9 | Use `rst_n`; state is lost when deselected, so programs reload | reset sync and safe reset (architecture §2) | Met in the RTL (#11); programs reload after reset through the host |
| R10 | Software side: assembler or toolchain plus example programs | `toolchain/` (compiler, model); `toolchain/emu/protocols/` | Met: the compiler and model (`toolchain/`) and 31 protocols in `toolchain/emu/protocols/` (#42 to #252). [writing-a-protocol.md](writing-a-protocol.md) shows how to add one |
| R11 | Public repo with RTL, tests and a passing GDS and precheck from the TT flow | CI `gds.yaml` (harden, precheck, `gl_test`) | Met: gds, precheck, `gl_test` and gate-level co-sim pass on `main`, and the netlist is proven equal to the RTL (9383057, 12-29) |
| R12 | Architecture and ISA documentation | `docs/design/architecture.md`, `isa.md` | Met (kept current by verification) |
| R13 | Verification write-up | `docs/design/verification.md`; `docs/writeup.md` | Partial: `design/verification.md` has the layers and the 100 bugs they caught; `writeup.md` §6 updated 12-28, finished at submission |
| R14 | Describe AI use in the write-up | `decisions.md` "Claude (delegated)" rows; `docs/writeup.md` | Partial: `writeup.md` §8 drafted (12-10); finished at submission |
| R15 | Document any external parts the design needs | architecture §8 (pull-ups); `docs/info.md` | Met: no on-chip pull-ups (TT, 11-21, Q3), so `info.md` lists every pull-up the board must supply |
| R16 | Stick to the TT flow; a custom GDS action only for the 6-hour limit, still passing precheck | CI uses the TT flow; what we changed in it is in [submission.md](submission.md) §3 | Met |
| R17 | Gate-level simulation strongly recommended | CI `gl_test` | Met |
| R18 | One entry per team | one repo | Met |

## 3. Tiny Tapeout and IHP submission rules

| Rule | Where | Status |
|---|---|---|
| Tile size in `info.yaml` | `tiles: "8x4"` | Met |
| `info.yaml` fields: title, author, description, language, `clock_hz`, `top_module` (`tt_um_` prefix), `source_files`, pinout | `info.yaml` | Met: description and pinout per architecture §8 (#26); `clock_hz` see the timing row |
| Datasheet `docs/info.md`: how it works, how to test, external hardware; images < 512 KB each, < 1 MB in all | `docs/info.md` | Met (#26); updated as features land |
| Pins: 8 in, 8 out, 8 bidirectional, plus clock and reset; no analog pads | architecture §8 | Met (#26) |
| Area: "each winner takes up a full 8x4 slot, so we'll favor designs that make the most of the area" (brief) | `main` routes at 61.5 % utilisation (12-28), with every block on: CRC units, CODEC lanes and debug commands included | **Partial:** routing is "thin" (43 of 64 rounds) and a layout takes up to 4 h 55 min of the 5 h 50 min CI allows, so there is little room for more |
| Fewer protocols can compete: "a design with fewer protocols but a strong architecture and verification approach can definitely be competitive" (brief) | our verification (`design/verification.md`) and the write-up | Noted: we now show both: 31 protocols and the verification layers |
| USB and Ethernet: "the more of the protocol work (line coding, CRC, clock recovery) your chip does itself, the better" (brief) | CRC unit and CODEC lane (isa §4.4, §4.10) | Partial (12-28): CRC (#214) and line coding (#219, on since #232) on the chip; for clock recovery, a step with the RESYNC flag re-anchors the receiver's sample points at each data edge inside its timing window (isa §4.3). Shown on low-speed USB in simulation, packets and a whole mouse |
| SRAM power: ExtendPowerStripes (or a custom PDN with it); LVS matches and IR drop reports every VPWR/VGND shape connected (brief FAQ) | custom `src/pdn_cfg.tcl`, which draws the SRAM's power connections itself on Metal4 instead of running ExtendPowerStripes; every layout run checks the result | Met by the check, **open on the method (12-23):** on `main` LVS matches uniquely, every VPWR and VGND shape is connected, worst IR drop 10.17 mV at the typical corner. The FAQ says a custom `pdn_cfg.tcl` "still needs that step", which we don't run, so we ask TT (Q4) |
| Demo board clock: the RP2350 makes 60 MHz from 120 MHz, integer dividers only (brief FAQ) | 40 MHz is 120 / 3, so the duty cycle may be 1/3; every flop is on the rising edge (`negedge` only on reset), so that's harmless | Met |
| Pad speed (TT Discord, 11-10): ~60 MHz out, ~75 MHz in; estimates until the first CMOS5L chips return, end of 2027 (TT, 11-21) | the fastest pin toggles at clk/2 = 20 MHz at 40 MHz; host SPI SCK at ≤ clk/8 | Met |
| Demo board I/O is 3.3 V; external parts go on a Pmod | architecture §8 | Partial: no on-chip pull-ups or pull-downs (TT, 11-21); the rest of architecture §8 "Verify against the TT demo-board docs" still to check |
| IHP SRAM macros allowed, several, if they fit and pass precheck | 2 × `RM_IHPSG13_1P_512x32` (architecture §3) | Met: both macros at 8x4 in every passing gds run (architecture §9) |
| Precheck clean | CI `gds.yaml` | Met on every passing gds run |
| Flow: "use the latest ttihp27a release" of TT's action (FAQ, on the custom GDS route) | CI pins tt-gds-action at the `ttihp27a` tag of 12-23, `cb8b4224` (LibreLane 3.1.0, PDK e73adb40), and the shuttle's own tt-support-tools (#170, #233) | Met (the newest tag on 12-28); check for a newer tag before the final layout |
| Timing at `clock_hz` (40 MHz) | sign-off clock 40 MHz (verification, 11-11, #45); both corners reported in every hardware PR | Met: slow corner +4.07 ns at 25 ns, fast hold +0.073 ns (gds run 52586532579, `main` on 12-29) |
| Open-source license: **Apache 2.0 is required** for TT designs (11-21) | `LICENSE` (Apache 2.0), `NOTICE` (our copyright and the third-party files); every file in the repo is Apache-2.0 (§6) | Met |

## 4. Open questions

| # | For | Question | Why |
|---|---|---|---|
| Q1 | Jane Street | Which MCU is on the demo board: RP2350 (the brief, Nov 9) or RP2040 (architecture §8, chip-spec §3)? **Not asked (team decision 11-10). Working answer: RP2350**, as the brief says. Host SPI uses PIO, which both chips have, so nothing in the design depends on it | host software; the pin check in architecture §8 |
| Q2 | Jane Street | Is a design that ships the host-driven fuzzer (our Dec 15 cut rule) judged the same way? **Not asked (team decision 11-10). Working answer: yes.** The brief has no fixed weighting and says fewer features with a strong architecture and verification can compete. If the cut happens, the writeup says so plainly, with the gate evidence | the Novel tier's fallback |
| Q3 | Tiny Tapeout | Pad pull-ups, and the pad round-trip delay on CMOS5L. **Answered 11-21** (TT): March 2027 is the first CMOS5L shuttle, so ~10 ns round trip and ~60–66 MHz are the best numbers until its chips return at the end of 2027; the pads have **no pull-ups or pull-downs**. What follows is in §5 | host SPI at clk/8; flash sampling (architecture §6), for a later chip |
| Q4 | Tiny Tapeout | We don't run ExtendPowerStripes: our `pdn_cfg.tcl` draws Metal4 stripes from each SRAM power pin to the core grid. LVS matches and every supply shape is connected. Is that acceptable, or must the step itself run? **Not yet sent** (12-30) | the SRAM power row in §3; better settled before the final layout |

Draft messages for the human to send live in the supervisor's handoff, not here.

## 5. Q3: what TT's answer means

**Flash sampling margin**, for a later chip: standalone boot is not in v1 (#234), so the flash pins sit idle
(architecture §6, at 40 MHz, clk = 25 ns, flash SCK = clk/8 = 200 ns):

| Step | Time after the SCK fall's flop edge |
|---|---|
| MISO is read from the synchronizer, 5 clk after the launching fall | 125 ns |
| so it must reach the first sync flop before edge 3 (2 sync flops) | < 75 ns |
| the path: pad round trip (~10 ns, TT estimate) + the flash's clock-to-output (W25Q: ≤ 6–8 ns; ≤ 15 ns for older 3.3 V parts) + flop and board | ~20–30 ns |
| **setup margin** | **~45–55 ns (about 2 clk)**; it still holds if the real pads are 4× slower than the estimate |
| the next bit changes at the next SCK fall, 8 clk after launch | **hold margin ~5 clk** |

Flash SCK would run at 5 MHz, far under the pads' ~60 MHz.

**No on-chip pull-ups or pull-downs:**
- **Open-drain lines** (I2C SDA and SCL) need external pull-ups on the board, and a low-speed USB link needs its
  1.5 kΩ on D−, as architecture §8 already says.
- **Unused `uio` pins float.** Until RUN every `uio` is an input. Nothing reads a line no program
  uses, so a floating pin costs nothing logically; a 10–100 kΩ pull-up keeps it quiet if wanted.
- **The strap** `ui[7]` TESTMODE must be driven by the board (the DIP switches or the MCU): left floating, it could
  enter the pad test at reset. `ui[4]` BOOT is ignored in v1.
- **Flash MISO** (`ui[3]`) may float: nothing reads it in v1.

## 6. Apache 2.0

TT requires designs to be Apache 2.0 (11-21). The repo already is: `LICENSE` is Apache 2.0, the
toolchain's package says `Apache-2.0`, and the toolchain has no runtime dependencies.

| What's in the repo | Licence | Kept as Apache asks |
|---|---|---|
| our RTL, toolchain, tests and docs | Apache-2.0 | `LICENSE`, `NOTICE` |
| TT IHP Verilog template files | Apache-2.0 | `NOTICE` |
| `src/pdn_cfg.tcl`, from 2AMLogic | Apache-2.0 (no upstream NOTICE file) | source and commit in the file's header and in `NOTICE` |
| `test/sram/*.v`, IHP SRAM models | Apache-2.0 | headers kept, unmodified; `NOTICE` |
| IHP PDK cells and SRAM macros, used through the flow | Apache-2.0 | not copied into the repo |

**Rules for anything new** (proposed to every role, plan A15):
- Bring in only Apache-2.0, MIT, BSD or ISC files. Keep their headers and add a `NOTICE` line in
  the same PR.
- No GPL, LGPL, CC-BY-SA, non-commercial or unlicensed code. Other entries' repos are often
  unlicensed: read them, but don't copy from them.
- Don't add licence headers to our own files (team rule). `LICENSE` and `NOTICE` cover them.
- AI-assisted code is ours, under the same licence. Its use is documented in `decisions.md` and
  the writeup (R14).
