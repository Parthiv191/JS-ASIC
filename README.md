![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg) ![](../../workflows/toolchain/badge.svg)

# Role-switching protocol emulator

A Tiny Tapeout chip for the IHP SG13CMOS5L shuttle (8x4 tiles), built for the
Jane Street ASIC design competition. Each bus protocol is written once, as an
owner-labelled description. The same program then runs in any role: controller,
target or monitor. A learning bus fuzzer mutates the messages it sends and keeps
the ones that make a device respond in new ways.

**Try it:** [write a protocol](docs/writing-a-protocol.md) that isn't in our library, in one Python file, and run it in every role.
The whole story is in the [write-up](docs/writeup.md).

Top module: `tt_um_prot_emu_SAP`. Datasheet: [docs/info.md](docs/info.md).

## For reviewers: check our claims

| Claim | Where the evidence is | Reproduce it |
|---|---|---|
| One description runs in every role (controller, target, monitor) | [isa.md](docs/design/isa.md), [toolchain/emu/protocols/](toolchain/emu/protocols) | toolchain tests (below) |
| A new protocol needs no hardware change | [writing-a-protocol.md](docs/writing-a-protocol.md) | follow it: one file, on the model and the RTL |
| The RTL matches the model on every protocol pin, every cycle, both engines | [test/cosim/README.md](test/cosim/README.md) | co-sim (below) |
| The tests would catch a planted bug | [verification.md](docs/design/verification.md) (RTL and model mutation rounds) | mutation testing (below) |
| Small blocks proved (host SPI, engine 0's fetch and bus detector, fuzz budgets, let-go under DBG_HALT). The host FIFOs are searched, not proved: no counterexample in 50 minutes (12-04) | [formal/README.md](formal/README.md) | `MAKEFLAGS=-j1 bash formal/check.sh` (SymbiYosys, OSS CAD Suite; about 35 min, needs 10 GB of free memory) |
| It runs on an FPGA against a real microcontroller, 100 times in a row | [verification.md](docs/design/verification.md) §4, [demo.md](docs/demo.md) | `host/bringup.py` on a Basys 3 ([fpga/README.md](fpga/README.md)) |
| The library's wire decodes in a tool we didn't write (sigrok: 29 of 31 protocols) | `toolchain/tests/test_sigrok.py` | CI's `sigrok` job ([toolchain.yaml](.github/workflows/toolchain.yaml)), which builds the `sigrok-cli` it needs. To run it yourself, build that one, set `SIGROK_CLI` to its absolute path and run the toolchain tests (below). With Ubuntu's 0.7.2 some of these tests fail |
| The fuzzer's feedback helps on devices it wasn't tuned on, but it doesn't beat blind random in general | [bus-fuzzer.md](docs/design/bus-fuzzer.md) §8, test fixed before the run | `(cd toolchain && ../.venv/bin/python -m emu.fuzz.evaluate emu/fuzz/heldout/devices.json --csv runs.csv)` |
| Hardens at 8x4 for 40 MHz, precheck and gate-level clean | the `gds` workflow on every `main` commit | GitHub Actions |

Setup: Python 3.11 to 3.13, Icarus Verilog 12 (13 refuses `src/engine.v` today: it wants three signals declared earlier, #256) and make (on Ubuntu 24.04,
`sudo apt-get install -y iverilog make g++ python3-venv python3-dev`), then
`python3 -m venv .venv && .venv/bin/pip install -e "./toolchain[dev]" -r test/requirements.txt`.

```sh
# Run these from the repo root. The one co-sim test takes half a minute, the compiler tests 10 to 25 min, the full
# RTL and co-sim suites one to two hours each, and the mutation sample several hours
# Compiler, model and analyses
(cd toolchain && PYTHONPATH=. ../.venv/bin/python -m pytest)
# RTL unit tests (`make` passes a run where no test ran, so check the results)
(cd test && PATH=$PWD/../.venv/bin:$PATH make && ../.venv/bin/python check_results.py results.xml)
# Co-sim, model against RTL, cycle by cycle
(cd test/cosim && PATH=$PWD/../../.venv/bin:$PATH make WAVES=0 && ../../.venv/bin/python ../check_results.py results.xml)
# One co-sim test, by name
(cd test/cosim && PATH=$PWD/../../.venv/bin:$PATH make WAVES=0 COCOTB_TEST_FILTER=test_uart_protocol && ../../.venv/bin/python ../check_results.py results.xml)
# RTL mutation testing: a sample of 50 planted bugs in the engine
(cd toolchain && PATH=$PWD/../.venv/bin:$PATH PYTHONPATH="tests:." python -m emu.mutate_rtl src/engine.v --sample 50 --workers 4)
```

On Windows, the `PYTHONPATH` separator is `;`.

## Status (2026-12-30)

- **Milestones:** M1, the first end-to-end chip, met 12-05 (`m1-first-chip`). M2, Core on the
  FPGA, met 12-15 (`m2-core`), and the Dec 15 gate passed: the learning fuzz unit is in the
  submitted build. A blind trial on fixed hardware is under way
  ([rules](docs/blind-trial.md)); we submit by Jan 17 ([plan](docs/plan.md)).
- **On the chip:** both engines, with timed steps, FIFOs, clocked lanes (CPOL/CPHA, duplex, clock
  stretching), the I2C and chip-select bus detector, and gated lines. Also a CRC unit in each engine, the capture log,
  DBG_HALT with readback, LOOPBACK, TESTMODE and GPIO override, and the on-chip learning fuzz unit.
  Since #232 also the CODEC lanes for low-speed USB (NRZI, bit stuffing) and three debug commands
  (BREAK_PC, DBG_STEP, DBG_EXEC). CI hardens every `main` commit at 8x4 for 40 MHz
  (61.5% utilisation, 0 slew, cap or antenna violations) and passes precheck, gate level and gate-level co-sim.
- **Toolchain:** the compiler and reference model at ISA v1, and a library of 31 protocols, each in
  every role from one description: UART, SPI, I2C, PS/2, 1-Wire, DMX512, LIN, JTAG, MDIO, WS2812,
  HD44780, Wiegand, NEC, RC-5 and Sony SIRC infrared, SWD, Microwire, DALI, I2S, HDMI-CEC, J1850 VPW,
  S/PDIF, MIDI, SPI NOR flash, quadrature, servo PWM, S.BUS, SENT, EM4100, CAN 2.0A and low-speed USB data packets. A raw image also makes the chip a low-speed
  USB mouse, in simulation only ([host/usb_device.md](host/usb_device.md)).
- **Verification:** co-sim against the model on every protocol pin, every cycle, with both engines; random
  programs and a rule cross-check; formal proofs (host SPI, fetch, bus detector,
  and a whole UART transaction for every byte);
  mutation testing; oracles written apart from the repo. 100 bugs caught by 12-22, and more since
  ([verification.md](docs/design/verification.md) §5).
- **FPGA (Basys 3):** bring-up layers 2–6, with LOOPBACK on 15 UART, SPI and I2C cases both ways, 100 in a row.
  Also under LOOPBACK: co-sim's 15 two-engine cases (11 protocols) both ways, 1,000 random programs and
  200 fuzz programs, all against the model. Against an Arduino Mega: UART both ways, SPI as controller and
  target, the monitor on UART and SPI, pulse widths within one clock cycle, 100 in a row each. A whole fuzz campaign runs on the chip with no host in the loop
  (~24,500 iterations a second) and matches the model cell for cell.
- **Fuzzer:** on 12 devices it was not tuned on, learning beat the same fuzzer with feedback off on 7
  and lost to it on none. It beat blind random messages on 6 and lost on 1, so it helps where a device
  gives hints it can see, and not in general (bus-fuzzer §8.6). A hint in response time counts only if it
  moves the wait across a power of two of clock cycles (§10).
- **Challenge compliance:** [docs/challenge.md](docs/challenge.md).

## Layout

| Path | Contents |
|---|---|
| `src/` | Verilog (`project.v` top level, `engine.v`, `fuzz.v`, `capture.v`, `host_spi.v`, `prog_mem.v` SRAM wrapper), LibreLane config, custom PDN script |
| `test/` | cocotb tests, RTL and gate-level ([test/README.md](test/README.md)), and the co-sim ([test/cosim/README.md](test/cosim/README.md)) |
| `formal/`, `fpga/`, `host/` | the proofs ([formal/README.md](formal/README.md)), the Basys 3 build ([fpga/README.md](fpga/README.md)), the host driver and board checks |
| `flow/` | blackbox of the SRAM macro for the lint step |
| `toolchain/` | Python ISA, compiler and reference model ([toolchain/README.md](toolchain/README.md)) |
| `docs/design/` | the design docs: chip spec, architecture, the ISA v1 contract, the bus fuzzer, the decision log ([index](docs/design/README.md)) |
| `docs/plan.md`, `docs/challenge.md` | the schedule; what the challenge requires and where we meet it |
| `docs/superpowers/plans/` | the first task plan, superseded by `docs/plan.md`; its task designs are still referenced |

## Tiny Tapeout

The GitHub actions build the ASIC files with
[LibreLane](https://www.zerotoasiccourse.com/terminology/librelane/), run the
precheck and the gate-level tests, and publish the
[results page](https://tinytapeout.com/faq/#my-github-action-is-failing-on-the-pages-part).

- [FAQ](https://tinytapeout.com/faq/)
- [Digital design lessons](https://tinytapeout.com/digital_design/)
- [Build your design locally](https://www.tinytapeout.com/guides/local-hardening/)
- [Join the community](https://tinytapeout.com/discord)

## License

Apache 2.0, as Tiny Tapeout requires ([LICENSE](LICENSE)). Third-party files and their licences are listed in [NOTICE](NOTICE).
