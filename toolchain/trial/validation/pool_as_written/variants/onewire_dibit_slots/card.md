# onewire_dibit_slots
Write `build()`, returning a `Description` that runs in every role.

A 1-Wire-style open-drain line, changed so that every time slot carries **two** bits, coded in
the width of its low pulse (one of four widths). A word is 16 bits in 8 slots, most significant
pair first, after a reset pulse. Nobody answers: there is no presence pulse and no read slot.

- **Parties:** ("master", "slave"). `master` sends; `slave` and the monitor receive.
- **Lines:** one, named `dq`: open-drain, owned by `master`, idle **high** (pulled up). Only
  `master` ever pulls it low. The program declares no other line.
- **Frame** (one per word; times on the wire, 1 µs = 40 cycles at 40 MHz):

  | Part | Line | Nominal | Legal (sender) |
  |---|---|---|---|
  | reset | low | 240 µs | 200-300 µs |
  | recovery | high, reset release to the first slot's falling edge | 60 µs | 50-100 µs |
  | 8 slots | each: low for the symbol's width, then high | | |
  | between slots | high, from a slot's rising edge to the next slot's falling edge | 50 µs − the slot's low time (a 50 µs slot period) | 12-60 µs |
  | after slot 8 | high until the next word's reset | | at least 20 µs |

  Slot i (i = 0..7) carries the symbol S = bits (15 − 2i, 14 − 2i) of the word, the higher bit
  first: slot 0 carries bits 15-14, slot 7 bits 1-0. Its low width codes S:

  | S (binary) | Low width, nominal | Legal (sender) | A receiver reads S when the low lasts |
  |---|---|---|---|
  | 00 | 6 µs | 4-8 µs | under 11 µs |
  | 01 | 16 µs | 14-18 µs | 11 µs to under 21 µs |
  | 10 | 26 µs | 24-28 µs | 21 µs to under 31 µs |
  | 11 | 36 µs | 34-38 µs | 31 µs to under 41 µs |

  A low of 100 µs or more is a reset. Example: word 0x1B1B (00 01 10 11 00 01 10 11) is a reset,
  then lows of 6, 16, 26, 36, 6, 16, 26, 36 µs.
- **Data:**

  | Who | Words, per frame |
  |---|---|
  | `master` host gives | the word (1 TX word, 16 bits) |
  | `slave` pushes | the word, once all 8 slots have arrived |
  | `master` pushes | nothing |
  | monitor pushes | the word |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. A receiver must read any
  sender inside the Legal columns (every slot's low anywhere in its band, every high anywhere in
  its range). A sender must stay inside them.
- **Errors:** a word cut short by a reset, a ninth slot, a slot with no reset before it, or a low
  of 41-100 µs need not be pushed. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
