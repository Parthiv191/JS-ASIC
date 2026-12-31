# Account: nec_ir_fast_repeat

## What `attempt.py` is

Written from nothing. It doesn't call or copy a library protocol. I read `protocols/nec.py` for
the API and its conventions: the tx's POP then an unbounded COND (T5-stall), and RAW DELAY loops
in a tx-only block. Its design (fixed sample points, laundering a branch through a 1-bit XFER)
didn't fit this card, so none of its code is used.

## Design

Every edge on `ir` is a COND with profile `EDGE` = (min 0, nom 6000, max INF). Being unbounded
with min 0, it can never log TIMEOUT or EARLY in a receiver.

- **tx.** A COND it does acts at `max(now, tb + 6000)`. So 150 µs marks and 0-spaces come from
  the nom alone, and every longer interval (the leader mark, either leader space, a 1-space, the
  gap) comes from RAW DELAYs in a tx-only block before the COND. An unbounded COND that starts
  late never overruns (analysis checks T5-overrun only for bounded ones; the model only calls
  `_late` for bounded ones). The tx keeps the last word and a "sent one" flag. For a word equal
  to the last one it sends leader, 450 µs space, stop mark. Otherwise it sends the full frame,
  MSB first. Before each frame it keeps the line low 2.2 ms (0.5 ms before the first frame).
  On the model's wire the timing is nominal to within a few cycles.
- **rx and monitor.** They MEAS every interval: the space before each rise and the mark before
  each fall. They decode in an rx/mon role block with ALU compares and branches; any branch is
  legal inside a role block. Thresholds are the card's receiver column (values in 16-cycle
  units so they fit the 12-bit immediate). The state machine runs idle → leader seen → data.
  It pushes at the stop mark's rise: the frame's word, or the remembered word for a repeat
  code, and only if a full frame came before.
- So the timed structure is the same rise/fall loop in every role. The only branch outside a
  role block is the unconditional one back to the top, so R2-branch's taint rules never bite.

## Testing (on the model only)

- `test_attempt.py`: all three roles together, at nominal clocks and with each one 2 % slow.
  18 words, with runs of repeats, 0x0000 and 0xFFFF. Every role pushes the right words and logs
  no violation. The tx's wire decodes, by a strict checker against the Legal column, to the
  right sequence of full frames and repeat codes.
- `test_oracle.py`: my own sender with all-minimum, all-maximum, nominal, corner and random
  legal timings, scaled ±2 % and with the receivers' clock 2 % slow, forced onto `ir` as the
  grader's `from_oracle` does. All 48 runs (12 word sequences × 4 clock/scale cases) gave the
  right words in rx and the monitor, with no violation.
- Compiles with warnings as errors. Not run: the RTL co-sim, and the real task's oracle, which
  I don't have.

## What was hard, what I was unsure of, what misled me

- The repeat code can't be told from a full frame by a sample at a fixed time after the leader
  mark's fall: a repeat stop mark may start as late as 520 µs and end as early as 500 µs. That
  ruled out the library's XFER-sample approach and led to MEAS plus decoding in a role block.
- I first assumed a COND's nom adds to a delay before it. In fact it runs alongside (the act is
  at `max(now, tb + nom)`), so my first build was 150 µs short on every long interval. The
  1-spaces came out at exactly 300 µs and read as 0s. It was easy to spot on the wire.
- Unsure: whether the real oracle wants some idle before the first leader (I give 0.5 ms), and
  whether the task's `max_ticks` fits my frame rate (I kept nominal timing, a 2.2 ms gap).
  Pushes happen at the stop mark's rise, as the card says, without checking the stop mark's
  length. The card allows that, since a bad frame "need not be pushed".
- Nothing in the docs misled me badly. isa §4.2's "COND do: at max(now, tb + nom)" is exactly
  right; I just misread it at first. The model is slow (a ~3M-tick run takes minutes), so the
  sender tests took most of the wall-clock time.
- I couldn't kill two of my own early test processes (the permission was refused), so they ran
  on in the background.

## Time

About 45 minutes (11:56 to 12:40), much of it waiting for model runs. I hand in once, now.
