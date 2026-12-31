# BiSS C position read (point-to-point, sensor data only), 500 kHz

Write `build()`, returning a `Description` that runs in every role.

BiSS C is the open encoder interface (iC-Haus) used by rotary and linear position encoders on motor
drives. The master clocks; the encoder answers on its own data line. This card fixes one setting:
point-to-point, one slave, MA at 500 kHz, no control (register) communication (CDM = 0 always), a
26-bit data channel (8-bit multi-turn, 16-bit single-turn, error and warning bits) with a 6-bit CRC,
and no line delay beyond 400 ns.

- **Parties:** ("enc", "master"). `enc` (the encoder) sends position data; `master` receives it and
  **clocks** every bit. The monitor receives.
- **Lines:** two. The program declares no other line.

  | Line | Drive | Owner | Idle |
  |---|---|---|---|
  | `ma` (clock) | push-pull | `master` | high |
  | `slo` (data) | push-pull | `enc` | high |

- **Clock (MA):** while a frame is clocked, each low phase and each high phase of `ma` lasts
  1000 ns (40 cycles at 40 MHz); every phase must be within 800-1250 ns. A frame starts with the first
  falling edge of `ma` after idle and ends with `ma` held high (the high level during the timeout means
  CDM = 0). Rising edges of a frame are numbered r1, r2, ...; falling edges f1, f2, ... (f1 starts the
  frame, f_k comes just before r_k).
- **Encoder (SLO):** the encoder changes `slo` only 0-400 ns after a rising edge of `ma` (recommended
  under 200 ns, 8 cycles), and holds it until the next rising edge. The master and the monitor sample
  `slo` at each falling edge of `ma`: f_k reads the bit set at r_(k-1).
- **Frame, bit by bit** (b = number of busy bits; the encoder role in this task always uses b = 0,
  other encoders use 0-8):

  | Rising edge | `slo` after it | Meaning |
  |---|---|---|
  | r1 | stays 1 | LAT: the encoder latches the position |
  | r2 | 0 | ACK |
  | r3 .. r(2+b) | 0 | busy (processing), only if b > 0 |
  | r(3+b) | 1 | STR, start bit |
  | r(4+b) | 0 | CDS, control data bit, always 0 here |
  | r(5+b) .. r(30+b) | data | 26 data bits, MSB first: MT7..MT0, ST15..ST0, nE, nW |
  | r(31+b) .. r(36+b) | CRC | C5..C0, the CRC **inverted**, MSB first |
  | r(37+b) | 0 | STP, stop bit; this is the last rising edge, `ma` then stays high |
  | 12.5-40 us after r(37+b) | 1 | timeout over: `slo` back to idle high (encoder role: 20 us = 800 cycles, +-10 %) |

  So a frame has 37 + b falling and 37 + b rising edges; f(37+b) samples C0.
- **CRC:** CRC-6, polynomial x^6 + x + 1 (BiSS "0x43"), start value 0, over the 26 data bits in wire
  order (MT7 first, nW last; ACK, STR and CDS are not included), shifted in MSB first:
  `fb = bit ^ (crc >> 5); crc = (crc << 1) & 0x3F; if fb: crc ^= 0x03`. The encoder sends
  `crc ^ 0x3F`. (The same CRC in a 16-bit register: polynomial 0x0C00, start 0, MSB first; the CRC is
  the register's top 6 bits.) Example: host words (0x0112, 0x00D3) (MT 0x01, ST 0x1234, nE 1,
  nW 1) give CRC 0x31, sent as 0x0E = 001110.
- **Master, step by step:** for each read: clock f1, r1, f2, r2; from f3 on, keep clocking and sample
  at each falling edge. f3 must read 0 (ACK). Keep clocking until a 1 is read (STR; at most 8 more 0s
  come first). Read CDS, then 26 data bits, then 6 CRC bits. After the falling edge that reads C0,
  give one more rising edge (STP) and hold `ma` high. Before the next read, wait until `slo` has gone
  high (the timeout), and start the next read no sooner than 250 us (10 000 cycles) after this read's
  f1. Start the first read at least 10 us after start-up. If f3 does not read 0, or no 1 has been
  read by f12, abandon the read: give the rising edge that follows, hold `ma` high, push nothing, and
  wait at least 40 us and until `slo` is high before the next read.
- **Data:**
  - `enc` host: two TX words per read, already in the FIFO when the read starts:
    the 26 data bits in wire order, MSB first: word 0 = the first 16 (MT7..MT0, ST15..ST8, so
    MT << 8 | ST >> 8), word 1 = the last 10 in its bits 9..0 (ST7..ST0, nE, nW, so
    (ST & 0xFF) << 2 | nE << 1 | nW; bits 15..10 are 0).
    The encoder sends them as above and pushes nothing.
  - `master` host: one TX word per read (value 0x0000; any value means "do one read"). The master
    starts a read only after it has that word. It pushes word 0 then word 1, rebuilt from the bits, if
    ACK, STR and CDS = 0 were seen and the CRC matches; otherwise it pushes nothing for that read.
  - Monitor: pushes the same two words per read as the master, under the same conditions.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other encoders answer 0-400 ns after
  a rising edge, insert 0-8 busy bits before STR and end the timeout 12.5-40 us after STP; other masters
  use MA phases of 800-1250 ns. All must be read.
- **Errors:** a read with a CRC mismatch, no ACK at f3, or no STR within 8 busy bits is dropped without
  a push and without any error word. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
