# ZACwire: TSic 306 temperature sensor output

Write `build()`, returning a `Description` that runs in every role.

ZACwire is the single-wire digital output of the IST TSic temperature sensors (and other ZMD/IDT
sensor ICs). Each bit is one falling edge plus a duty cycle, so the receiver resynchronises on every
bit. This card fixes one setting: the TSic 306 format (an 11-bit reading in two packets with even
parity), 125 us bit window, and a shorter gap between readings than the real part's 100 ms.

- **Parties:** ("tsic", "mcu"). `tsic` sends readings; `mcu` and the monitor receive. Nobody answers.
- **Lines:** one, named `zac`: push-pull, owned by `tsic`, idle high. The program declares no other
  line.
- **Bit window:** T = 125 us nominal (5000 cycles at 40 MHz). Every bit starts with a falling edge at
  the start of its window and ends high; the low time encodes the bit:

  | Bit | Low time | Then high for | Cycles at T = 125 us (low / high) |
  |---|---|---|---|
  | start bit | T/2 = 62.5 us | T/2 | 2500 / 2500 |
  | logic 1 | T/4 = 31.25 us | 3T/4 | 1250 / 3750 |
  | logic 0 | 3T/4 = 93.75 us | T/4 | 3750 / 1250 |

- **Packet:** 10 windows back to back: start bit, 8 data bits **MSB first**, then an **even** parity
  bit (the 8 data bits plus the parity bit hold an even number of ones).
- **Reading (one transmission):** packet 1, then the line stays high for one stop window (T), then
  packet 2. So packet 2's start bit falls 11 T (1375 us, 55 000 cycles) after packet 1's start bit.
  Packet 1 = 0 0 0 0 0 T10 T9 T8 (5 zero padding bits, then the reading's top 3 bits); packet 2 =
  T7..T0. Between the end of one reading (the end of packet 2's parity window) and the next reading's
  first falling edge the line is high for at least 1 ms (sender role: 1.5 ms, 60 000 cycles). The first
  reading starts at least 200 us after start-up.
- **Reading a packet:** at each falling edge, wait T/2 (62.5 us) and sample: high = 1, low = 0. (The
  data sheet's method works too: measure the start bit's low time Tstrobe and sample Tstrobe after each
  later falling edge.) A falling edge after 600 us or more of high line (or the first one after
  start-up) is the start bit of a new reading's packet 1.
- **Data:**
  - `tsic` host: one TX word per reading, the 11-bit value (0x0000-0x07FF). The sender puts bits 10..8
    in packet 1 and bits 7..0 in packet 2.
  - `mcu` and the monitor: one RX word per reading, packet 1 << 8 | packet 2 (equal to the sent word),
    pushed only if both packets have correct parity. A reading with a parity error in either packet
    is dropped without a push.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other senders (a real TSic's clock
  drifts with temperature and supply) use any T from 106.25 to 143.75 us (+-15 %), the same T for a whole
  reading with each falling edge within +-5 % T of its place; low times within +-T/8 of the table; a
  stop of 0.5-2 T between the packets; at least 1 ms between readings. All must be read.
- **Errors:** a parity error (in either packet) drops that reading; no error word is pushed. No role
  logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
