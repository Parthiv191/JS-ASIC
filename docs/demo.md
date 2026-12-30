# Demo

Owner: supervisor role; the verification role runs it on the FPGA (Basys 3) and later on the
TT demo board. Status: **Agreed** (verification's review in #52, 2026-11-21). Each step names what it shows and what
passing looks like. Steps follow the bring-up order in `design/architecture.md` §5, so a failed
step points to one layer.

| # | Step | Shows | Pass | Tier | Run with (`host/bringup.py`), status 12-30 |
|---|---|---|---|---|---|
| 1 | TESTMODE: toggle `ui_in`, watch `uio` (and back) | clock, reset, every pad | each pad follows with 2 cycles of latency | Core | by hand, on the switches (F1) |
| 2 | Host SPI: read ID (0x5E), write and read SCRATCH | the host port | ID matches; SCRATCH patterns read back | Core | `id` (F1): passes |
| 3 | GPIO override: drive each `uio` pin high, low, input | the pin drivers | PINS reads back the drive | Core | `gpio` (F1): passes |
| 4 | Load an image, read it back | the program SRAM | every word matches | Core | `sram` (F1): passes, 100 in a row |
| 5 | UART transmit: host writes bytes, the chip sends them | one engine, a timed program | the microcontroller receives and prints the bytes at 115200 (on the FPGA: `host/bringup.py uart-tx`, #46) | Core (M1) | `uart-tx`, `uart-rx` (F3): pass on the board with an Arduino Mega, 100 in a row |
| 6 | LOOPBACK: engine 0 as UART tx, engine 1 as rx, same program | role switching on-chip | rx reads what tx sent; no pins driven | Core | `loopback` (F2): passes, 15 cases both ways, 100 in a row |
| 7 | Swap roles with no reload: engine 0 rx, engine 1 tx | one description, every role | same result | Core | `loopback` (F2): passes |
| 8 | I2C controller reads a real sensor or EEPROM | open-drain, ACK readback, START/STOP | the expected ID or data | Core | `i2c-read` (F4): `fpga/sim` only; the board needs a 5 V to 3.3 V I2C level shifter |
| 9 | I2C target: the chip impersonates a sensor to a microcontroller | the target role | the MCU's driver reads the chip's values | Core | `i2c-target`, `i2c-target-read` (F5): `fpga/sim` only, as step 8 |
| 10 | SPI controller reads an SPI flash's JEDEC ID; the chip as SPI target to the MCU | SPI modes, CS framing | the ID; the MCU reads back what the chip serves | Core | `spi-jedec`, `spi-target` (F6, F7): pass on the board with the Mega as flash and as controller, 100 in a row |
| 11 | Monitor: sniff an MCU ↔ sensor I2C bus and dump the capture log with timing | MON role, capture | decoded transfers with Δt | Core | `monitor` (F8), `debug` (F10): UART, SPI and the capture log pass on the board, 100 in a row; I2C in `fpga/sim` only |
| 12 | MEASURE: pulse widths and response latency | MEASURE L1 | against a pulse of known width from the microcontroller's PWM or timer: within one cycle of the programmed width | Core | `measure` (F9): pulse widths pass on the board, 100 in a row; the latency case needs its rerun |
| 13 | Fuzz a device and show the corpus grow; replay a finding | the learning fuzzer | new responses found; the finding reproduces | Novel, or host-driven if cut | `fuzz` (F12): passes, 200 of 200; `campaign` (#121): the whole loop on the chip |
| 14 | ~~Standalone boot and REPORT~~ | | | | cut from v1 on 12-26 (#234) |
| 15 | **Proposed (12-10):** protocols it wasn't designed for: JTAG IDCODE, MDIO, LIN, DMX512 and WS2812 from the library, both engines under LOOPBACK, then one against a real part | the brief's first criterion, on hardware | each engine's RX matches the model's | Core (library only, no RTL) | `library` (F11) runs co-sim's two-engine cases; these protocols to add |
| 16 | **Proposed (12-30):** the chip as a USB mouse on a real computer | a stretch goal, on hardware | the computer lists device 1209:0001 and the pointer draws squares | Stretch | `host/usb_device.py`, steps in `host/usb_device.md`: passes in simulation, no computer has seen it |

Hardware:
- a Basys 3 (the chip's RTL) and a microcontroller. The microcontroller stands in for every
  device: the UART peer, the I2C target and the SPI flash, so every step runs with no other parts.
- for steps 8 and 10 against *real* devices (V6), a few dollars of parts: an I2C EEPROM
  (24LC256) and an SPI flash (W25Q series). Buying them is the verification role's human's call.
- pull-ups on every open-drain line, 2.2–4.7 kΩ for I2C, even with the microcontroller as the
  target: the pads have no pull-ups (challenge Q3). The Basys 3's internal ones are too weak for
  400 kHz.

Pins: `design/architecture.md` §8.

Each step is a layer of `host/bringup.py` (`fpga/README.md`), and the F rows are M2's pass list
(`design/verification.md` §4). The microcontroller end is one Arduino sketch,
`fpga/arduino/jsasic_peer` (#124), driven by `host/peer.py`.

## Video script (plan S8)

About two and a half minutes. The brief doesn't ask for a video but says they'll look at one. Every board shot is a run that has already
passed on the board, except shot 5. Say on screen what is live and what is simulated.

| # | Length | On screen | Said |
|---|---|---|---|
| 1 | 15 s | the board, a UART program of a few lines, the chip's layout | "This chip speaks serial buses it was never designed for. Each one is a short program." |
| 2 | 35 s | the protocol guide's example file (plan S12); it runs on the model and then on the RTL; change one number, run again | "This bus isn't in our library. One file describes it. The same program is the master, the encoder and the monitor." |
| 3 | 35 s | steps 6 and 7 (roles swapped with no reload), then step 11: the monitor on the Arduino's SPI bus | "The chip talks to itself, then swaps sides. Here it only listens to someone else's bus." |
| 4 | 35 s | step 13, `campaign`: the corpus growing, then the finding | "The fuzzer runs on the chip, 24,500 tries a second. It keeps the messages that make the device answer in a new way. It doesn't always beat random guessing, and the write-up shows where." |
| 5 | 15 s | step 16, the mouse pointer drawing squares. **Cut this shot if the bench run hasn't passed** | "And this is the same chip as a USB mouse." |
| 6 | 15 s | the verification table, the green checks, the repository's address | "Model and hardware agree on every pin, every cycle. You can rerun all of it." |

**Needs:** a person at the Basys 3 with the Mega (shots 3 and 4), the parts in `host/usb_device.md` (shot 5), a screen
recording for shots 1, 2 and 6. Recorded by Jan 10.
