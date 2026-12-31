# inv_od_query_bus: one-wire open-drain request/reply bus
Write `build()`, returning a `Description` that runs in every role.

An invented shared one-wire bus. The host opens each transaction with a long low **break**,
sends a 16-bit request, and releases the bus; the device then answers on the same wire with a
16-bit reply. Every bit, in either direction, is one low pulse: short for 0, long for 1.

- **Parties:** ("host", "dev"). `host` sends the request; `dev` and the monitor receive it.
  `dev` answers every complete request with a reply, which `host` and the monitor receive.
- **Lines:** one, named `bus`: **open-drain**, idle **high** (pulled up), owned by `host`. Both
  parties pull it low: `host` for the break and the request, `dev` for the reply. A party that
  is not sending leaves it released (high). The program declares no other line.
- **Bits** (both directions): the sender pulls the bus low, then releases it.

  | Low pulse | Nominal | Receiver reads it as |
  |---|---|---|
  | bit 0 | 10 µs (400 cycles) | low 5 µs to under 20 µs |
  | bit 1 | 30 µs (1200 cycles) | low 20 µs to under 45 µs |
  | break (host only) | 150 µs (6000 cycles) | low 100 µs or more |
  | (invalid) | | under 5 µs (glitch) or 45 µs to under 100 µs |

  Between two bits of one message the bus is high for 10 µs (400 cycles). Words go most
  significant bit first.
- **Transaction:**

  | Step | Who | What | Timing (nominal) |
  |---|---|---|---|
  | 1 | `host` | break: bus low | 150 µs |
  | 2 | `host` | bus high, then the first request bit's low starts | 20 µs (800 cycles) after the break ends |
  | 3 | `host` | 16 request bits, bit 15 first, 10 µs high between bits | |
  | 4 | `dev` | turnaround: the first reply bit's low starts after the request's last bit ends (the bus rises) | 30 µs (1200 cycles); legal 20 to 60 µs |
  | 5 | `dev` | 16 reply bits, bit 15 first, 10 µs high between bits | |
  | 6 | `host` | idle: bus high after the reply's last bit ends, before the next break | at least 100 µs (4000 cycles); no maximum |

  **No reply:** if no low starts within 100 µs after the request's last bit ended, `host` gives
  up on that transaction (pushes nothing for it) and may start the next break no earlier than
  200 µs after the request's last bit ended.
  Inside a message the bus is never high for more than about 11 µs (21 µs after the break); a
  high of more than 50 µs inside a message, a glitch or an invalid pulse cuts the message short.
  A message is complete when its 16th bit's low ends (no timeout needed).
- **Data:**

  | Who | Words |
  |---|---|
  | `host` host gives | one 16-bit request word per transaction (TX FIFO) |
  | `dev` host gives | one 16-bit reply word per transaction (TX FIFO), written before the request arrives; `dev` answers each complete request with its next word |
  | `dev` pushes | each complete request word, in order |
  | `host` pushes | each complete reply word, in order; nothing for a transaction with no reply |
  | monitor pushes | per transaction, the request word then the reply word (only the request when there is no reply) |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other parties must also be
  read: any sender whose break, bit lows, the 20 µs break-to-first-bit time and the 10 µs
  high between bits are within ±4 % of nominal plus ±250 ns of edge jitter, and any device
  whose turnaround is anywhere from 20 to 60 µs. A chip should use the nominal values (a chip
  `dev` turns around in 30 µs).
- **Errors:** a message cut short need not be pushed (a reply cut short counts as no reply). A
  pulse outside a transaction is ignored. No role logs a violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
