# Held-out protocol oracles

**The held-out round (12-04).** Two agents wrote these modules with no access to this repository:
they worked only from the public standards, datasheets and real drivers' sources each module's
`SOURCES` names, and from an interface given to them (below). `tests/test_heldout.py` runs the
library against them both ways: their senders' waveforms (spec corners, named chips and
libraries, with jitter) into the library's receivers, and the library's wire into their
decoders. It found four bugs, fixed in the library (UART's second stop bit ran during the
first; PS/2 held DATA low for the start bit through the whole gap, and sent with CLK high under
50 µs; DMX512 packets came every 584 µs, under E1.11's 1204 µs), and four limits, now in the
modules' docstrings (LIN under 8.4 kbit/s doesn't build; I2C's fast mode stops at 385 kHz with
equal SCL halves; 1-Wire's read slot has a 0.5 µs high between the controller's low and the
device's 0; SPI's MISO changes 75-100 ns after the edge). The modules are kept as their authors
wrote them; their own self-tests (`test_heldout*_self.py`) run with the suite.

**Direction B (12-05).** Set 2's controller drives (`drives()["controller"]`) forced onto the
library's lines, with the library's target and a monitor alone on them and the oracle decoding the
wire they share. It found the MDIO PHY too slow for a 2.5 MHz MAC (fixed) and a model run that
ended before its last forced low did (fixed), and three limits, now documented: SPI's CS lead and
CS high times, JTAG's TCK up to 909 kHz, and a 1-Wire monitor's read sample at 12.5 µs.


## Set 1 (UART, DMX512, LIN, PS/2, WS2812, HD44780)

Independent reference senders and receivers for six serial protocols, written from public
standards, datasheets and library sources only (each module's `SOURCES`). Pure Python 3.11,
standard library only. Use them to judge another implementation: feed its wire to `decode`, and
feed `waveform` output to its receiver.

## Interface (every module)

| Name | What |
|---|---|
| `SOURCES` | the standard / datasheet sections used |
| `PROFILES` | named sender timings (ns as ints): the spec's fastest and slowest legal sender, and real implementations |
| `waveform(frames, profile, clock_hz, rng_seed=None)` | `{line: [(tick, level), ...]}`, starting `(0, idle)`; `rng_seed` adds jitter inside the profile's limits. `profile` may also be a dict with a profile's keys (for planting violations) |
| `decode(edges, clock_hz, **options)` | `(frames, [(tick, message), ...])`: what a compliant receiver reads, plus every spec violation |

Extra keyword-only `decode` options (all have defaults): `uart`: `profile`, `baud`, `data_bits`,
`parity`, `stop_bits`, `rate_tolerance`; `dmx512`: `limits="tx"|"rx"`; `lin`: `bitrate`; `ws2812`:
`part`; `hd44780`: `supply="5v"|"3v"`, `start_mode`, `check_power_on`.

## Protocols

| Module | Lines | frames | Covered | Profiles | Open questions |
|---|---|---|---|---|---|
| `uart.py` | `tx` | ints and `"BREAK"` | 5-9 data bits, none/even/odd parity, 1-2 stop bits, LSB first; 16x-style receiver (mid-bit majority sampling, re-sync on each start edge, false-start rejection); parity, framing (first stop bit low), break (low for a whole frame, 16550 BI); bit edges off the grid; stop bits too short | nominal 115200/9600 8N1, 9600 7E1, 38400 8O2, 57600 5N1; fast/slow limit (+-2 %) at 8N1, 9E2, 9N1; AVR 16 MHz U2X 115200 (+2.12 %), AVR 9600, FT232R 115200 | No standard. Sender tolerance = half of a 16x receiver's budget (0.5-1/16)/(n+0.5): +-2.30 % at 8N1 (the permissive reading; a flat +-2 % would flag Arduino's 115200) |
| `dmx512.py` | `data` | `[[start_code, slot...], ...]` | ANSI E1.11 8N2 at 250 k (bit 3.92-4.08 us), BREAK, MAB, MBS, MBB, BREAK-to-BREAK, 512-slot limit, framing (both stop bits), data before the first BREAK ignored; transmitter or receiver limits | spec fastest, spec slowest, typical 176/12 us, DMXSerial (100 us / 16 us), DMX512-1990 transmitter (88/8 us: legal to receive, below DMX512-A TX minimums) | Table 6 numbers come from secondary sources quoting E1.11 (the standard itself was not read); RX bit-time limits assumed equal to TX; a 44-88 us low is accepted as a BREAK with a violation |
| `lin.py` | `lin` | `[{"id", "data", "checksum"}]` | LIN 2.2A: BREAK >= 13 bits (slave detects at 11), delimiter >= 1 bit, SYNC 0x55 (T measured from it), PID parity, classic/enhanced checksum (classic for 0x3C/0x3D), 1-8 data bytes, header-only frames, reserved IDs, 1-20 kbit/s, master +-0.5 %, slave +-2 % of master, T_Header/T_Response/T_Frame_Maximum (1.4x) | spec fastest (20 k +0.5 %, slave +1.9 %), spec slowest (1 k -0.5 %, 20-bit break, 3-bit spaces), nominal 19200/10417/9600/2400, UART 9/13-baud break trick | Whether the 13-bit break is judged in nominal or the master's own bits (we take the smaller); classic vs enhanced for IDs 0-59 cannot be seen on the wire, so both are accepted |
| `ps2.py` | `clk`, `data` | ints | Device-to-host 11-bit frames (start, 8 data LSB first, odd parity, stop); CLK low/high 30-50 us; DATA change >= 5 us after CLK rise and 5-25 us before CLK fall; no change while CLK low; >= 50 us CLK high before transmitting; host inhibit (CLK low > 100 us) and 2 ms frame timeout | spec fastest (16.7 kHz), spec slowest (10 kHz, T1 = 25 us), ps2dev Arduino library (40 us phases, 1 ms between bytes) | No device-to-host host timeout in the sources: 2 ms chosen (permissive; PS2Keyboard uses 250 ms); IBM's own table not consulted |
| `ws2812.py` | `din` | `[[(g, r, b), ...], ...]` per latch | 24 bits per LED, GRB, MSB first; LED-style decode (one sample after each rise, midway between T0H max and T1H min); T0H/T1H/T0L/T1L, TH+TL, reset; a mid-frame low shorter than RES is reported, not latched; partial LEDs | nominal, fastest, slowest for WS2812, WS2812B, WS2812B-V5, SK6812; Adafruit_NeoPixel AVR 16 MHz, FastLED WS2812 (= RP2040 pio example), FastLED SK6812 | WS2812/WS2812B numbers from memory of the datasheets; V5's T1L (580-1000 ns) rejects what common drivers send; SK6812's T0H max equals its T1H min (450 ns); real LEDs latch long before RES min |
| `hd44780.py` | `rs`, `e`, `d4`-`d7` | `[(rs, value), ...]` as executed | HD44780U write timing at 4.5-5.5 V and 2.7-4.5 V (tcycE, PWEH, tAS, tAH, tDSW, tH); 8-bit power-on state and init by instruction (4.1 ms, 100 us), 4-bit nibble pairing, switching back to 8-bit; execution waits (37 us, 1.52 ms for clear/home) with RW tied low; RS stability; optional power-on wait | fastest 5 V, fastest 3 V, a slow legal host, Arduino LiquidCrystal on a 16 MHz AVR (~4 us per digitalWrite) and on a fast MCU | Clear Display's time is blank in the table (1.52 ms used); wait measured to the next E fall (permissive) at typical fOSC (37 us; 52.6 us at fOSC min); the AVR digitalWrite time is approximate |

## Self-test

`python -m pytest <this folder>`: round trips (`decode(waveform(x)) == x`, no violations) for
every profile with and without jitter; each spec check firing on a planted violation; decoders
fed random wires must not raise.

## Set 2 (SPI, I2C, 1-Wire, JTAG, MDIO)

Independent reference models of five serial protocols, written from public standards and
datasheets only (Python 3.11, standard library). Each module has `SOURCES`, `PROFILES` (ns,
ints), `waveform()`, `drives()`, `decode()`, plus `combine(drives)` (wired-AND, released = 1)
and `canonical(frames)` (the form `decode` returns: defaults filled, generator-only hints
removed). The `frames` format is in each module's docstring.

Shared conventions:
- Edges: `{line: [(tick, level), ...]}`, starting `(0, idle)`, at `clock_hz` ticks per second.
- `drives()`: `{"controller": {...}, "target": {...}}`. Open-drain lines (I2C, 1-Wire): 0 =
  pulling low, 1 = released. Tri-state lines (SPI MISO, JTAG TDO, MDIO): 0, 1 or `Z` (-1); the
  wire reads `Z` as 1 (pull-up assumed).
- Decoders compare intervals exactly (integer ns x Hz). A change at the same tick as a sampling
  edge counts as after the edge (hold 0). Generators round minimums up to whole ticks and raise
  `ValueError` when `clock_hz` is too coarse for a profile.
- `rng_seed` stretches durations that have no maximum by 0-25 % (timings stay legal).

Run: `python -m pytest <this folder>` (204 tests: every profile round-trips with no
violations, and every decoder check fires on a planted violation).

| Protocol | Covered | Profiles | Open questions |
|---|---|---|---|
| `spi.py` | Modes 0-3, MSB/LSB first, CS active low, MOSI and MISO, multi-byte, inter-byte gaps. Checks against a part's limits (`decode(..., mode, lsb_first, limits)`, default 25LC256 at 5 V): fCLK, SCLK high/low, CS lead (TCSS), lag (TCSH), CS high (TCSD), MOSI setup/hold, MISO output valid/hold after the shifting edge, MISO changing at a sampling edge, CPOL at CS fall, whole bytes, mode supported. `LIMITS`: 25LC256 at 5 V / 2.5 V / 1.8 V (DS21822G), W25Q64JV Read 03h at 50 MHz (rev J), `none`. | `25lc256_5v_fastest`, `25lc256_2v5_fastest`, `25lc256_1v8_fastest`, `w25q64jv_50mhz` (needs 1 GHz ticks), `slowest_10khz`, `arduino_avr_4mhz` (lead/lag/gap approximate) | No standard, so limits are per part. TCSH is measured from the last sampling edge (the more permissive reading of the 25LC256 figure). TCLD/TCLE (25LC256) and output-disable time are not checked. Mode and bit order cannot be read off the wire: pass them to `decode`. |
| `i2c.py` | UM10204 rev 7: START, repeated START, STOP, 7-bit address + R/W, ACK/NACK, data, byte-level clock stretching by the target (frames key `stretch`), both parties' open-drain drives. Table 11 limits for Standard, Fast and Fast-mode Plus: fSCL, tHD;STA, tLOW, tHIGH, tSU;STA, tSU;DAT, tSU;STO, tBUF. Reports address and data NACKs, an ACK on the last byte read, bytes after a NACK, START/STOP inside a byte, the void START-STOP message, no STOP. | `standard_fastest`, `standard_slowest`, `fast_fastest`, `linux_i2c_algo_bit_100k`, `linux_i2c_algo_bit_udelay2` (250 kHz) | `decode(mode=None)` accepts a transfer that is legal in Standard *or* Fast mode (fewer violations wins); pass `mode=` to check one. tVD;DAT/tVD;ACK are not checked (note [3]: they bind only when tLOW is not stretched, which the wire cannot show). Same-tick order is SCL fall, SDA, SCL rise. 10-bit addresses are decoded as 7-bit. |
| `onewire.py` | Standard speed: reset/presence, write-1/write-0/read slots, ROM commands 33h, 55h, CCh, F0h, ECh, A5h (overdrive 3Ch/69h reported), Search ROM triplets with one target, Dallas CRC-8 (`crc8`, AN27 test vector). Limits from the DS18B20: tRSTL 480-960, tRSTH 480, tPDHIGH 15-60, tPDLOW 60-240, tSLOT+tREC 61, tREC 1, tLOW0 60-120, tLOW1 1-15, tRDV 15 (us). Reports missing presence, bad ROM CRC, Search with no answer or an impossible bit, unknown ROM command, partial bytes. | `an126_standard`, `linux_w1`, `arduino_onewire`, `spec_fastest`, `spec_slowest` | Write-1 and read-1 look the same on the wire, so a 0xFF data byte's direction is `?` unless `decode(..., dirs=[...])` is given; without directions a too-short write-0 (15-60 us) reads as a read-0. Read-0 release limit taken as 60 us (my reading of "by the end of the time slot"). tSLOT max 120 us not checked (recovery may be infinite). A 60 us low with unknown direction is read as a write-0. AN126 values are from memory (they match Linux w1). |
| `jtag.py` | IEEE 1149.1 TAP: the 16-state controller replayed from TMS on TCK rising, TDI/TDO shifted LSB first, TDO changing on TCK falling and `Z` outside Shift states, ops `reset`/`idle`/`ir`/`dr` (Pause detours accepted). Checks: TMS/TDI not changing at a rising edge, TDO only while TCK is low, Capture-IR `...01` pattern, IDCODE (bit 0 = 1, manufacturer not 0x7F) on the first DR scan after Test-Logic-Reset, optional TCK/setup/hold/TDO-delay limits. | `static_slowest_1khz`, `ftdi_mpsse_30mhz`, `adapter_1mhz`, `bitbang_100khz_late_data` | 1149.1 sets no numeric timing; device limits must be passed in as `limits=`. The standard is not freely available: rules quoted from memory. The decoder assumes the power-up state Test-Logic-Reset. TRST* is not modelled. |
| `mdio.py` | 802.3 Clause 22: 32-bit preamble, ST 01, OP read 10 / write 01, PHYAD, REGAD, turnaround (read Z then PHY 0; write 10), 16 data bits, IDLE; both drives with `conflicts()`. Checks: MDC high/low >= 160 ns and period >= 400 ns, STA setup/hold 10 ns, PHY output 0-300 ns after MDC rising, short preamble, write TA, read TA (no PHY), ST 00 (Clause 45) and bad OP skipped. | `spec_fastest`, `spec_edges` (160 ns high, 10 ns hold, PHY at 300 ns), `slow_10khz`, `linux_mdio_bitbang` | 802.3 numbers are from memory, corroborated by Linux mdio-bitbang.c. Preamble suppression is reported as a violation (legal only toward PHYs that set 1.6). The PHY's release after the last data bit is not checked. |

## Set 3 (NEC IR, Wiegand; 12-21)

Written by an agent with no access to this repository, for plan A1's breadth sprint, before
it saw the library's modules. `tests/test_heldout.py` runs the library's Wiegand both ways (both
pass with no violation); NEC follows with its library module.

Pure Python 3.11, standard library only. Written from public standards and drivers
(each module's `SOURCES` names them; all are marked "from memory", no document was
opened while writing). Self-tests: `python -m pytest -p no:cacheprovider test_heldout3_self.py`
(152 passed).

| Module | Lines | Frames | What's covered | Profiles | Open questions |
|---|---|---|---|---|---|
| `nec.py` | 386 | `{"address": a8, "command": c}`, `{"address": a16, "command": c, "extended": True}`, `"REPEAT"`; decode adds `"error": "inversion"`; waveform also takes `{"raw32": n}` to plant bad frames | line `ir`, idle 1, active low; leader, leader space, repeat space, 32 bit bursts and spaces, trailing burst, each against a strict window (reported) and a lenient window (still decodes); command inversion; message period too short; orphan repeat; glitches, truncation, stuck-low, malformed or out-of-order edges | `nec_nominal`, `spec_fast` (-10 %), `spec_slow` (+10 %), `irremote_sender` (560 us unit, 110 ms period), `tsop_stretched` / `tsop_shortened` (bursts +/-120 us) | NEC states no tolerance, so the +/-10 % "legal sender" range is an assumption. An extended address whose high byte is the inverse of its low byte decodes as standard (as in IRremote and Linux). A failed address inversion is not an error: the frame is read as extended. Is a repeat code with no frame before it a violation (here: yes, reported, still returned)? |
| `wiegand.py` | 217 | bit strings, MSB first as sent; `h10301(f, c)`, `parse_h10301(bits)` | lines `d0`, `d1`, idle 1; pulse width 20-100 us; interval 200 us-20 ms falling edge to falling edge; end of frame after 25 ms quiet; both lines low at once; line low at start or end; 26-bit parity | `spec_fast` (20 us / 200 us), `spec_slow` (100 us / 20 ms), `hid_typical` (50 us / 2 ms, jittered), `reader_1ms` (40 us / 1 ms, jittered) | Interval measured start to start (SIA AC-01 drawing as remembered); some documents measure the gap between pulses. Parity is checked only for 26-bit frames (H10301); other lengths (34, 35, 37 bit) have vendor-specific parity. Gaps between 20 ms and 25 ms are reported but kept in the frame. |

### Tolerances

| Check | Window | Why |
|---|---|---|
| NEC strict | nominal +/- max(25 %, 160 us) + 1 tick | 25 %: IRremote's `TOLERANCE`. 160 us: Vishay TSOP output pulse width tpi - 5/f0 .. tpi + 6/f0 (158 us at 38 kHz), which is more than 25 % of a 562.5 us burst |
| NEC lenient | max(strict, Linux ir-nec-decoder margin) | Linux: header +/- 2 units, header space +/- 1 unit, repeat space, bits and trailer +/- unit/2. Only bit bursts, 0 spaces and the trailer have a lenient band wider than strict (+/- 281 us) |
| NEC period | start to start >= 0.75 x 108 ms; repeat within 1.25 x 108 ms of a message | NEC 108 ms period, same 25 % |
| Wiegand | the SIA AC-01 limits above, +/- 1 tick | SIA AC-01; 25 ms end of frame from the monkeyboard Arduino library |

