# Brief for a pool-writing session (blind trial, docs/blind-trial.md §2)

You get only this brief: no repository, no RTL, no protocol library, no earlier attempt, and no
other session's tasks.

## You are writing tasks for a blind trial

A programmable protocol chip will be asked to speak protocols nobody tuned it for. You write
**tasks**: a protocol, a card that describes it, and an **oracle** that judges a recording of the
wire. Later, a different session that has never seen your oracle writes firmware from your card
alone, and the oracle grades it. Write tasks that are fair and possible, not traps.

## What the chip can do (all you may assume)

- One program (`build()`) runs in every role: as either party (`P0`, `P1`, the card's two
  party names in order) and as a monitor that only listens. Each party's host writes 16-bit
  words to its TX FIFO (4 deep) and reads what it pushes from an RX FIFO (8 deep).
- At most **8 lines**, each push-pull or open-drain, owned by one party, with an idle level.
- A 40 MHz clock. Between any two parties, clocks may differ by up to 2 % in all.
- Speed limits (chip-spec §5, the 40 MHz sign-off clock): UART 8N1 from ~635 baud to ~2.9 Mbaud
  (back-to-back frames ~2.1 Mbaud); SPI as a controller with a clock half-period of 2+ cycles,
  as a target ~2.2-3.3 MHz; I2C at 100 kHz, or fast mode to ~385 kHz. A timed step lasts at most
  ~1.3 ms (signals longer than that need a counted loop).
- Switched on at the tag: CRC (16-bit, configurable polynomial), the CODEC lanes (NRZI and bit
  stuffing, as for USB low speed), debug commands.

### chip-spec §5, as written

The limits assume the 40 MHz sign-off clock (§7) and `tolerance_ppm = 20000`, i.e. at most 2% total clock-rate difference
between any two parties. They follow from isa §6 (hand-checked; the compiler gives the exact
answer).

| Protocol | Roles | Limits |
|---|---|---|
| UART 8N1 | tx, rx, mon | ~635 baud to ~2.9 Mbaud (bit ≥ 14 cycles, isa §6 rule T1). Back-to-back frames need bit ≥ 19 cycles (~2.1 Mbaud, isa §6 rule T5-watch). At ≤ 1% drift, ~4 Mbaud. 115200 baud is 347 cycles. |
| SPI modes 0–3 | controller, target, mon; CS framing via SELECT | Controller: H ≥ 2 by rule; the real limit is the device. Target mode 3: H ≥ 6 (3.33 MHz) with one `BR ROLE` between bytes. Target mode 0: H ≥ 7 unrolled, ≥ 9 with a branch loop (~2.2 MHz). |
| I2C | controller, target, mon; repeated START, NACK, mid-byte STOP, address match | 100 kHz (H = 200). Fast mode at H = 52 (≤ 385 kHz); with stretch tracking and a 300 ns rise time, the real rate is ~345 kHz. Data hold ~300 ns (`ldelay` 12). In Fast mode the repeated-START path allows at most ~1 instruction before `abort_pc`'s COND. **As target the chip doesn't stretch** (UNDERRUN sends 0xFF). |
| Paper-checked (Later tier) | PS/2 host/MON, JTAG controller, SWD (open-drain, ≤ ~1 MHz), 1-Wire | fit the ISA (protocol review, 11-05) |

H = a clock half-period, in engine cycles.

## Two folders

| Folder | How many | What |
|---|---|---|
| `variants` | 4 | a common protocol (UART, SPI, I2C, 1-Wire, PS/2, NEC IR, ...) changed in framing, polarity, bit order or timing, enough that no option of an existing UART/SPI/I2C driver covers it |
| `new` | 12 | protocols that are not UART, SPI, I2C or a protocol on this list: CEC, DALI, DMX512, EM4100, HD44780, I2S, J1850, JTAG, LIN, MDIO, Microwire, MIDI, NEC IR, 1-Wire, PS/2, quadrature encoders, RC5, SBUS, SENT, hobby servo PWM, Sony SIRC, S/PDIF, SPI flash, SWD, Wiegand, WS2812 (the library at the tag), the plan's list to add (DShot, RC-6, SMBus, Manchester, 24xx EEPROM commands, 1-Wire search ROM, CAN), nor HX711, USB-PD BMC, Joybus, CAN, MAX6675, DHT22 or low-speed USB (drafts of those are public before the trial ends). Real or invented |

Every task: within the speed limits above, at most 8 lines, one party sends, the other and the
monitor receive. Where the receiver must answer (an ACK, a reply), say so: the task then gives
the receiving host's words too.

## Files per task (a directory named after the task, unique across both folders)

1. `card.md`, in the form of this example:

   ```
   # <name>
   Write `build()`, returning a `Description` that runs in every role.
   - **Parties:** ("tx", "rx"). `tx` sends; `rx` and the monitor receive.
   - **Lines:** one, named `line`: push-pull, owned by `tx`, idle high. The program declares no other line.
   - **Frame:** ...every bit, its order, its timing in ns or cycles at 40 MHz...
   - **Data:** what each host gives (TX words) and what each party and the monitor push (RX words), word by word.
   - **Tolerance:** the two parties' clocks may differ by 2 % in all, and other senders within the protocol's own tolerance must be read.
   - **Errors:** what need not be pushed; no role logs a violation (isa §7) in a clean run.
   - **Chip:** CRC, CODEC and debug are on.
   ```

2. `oracle.py`, standard library only, with this interface:

   | Name | What |
   |---|---|
   | `SOURCES` | the standard, datasheet or your own invented spec it follows |
   | `PROFILES` | named sender timings (ns as ints): the fastest and slowest legal sender, and one or two realistic ones |
   | `waveform(frames, profile, clock_hz, rng_seed=None)` | `{line: [(tick, level), ...]}` starting `(0, idle)`; `rng_seed` adds jitter inside the profile's limits |
   | `decode(edges, clock_hz, **options)` (edges: the same `{line: [(tick, level), ...]}` form) | `(frames, [(tick, message), ...])`: what a compliant receiver reads, and every violation of the spec |

   With a self-test: `decode(waveform(f, p)) == (f, [])` for every profile, with and without
   jitter; each check fires on a planted violation; random wires never raise.

3. `task.py`: `TASK = Task(id, parties, sender, lines, words, oracle, profiles, frames, expect, ...)`:
   - `lines`: the oracle's line name -> the card's;
   - `words`: the sender's host words;
   - `frames(words)`: the oracle's frames for them;
   - `expect(words)`: what the receiver pushes;
   - `expect_mon`, if the monitor pushes something else;
   - for a receiver that answers or clocks: `reply` (its host's words), `expect_back` (what the sender pushes), `replay_oracle=False`, and `PROBES` (below): required there;
   - `od`: the open-drain lines (the oracle's names);
   - `frame_words`: host words per frame, (sender, reply);
   - `allowed`: violation messages to tolerate, digits removed;
   - `PROBES`, where the card asks for something a clean frame can't show (refuse a bad
     checksum, wait for a slow device, answer within a time): a list of scenarios, each a
     wire your oracle's `waveform` can make (a bad frame, a slow answer) and what each role
     must push or leave out for it. Verification turns each into the task's `probe` (you have
     no toolchain). Without one, a program that ignores the checksum grades full.
   Here is a complete `task.py` (the practice task's, a UART; `load` and `Task` come from the
   grader, which you don't have):

   ```python
   from pathlib import Path
   from emu.trial import Task, load

   oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_uart")

   TASK = Task(
       id="uart_115200",
       parties=("tx", "rx"),
       sender="tx",
       lines={"tx": "line"},
       words=[0x00, 0xFF, 0x55, 0xA4, 0x0F],
       oracle=oracle,
       profiles=["nominal_115200_8n1", "fast_limit_115200_8n1", "slow_limit_115200_8n1"],
       decode_opts=dict(profile="nominal_115200_8n1"),
       tail=20 * 347,          # ticks a receiver gets after the oracle's wire ends
   )
   ```
   `frames` and `expect` default to the words themselves; `max_ticks` (default 2,000,000 ticks
   at 40 MHz) should be a little over what the words take.
   Put first a frame of at most 4 host words a side whose pushes are 8 words or fewer in every
   role: the RTL check sees only whole frames that fit the FIFOs.

Hand in the directories and nothing else.
