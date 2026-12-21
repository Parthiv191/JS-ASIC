![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg) ![](../../workflows/toolchain/badge.svg)

# Role-switching protocol emulator

A Tiny Tapeout chip for the IHP SG13CMOS5L shuttle (8x4 tiles), built for the
Jane Street ASIC design competition. Each bus protocol is written once, as an
owner-labelled description. The same program then runs in any role: controller,
target or monitor. A learning bus fuzzer mutates the messages it sends and keeps
the ones that make a device respond in new ways.

Top module: `tt_um_prot_emu_SAP`. Datasheet: [docs/info.md](docs/info.md).

## For reviewers: check our claims

| Claim | Where the evidence is | Reproduce it |
|---|---|---|
| One description runs in every role (controller, target, monitor) | [isa.md](docs/design/isa.md), [toolchain/emu/protocols/](toolchain/emu/protocols) | toolchain tests (below) |
| The RTL matches the model on every pin, every cycle, both engines | [test/cosim/README.md](test/cosim/README.md) | co-sim (below) |
| The tests would catch a planted bug | [verification.md](docs/design/verification.md) (RTL and model mutation rounds) | mutation testing (below) |
| Small blocks proved (host SPI, fetch, bus detector, host FIFOs, fuzz budgets, let-go under DBG_HALT) | [formal/README.md](formal/README.md) | `formal/check.sh` (SymbiYosys, OSS CAD Suite) |
| It runs on an FPGA against a real microcontroller, 100 times in a row | [verification.md](docs/design/verification.md) §4, [demo.md](docs/demo.md) | `host/bringup.py` on a Basys 3 ([fpga/README.md](fpga/README.md)) |
| The on-chip fuzzer learns where a blind baseline doesn't | [bus-fuzzer.md](docs/design/bus-fuzzer.md) §7.3 | `FUZZ_LONG=1` in the toolchain tests |
| Hardens at 8x4 for 40 MHz, precheck and gate-level clean | the `gds` workflow on every `main` commit | GitHub Actions |

Setup: Python 3.11 or newer and Icarus Verilog, then
`python3 -m venv .venv && .venv/bin/pip install -e "./toolchain[dev]" -r test/requirements.txt`.

```sh
# Compiler, model and analyses
cd toolchain && PYTHONPATH=. ../.venv/bin/python -m pytest -q
# RTL unit tests (make exits 0 even when a test fails, so check the results)
cd test && PATH=$PWD/../.venv/bin:$PATH make && ../.venv/bin/python -m cocotb_tools.check_results results.xml
# Co-sim, model against RTL, cycle by cycle (one test: COCOTB_TEST_FILTER='test_cosim.test_uart_protocol\b')
cd test/cosim && PATH=$PWD/../../.venv/bin:$PATH make WAVES=0
# RTL mutation testing: a sample of 50 planted bugs in the engine
cd toolchain && PYTHONPATH="tests:." ../.venv/bin/python -m emu.mutate_rtl src/engine.v --sample 50 --workers 4
```

On Windows, the `PYTHONPATH` separator is `;`.

## Status (2026-12-21)

- **Milestones:** M1, the first end-to-end chip, met 12-05 (`m1-first-chip`). M2, Core on the
  FPGA, met 12-15 (`m2-core`), and the Dec 15 gate passed: the learning fuzz unit is in the
  submitted build. Improvement rounds run to Jan 10, then the freeze; we submit by Jan 17
  ([chip-spec §4](docs/design/chip-spec.md), [plan](docs/plan.md)).
- **On the chip:** both engines, with timed steps, FIFOs, clocked lanes (CPOL/CPHA, duplex, clock
  stretching), the I2C and chip-select bus detector, and gated lines. Also the capture log,
  DBG_HALT with readback, LOOPBACK, TESTMODE and GPIO override, and the on-chip learning fuzz unit.
  CI hardens every `main` commit at 8x4 for 40 MHz (about 56% utilisation, 0 slew or cap
  violations) and passes precheck, gate level and gate-level co-sim.
- **Toolchain:** the compiler and reference model at ISA v1, and a library of 11 protocols, each in
  every role from one description: UART, SPI, I2C, PS/2, 1-Wire, DMX512, LIN, JTAG, MDIO, WS2812 and
  HD44780.
- **Verification:** co-sim against the model on every pin, every cycle, with both engines; random
  programs and a rule cross-check; formal proofs (host SPI, fetch, bus detector, host FIFOs);
  mutation testing; oracles written apart from the repo. 89 bugs caught so far
  ([verification.md](docs/design/verification.md) §5).
- **FPGA (Basys 3):** bring-up layers 2–6, LOOPBACK on every library protocol both ways (100 in a
  row), 1,000 random programs and 200 fuzz programs, all against the model. Against an Arduino
  Mega: UART both ways, SPI as controller and target, the monitor on UART and SPI, pulse widths
  to the clock, 100 in a row each. A whole fuzz campaign runs on the chip with no host in the loop
  (~24,500 iterations a second) and matches the model cell for cell.
- **Fuzzer:** at the chip's 32 slots, learning finds every planted behaviour with partial feedback
  in 5 of 5 seeds, and the baseline in none (bus-fuzzer §7.3).
- **Challenge compliance:** [docs/challenge.md](docs/challenge.md).

## Layout

| Path | Contents |
|---|---|
| `src/` | Verilog (`project.v` top level, `host_spi.v`, `prog_mem.v` SRAM wrapper), LibreLane config, custom PDN script |
| `test/` | cocotb tests, RTL and gate-level ([test/README.md](test/README.md)) |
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
