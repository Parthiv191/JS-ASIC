# nec_ir_fast_repeat
Write `build()`, returning a `Description` that runs in every role.

NEC-style infrared pulse-distance coding on an already-demodulated line (no carrier), changed:
**active high** (idle low, a mark is high), every time about a fifth of NEC's, one 16-bit word
sent **MSB first** with no address byte and no inverted copy, and a short **repeat code** that
the sender must send whenever a word equals the word before it.

- **Parties:** ("tx", "rx"). `tx` sends; `rx` and the monitor receive. Nobody answers.
- **Lines:** one, named `ir`: push-pull, owned by `tx`, idle **low**. A mark is high, a space
  low. The program declares no other line.
- **Full frame:** leader mark, leader space, 16 data bits, stop mark, then at least 2 ms low.
  Data bit i (i = 15 first, down to 0) is a mark followed by a space whose length gives the bit.
  The space ends at the next mark's rising edge, so the stop mark ends bit 0's space.
- **Repeat code:** leader mark, repeat space, stop mark, then at least 2 ms low. It means "the
  same word again".
- **Timing** (on the wire, 1 µs = 40 cycles at 40 MHz):

  | Part | Level | Nominal | Legal (sender) | A receiver takes it as |
  |---|---|---|---|---|
  | leader mark | high | 1.80 ms | 1.65-1.95 ms | any mark of 1.0 ms or more |
  | leader space, full frame | low | 900 µs | 800-1000 µs | 650 µs to under 1.5 ms |
  | leader space, repeat code | low | 450 µs | 380-520 µs | 250 µs to under 650 µs |
  | bit mark, stop mark | high | 150 µs | 120-180 µs | 60 µs to under 400 µs |
  | space of a 0 bit | low | 150 µs | 120-180 µs | under 300 µs |
  | space of a 1 bit | low | 450 µs | 390-510 µs | 300 µs to under 1.0 ms |
  | after the stop mark | low | 2.5 ms | at least 2.0 ms | (the frame ended with the stop mark) |

  Example: 0x8001 is the leader, then marks with spaces 450, 150 (14 times), 450 µs, then the
  stop mark.
- **Repeat rule:** `tx` remembers the last word it sent. When the next host word equals it, `tx`
  sends a repeat code instead of a full frame; otherwise a full frame. The first word of a run is
  always a full frame. A receiver remembers the word of the last full frame and pushes it again
  for each repeat code.
- **Data:**

  | Who | Words, per frame |
  |---|---|
  | `tx` host gives | the word (1 TX word, 16 bits) |
  | `rx` pushes | the word: for a full frame once the stop mark's rising edge ends bit 0's space; for a repeat code once its stop mark has come, the remembered word |
  | `tx` pushes | nothing |
  | monitor pushes | the same as `rx` |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. A receiver must read any
  sender inside the Legal column, each mark and space anywhere in its range independently. A
  sender must stay inside it.
- **Errors:** a frame with a mark or space outside the receiver's column, or a repeat code with
  no full frame before it, need not be pushed. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
