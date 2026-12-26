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
| Small blocks proved (host SPI, fetch, bus detector, host FIFOs, fuzz budgets, let-go under DBG_HALT), and a whole UART transaction | [formal/README.md](formal/README.md) | `formal/check.sh` (SymbiYosys, OSS CAD Suite) |
| It runs on an FPGA against a real microcontroller, 100 times in a row | [verification.md](docs/design/verification.md) §4, [demo.md](docs/demo.md) | `host/bringup.py` on a Basys 3 ([fpga/README.md](fpga/README.md)) |
| The library's wire decodes in a tool we didn't write (sigrok: 28 of 30 protocols) | `toolchain/tests/test_sigrok.py` | toolchain tests, with a `sigrok-cli` nightly (0.8.0-git, from [sigrok.org](https://sigrok.org/wiki/Downloads); set `SIGROK_CLI` to it). Without `sigrok-cli` they skip, and Ubuntu 24.04's 0.7.2 is too old to check nine of the protocols |
| The fuzzer's feedback helps on devices it wasn't tuned on, but it doesn't beat blind random in general | [bus-fuzzer.md](docs/design/bus-fuzzer.md) §8, test fixed before the run | `(cd toolchain && ../.venv/bin/python -m emu.fuzz.evaluate emu/fuzz/heldout/devices.json --csv runs.csv)` |
| Hardens at 8x4 for 40 MHz, precheck and gate-level clean | the `gds` workflow on every `main` commit, and the [layout in 3D](https://parthiv191.github.io/JS-ASIC/) | GitHub Actions |

## Run it

You need git, make, Icarus Verilog and Python 3.11, 3.12 or 3.13. cocotb 2.0.1 doesn't install on 3.14.
On Ubuntu 24.04: `sudo apt install git make iverilog python3-venv` (on an ARM machine, `g++ python3-dev` too).
Ubuntu 26.04 has only Python 3.14: install [uv](https://docs.astral.sh/uv/), make the environment with
`uv venv --seed --python 3.13 .venv`, then run the setup line from `.venv/bin/pip` on.
On macOS: `brew install icarus-verilog python@3.13`, and use `python3.13` in the setup line.

```sh
git clone https://github.com/Parthiv191/JS-ASIC && cd JS-ASIC
python3 -m venv .venv && .venv/bin/pip install -e "./toolchain[dev]" -r test/requirements.txt
```

**First look (a few seconds).** One UART description runs on the model as sender, receiver and monitor:

```sh
.venv/bin/python - <<'EOF'
from emu.protocols import get, run_roles
uart = get("uart").build(bit_cycles=347)    # 115200 baud at 40 MHz
tx, rx, mon = run_roles(uart, (0, 1, 2), {"tx": [0x4A, 0x53]}).engines
print("rx", [hex(w) for w in rx.rx], "monitor", [hex(w) for w in mon.rx], "violations", rx.events + mon.events)
EOF
```

It prints `rx ['0x4a', '0x53'] monitor ['0x4a', '0x53'] violations []`.

**Your own protocol.** [Write a protocol](docs/writing-a-protocol.md) takes one that isn't in the library, from the wire to the RTL.

**The checks.** Run each line from the repo root. The times are from GitHub's runners.

```sh
# Compiler, model and analyses (about 20 min; one file: add tests/test_spi.py)
(cd toolchain && ../.venv/bin/python -m pytest)
# RTL unit tests (about an hour; one suite: add COCOTB_TEST_MODULES=test,test_inv)
# make passes a run where no test ran, so the second command checks the results
(cd test && PATH=$PWD/../.venv/bin:$PATH make && ../.venv/bin/python check_results.py results.xml)
# Co-sim, model against RTL, cycle by cycle (about 50 min; one test: add COCOTB_TEST_FILTER=test_cosim.test_uart_protocol)
(cd test/cosim && PATH=$PWD/../../.venv/bin:$PATH make WAVES=0 && ../../.venv/bin/python ../check_results.py results.xml)
# RTL mutation testing: a sample of 50 planted bugs in the engine (4 workers need about 16 GB of memory; use fewer on a smaller machine)
(cd toolchain && PATH=$PWD/../.venv/bin:$PATH PYTHONPATH="tests:." ../.venv/bin/python -m emu.mutate_rtl src/engine.v --sample 50 --workers 4)
```

On Windows, the `PYTHONPATH` separator is `;`.

## Status (2026-12-26)

- **Milestones:** M1, the first end-to-end chip, met 12-05 (`m1-first-chip`). M2, Core on the
  FPGA, met 12-15 (`m2-core`), and the Dec 15 gate passed: the learning fuzz unit is in the
  submitted build. Improvement rounds are running; we submit by Jan 17
  ([chip-spec §4](docs/design/chip-spec.md), [plan](docs/plan.md)).
- **On the chip:** both engines, with timed steps, FIFOs, clocked lanes (CPOL/CPHA, duplex, clock
  stretching), the I2C and chip-select bus detector, and gated lines. Also the CODEC lanes for low-speed USB (NRZI,
  bit stuffing), a CRC unit in each engine, the capture log, DBG_HALT with readback, a breakpoint, single step and
  run-one-instruction, LOOPBACK, TESTMODE and GPIO override, and the on-chip learning fuzz unit.
  CI hardens every `main` commit at 8x4 for 40 MHz (61.7% utilisation, +1.46 ns setup at the slow corner, 0 slew,
  cap or antenna violations) and passes precheck, gate level and gate-level co-sim.
- **Not built:** standalone boot from flash. The FLASH, BOOT and REPORT pins do nothing on this chip.
- **Toolchain:** the compiler and reference model at ISA v1, and a library of 30 protocols, each in
  every role from one description: UART, SPI, I2C, PS/2, 1-Wire, DMX512, LIN, JTAG, MDIO, WS2812,
  HD44780, Wiegand, NEC, RC-5 and Sony SIRC infrared, SWD, Microwire, DALI, I2S, HDMI-CEC, J1850 VPW,
  S/PDIF, MIDI, SPI NOR flash, quadrature, servo PWM, S.BUS, SENT, EM4100
  and low-speed USB data packets (a host sends, the others follow).
- **Verification:** co-sim against the model on every pin, every cycle, with both engines; random
  programs and a rule cross-check; formal proofs (host SPI, fetch, bus detector, host FIFOs,
  and a whole UART transaction for every byte);
  mutation testing; oracles written apart from the repo. 100 bugs caught so far
  ([verification.md](docs/design/verification.md) §5).
- **FPGA (Basys 3):** bring-up layers 2–6; LOOPBACK both ways on UART, SPI and I2C (100 in a
  row) and on 8 more library protocols; 1,000 random programs and 200 fuzz programs, all against the model. Against an Arduino
  Mega: UART both ways, SPI as controller and target, the monitor on UART and SPI, pulse widths
  to the clock, 100 in a row each. A whole fuzz campaign runs on the chip with no host in the loop
  (~24,500 iterations a second) and matches the model cell for cell.
- **Fuzzer:** on 12 devices it was not tuned on, learning beat the same fuzzer with feedback off on 7
  and lost to it on none. It beat blind random messages on 6 and lost on 1, so it helps where a device
  gives hints, and not in general (bus-fuzzer §8.6).
- **Challenge compliance:** [docs/challenge.md](docs/challenge.md).

## Layout

| Path | Contents |
|---|---|
| `src/` | Verilog (`project.v` top level, `host_spi.v`, `prog_mem.v` SRAM wrapper), LibreLane config, custom PDN script |
| `test/` | cocotb tests, RTL and gate-level ([test/README.md](test/README.md)) |
| `flow/` | blackbox of the SRAM macro for the lint step |
| `toolchain/` | Python ISA, compiler, reference model and protocol library ([toolchain/README.md](toolchain/README.md)) |
| `host/`, `fpga/` | the PC software that drives the chip, and the Basys 3 build it runs on ([fpga/README.md](fpga/README.md)) |
| `formal/` | SymbiYosys proofs ([formal/README.md](formal/README.md)) |
| `docs/writing-a-protocol.md` | how to write, compile and run a new protocol |
| `docs/design/` | the design docs: chip spec, architecture, the ISA v1 contract, the bus fuzzer, the decision log ([index](docs/design/README.md)) |
| `docs/plan.md`, `docs/challenge.md` | the schedule; what the challenge requires and where we meet it |
| `docs/superpowers/plans/` | the first task plan, superseded by `docs/plan.md`; its task designs are still referenced |

## Tiny Tapeout

The GitHub actions build the ASIC files with
[LibreLane](https://www.zerotoasiccourse.com/terminology/librelane/), run the
precheck and the gate-level tests, and publish the
[layout viewer](https://parthiv191.github.io/JS-ASIC/).

- [FAQ](https://tinytapeout.com/faq/)
- [Digital design lessons](https://tinytapeout.com/digital_design/)
- [Build your design locally](https://www.tinytapeout.com/guides/local-hardening/)
- [Join the community](https://tinytapeout.com/discord)

## License

Apache 2.0, as Tiny Tapeout requires ([LICENSE](LICENSE)). Third-party files and their licences are listed in [NOTICE](NOTICE).
