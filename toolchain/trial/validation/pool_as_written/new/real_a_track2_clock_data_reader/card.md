# Access-control reader, clock-and-data output (magnetic stripe Track 2 format)

Write `build()`, returning a `Description` that runs in every role.

Door-access card readers report a card number to the door controller either as Wiegand or as
"clock-and-data", which copies a magnetic-stripe reader's TTL output: card present, strobe and data,
carrying the card number in the ABA Track 2 format (ISO/IEC 7811-2 / 7813). This card fixes one
setting: 8-digit card numbers, forward swipes only, and shorter card-present times than a real
reader's 150 ms.

- **Parties:** ("reader", "panel"). `reader` sends a card number; `panel` and the monitor receive.
  Nobody answers.
- **Lines:** three, all push-pull, owned by `reader`, idle high, **active low**. The program declares
  no other line.

  | Line | Meaning |
  |---|---|
  | `cls` | card present: low for the whole swipe |
  | `clk` | strobe: one low pulse per bit |
  | `dat` | data: **low = 1**, high = 0 |

- **Bit timing:** one bit per `clk` low pulse. The receiver reads `dat` at the **falling edge** of
  `clk` (low `dat` = 1).

  | Rule | Sender role in this task | Allowed for any sender (judged with 2 % slack) |
  |---|---|---|
  | Bit period, `clk` falling edge to falling edge | 200 us (8000 cycles at 40 MHz) | 100-600 us; next period within +-25 % of the previous one |
  | `clk` low time | 64 us (2560 cycles) | 20-50 % of the period and at least 20 us |
  | `dat` changes | only while `clk` is high, 68 us (2720 cycles) after the rising edge | never while `clk` is low, nor within 1 us before a falling edge or after a rising edge |
  | `cls` falls, to the first `clk` falling edge | 1 ms (40 000 cycles) | 0.5-5 ms |
  | Last `clk` rising edge, to `cls` rising | 1 ms | 0.5-5 ms |
  | `cls` high between swipes | at least 3 ms (start-up counts as high) | at least 2 ms |
  | `clk` and `dat` while `cls` is high | stay high | stay high |

- **Swipe, bit by bit** (one swipe = one `cls` low window):
  1. 16 zeros (other senders: 10-40), so the receiver sees clocks before data.
  2. 11 characters of 5 bits each. Each character is its 4-bit value **LSB first** (b0, b1, b2, b3),
     then an **odd** parity bit (the 5 bits hold an odd number of ones):
     - start sentinel 0xB (bits 1 1 0 1 0),
     - 8 digits, each 0-9 (e.g. 0 = 0 0 0 0 1, 5 = 1 0 1 0 1),
     - end sentinel 0xF (bits 1 1 1 1 1),
     - LRC: its 4 bits are the XOR of the 4-bit values of the start sentinel, the 8 digits and the end
       sentinel; its parity bit is odd parity over the LRC's own 4 bits.
  3. 16 zeros (other senders: 10-40).

  The first 1 bit of a swipe is the first bit of the start sentinel. A swipe is 87 bits (17.4 ms at
  200 us) plus the card-present lead and lag.
- **Data:**
  - `reader` host: two TX words per swipe holding the 8 digits as BCD, first digit sent in the top
    nibble of word 0: words 0x1234, 0x5678 send the digits 1 2 3 4 5 6 7 8 in that order. Every nibble
    is 0-9.
  - `panel` and the monitor: two RX words per swipe, the same packing (first digit in the top nibble
    of the first word), pushed only if the swipe is **valid**: the first character after the leading
    zeros is the start sentinel, all 11 characters (including both sentinels and the LRC) have odd
    parity, exactly 8 characters with values 0-9 come between the sentinels, and the LRC matches.
    Otherwise nothing is pushed for that swipe.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other senders (hand swipes, other
  readers) may use any timing in the right-hand column, with the period changing from bit to bit; they
  must be read. Follow the strobe rather than timing the bits.
- **Errors:** an invalid swipe (parity error, bad LRC, missing sentinel, wrong digit count, a non-digit)
  is dropped with no push and no error word. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
