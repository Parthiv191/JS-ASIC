# inv_toggle_width_crc: toggle-width line code with a CRC-16
Write `build()`, returning a `Description` that runs in every role.

An invented self-clocked one-wire code. The line changes level after every bit, and how long it
stays at a level (a **run**) is the bit: one unit T is a 0, two units are a 1. Each frame carries
one 16-bit word and its CRC-16, which the receiver must check.

- **Parties:** ("tx", "rx"). `tx` sends; `rx` and the monitor receive. Nobody answers.
- **Lines:** one, named `line`: push-pull, owned by `tx`, idle **high**. The program declares no
  other line.
- **Unit:** T = 4.0 µs (160 cycles at 40 MHz).
- **Frame:** 33 runs, back to back. A run is the time between two consecutive transitions.

  | Run | Level | Length | Meaning |
  |---|---|---|---|
  | 0 (sync) | low (the frame starts with a fall from idle) | 3T = 12 µs (480 cycles) | start of frame |
  | 1 .. 16 | alternating: run 1 high, run 2 low, ..., run 16 low | 1T (4 µs, 160 cycles) for a 0, 2T (8 µs, 320 cycles) for a 1 | data word, bit 15 first (MSB first) |
  | 17 .. 32 | continuing to alternate: run 17 high, ..., run 32 low | as above | CRC-16 of the data word, bit 15 first |

  Run k is low when k is even and high when k is odd, so run 32 is low and the frame ends with
  the line rising back to idle high at the end of run 32. Every run boundary is a transition,
  including between two equal bits.
  Example: data 0x8000 starts fall, low 12 µs, high 8 µs (bit 15 = 1), low 4 µs, high 4 µs, ...
- **CRC:** CRC-16/XMODEM over the 16 data bits in the order they are sent (MSB first):
  polynomial 0x1021 (x^16 + x^12 + x^5 + 1), initial value 0x0000, no bit reflection, no final
  XOR. Bit-serial form: for each data bit b, `fb = crc[15] ^ b; crc = (crc << 1) & 0xFFFF;
  if fb: crc ^= 0x1021`. The 16-bit result is sent MSB first. Check values: 0x1234 → 0x13C6,
  0xFFFF → 0x1D0F, 0x0001 → 0x1021, 0xA55A → 0x1934, 0x0000 → 0x0000; the ASCII bytes
  "123456789" → 0x31C3.
- **Between frames:** the line stays high for at least 6T = 24 µs (960 cycles) after a frame's
  last rise before the next frame's fall; no maximum. (Nothing is required before the first
  frame beyond the line being idle.)
- **Receiving:** classify each run by its length: under 2 µs is a glitch, 2–6 µs is 1T, 6–10 µs
  is 2T, 10–14 µs is 3T, 14 µs or more is too long. Run 0 must be 3T; runs 1–32 must be 1T or
  2T. A frame is complete at the rise that ends run 32 (no timeout needed). After any bad run,
  drop the frame and wait for the line to be high for at least 16 µs before taking the next fall
  as a new frame.
- **Data:**

  | Who | Words |
  |---|---|
  | `tx` host gives | one 16-bit data word per frame (TX FIFO); `tx` computes and sends the CRC |
  | `tx` pushes | nothing |
  | `rx` pushes | the data word of each complete frame **whose CRC matches**, in order; nothing for a frame whose CRC does not match (the CRC itself is never pushed) |
  | monitor pushes | the same as `rx` |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other senders must also be
  read: any sender whose T is within ±3 % of 4.0 µs, with each edge within ±100 ns of its ideal
  time (so each run is within ±3 % of its nominal length plus ±250 ns). A chip sender should use
  T = 4.0 µs.
- **Errors:** a frame with a CRC mismatch must **not** be pushed (this is tested). A frame with
  a bad run (glitch, wrong sync, a 3T or longer run after the sync) or cut short need not be
  pushed. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
