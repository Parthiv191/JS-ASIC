# FPGA bring-up on the Basys 3

The chip's RTL (`src/`, the `PROJECT_SOURCES` list in `test/Makefile`) runs on a Digilent Basys 3
(Artix-7 `xc7a35tcpg236-1`) at the 40 MHz sign-off clock (chip-spec §7). The PC drives the host
SPI port through a UART-to-SPI bridge in the FPGA, so the only cable is the board's USB.

| File | What |
|---|---|
| `basys3_top.v` | the harness: MMCM 100 → 40 MHz, the bridge, the chip, Pmod JB = `uio`, LEDs, switches |
| `uart_spi_bridge.v` | PC frames (0xA5, 16-bit length, bytes) → host SPI, mode 0, SCK = clk/10 |
| `sram_fpga.v` | block-RAM stand-in for the IHP SRAM macro, with the macro model's read behaviour |
| `basys3.xdc` | pins |
| `build.tcl` | Vivado batch build → `build/basys3_top.bit`, `timing.rpt`, `utilization.rpt` |
| `sim/` | cocotb: every bring-up layer through the bridge and the chip's RTL (`cd fpga/sim && make`) |
| `../host/` | the PC side: `emu_host.py` (driver), `bringup.py` (one check per layer) |

## Board map

| Board | Chip |
|---|---|
| USB-UART, 1 Mbaud | host SPI, through the bridge |
| Pmod JB pins 1–4, 7–10 | `uio[0..7]` (IO0–IO7), with the FPGA's pull-ups. I2C at 400 kHz needs external 2.2–4.7 kΩ ones (architecture §8). |
| Pmod JC pins 1–4 | flash SCK, CS_N, MOSI, REPORT (debug) |
| btnC | reset |
| sw[15], sw[14] | TESTMODE strap and direction, read at reset |
| sw[5:3] | `ui_in[5:3]`: keep 0 |
| sw[2:0] | `ui_in[2:0]` in TESTMODE only |
| led[7:0] | `uo_out`: 0 HOST_MISO, 1 IRQ, 2 ERR, 3–5 flash, 6 REPORT, 7 ACT |
| led[15:8] | `uio_in`, the protocol pins as the chip sees them |

## Build

```sh
# from fpga/, so Vivado's scratch files (.Xil/) stay where .gitignore covers them;
# the 2026.1 install (the 2026.1.1 one rejects the license tier)
cd fpga
D:\2026.1\Vivado\bin\vivado.bat -mode batch -nojournal -nolog -source build.tcl
```

It prints `BUILD RESULT: setup WNS ... ns, hold WHS ... ns` (both must be ≥ 0) and `BUILD DONE`.
Rebuild from `main` before each session: the design follows `test/Makefile`'s file list, so a
bitstream from before 12-04 has no engine 1 or fuzz unit, and layer 6 needs engine 1.

## Bring-up session (architecture §5's order; stop at the first failure)

Setup: `pip install pyserial`, plug in the board, program `fpga/build/basys3_top.bit`
(Vivado Hardware Manager), and find the USB-UART's COM port (Device Manager, "USB Serial Port").
All switches down.

| Layer | Do | Expect |
|---|---|---|
| 1 TESTMODE | sw[15] and sw[14] up, press btnC. Toggle sw[5:0]. | led[13:8] follow sw[5:0], and led[15:14] are on: `uio` outputs the registered `ui_in`. With sw[14] down and btnC again, led[7:0] show `uio_in` (all 1 from the pull-ups). sw[15] down and btnC to leave. |
| 2 host port | `python host/bringup.py --port COM5 id` | ID 0x5E; SCRATCH holds 0x00, 0xFF, 0xA5, 0x5A |
| 3 GPIO override | `... gpio` | PINS follows PIN_OUT (led[15:8] too), and reads 0xFF once released |
| 4 program SRAM | `... sram` | 2048 random bytes read back |
| 5 one engine | `... engine` | engine 0 halts with r0–r2 = 0x1234, 0x0FF0, 0x1DC4 |
| 6 LOOPBACK | nothing on Pmod JB (unplug any device: nothing there is driven, and none is needed); `... loopback`, then `... loopback --repeat 100` | `STATUS.loopback` 1, then for each of 15 cases (UART 115200 and 2.1 Mbaud, SPI modes 0–3 at 0.8 and 2 MHz, I2C write at 100 kHz, 385 kHz and 1 MHz, I2C register read with ACK and with NACK) and each way (`engine 0 -> 1`, `engine 1 -> 0`) an `ok` line for RX (engine 0, engine 1), matching the model's run of the same roles, and one for VIOL [0, 0]: 61 `ok` lines, then `all checks passed`. A `FAIL` line names the case, the way and what each engine received |
| 6 library | as 6; `... library` (`all` runs it too) | co-sim's 15 two-engine cases (every library protocol: UART 8N1 and 8O2, SPI modes 0 and 3, I2C write and register read, PS/2, 1-Wire, WS2812, HD44780, JTAG, MDIO read and write, DMX512, LIN), each way: an `ok` line with nothing differing from the model in what the host reads after the run (each engine's RX, r0–r7, TX words left, HALTED, VIOL and FIRST_VIOL) |
| 6 random | as 6; `... random --programs 1000` (`--seed` to start elsewhere; 50000 by default) | emu/gen's random two-party programs (the lines and bus families in turn), both parties on the chip: the same end state, and for an engine that halts its NOW, which stops at the HALT, so the HALT's cycle to the clk. A progress count, then the tally |
| 6 fuzz | as 6; `... fuzz --programs 200` (seeds from 60000) | emu/gen's fz-family programs, the fuzzing party on engine 0 and the unit set up over the host port (a drawn configuration and seed slots): the same end state, and the unit's findings, LFSR, status, staged message, corpus and bitmap against the model's unit. It found two fuzz unit bugs (`docs/design/verification.md` §5.8), both fixed by #108; a scratch build with those fixes passed 200 of 200 |
| 6 campaign (demo step 13) | as 6; `... campaign --device unlock --iters 30000` (`--seed`, `--baseline`; `--every 1000` runs it in chunks and prints the coverage curve, the unit checked after each); `... campaign-table` for every device and stage 1's 5 seeds, learning and baseline (40 runs) | a fuzz campaign with no host in the loop: `emu/fuzz/onchip.py`'s looping image, engine 0 fuzzing a device with a planted behaviour on engine 1. The unit after the run matches the model's run of the same campaign (corpus, bitmap, findings, LFSR, staged message, status), and, when learning on unlock, leak or hang, the corpus on the chip holds a message that reaches the planted state. On the board (12-11) every run's unit matches the model's, and `campaign-table` gives `docs/design/bus-fuzzer.md` §7.3's learning rows cell for cell (unlock first at iteration 9246 with seed 0xACE1) and no find in the baseline. With `--every`, it also sums engine 0's NOW at each HALT: the chip's own time for the iterations, without the host's polling |
| 6 debug (F10) | as 6; `... debug` | the capture log (`MEM2_MODE` 1, `CAP_CTRL`) of engine 1 on an I2C register read and a UART frame under LOOPBACK, record for record as the model predicts (the first record's Δt aside); then DBG_HALT on a counting engine: halted at a PC in the loop, readback unchanged on a second read, and after resuming r0-r7 and NOW at HALT as the model's plus the resume's 2 clk |
| 6 measure-loop (F9 with no source) | as 6; `... measure-loop` | one description in both roles under LOOPBACK: one engine makes 3, 40, 400 and 4000 clk high pulses (75 ns to 100 us) with its CONDs, then answers the other's request 40 and 400 clk later, and the other times each with COND MEAS (pulse width, then response latency), both ways. RX, registers and NOW at HALT as the model's, so every high time to the clk. Passes on the board, 100 in a row (12-11) |
| 7a UART to a device (M1) | the microcontroller's UART RX on JB pin 1 at 115200 8N1 (3.3 V), ground shared; `... uart-tx` | it prints "Hello from the JS-ASIC engine"; TX drains, no violations, the engine waits on POP |
| 7b UART from a device | the microcontroller's UART TX on JB pin 1 instead; `... uart-rx`, then send 4 bytes | the bytes arrive in RX, no violations |
| 7c I2C read (demo step 8) | an I2C EEPROM or sensor: SDA on JB pin 1, SCL on JB pin 2, 3.3 V, ground, 2.2–4.7 kΩ pull-ups on both (breakouts usually have them); `... i2c-read --addr 0x50 --reg 0x00 --n 2` (a sensor: its address and WHO_AM_I register) | the bytes, no NACK (0x100), no violations; 100 kHz with a repeated START, the last byte NACKed |
| 7d SPI flash ID (demo step 10) | an SPI flash: CS on JB pin 1, SCK pin 2, MOSI (flash DI) pin 3, MISO (flash DO) pin 4, 3.3 V, ground, /WP and /HOLD high; `... spi-jedec` | three ID bytes, the first a manufacturer (EF Winbond, C2 Macronix, 20 Micron), no violations; mode 0 at 1 MHz |
| 7e I2C target (F5) | a microcontroller as the I2C controller at 100 kHz: SDA on JB pin 1, SCL pin 2, pull-ups, 3.3 V, ground shared. `... i2c-target` while it writes 2 bytes to 0x5A; then `... i2c-target-read` while it reads 2 bytes from any register of 0x5A with a repeated START | the 2 bytes in RX; the microcontroller reads 68 A5 and the register number arrives in RX; no violations |
| 7f SPI target (F7) | a microcontroller as the SPI controller, mode 0, 1 MHz or slower: CS on JB pin 1, SCK pin 2, MOSI pin 3, MISO pin 4; `... spi-target` while it sends one 4-byte frame | it reads 5E A5 3C 81 on MISO, and its MOSI bytes arrive in RX; no violations |
| 7g Monitor (F8) | two other devices on a link, the chip on the same wires: UART on JB pin 1, SPI on pins 1-4 (as 7d), I2C on pins 1-2 (as 7c); `... monitor --link uart` (or `spi`, `i2c`; one transaction's words: 4, 4, 3) | the words the link carried (UART bytes; SPI (MISO << 8) \| MOSI; I2C the register number, then the bytes); the chip drives nothing |
| 7h fuzz a microcontroller (demo step 13) | `fpga/arduino/fuzz_target` on an AVR Arduino, set to the device (`h` over its USB serial for hang; `u`, `l`, `m`): SCK on JB pin 1, MOSI pin 2, MISO pin 3 and RDY pin 7 (both through a divider from a 5 V board), CS pin 4, ground shared (the sketch's header has the pins); `... campaign-external --device hang --iters 30000` | the coverage curve and the corpus the chip built; for hang, a pinned slot holding `5A C3 ..`, and for unlock or leak a slot that unlocks the device. The sketch's `?` prints its frames, finds and hangs |
| 7i MEASURE (F9, demo step 12) | a pulse source on JB pin 1 (a microcontroller's timer or PWM output, high pulses, idle low; through a divider from a 5 V board), ground shared; `... measure --n 6 --widths 10,100,1000` with the widths it makes | each high time in 25 ns cycles, within 2 % plus 2 cycles of one of the widths; no violations. The chip measures 2 cycles and up, and saturates at 0xFFFF (1.64 ms) |
| 7j MEASURE, response latency (F9) | a device answering a request: the chip's request out on JB pin 2, the device's answer (a rise, idle low) in on JB pin 1, through dividers from a 5 V board; the Arduino peer's `latency` mode; `... measure-latency --n 8` | each latency from the chip's request to the answer in 25 ns cycles, within 2 % plus 2 cycles of 50, 200 or 1000 us (the peer's, in turn); the first request of each run isn't timed; no violations |

Layers 1–7i also run, register sequence and all, in `fpga/sim` against the RTL, so a failure on
the board points at the board, the pins or the build, not the sequence. Layer 6 runs there with
`bringup.py`'s own code (`layer_loopback` through `emu_host` and the bridge, in a cocotb bridge
thread) on 4 of its 15 cases, both ways, and checks that no pad is driven; the library, random and
fuzz layers run there on a case or two each (LIN both ways, a program from each random family, two
fz programs back to back), a 3-iteration campaign whose second iteration hangs, plus the `src = FZ`
repro (§5.8's second fuzz unit bug, fixed by #108). CI runs `host/`'s tests
(since #136) but not `fpga/sim`, and both draw from `emu/gen`. After merging `main` into a branch,
run `cd host && python -m pytest` (13 s): it checks that the drawn cases these tests use still
exist.

Layers 7b–7i run there with `bringup.py`'s own code against cocotb models of the other end:
- 7b: a UART sender;
- 7c: an I2C EEPROM at 0x50, which also checks that address 0x51 gives NACK and fails the layer;
- 7d: an SPI flash answering JEDEC ID `EF 40 18`;
- 7e: an I2C controller. It writes to 0x5A, gets no ACK at 0x5B, then reads a register with a
  repeated START. Every ACK is checked, and that the chip never holds SCL low (isa §4.3);
- 7f: an SPI controller in mode 0;
- 7h: a model of `fpga/arduino/fuzz_target` (the hang device) on JB pins 1-4 and 7, fuzzed by engine 0
  alone: 3 iterations, the second a hang that times out at 1 ms and is saved pinned;
- 7i: a pulse source making 1, 10 and 100 us pulses, measured to the cycle;
- 7j: a device answering the chip's requests 400, 2000 and 8000 clk later, each timed to the clk (+1: the
  device sees the request a clk after the chip drives it);
- 7g: the chip listens while two models talk: the UART sender, the SPI controller with the flash,
  and the I2C controller with the EEPROM. A watcher checks that the chip never drives a pin.

Each model drives its JB pins open drain against the harness's pull-ups, through
`basys3_top.v`'s `sim_dev_low`, which exists in simulation only (`FPGA_SIM`). Each model
keeps its own pulls and the pin gets their AND, so two models on one I2C bus work. The board build
doesn't have it. So the sequences, the IO line each signal uses (the XDC puts IO0–IO3 on JB pins
1–4) and the bytes read are
checked before any device is wired. What only real devices can show is their timing and the
electrical side: pull-up strength, edges, 3.3 V levels.
