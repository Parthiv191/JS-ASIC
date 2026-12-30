# Submission

Owner: supervisor role. What the submission form asks, our draft answers, and the steps on the day.
Status: **draft (2026-12-30)**. The form was read on 12-30; the address went by email to those who signed up.

## 1. Before we submit

| # | Step | Who | By |
|---|---|---|---|
| 1 | Last hardware change merged (plan §8) | devOps, verification | Jan 12 |
| 2 | Core run on the FPGA again, on the final RTL | verification, at the board | Jan 15 |
| 3 | Blind trial graded, the pool committed, the results in the write-up and in answer 2 | verification, supervisor | Jan 15 |
| 4 | The protocol guide on `main` (plan S12), then every number in the README, the write-up and §2 checked against the commit to submit | supervisor | Jan 15 |
| 5 | Last merge of any kind. Every `main` commit gets its own `gds` run of 4 to 5.5 h, and the form wants the run **of the commit we name** | all | Jan 15 |
| 6 | That run green: gds, precheck, gate level; `netlist_equiv` says PROVEN with 12 copies refused | devOps | Jan 16 |
| 7 | Tag that commit `submission` | supervisor | Jan 16 |
| 8 | Fill in and send the form | the team's humans | **Jan 17** (deadline Jan 18, 11:59 pm AoE) |

One entry per team. The form doesn't say whether it can be sent again, so we send it once, when it is final.

## 2. Draft answers (100 words at most each)

GUIDE is the page that plan S12 adds, and RESULT is the blind trial's. Both are filled in once the trial is graded.

**What does your chip do, and what makes it unique?**

> It speaks, impersonates, monitors and fuzzes serial buses. A protocol is a short program, written once with each step labelled by who performs it. The same program then runs as controller, target or monitor: we call that role switching. Two engines share the program, so the chip can play both ends of a bus. The compiler checks timing against clock drift and refuses programs that could misread. An on-chip fuzzer mutates messages and keeps those that make a device respond in new ways, with no host in the loop. No protocol's message format is in silicon.

**Which protocols have you demonstrated?**

> The library has 31, each in every role; sigrok decodes 29. On an FPGA with a microcontroller: UART, SPI and monitoring. On the RTL in simulation: the rest, including I2C, CAN with arbitration, and a USB low-speed mouse. On the chip: timing, sampling, framing, CRC, line coding. The host loads programs and moves data words. To try a new protocol, follow GUIDE: it writes one that isn't in our library, in one Python file you can edit, compile and run in every role on the model and the RTL, then load over SPI. Blind trial: RESULT.

**Which 2-3 capabilities are you most proud of?**

> 1) Role switching: test/cosim compares RTL and model on every protocol pin, every cycle, for every library protocol and role, with peers 2 % off. I2C, CAN and USB haven't met real devices. 2) On-chip learning fuzzer: about 24,500 iterations/s on the FPGA, matching the model exactly (demo.md step 13). On 12 unseen modelled devices it beat no-feedback on 7 and lost none, but it doesn't beat blind random in general (bus-fuzzer.md §8). It hasn't fuzzed real firmware. 3) Compiler-checked timing: accepted random programs must run without a violation (verification.md §1).

**How did you verify your design?**

> Two roles read one spec: one wrote a Python model, the other the RTL. Co-simulation compares them every cycle on directed, random and compiler-refused programs. We also use formal proofs (host SPI, fetch, bus detector, a whole UART transaction), gate-level tests, and an equivalence proof of every routed netlist against the RTL. We plant bugs to check that the tests catch them. Outside evidence: sigrok, reference decoders by authors who never saw our code, and an FPGA run 100 times in a row. Commands are in the README under "check our claims", and CI runs them as written. Details: docs/design/verification.md.

**If you used AI tools, how did you convince yourself of the design's correctness?**

> AI wrote most of the code, so we never let one session check itself. Model and RTL came from separate roles reading the same spec, and co-simulation settles differences. Reviewers without the author's context read each change; they found 39 of our first 100 logged defects. Evidence from outside our code counts most: sigrok, standards-based decoders from sessions that never saw the repository, formal proofs, and an FPGA with a real microcontroller. Planted bugs test the tests. Fuzzer rules were fixed before the runs, and we published the claims that failed. People lead each role, and every decision is logged.

## 3. The other questions

| The form asks | Answer |
|---|---|
| Project name, repository | Protocol Emulator; this repository (public) |
| Commit or tag to judge | `submission` (step 7) |
| Where to read about the design | `docs/writeup.md` first; then `docs/design/architecture.md`, `isa.md`, `bus-fuzzer.md`, `verification.md` |
| Did the flow and the hosted precheck pass on the exact GDS? | "Yes, built on GitHub Actions", with the link to that commit's `gds` run |
| Changes to the flow (optional) | Our own `src/pdn_cfg.tcl` draws each SRAM's power stripes on Metal4 in place of ExtendPowerStripes; LVS matches and every supply shape is connected. Tools are pinned at the `ttihp27a` tag of 12-23 (LibreLane 3.1.0). Wire-length caps in `src/config.json`. A failed sign-off check fails the run |
| Licences for design and documentation | Apache 2.0 for both: `LICENSE`, `NOTICE` |
| Timing constraints (optional) | One clock at 40 MHz, no exceptions. `src/hold.sdc` sets the clock uncertainty for hold to 0.10 ns, where the PDK's file has 0.25 ns for both; setup keeps 0.25 ns |

**Only the team's people can answer:** team name, main contact and email, each member's name, status and affiliation, the country for
the board, help after the deadline, whether Jane Street may feature the project and how to credit us, and the Tiny Tapeout terms.
