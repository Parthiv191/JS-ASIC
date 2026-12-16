# Arduino peer for bring-up layer 7

`jsasic_peer/jsasic_peer.ino` makes one classic AVR Arduino (Uno/Nano, Mega 2560, Leonardo/Micro)
the device at the other end of Pmod JB for `host/bringup.py`'s layer-7 checks
(`fpga/README.md` 7a–7g; `docs/design/verification.md` §4, F3–F9). It mirrors the device models in
`fpga/sim/test_bridge.py`. `host/peer.py` drives it from the PC.

Status (12-14): compiles for the Uno, the Mega 2560 and the Leonardo (`arduino-cli`, `arduino:avr`).
On the board with a Mega 2560 (12-12 to 12-15): `t`, `r`, `u`, `p`, `s`, `m` and `f` pass their rows
100 in a row each (`docs/design/verification.md` §4: F3, F6, F7, F8's UART and SPI, F9's pulses);
`l` passes single runs, with rare outliers (F9). The I2C modes haven't run on a board yet.

The second sketch, `fuzz_target/fuzz_target.ino`, is a device for the chip's fuzz unit to find a
planted bug in (demo step 13 against real firmware, `fpga/README.md` 7h). It runs the four state
machines of `toolchain/emu/fuzz/devices.py` (unlock, leak, hang, magic) as an SPI peripheral with
a ready line, so the chip's corpus can be checked against the model's. Its header lists the pins:
SCK, MOSI, MISO and CS on JB pins 1–4 and RDY on JB pin 7, with MISO and RDY (the sketch's
outputs) through dividers as below. Upload it, pick the
device over USB serial at 115200 (`u`, `l`, `h`, `m`; `?` prints its frames, finds and hangs),
then run `python host/bringup.py --port COM5 campaign-external --device hang`. Status (12-14): compiles
for the Uno, the Mega 2560 and the Leonardo; not yet run on a board. `fpga/sim` runs the layer
against a model of it.

## Use

1. Upload the sketch (Arduino IDE: pick the board and port, then Upload).
2. Open its serial port at 115200 baud: the Serial Monitor (any line ending) or `host/peer.py`.
   `?` lists the modes and pins. Opening the port resets an Uno or Mega (`peer.py` avoids the
   reset where the driver allows it), so open it before you pick a mode.
3. Power the Basys 3, then wire the mode (tables below).
4. Press the mode's key. A **listening** mode (`t`, `e`, `f`, `p`) answers until the next key:
   start the layer. A **one-shot** mode runs its transaction on every press and keeps its lines
   idle in between: press once (the lines go idle; nothing answers yet, so expect ERR), start the
   layer, then press again while it waits (5 s for `uart-rx`, 10 s for the others).

```sh
python host/bringup.py --port COM5 i2c-target          # terminal 1: the chip waits 10 s
python host/peer.py --port COM7 i2c-ctl-write          # terminal 2: one transaction
python host/peer.py --port COM7 i2c-ctl-write --count 120 --every 1   # alongside --repeat 100
```

Every line the sketch prints starts with its kind: `READY`, `MODE <name>`, `SENT [label:] <hex>`,
`GOT [label:] <hex>`, `OK <text>`, `ERR <text>`, `INFO <text>`, `DONE <name>` (one-shot modes).
`peer.py` exits 1 if any `ERR` line came. In a `--repeat` run, a press that lands while
bringup.py reloads the chip gets an ERR here and the next press serves that run: bringup.py's
count is the verdict there.

## Level shifting: Pmod JB is 3.3 V and not 5 V tolerant

| Line | Part |
|---|---|
| Arduino output → JB pin ("D" below) | a divider: 1 kΩ from the Arduino pin to the JB pin, 2 kΩ from the JB pin to GND (3.33 V from 5 V). 1.8 kΩ + 3.3 kΩ also works; 1 kΩ + 2.2 kΩ (3.44 V) doesn't |
| JB pin → Arduino input ("W") | a wire. 3.3 V clears the AVR's 3.0 V input high (0.6 × VCC) by about 0.3 V; if reads are flaky, a 74AHCT125 at 5 V. No divider here: its 2 kΩ would load the chip's pin and pull an undriven line to 0 |
| I2C SDA, SCL | wires, open drain, 2.2–4.7 kΩ from each to 3.3 V (JB pin 6). The sketch turns the AVR's internal pull-ups (to 5 V) off after `Wire.begin()`. The datasheet's TWI input high is 0.7 × VCC (3.5 V): 3.3 V works on most boards but isn't guaranteed, and a BSS138 bidirectional shifter module makes it so. Many Mega 2560 boards have 10 kΩ pull-ups to 5 V on D20/D21 (check yours): with those the bus idles near 3.6 V, so use the BSS138 module there |
| Ground, power | Arduino GND to JB pin 5. Never the Arduino's 5 V to JB's 3.3 V. Power the Basys 3 before the Arduino drives a JB pin |

JB pins: 1 IO0, 2 IO1, 3 IO2, 4 IO3, 5 GND, 6 3.3 V (7–12: IO4–IO7, GND, 3.3 V).

## Pins

| Signal | Uno / Nano | Mega 2560 | Leonardo / Micro |
|---|---|---|---|
| RX (uart-tx) | D8 | D19 (RX1) | D0 (RX1) |
| TX (uart-rx, monitor-uart, pulse; Timer1's OC1A) | D9 | D11 | D9 |
| CS out (spi-ctl, monitor-spi, monitor-spi-dev; latency's answer) | D10 | D53 | D10 |
| SS in (spi-flash) | D10 | D53 | PB0, the RX LED: on no Leonardo header |
| MOSI, MISO, SCK (SCK also latency's request in) | D11, D12, D13 | D51, D50, D52 | ICSP pins 4, 1, 3 |
| SDA, SCL | A4, A5 | D20, D21 | D2, D3 |

## Modes

The bring-up command is `python host/bringup.py --port COM5 <layer>`. Wiring: "D" a divider, "W"
a wire (above).

| Key, mode | Layer (row) | Wiring | Pass: the Arduino prints | Pass: bringup.py prints |
|---|---|---|---|---|
| `t` uart-tx | `uart-tx` (7a, F3) | JB1 → RX (W) | `GOT 48 65 … 0D 0A`, `OK the chip's text, every byte` | `ok` TX drained, violations 0, running; `all checks passed` |
| `r` uart-rx | `uart-rx` (7b, F3) | TX → JB1 (D) | `SENT 4A 53 00 FF` | `received ['0x4a', '0x53', '0x0', '0xff']` |
| `e` i2c-eeprom | `i2c-read --addr 0x50 --reg 0x00 --n 2` (7c, F4) | SDA–JB1, SCL–JB2, pull-ups | `GOT reg: 00`, `SENT offered: C3 C2 C1 C0` | `device 0x50, register 0x00: ['0xc3', '0xc2']`; `--addr 0x51` fails on its NACK |
| `f` spi-flash | `spi-jedec` (7d, F6) | JB1 → SS, JB2 → SCK, JB3 → MOSI (W); MISO → JB4 (D) | `GOT mosi: 9F 00 00 00`, `SENT miso: FF EF 40 18`, `OK answered …` | `JEDEC ID: EF 40 18` |
| `w` i2c-ctl-write | `i2c-target` (7e, F5) | as `e` | `OK 0x5B not acknowledged …`, `SENT 12 34`, `OK 0x5A acknowledged …` | `received ['0x12', '0x34']` |
| `g` i2c-ctl-read | `i2c-target-read` (7e, F5) | as `e` | `SENT reg: 0F`, `GOT 68 A5`, `OK the chip served 68 A5` | `register ['0xf']` |
| `s` spi-ctl | `spi-target` (7f, F7) | CS → JB1, SCK → JB2, MOSI → JB3 (D); JB4 → MISO (W) | `SENT mosi: 9F 01 80 7E`, `GOT miso: 5E A5 3C 81`, `OK …` | `MOSI ['0x9f', '0x1', '0x80', '0x7e']` |
| `u` monitor-uart | `monitor --link uart` (7g, F8) | as `r` | `SENT 4A 53 00 FF` | `saw ['0x4a', '0x53', '0x0', '0xff']` |
| `m` monitor-spi | `monitor --link spi` (7g, F8) | CS, SCK, MOSI, MISO → JB1–4 (D) | `SENT mosi: 9F 00 00 00`, `SENT miso: FF EF 40 18` | `saw ['0xff9f', '0xef00', '0x4000', '0x1800']` |
| `i` monitor-i2c | `monitor --link i2c` (7g, F8) | as `e` | `SENT ctl: A0 10 A1`, `SENT tgt: D3 D2` | `saw ['0x10', '0xd3', '0xd2']` |
| `M` monitor-spi-dev | `monitor --link spi` (7g, F8) | as `s`, plus an SPI flash at 3.3 V on JB1–4 (/WP, /HOLD high) | `GOT miso: FF EF 40 18` (a W25Q128), `OK a flash answered` | the `saw` its INFO line gives |
| `I` monitor-i2c-dev | `monitor --link i2c` (7g, F8) | as `e`, plus a 24C02-style EEPROM (one address byte) at 0x50, 3.3 V | `GOT` 2 bytes, `OK the EEPROM at 0x50 answered` | the `saw` its INFO line gives |
| `p` pulse | F9: `bringup.py measure --n 8 --widths 1,10,100,1000` (#122) | TX → JB1 (D) | `INFO high pulses …` | each high time within 2 % + 2 clk of a width |
| `l` latency | F9: `bringup.py measure-latency --n 8` | CS → JB1 (D); SCK and JB2 on one divider (the chip drives its node, SCK reads it through the 1 kΩ) | `INFO answers a rise on pin 52 …` | each latency within 2 % + 2 clk of 50, 200 or 1000 µs |
| `x` idle | — | — | every pin an input | — |

Each monitor mode prints the line bringup.py should print, as `INFO bringup.py monitor should
print: saw [...]`. bringup.py checks the values in the last column itself, not only how many came
(on SPI and I2C the chip's profiles are unbounded and carry no CHK, so a slipped bit shows only as
a wrong value): with a real device instead of this sketch, pass `--any`.

## What one AVR can't do, and limits

| Mode | Limit |
|---|---|
| uart-tx, Uno/Nano | The one hardware UART is the USB link's. A polled receiver on D8, timed by Timer1 with interrupts off, samples each bit at its middle to within a few cycles, but prints only when the message ends (`\n`, 96 bytes or 0.5 s of quiet). A key from the PC stops it. SoftwareSerial isn't used: at 115200 its receive is unreliable on back-to-back bytes, and millis()'s interrupt shifts its sampling |
| uart-tx, Mega/Leonardo | Serial1 runs at 117647 baud at 16 MHz, 2.1 % fast against the chip's 115274: 0.2 bit of drift by the stop bit's sample, inside its half bit |
| uart-rx, monitor-uart | Timer1's output compare (OC1A) on every board: the timer sets or clears the pin at each bit's tick, interrupts off for the 350 µs burst, so every edge is on time, rising or falling; 115108 baud, 0.14 % from the chip, back to back with one stop bit. The chip checks a frame's edges to 2 % (CHK): a bit-banged loop ended start bits 0.28 bit early, and the chip logged EDGE (12-13) |
| spi-flash at 1 MHz | The AVR's SPI sends from a single buffer: each reply byte has to be written between one byte's last SCK edge and the next one's first, one SCK period when the chip clocks back to back: 1 µs, 16 cycles. The polled loop (interrupts off, fixed replies, nothing decoded) takes about 11–15 cycles with SCK's synchronizer, so 1 MHz is marginal. A late reload sets WCOL: the sketch prints `ERR … loaded late`, and that byte goes out as the MOSI byte before it (bringup.py then shows `9F` in the ID). It has 2× margin at 500 kHz or slower (`half_cycles` ≥ 40 in `layer_spi_jedec`, which takes no option for it yet) |
| spi-flash, Leonardo/Micro | SS is PB0, which drives the RX LED and is on no Leonardo header: it needs a wire soldered to PB0 |
| spi-flash, all | If the Basys 3 loses power mid-frame, the frame loop waits with interrupts off for CS to rise: press the Arduino's reset |
| i2c-eeprom | The AVR's TWI holds SCL low while its interrupt runs (a few µs a byte); the chip's controller waits that out (`i2c_reg`'s `stretch`, on by default; isa §4.3), so this also tests that. `SENT offered` lists what it would serve: Wire doesn't say how many bytes the controller took |
| monitor-spi, monitor-i2c | One program plays both ends, bit-banged at about 100 kHz. The chip sees valid links, but both ends share one clock and one CPU, so these test the monitor's decoding, not two independent devices. That needs a second device: `M` and `I` with a real flash or EEPROM and the Arduino as controller, or two microcontrollers. UART needs none: the monitor only listens, and a receiver changes nothing on the wire |
| pulse | Timer1 fast PWM, so the widths are exact in timer ticks (62.5 ns); their accuracy is the board's clock (the Uno R3's ATmega328P runs from a ceramic resonator, about ±0.5 %). The first period after picking the mode may be odd |
| latency | Interrupts off from the wait to the answer; the wait polls SCK every few cycles and `__builtin_avr_delay_cycles` makes the latency, less the cycles the poll's exit and the CS write take (LATENCY_FIX), so an answer is a few cycles late at most, under 1 % of 50 µs. Each wait gives up after 2 Timer1 overflows (8 ms at 16 MHz) and lets interrupts in, for keys and this board's lines. The chip doesn't time its first request of a run: the board may not be waiting yet |

## Other boards

A 3.3 V board needs no level shifting: every "D" becomes a wire (I2C pull-ups still to 3.3 V).

| Board | I/O | This sketch |
|---|---|---|
| Pro Mini 3.3 V, 8 MHz (ATmega328P) | 3.3 V | builds as `uno`. At 8 MHz spi-flash needs SCK ≤ 250 kHz |
| Nano Every (ATmega4809), Uno R4 (Renesas RA4M1) | 5 V | doesn't build (other registers): port it, keep the dividers |
| Nano 33 IoT/BLE, Zero, MKR, Due, Pico (RP2040) | 3.3 V | doesn't build: port it (a hardware UART, an SPI peripheral driver or PIO, a Wire target), no dividers |

Architecture §8 suggests the TT demo board's RP2350 as the peer later: its PIO can serve every
mode here, spi-flash at full speed included.
