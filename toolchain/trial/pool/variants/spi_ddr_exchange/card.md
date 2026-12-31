# spi_ddr_exchange
Write `build()`, returning a `Description` that runs in every role.

SPI with chip-select framing, but **double data rate**: one bit moves on **every** clock edge,
rising and falling, in both directions. Each select carries one 16-bit word from the controller
and, at the same time, one 16-bit answer from the target.

- **Parties:** ("ctl", "tgt"). `ctl` sends and drives the clock; `tgt` receives and **answers**;
  the monitor listens to all four lines.
- **Lines:** four, all push-pull. The program declares no other line.

  | Line | Owner | Idle |
  |---|---|---|
  | `cs` | `ctl` | high |
  | `sck` | `ctl` | low |
  | `mosi` | `ctl` | low |
  | `miso` | `tgt` | low |

- **Frame** (one per `cs` low; all times on the wire, 1 µs = 40 cycles at 40 MHz):

  | Step | Rule | Nominal | Legal |
  |---|---|---|---|
  | 1 | `ctl` pulls `cs` low (time F) with `sck` low, and puts W bit 15 on `mosi` no later than F | | |
  | 2 | `tgt` puts R bit 15 on `miso` within 1 µs after F | | 0-1.0 µs |
  | 3 | first `sck` edge (rising) after F | 3.0 µs | 2.5-10 µs |
  | 4 | 16 `sck` edges in all, alternately rising and falling, edge i (i = 1..16) carrying bit 16 − i (MSB first); `sck` ends low | | |
  | 5 | time from each edge to the next | 3.0 µs | 2.5-6.0 µs |
  | 6 | at every edge, the target and the monitor take `mosi`; `ctl` and the monitor take `miso` (the level just before the edge) | | |
  | 7 | after edge i (i = 1..15), `ctl` changes `mosi` to W bit 15 − i; `mosi` must not change from 1.0 µs before any edge to 1.0 µs after it | midway between edges | |
  | 8 | after edge i (i = 1..15), `tgt` changes `miso` to R bit 15 − i, no sooner than 50 ns and no later than 1.0 µs after the edge; at no other time while `cs` is low before edge 16 | 0.3 µs | 0.05-1.0 µs |
  | 9 | `ctl` raises `cs` after edge 16 | 3.0 µs | 1.0-10 µs |
  | 10 | `tgt` returns `miso` low within 1.0 µs after `cs` rises (it may do so any time after edge 16) and keeps it low while `cs` is high | | |
  | 11 | `cs` stays high before the next frame | 10 µs | at least 5.0 µs |

  While `cs` is high, `sck` does not move and receivers ignore `mosi` (`ctl` drives it low).
  Example: W = 0xA55A puts `mosi` = 1,0,1,0, 0,1,0,1, 0,1,0,1, 1,0,1,0 at edges 1 to 16.
- **Data:** one word each way per frame.

  | Who | Words, per frame |
  |---|---|
  | `ctl` host gives | W (1 TX word) |
  | `tgt` host gives | R (1 TX word), written before the frame starts |
  | `tgt` pushes | W |
  | `ctl` pushes | R (the 16 bits it sampled on `miso`) |
  | monitor pushes | W, then R |

- **Tolerance:** the two parties' clocks may differ by 2 % in all. A target must follow any
  controller timing in the Legal column (it is clocked, so only the 2.5 µs minimum matters);
  a controller must read a target that answers anywhere from 50 ns to 1.0 µs after each edge.
- **Errors:** a frame with other than 16 edges need not be pushed. No role logs a violation
  (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
