# DCC baseline packets (model-railway Digital Command Control, NMRA S-9.1 / S-9.2)
Write `build()`, returning a `Description` that runs in every role.

- **Parties:** ("station", "decoder"). `station` (the command station) sends; `decoder` and the monitor receive.
- **Lines:** one, named `track`: push-pull, owned by `station`, idle low. It is the logic-level
  copy of the track signal (the booster turns it into the bipolar rail voltage). The program
  declares no other line.

- **Halves.** The signal is a run of *halves*. A half is the time from one edge of `track` to the
  next (either direction). Every bit is two halves in a row of the same kind:

  | Bit | Each half: sender sends | Receiver must read as this kind |
  |---|---|---|
  | `1` | 58 µs nominal, 55–61 µs (2200–2440 cycles); the two halves of one `1` differ by ≤ 3 µs | 52–64 µs (2080–2560 cycles) |
  | `0` | 100 µs nominal, 95–200 µs (3800–8000 cycles) | 90–200 µs (3600–8000 cycles) |

  A half of 65–89 µs is neither. A half longer than 200 µs ends the stream (below). Only
  durations matter: the level during a half carries no information. A receiver can classify a
  half by whether the next edge comes before or after ~77 µs (3080 cycles) from the last one.

- **Stream.** The first stream may start any time after the run starts; between streams `track`
  is low for at least 1 ms. A stream's first rising edge
  starts half 1, which is high; the line toggles at the end of every half. After the stream's last
  half ends (with its edge; the line is then high), the sender holds the line for at least 1 ms
  (40,000 cycles), then drives it low (idle). A new stream may start after ≥ 1 ms of idle low.
  The sender may put all its packets in one stream, back to back, or make each packet its own
  stream; a receiver must handle both.

- **Packet** (every packet in this task is exactly 3 bytes), bits in this order, each byte MSB first:

  | Field | Bits |
  |---|---|
  | preamble | at least 14 `1` bits from the sender (this task's senders send 14–20) |
  | packet start bit | `0` |
  | address byte | 8 bits = high byte of the host word |
  | data start bit | `0` |
  | instruction byte | 8 bits = low byte of the host word |
  | data start bit | `0` |
  | error detection byte | 8 bits = address XOR instruction |
  | packet end bit | `1` |

  In a stream with several packets, the next packet's preamble starts right after the end bit;
  the end bit does not count towards that preamble. Count preamble ones from the stream's first
  half, or from the half after the previous end bit. The first `0` half after the preamble is the
  first half of the packet start bit; pair halves from there.

- **Data:**
  - `station`'s host writes one 16-bit word per packet: bits 15–8 = address byte, bits 7–0 =
    instruction byte (any values 0x00–0xFF; this task does not use long addresses or 4-byte
    packets). The station computes the error byte. `station` pushes nothing.
  - `decoder` and the monitor each push one word per packet they accept: the same 16-bit word
    (address << 8 | instruction).
  - A receiver accepts a packet only if its preamble had at least **10** ones, every half was
    readable, the separators are `0` and the end bit `1`, and the error byte equals address XOR
    instruction. A packet with a wrong error byte must be dropped (nothing pushed), and reception
    continues with the next preamble. A receiver must accept a preamble of 10–13 ones even though
    a compliant sender sends ≥ 14.

- **Tolerance:** the two parties' clocks may differ by 2 % in all. A receiver must read any
  sender inside the receiver column of the table above (52–64 µs and 90–200 µs halves).
- **Errors:** a dropped packet (bad error byte, short preamble, unreadable half) need not be
  pushed or reported. The S-9.2 rule of 5 ms between packets to the same address does not apply.
  No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
