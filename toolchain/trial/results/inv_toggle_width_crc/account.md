# Account: inv_toggle_width_crc

## What `attempt.py` is

Written from scratch. It doesn't call or copy a library protocol. I read `protocols/j1850.py`
(J1850 VPW is also a code where the length of each run is the bit) and took two ideas from it:
- each edge is a COND that the sender does and the receivers follow with MEAS, so receivers
  measure every run to the cycle instead of sampling it;
- the sender makes a long run by waiting in its own role block (RAW DELAY) before a COND of
  nominal 1T, with max = INF.

The rest is mine:
- the sync check: two HOLD samples with ABORT, at 4.75 µs and 10.25 µs, plus a bounded rise by
  14 µs with ABORT. A misaligned receiver resyncs through these: no data run is low at both
  samples, so a wrongly taken sync aborts;
- the per-run classification and validity flag;
- the CRC check with the CRC unit, and a push only in an rx/mon role block;
- calibrating the delays on the model.

## Testing (my own scripts in `scratch/`; I had no grader task or oracle)

- Compiles with no warnings, at `tolerance_ppm` 50000 (3 % sender + 2 % clocks). It fails at
  60000.
- **Every role at once**, at nominal clocks and with the sender, receiver or monitor 2 % slow:
  rx and mon push every word, tx pushes nothing, no violations, no words left.
- **My own decoder on the chip's wire:** runs are exactly 160/320 cycles, the sync 480, gaps
  ≥ 960. The card's CRC check values hold.
- **Foreign senders replayed into rx and mon:**
  - T at ±3 %, random ±100 ns edge jitter, and systematic worst-case ±100 ns skew;
  - gaps of 23.3 µs (6T at −3 %) and longer;
  - receiver clock 2 % slow on top of a ±3 % sender;
  - bad-CRC frames mixed in.

  Every good frame is pushed, every bad-CRC frame is dropped, and there are no violations.

## What was hard, and what I'm unsure of

- **Timeouts on data runs.** Every edge is a COND that tx does and the others follow, and a
  long run means tx acts 1T after its COND's nominal. On a bounded profile that logs OVERRUN in
  tx. A lead block doesn't help either: R3-lead requires its successor to have max INF. So the
  data CONDs are unbounded, and a receiver can't time out mid-frame. Effects:
  - after a frame **cut short**, the receivers also lose the *next* frame: they take its sync as
    the missing data runs, then abort at fake syncs until the frame after;
  - glitches, 3T data runs, short or long syncs and bad CRCs all recover by the next frame (tested).
- **"Wait for 16 µs high after a bad run" isn't implemented literally.** After an abort the
  receiver takes the next fall, but only accepts it as a frame if the line is low at both HOLD
  samples (10.25 µs or longer) and rises by 14 µs. No data run passes that. A real sync starting
  less than 16 µs after a bad run would be accepted where the card says to drop it.
- **A glitch inside the sync isn't seen** (the HOLDs only sample), so that frame is still pushed
  if its CRC matches. The card says such a frame "need not be pushed", so I read that as allowed.
- Bad frames log violations (LEVEL/ABORT, TIMEOUT on a long sync). The card allows that, since
  they aren't clean runs. A CRC mismatch logs nothing.
- **Delays calibrated on the model.** The tx delays (310 for run 1, 292 for run 17, 298
  elsewhere) come from simulation, not derived by hand: my first estimate was 8 cycles short at
  every position. If the RTL's issue timing differed from the model, long runs would be off by a
  few cycles. That is well inside the receive windows, but I couldn't run the RTL co-sim here.

## Docs and toolchain

- Nothing misled me outright. The ISA doc is very dense. The key facts were spread across
  sections: edges during untimed instructions aren't latched (§4.1); a COND do logs OVERRUN
  only on a bounded profile (I confirmed that in `engine.py`); a followed COND waits for an
  edge *to its level*.
- `analysis.py` says "descriptions have no BR ROLE", so the ISA's BR ROLE isn't available from
  the `Description` API.
- The README names tests and a venv that aren't in this folder. `run.sh` was all I needed.

## Time

About 15 minutes of wall-clock time by the shell's clock (11:56 to about 12:10). I handed in once.
