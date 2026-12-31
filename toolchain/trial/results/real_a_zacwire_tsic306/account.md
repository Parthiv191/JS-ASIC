# Account: ZACwire / TSic 306

## Library use
`attempt.py` starts from nothing. It doesn't call or import a library protocol (there is no
ZACwire in `emu/protocols`). The structure borrows the *idea* of `ws2812.py`: a COND edge that everyone
re-anchors on, then a 1-bit XFER that the receivers sample at its middle, and the sender shaping
the pulse with RAW DELAY / RAW SET in its own role block. I copied no code from it. I also read `sent.py` for
style. The only toolchain imports are `Description`, `MON` and `INF`.

## Design
- Each of the 20 windows of a reading is `COND FALL` (owned by `tsic`) plus `XFER 1` with P = T = 5000.
  So the receivers sample T/2 after each fall (high = 1, low = 0). The sender drives the bit from
  ZERO and ends the low with RAW DELAYs plus RAW SET 1 after 1250 / 2500 / 3750 cycles. Measured on the
  model, the lows come out exact to the cycle, and fall-to-fall is exactly 5000.
- The profiles set the gaps:
  - a reading's start fall has nom 60000 (1.5 ms after the last parity window; the first one is 1.5 ms after
    start-up). It has min 0 and max INF, and a POP comes just before it (T5-stall);
  - packet 2's start fall has nom T, which gives one stop window;
  - the in-packet falls have nom 0.
- The receivers' in-reading falls are bounded (max T in a packet, 4T for packet 2's start), and they
  have ABORT and min 0. Every sender within the card's tolerance stays inside those bounds, so a clean run logs
  nothing. A receiver that loses count (started mid-reading, a missed or extra edge) times out in
  the ≥ 1 ms gap and aborts back to the unbounded reading-start fall. That gives the card's "a fall after
  ≥ 600 us high starts a reading" in effect, without a branch on a tainted MEAS.
- Parity is checked with XOR folds in the receivers' role block. A reading is pushed as
  `p1 << 8 | p2` only if both packets have even parity.

## Testing
I tested on the model only; I can't run the RTL here.
- Every role at once, at nominal clocks and with each party 2 % slow: correct pushes, no
  violations, and nothing left in TX.
- Late host words (POP stalls): correct, and no violations.
- My own sender, written from the card and forced onto `zac` as glitches into mcu + monitor (the
  way `trial.py`'s `from_oracle` does it), with the receivers nominal and 2 % slow. It covered:
  - T = 106.25, 125 and 143.75 us;
  - fall jitter 0 and ±5 % T;
  - lows at −T/8, +T/8 and random;
  - stops of 0.5 T, 2 T and random;
  - gaps of 1.0–1.3 ms;
  - injected parity errors.

  All 216 runs passed.
- Resync: receivers started mid-reading, or with a dropped fall, lose that one reading (they log
  TIMEOUT/ABORT, which is expected in an unclean run) and decode every later one.

## What was hard / unsure
- Telling the receivers' resync apart from the sender's fixed timeline was the main design question.
  Descriptions have no BR ROLE, a branch on MEAS is tainted outside role blocks, and a role block
  can't branch out to another point in the program. So I used bounded COND + ABORT instead of the
  600 us rule. I'm unsure whether the grader's oracle senders include anything that would trip a
  bounded fall in what it counts as a clean run (e.g. a stop longer than 2 T or a ~3T gap between packets).
  The bounds have plenty of headroom over the card's numbers (4T past the planned stop).
- Sampling at a fixed T/2 is tightest for a fast sender (T = 106.25 us) sending a 0 whose low is
  T/8 short: the low ends at 66.4 us against a sample at about 62.6–63.9 us. That leaves a margin of about 100 cycles
  with the receiver 2 % slow. It passed. I considered the Tstrobe method but didn't use it: the start bit's own ±T/8
  makes it worse in the worst case.
- One thing in the docs nearly misled me: isa.md is very dense, and R2-edge calls a RAW in the
  slot of an unclocked XFER an "Open" item. I relied on ws2812 doing the same thing, and on the
  compiler accepting it.
- Nothing in the toolchain misled me. A sweep of 240 model runs was too slow for one 10-minute
  background command, so I split it into smaller runs.

## Time
About 35 minutes of wall-clock time, from 12:07 to about 12:40.
