# Commodore serial bus (IEC: VIC-20 / C64 / 1541), byte transfer with EOI
Write `build()`, returning a `Description` that runs in every role.

- **Parties:** ("talker", "listener"). `talker` sends bytes; `listener` receives them and
  handshakes every byte on `data`; the monitor receives. The listener answers (it paces the
  talker); its host gives no words.
- **Lines:** two. The program declares no other line.

  | Line | Kind | Owner | Idle | Who pulls it low |
  |---|---|---|---|---|
  | `clk` | open-drain | `talker` | high | only the talker |
  | `data` | open-drain | `talker` | high | the talker (for 0 bits) and the listener (for its handshakes) |

  *Pull* = drive low; *release* = stop driving. A released line reads high only if the other
  party isn't pulling it. This task has no ATN line (the real bus's third line).

- **Frame.** All times at 40 MHz; one cycle = 25 ns. "x after E" is measured from event E on the
  wire.

  *Message start* (bus idle: both lines high for ≥ 200 µs = 8000 cycles):

  | Step | Who | Action | When |
  |---|---|---|---|
  | M1 | talker | pull `clk` | once the bus has been idle ≥ 200 µs (the first message: ≥ 200 µs after the run starts) |
  | M2 | listener | pull `data` ("listener present") | 0–1000 µs (≤ 40,000 cycles) after M1 |

  *Each byte* (both lines are low here: the talker holds `clk`, the listener holds `data`):

  | Step | Who | Action | When |
  |---|---|---|---|
  | B1 | talker | release `clk` ("ready to send") | 100–1000 µs (4000–40,000 cycles) after `data` fell (M2, or the previous byte's B6) |
  | B2 | listener | release `data` ("ready for data") | 0–2000 µs after B1 (≤ 80,000 cycles; the talker must wait however long it takes, inside this) |
  | B3 | talker | not the last byte: pull `clk` | 0–150 µs (≤ 6000 cycles) after B2 |
  | B3e | | last byte (EOI): the talker leaves `clk` released, then: | |
  |  | listener | sees `clk` still high 200 µs after its B2, pulls `data` ("EOI acknowledge") | 200–300 µs (8000–12,000 cycles) after B2 |
  |  | listener | releases `data` | after holding it 60–100 µs (2400–4000 cycles) |
  |  | talker | pull `clk` | 0–60 µs (≤ 2400 cycles) after that release |
  | B4 | talker | 8 bits, LSB first, each: | |
  |  | | set `data` to the bit (release = 1, pull = 0) | ≥ 1 µs (40 cycles) after `clk` fell, and ≥ 20 µs (800 cycles) before the next `clk` rise |
  |  | | release `clk` (data valid) | `clk` low 25–200 µs (1000–8000 cycles) since it fell |
  |  | | pull `clk` | `clk` high 20–100 µs (800–4000 cycles); `data` must not change while `clk` is high, nor in the 1 µs after it falls |
  | B5 | talker | release `data` (if pulled) | 1–20 µs (40–800 cycles) after the 8th bit's `clk` fall; keeps `clk` pulled |
  | B6 | listener | pull `data` ("frame acknowledge") | 30–1000 µs (1200–40,000 cycles) after the 8th bit's `clk` fall |

  The listener reads each bit as `data`'s level while `clk` is high (sample it right after `clk`
  rises). Between bits the talker may release `data` (as the C64 does) or leave it; only the
  level while `clk` is high counts. The listener tells B3 from B3e by whether `clk` falls within
  200 µs of its B2.

  *Message end*, after the EOI byte's B6: the talker releases `clk` 100–1000 µs after B6 (as
  B1), the listener releases `data` 0–2000 µs after that (as B2), and the bus is idle. The
  listener does not time an EOI here. The next message starts no sooner than 200 µs later.

- **Data:**
  - `talker`'s host writes one word per byte: bits 7–0 = the byte, bit 8 = 1 if it is the last
    byte of its message (send it with EOI, then end the message); bits 15–9 are 0. A message is the
    words up to and including one with bit 8 set; the host's words always end with such a word.
    `talker` pushes nothing.
  - `listener`'s host writes nothing. `listener` pushes one word per byte: the byte in bits 7–0
    and bit 8 = 1 if it came with EOI.
  - The monitor pushes the same words as the listener.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. Each side must accept the other
  anywhere inside the windows above.
- **Errors:** nothing need be pushed for a message cut short. No role logs a violation (isa §7)
  in a clean run.
- **Chip:** CRC, CODEC and debug are on.
