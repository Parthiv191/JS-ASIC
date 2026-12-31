# uart_inverted_msb12_sum
Write `build()`, returning a `Description` that runs in every role.

An asynchronous serial line like a UART, but with every level inverted, 12 data bits per
character sent most significant bit (MSB) first, and characters grouped in checked packets of 4.

- **Parties:** ("tx", "rx"). `tx` sends; `rx` and the monitor receive. Nobody answers.
- **Lines:** one, named `line`: push-pull, owned by `tx`, idle **low**. The program declares no
  other line.
- **Character** (14 bit times, bit time T = 4.000 µs = 160 cycles at 40 MHz, i.e. 250 kbaud):

  | Bit time | Level |
  |---|---|
  | 0 (start) | high |
  | 1 to 12 | data bits 11, 10, ..., 0 (MSB first); a data bit 1 is sent **low**, a 0 **high** |
  | 13 (stop) | low, for at least one bit time |

  Every bit boundary is a multiple of T after the start bit's rising edge. Between characters
  the line stays low (idle) for any extra time, including none: from one character's rising
  start edge to the next one's is at least 14 T.
  Example: data 0x0A5 (0000 1010 0101) is, from the start bit on: high, then
  high high high high, low high low high, high low high low, then low (stop).
- **Packet:** 4 characters in a row: D0, D1, D2, then the check character
  C = (4096 − ((D0 + D1 + D2) mod 4096)) mod 4096, so that (D0 + D1 + D2 + C) mod 4096 = 0.
  The first character on the wire is a D0, and packets follow each other with no other framing:
  characters 4n to 4n+3 are packet n. Between packets the sender idles longer: after C's stop
  bit, the line stays low at least 8 more bit times, so from C's rising start edge to the next
  packet's rising start edge is at least 22 T (88 µs at 4.000 µs, 86.24 µs at 3.92 µs).
- **Data:**

  | Who | Words, per packet |
  |---|---|
  | `tx` host gives | D0, D1, D2 (3 TX words, each 0x000-0xFFF; bits 15-12 are 0) |
  | `tx` sends | D0, D1, D2 and C, which `tx` computes |
  | `rx` pushes | D0, D1, D2 (as received, 0x000-0xFFF), then one status word: 0x0000 if the four characters sum to 0 mod 4096, 0xFFFF if not |
  | `tx` pushes | nothing |
  | monitor pushes | the same 4 words as `rx` |

  The data words of a bad packet are still pushed; only the status word changes.
- **Tolerance:** the two parties' clocks may differ by 2 % in all: a receiver must read a sender
  whose bit time is anywhere from 3.92 to 4.08 µs, with each edge also up to ±50 ns off its grid
  position, a stop bit of any length from one bit time up, and any extra idle between
  characters. A sender's bit time must be inside 3.92-4.08 µs.
- **Errors:** a character whose stop bit is high (framing error) need not be pushed, and nothing
  after it need be right. No role logs a violation (isa §7) in a clean run. A bad checksum is not
  a violation the receiver must log; it must push 0xFFFF as the status word.
- **Chip:** CRC, CODEC and debug are on.
