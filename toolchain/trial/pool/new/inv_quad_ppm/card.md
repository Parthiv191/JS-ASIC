# inv_quad_ppm: four-position pulse code
Write `build()`, returning a `Description` that runs in every role.

An invented one-wire code: each 16-bit word goes as a start pulse and 8 symbols. A symbol is a
short reference pulse followed by a short data pulse, and the data pulse's delay after the
reference pulse carries 2 bits.

- **Parties:** ("tx", "rx"). `tx` sends; `rx` and the monitor receive. Nobody answers.
- **Lines:** one, named `line`: push-pull, owned by `tx`, idle **low**. The program declares no
  other line.
- **Frame** (one per 16-bit word; nominal times, 1 µs = 40 cycles at 40 MHz):

  | Step | What `tx` does | Nominal |
  |---|---|---|
  | 1 | start pulse: drive high, then low | high 6.0 µs (240 cycles) |
  | 2 | first reference pulse rises this long after the start pulse rose | 10.0 µs (400 cycles) |
  | 3 | symbol k = 0..7: a reference pulse, high 1.0 µs (40 cycles) | |
  | 4 | then a data pulse, high 1.0 µs, rising `d` after the reference pulse **rose** | d = 4.0 + 3.0 × v µs: v=0: 4 µs (160), v=1: 7 µs (280), v=2: 10 µs (400), v=3: 13 µs (520 cycles) |
  | 5 | the next symbol's reference pulse rises this long after this one's reference rose | 16.0 µs (640 cycles) |
  | 6 | after symbol 7's data pulse falls, the line stays low before the next start pulse | at least 30 µs (1200 cycles); no maximum |

  Symbol order is most significant first: symbol 0 carries word bits 15..14, symbol 1 bits
  13..12, ..., symbol 7 bits 1..0. v is the 2-bit value (bit 15 is v's high bit in symbol 0).
  Example: 0x1B4E = 00 01 10 11 01 00 11 10 → v = 0,1,2,3,1,0,3,2.
  All pulses are high and every gap between them is low. A frame is exactly 1 start pulse and
  16 short pulses (reference, data, reference, data, ...).

- **Receiving:** a high pulse of 3 µs or more is a start pulse; a shorter one is a reference or
  data pulse, alternating after the start pulse. Measure d from the reference pulse's rising
  edge to the data pulse's rising edge and pick v by the nearest nominal: d < 5.5 µs → 0,
  5.5–8.5 µs → 1, 8.5–11.5 µs → 2, 11.5 µs up to 14.5 µs → 3. A legal d is never under 2.5 µs or
  at or over 14.5 µs. Inside a frame the line is never low for more than about 12.5 µs; a low of
  more than 20 µs, or a new start pulse, cuts the frame short. A frame is complete when its 16th
  short pulse falls (no timeout needed at the end).
- **Data:**

  | Who | Words |
  |---|---|
  | `tx` host gives | one 16-bit word per frame (TX FIFO) |
  | `tx` pushes | nothing |
  | `rx` pushes | the 16-bit word of each complete frame, in order |
  | monitor pushes | the same as `rx` |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other senders must also be
  read: any sender whose every duration above (pulse widths, the 10 µs lead, the 16 µs symbol
  period, each d and the 30 µs gap) is within ±4 % of nominal plus ±250 ns of edge jitter.
  A chip sender should use the nominal values.
- **Errors:** a frame cut short (low over 20 µs inside it, or a new start pulse) or with a d out
  of the 2.5–14.5 µs range need not be pushed. Short pulses outside a frame are ignored. No role
  logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
