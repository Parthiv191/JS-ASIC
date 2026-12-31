# Account

## Origin of attempt.py
Written from nothing. It calls no library protocol and copies none. I read `onewire.py` (for
the shape of an open-drain description and the POP-before-an-unbounded-COND pattern) and
`j1850.py` (for its idea of measuring a pulse with `COND ... meas=` and timing a sender's
variable pulse with RAW DELAYs in a role block before an unbounded COND). The code is my own.

## Design
One loop, one low pulse per pass, run by every role:
`COND FALL` (master does it, unbounded) → master-only RAW DELAYs picked by branching on the
symbol (or the reset) → `COND RISE meas=r3` (followers get the low's length in their own
cycles) → slave/monitor role block that classifies it (≥100 µs reset; <41 µs a symbol by three
`lt` compares; 41–100 µs drops the word), shifts it in, and pushes after the 8th slot →
master-only block that waits out the high (50 µs period, 60 µs recovery, 34–64 µs after slot 8)
and POPs the next word after slot 8 → `BR loop`. The receivers keep their state in registers and
start "not in a word", so they resynchronize on every reset. Both CONDs have min 0 and max INF,
so nothing logs EARLY, TIMEOUT or OVERRUN, and the receivers take any timing.

The master's per-path instruction overhead was measured on the model and subtracted from each
RAW DELAY, so at nominal clock every low and high on the wire is nominal to the cycle (6/16/26/36,
240, 60 µs recovery, 50 µs period).

## Testing (on the model)
- `test_attempt.py`: all three roles, 10 words (including 0x1B1B, 0, 0xFFFF), nominal and each
  engine 2% slow: right words pushed, no violations, no words left; wire widths printed.
- `test_rx.py`: slave and monitor alone against forced waveforms (Glitch lows), with every low
  at the band's min, max, or random, highs/recovery/reset at their range's min, max, random, or
  "tight" (longest low, shortest high), receivers nominal, 2% slow, or the wave stretched 2%;
  plus cut-short words, 41–100 µs lows, stray slots and ninth slots. All pass except one case
  that is an artefact of my test (a 7-slot cut word followed by a stray slot with no reset between
  is a legal 8-slot word).
- Compiled with `-W error`: no CompileWarning.
- I could not run the RTL co-simulation (no RTL in this folder); the program only uses ordinary
  COND, RAW DELAY, ALU, BR, PUSH and POP.

## What was hard / unsure
- Not much was hard. The main question was whether the compiler would accept an owner reaching
  a COND long after its `nom`. I checked `analysis.py`: T5-overrun applies only to bounded
  profiles, so an unbounded COND is fine (j1850's docstring says the same).
- Unsure: whether the grader wants a word with a ninth slot pushed or not. Mine pushes at the
  8th slot (as the card's Data table says), so that word is pushed and the ninth slot is ignored.
  The card says such a word "need not be pushed", so I read this as allowed.
- Unsure what high the grader's oracle expects after slot 8: I used 50 µs − 36 µs + 20 µs = 34 µs
  whatever the last symbol (the card only asks for at least 20 µs).
- Nothing in the docs misled me. The ISA doc is dense. The key facts (MEAS semantics, edges
  not latched during untimed instructions, unbounded CONDs not overrun-checked) were all there.

## Time
About 10 minutes (11:56 to 12:05 by the shell clock), plus writing this.
