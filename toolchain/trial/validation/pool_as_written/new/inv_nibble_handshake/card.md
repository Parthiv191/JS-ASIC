# inv_nibble_handshake: 4-bit parallel bus with a strobe/ack handshake
Write `build()`, returning a `Description` that runs in every role.

An invented parallel link. The source sends each 16-bit word as four nibbles on four data lines.
Every nibble is acknowledged by the sink with a four-phase handshake (strobe up, ack up, strobe
down, ack down), so the link runs at whatever speed the slower party allows. Nothing is timed
except a minimum setup time and a 1 ms limit on each response.

- **Parties:** ("src", "snk"). `src` sends; `snk` and the monitor receive. `snk` answers each
  nibble on `ack` (it drives `ack` itself; its host gives no words).
- **Lines:** seven, all push-pull, all idle **low**. The program declares no other line.

  | Line | Owner | Meaning |
  |---|---|---|
  | `d0`, `d1`, `d2`, `d3` | `src` | the nibble, `d3` is its most significant bit |
  | `fst` | `src` | high during a word's first nibble, low during its other three |
  | `stb` | `src` | strobe: high means the nibble on d3..d0 and `fst` is valid |
  | `ack` | `snk` | acknowledge |

- **Word:** four nibbles, most significant first: bits 15..12 (with `fst` = 1), then 11..8, 7..4,
  3..0 (each with `fst` = 0). Example: 0xBEEF goes as 0xB (fst 1), 0xE, 0xE, 0xF.
- **Handshake** (one per nibble):

  | Step | Who | Does | Timing |
  |---|---|---|---|
  | 1 | `src` | waits until `ack` is low, then sets d3..d0 and `fst` | any time |
  | 2 | `src` | raises `stb` | at least **1.0 µs** (40 cycles) after the last change on d3..d0 or `fst`; a chip should use 1.25 µs (50 cycles) or more for margin |
  | 3 | `snk` | on seeing `stb` high, reads d3..d0 and `fst`, then raises `ack` | within 1 ms of `stb` rising |
  | 4 | `src` | on seeing `ack` high, drops `stb` | within 1 ms of `ack` rising |
  | 5 | `snk` | on seeing `stb` low, drops `ack` | within 1 ms of `stb` falling |
  | 6 | `src` | next nibble from step 1 | |

  `src` keeps d3..d0 and `fst` unchanged from 1 µs before `stb` rises until `stb` falls; it may
  change them at or after `stb` falls (even before `ack` falls). It never raises `stb` while
  `ack` is high and never drops `stb` before `ack` is high. `snk` never raises `ack` while `stb`
  is low and never drops `ack` while `stb` is high. Between words there is no gap requirement
  and no maximum: `src` may wait as long as it likes (for its host) at step 1. Two equal
  nibbles in a row change no data line: only the strobe marks a new nibble. The data lines need
  not return low between words.
- **Data:**

  | Who | Words |
  |---|---|
  | `src` host gives | one 16-bit word per word sent (TX FIFO) |
  | `src` pushes | nothing |
  | `snk` host gives | nothing |
  | `snk` pushes | each complete word (four acknowledged nibbles, the first with `fst` = 1), in order |
  | monitor pushes | the same as `snk`: a nibble counts when `ack` rises with `stb` high, taking d3..d0 and `fst` as they were when `stb` rose |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other parties must also be
  worked with: any source with setup from 1.0 µs up and responses from 50 ns to 1 ms, and any
  sink answering from 50 ns to 1 ms (for example a sink that takes 0.9 ms to raise `ack`: the
  source must simply wait).
- **Errors:** a word cut short (a nibble with `fst` = 1 arriving before the fourth) need not be
  pushed, and a nibble with `fst` = 0 outside a word is ignored. No role logs a violation
  (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
