# Writeup: a role-switching protocol emulator

Owner: supervisor role. The story the judges read. Status: **draft (2026-12-30)**; finished in
the submission week (Jan 11–17). Each section links to the design docs, which have the detail. Numbers
are from `main` on 12-30 unless a section says otherwise.

## 1. What it is

A Tiny Tapeout chip (IHP CMOS5L, 8x4 tiles, 40 MHz) for debugging and reverse-engineering serial
buses. Each protocol is a short program, written once as an owner-labelled description. The same
program runs in any role: controller, target or monitor. That is **role switching**.

- **Two identical timing engines** share one program memory, so the chip can play both sides of a
  bus, or one side and a monitor.
- **An on-chip learning bus fuzzer** mutates what the chip sends and keeps the inputs that make a
  device respond in new ways. It runs whole campaigns at bus speed with no host in the loop.
- **31 protocols** are in the library today, from UART, SPI and I2C to SWD, HDMI-CEC, S/PDIF,
  SENT, infrared remotes, CAN and low-speed USB data packets. Each is a program; none has its own controller on the chip.

Scope and limits: `design/chip-spec.md`.

## 2. Why this answers the challenge

The brief puts flexibility first: can the chip run protocols it wasn't designed for?

| The brief asks | Our answer | Detail |
|---|---|---|
| Reprogrammable after fabrication | [writing-a-protocol.md](writing-a-protocol.md) adds an encoder bus that isn't in the library, in one file. Programs and tables load over host SPI; no protocol's message format is in silicon | `design/architecture.md` §4 |
| General purpose | a cycle-level timing ISA. The helpers are blocks a program sets up: a START/STOP, chip-select and USB end-of-packet detector, a CRC unit, and a line coder (NRZI, bit stuffing) | `design/isa.md` |
| UART, SPI, I2C | all three in every role from one description each, on the FPGA in both directions under LOOPBACK | §9 |
| Protocols it wasn't designed for | 28 more in the library, each in every role: from PS/2, 1-Wire, JTAG and LIN to CAN, SWD, DALI, HDMI-CEC, J1850, I2S and S/PDIF. 29 of the 31 are decoded by sigrok, which we didn't write; the first 11, and two since, are also checked against senders and decoders by agents that never saw our code. A blind trial on fixed hardware is under way (`blind-trial.md`) | §4, §6 |
| Novelty | role switching; an on-chip learning fuzzer; compiler-checked timing rules | §4, §5 |
| Verification | the model and the RTL are two independent readings of one spec, compared on every protocol pin, every cycle; twelve layers in all; 100 defects found and fixed by 12-22, before silicon | §6 |

Full compliance map: `challenge.md`.

## 3. Architecture

From `design/architecture.md` §1–3:

| Block | What it does |
|---|---|
| 2 engines | identical; each runs any role. Per engine: r0–r7, 24-bit time (`now`, `tb`, anchors), a TX FIFO (4 × 16) and an RX FIFO (8 × 16) |
| Program memory | SRAM column 1 (512 × 32), interleaved: engine 0 fetches on even cycles, engine 1 on odd, so both run from one image at full rate |
| Shared tables | 8 timing profiles `(min, nom, max)`, 4 lanes (clocked transfers: CPOL/CPHA, duplex, clock stretching), 8 lines (push-pull or open-drain, mapped to any `uio` pin) |
| Bus detector | per engine: I2C START/STOP, chip-select framing and USB's end of packet (SE0), so a role can wait for or exit on a bus event |
| CRC unit | per engine: any CRC up to 16 bits, set up by the host, fed by the program |
| Line coder | in each engine, on any unclocked lane: NRZI, bit stuffing and a complement line, for low-speed USB (isa §4.10) |
| Fuzz unit | on engine 0; its corpus, bitmap and findings live in SRAM column 2 |
| Capture writer | timestamped records of the chosen engine's bus events into column 2 (the capture log) |
| Pins | every output is driven from flops; each engine has its own drive flops per pin, merged as a wired-AND |
| Host port | SPI mode 0: load the image, start and stop engines, move data through the FIFOs, read status |
| Debug | TESTMODE (pads with no SPI), LOOPBACK (the engines talk on-chip), GPIO override, DBG_HALT with register readback, a breakpoint, single step, and running one instruction from the host |

Column 2 has one client at a time: the fuzz unit, the capture writer, or the host.

## 4. The ISA and role switching

A description names two parties, P0 and P1, and labels each timed step with its owner
(`design/isa.md` §2). An engine running a role **does** the steps that role owns and **follows**
the rest. A follower waits for the edge the owner makes, then samples. A monitor follows
everything. So one UART description is a transmitter on one engine, a receiver on the other, and
a monitor on a third party, with no second program.

| Idea | What it buys |
|---|---|
| Owner-labelled timed steps: `COND` (wait for an edge or level), `HOLD`, `XFER` (a frame, clocked or not) | one program per protocol instead of one per role |
| Timing anchored to the other party's edges | a follower re-anchors at each edge it waits for and at each clock edge, so drift doesn't build up from frame to frame. Inside an unclocked frame a step can also re-anchor at data edges (`RESYNC`; the library's low-speed USB does) |
| Each step carries a profile `(min, nom, max)` | early and late edges are violations the chip reports, not silent misreads |
| The compiler checks timing rules (isa §6: sample points, windows, latency, start-up, aborts, stalls) | an accepted program meets its timing: cross-checked against the model, and, for seven library targets, against held-out controllers at the compiler's own limits, where the rules held exactly and were tight (#113) |
| Lead blocks, bus exits, `abort_pc` | I2C's repeated START, clock stretching, a STOP that ends a frame early |

The rules are conservative bounds, and the fuzz loop and the random-program campaigns are the
arbiter: an accepted program that hangs or misreads is a rule bug. They found several (§6).

## 5. The learning bus fuzzer

**Idea** (`design/bus-fuzzer.md` §1): send slightly changed messages to a device and fingerprint
how it responds: reply bytes, ACK/NACK, latency, timeouts and timing violations. Keep only the
messages that produced a new fingerprint, and mutate those next. The corpus only ever holds inputs
that reached new behaviour, so it climbs into behaviour random guessing almost never reaches.

**Model result on the four devices we tuned it on** (the chip's configuration: 32 slots, 4096-bit bitmap; 30K iterations, 5 seeds;
bus-fuzzer §7.3):

| Device | Learning | Baseline (seed pinned) |
|---|---|---|
| unlock (3-byte sequence) | 5/5 | 0/5 |
| leak (progress shows only in timing; the device answers a byte that matches nothing in 0.9 µs) | 5/5 | 0/5 |
| hang | 5/5 | 0/5 |
| 16-bit magic (control, no partial feedback) | 0/5 | 0/5 |

Learning reaches ~3–6× the baseline's coverage. The magic control shows it needs partial
feedback, as designed.

**On devices we didn't tune it on.** That table is from our own devices, so we tested the claim again on 12
new ones, from an author who had never seen the fuzzer. The devices, the seeds, the statistics and
the rule for calling it were all on `main` before the first run (#208; `design/bus-fuzzer.md` §8).

| Learning against | Wins | No difference | Losses | Does the claim hold? |
|---|---|---|---|---|
| the same fuzzer, feedback off | 7 | 5 | 0 | yes, by the smallest margin |
| blind random messages | 6 | 5 | 1 | no |
| both | 6 | 5 | 1 | **no** (it needed 7 wins with no loss) |

So the feedback is worth having where a device gives hints the fuzzer can see: the biggest wins are 13 to 44 times faster. It is not a
general win over random. The loss is the clearest case: a device that gives no hint before its secret
was found by random in 20 runs of 20, and by learning in 11. The Dec 15 gate compared learning with feedback
off, which still holds.

**Hints in response time.** In our model, on six emulated devices whose only clue is response time, the fuzzer did better
with response time fed back than without it on all six. It beat blind random messages on five and lost on none.
The clue has to move the wait across a power of two in clock cycles: with 10 to 20 µs, or 100 to 200 µs, added to every
answer, the same fuzzer beat random on none of the six and lost on one or two. The rules were committed before the runs,
but the devices had been used before, so this explains a known result. A plain byte-by-byte timing attack needs fewer
messages on five of the six (`design/bus-fuzzer.md` §10).

**A second design, tested and not built.** §8's loss suggested mixing random messages into the learning. We fixed the rules,
then ran it in the model on 16 new devices. It beat both feedback off and blind random on 10, tied on 4 and lost on 2,
so "beats both" holds, but by one win. Don't read it as a clean win: five of the 16 devices were too long for a limit in
our tools and were let in after the device file was opened (before any run), and without them the claim fails. On two devices it was more
than twice as slow as blind random, which our rule doesn't allow, so the chip keeps the first design
(`design/bus-fuzzer.md` §9).

**On the chip.**
- **Built** (#100): `src/fuzz.v` on engine 0, behind a Verilog parameter. It has a 32-bit LFSR,
  seed picker, mutator (SPLICE, DUP, DELETE), fingerprint CRC, a 4096-bit coverage bitmap,
  findings and hang saves.
- **Fit:** storage moved into SRAM column 2, so the unit costs ~53K µm² instead of ~112K (synthesis, 12-11). The
  engines were slimmed by 22.1K µm² to make room, with 8 restructures proven equivalent.
- **Tested** draw for draw against the model (`test_fuzz.py`), at gate level, and on the FPGA
  (200 of 200 random fuzz programs, with #108's fixes).
- **FZ op costs proven:** a formal proof shows each op meets its fixed cycle budget from every
  idle state, tight to the cycle (#126).
- **A whole campaign with no host** (#121): engine 0 fuzzes and engine 1 plays a device with a
  planted behaviour, under LOOPBACK, at ~25K iterations/s. The chip's loop reproduces the model's
  table cell for cell.

A design flaw the model caught early: a 16-bit LFSR with one step per draw replays the same
~5,200 mutations and can't learn, so the unit uses a 32-bit LFSR with 16 steps per draw.

The Dec 15 gate kept the unit on the chip (decisions 12-15). Since then a fourth-round seed pick
(ring4, #139) reaches every planted finding in about half the iterations. *To come:* the campaign
against real microcontroller firmware on the FPGA (`campaign-external`, #130), with a finding
replayed in capture mode.

## 6. Verification

The spec (`design/isa.md`) is the contract. Two roles read it independently: verification writes
the Python reference model, devOps writes the RTL. Neither copies the other. Wherever they
disagree, the spec is fixed or one side is, and the ruling goes in `design/decisions.md`.

| Layer | What it checks | Defects found |
|---|---|---|
| Model and cross-role tests | every protocol's roles talk to each other at ±2% clock drift | 3 |
| Rule coverage | every ISA rule and event kind has a test; the code raises exactly the rules the ISA names | 1 |
| Co-sim | the RTL against the model on every protocol pin, every cycle, plus registers, FIFOs and status: every library protocol in every role at RTL, 11 of them also with both engines on the chip, and a subset at gate level | 10 |
| Constrained-random programs | thousands of generated programs per family (lines, I2C bus, lead blocks, CHK/RESYNC, the fuzzer), shrunk on failure | 11 |
| Rule cross-check | no program the compiler accepts breaks a timing rule on the model | 1 |
| Formal (SymbiYosys) | host SPI against a model of the frame; engine 0's fetch; the bus detector against isa §4.7's table; the fuzz unit's cycle budgets; a whole UART transaction on three engines, for every byte. The host FIFO paths are searched, not proved: no counterexample in 50 minutes, but the proof doesn't converge | 5 |
| Gate level | the netlist against the same tests | 2 |
| FPGA (Basys 3) | bring-up layers, LOOPBACK, 1,000 random programs and 200 fuzz programs against the model | 6 |
| Mutation testing | plant a bug in the model or a check: a test must fail | 9 |
| Fresh-context reviews | reviewers with no history read each change | 39 |
| Held-out oracles | senders and decoders for the first 11 protocols, Wiegand and NEC, written from the standards and real drivers by agents with no access to the repo; run both ways | 5 |
| Outside decoder (sigrok) | 29 of the 31 library protocols, run on the model and decoded by sigrok, in CI | — |
| Outside bus partners | a USB host written from the USB 2.0 text, which rejects 40 planted faults; three chips on one CAN bus | — |
| Netlist equivalence | after each layout, a proof that the routed netlist computes what `src/` does (11,115 points); 12 damaged copies must be refused | — |

With 8 found outside these layers, that's **100 defects, 16 of them in the chip's RTL or flow**, counted to 12-22 and all fixed before silicon
(`design/verification.md` §5). Most were in the compiler's timing rules, because the model and
compiler were built and attacked first. The RTL bugs came from co-sim's pin check, gate level,
formal, one RTL review and devOps's own tests. Two fuzz-unit bugs got past every simulation and
showed up only on the FPGA, which is why the board runs the same random programs as co-sim.

*To come:* the final counts at submission, and the blind trial (`blind-trial.md`).

## 7. Physical design

From `design/architecture.md` §9–10 and the hardware PRs:

| Item | Value |
|---|---|
| Die | 8x4 tiles, two `RM_IHPSG13_1P_512x32` SRAM macros at the right edge (in the middle they walled off Metal3, the only horizontal routing layer) |
| Utilisation | 61.5% with every block on: both engines, capture, the fuzz unit, the CRC units, the line coder and the debug commands (gds run 52586532579, `main` on 12-29) |
| Slow corner (1.08 V, 125 °C) | setup +4.07 ns at 25 ns |
| Fast corner | hold +0.073 ns |
| DRC, LVS, antenna, slew, cap | 0; every layout run fails if one appears |
| IR drop | 10.17 mV worst at the typical corner; every VPWR and VGND shape connected |
| Flow | Tiny Tapeout's `ttihp27a` actions (LibreLane 3.1.0), pinned, with timing-driven placement |

**Why 40 MHz.** One engine missed 50 MHz by 2.76 ns at the slow corner (#36). The clock comes
from the demo board, so the drop changes no silicon and no cycle counts: every protocol rate
scales by 0.8. **How it fit.** Post-route area ran 1.6–1.7× the synthesis numbers.
Two engines first failed sign-off at 47.9% (11-11). Fixes that made room:
- macros moved to the die edge;
- profiles muxed by index, not fanned out;
- the engines' restructures, proven equivalent;
- the fuzz unit's storage in SRAM.

## 8. How we built it, and AI use

Three roles, each run as a Claude Code session with a human lead:
- **verification:** spec, model, compiler, co-sim, formal, FPGA;
- **devOps:** RTL, physical design, CI, the fuzzer algorithm;
- **supervisor:** plan, challenge compliance, this writeup.

Each role edits only the paths it owns. The roles share context through Delta threads: a board
lists each session, and every session ends with a handoff that the next one picks up. Requests
between roles are tracked in `plan.md` §5. Every change goes through a PR with CI: the RTL tests,
co-sim and formal, and for hardware changes a full harden, precheck and gate level. Rows marked "Claude (delegated)" in
`design/decisions.md` are decisions the verification role asked Claude to make on evidence; the
rest were made by a role. AI was also used to write the held-out oracles (agents with no repo
access) and for the fresh-context reviews.

**How we trusted work that AI wrote.** No session checks itself. The model and the RTL are two readings of the spec, reviewers
get the change without the author's reasoning, and the strongest checks come from outside our code: sigrok, oracles by
sessions that never saw the repository, proofs, and the FPGA with a real microcontroller.

| | What we learned |
|---|---|
| Worked | two independent readings of one spec: each disagreement showed a bug or a gap in the text |
| Worked | reviewers with no history: 39 of the first 100 defects, more than any other layer |
| Worked | writing the rule before the run. It cost us the claim that the fuzzer beats random guessing, which we would otherwise have made |
| Didn't | trusting a green check. Four of the README's commands were broken while every check passed, because CI ran its own versions. CI now runs the README's (#250) |
| Didn't | the first area estimate: about 46 % of the die, against 61.5 % routed. Two engines failed sign-off before we made room (§7) |
| We'd change | check against outside senders and decoders from the first protocol on. When ours came, they found faults in PS/2, DMX512 and MDIO that our own roles had accepted from each other |
| We'd change | keep layouts short. At 4 to 5 h each, the layout set the pace of the last month |

## 9. Results

| Milestone | Result |
|---|---|
| M1, first end-to-end chip (Nov 29) | met late, on 12-05: an engine, host SPI and SRAM run UART; hardened, precheck and gate level clean; co-sim passes at gate level on `main`'s netlist (133 of 134) |
| M2, Core on the FPGA (Dec 13) | met on 12-15, two days late, on a bitstream built from `main`: with an Arduino Mega as the device, UART both ways, SPI as controller and target, the monitor on UART and SPI, and pulse widths within one clock cycle, each 100 times in a row. The I2C rows were waived for want of a 5 V to 3.3 V shifter; I2C stays covered by co-sim in every role, at RTL and gate level |
| Dec 15 gate | passed: Core on the FPGA, and learning beats the baseline (5/5 against 0/5 on each planted behaviour). The fuzz unit stays in the submitted build |
| Improvement rounds | the CRC units (#214), the line coder and three debug commands (#232), 20 more protocols, the netlist proof (#251). Boot, REPORT and `PROF` were measured and cut (§10) |
| Blind trial | *to come*: the draw is on 12-30, the results by Jan 5 |
| Final commit | *to come*: the tag `submission` |

## 10. Limits

From chip-spec §5–6 and the library's stated limits:
- **Speed:** 40 MHz, so a half period of a few cycles is the floor. SPI target to ~3.3 MHz,
  I2C fast mode, UART to ~2.9 Mbaud; MDIO's 2.5 MHz with no margin.
- **Some receivers don't resynchronise mid-session** (LIN, 1-Wire, HD44780). 1-Wire would need a
  "wait for a level" step, which the ISA doesn't have, to tell a reset from a long write-0.
- **Low-speed USB has only run in simulation, and there is no Ethernet.** The line coder USB needs (NRZI, bit stuffing) is on
  the chip. The library's `usb_ls` sends and sniffs data packets. A separate 339-word image is a USB mouse: it enumerates and
  sends reports to a test host, on the RTL. It is a raw image, because a description gives each line one owner and a USB device
  takes both and lets go, so the compiler's timing rules don't cover it. No computer has seen it yet. 10 Mbit Ethernet is out of reach at 40 MHz: half a bit is 2 clocks.
- **CAN is not a full controller:** it has no retransmission, error counters or 29-bit frames, and it notices another node's error
  flag late (isa §4.10). It hasn't been on a live bus.
- **Fixed message shapes on some open-drain buses** (DALI, HDMI-CEC, J1850): a program can't branch
  on what it reads there, so the message length is chosen when the program is built.
- **The fuzzer** fingerprints one message per input and needs a reset prefix for stateful
  devices. It sees response time as a power-of-two bucket, so a slow device can hide a timing hint.
- **Cut from this chip (12-26):** standalone boot from flash, the text report pin and a per-engine timing profile
  (`PROF`). The host loads every program and reads the 512-record capture log (chip-spec §4). *To come:* any later cut.
