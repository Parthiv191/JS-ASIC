# Account

## What `attempt.py` is
Written from nothing. It doesn't call or copy a library protocol. I read `onewire.py`, `cec.py`
and `j1850.py` to learn the DSL. The technique comes from J1850 VPW: receivers time each symbol
with COND + MEAS, and the sender makes a long symbol by waiting (RAW DELAY in its own role block)
before an unbounded COND, which then acts late with no OVERRUN. No code was copied.

Design: one OD line `bus` (owner shared, idle 1), 6 profiles, 77 words.
- The host POPs, then does the break: FALL 110 µs after the last reply rise, two HOLD 0 that the
  receivers sample at 46 and 97 µs with ABORT, then RISE at 150 µs.
- Each message is 16 bits. Each bit is a COND FALL (MEAS → high time) and a COND RISE (MEAS → low
  time). Receivers read a bit as 1 when low ≥ 800 cycles. A low < 5 µs or ≥ 45 µs, or a high
  > 50 µs, sets an error flag, and a flagged message isn't pushed.
- The dev pushes the request, POPs its reply word after the request (so T5-stall holds) and turns
  around 30 µs after the last rise. Host and monitor push the reply.
- Request falls are bounded at 50 µs with ABORT, so a cut request sends the dev and monitor back
  to wait for a break. Reply falls are unbounded.

## Testing (on the model only; the RTL co-sim wasn't run)
- `test_attempt.py`: every role at once, run at nominal clocks and with host, dev or monitor 2%
  slow. Every role pushed exactly what it should and logged no violations. Wire widths are exact:
  lows 400/1200/6000, highs 400/800/1200/4400.
- `test_ext.py`: my own independent senders forced onto the wire. That's 40 random runs with
  ±4% timings, ±250 ns jitter, 20–60 µs turnarounds and receiver clocks off by up to 2%. The
  monitor decoded every one. The dev, against an outside host, pushed every request and always
  turned around within 20–60 µs.
- `test_err.py`: a stray pulse is ignored, a cut request isn't pushed and isn't answered, and a
  glitched reply is dropped. In each case the receivers resync on the next break. Violations
  (LEVEL/TIMEOUT/ABORT) appear only in these faulty runs.

## What was hard / unsure / misleading
- The main constraint is that receivers can't branch on anything read from the wire outside a
  role block (R2-branch), and a role block can only branch to its own exit. So receivers can't
  loop "until a real break" in software. Rejecting non-break pulses has to go through HOLD
  samples with ABORT, which logs LEVEL/ABORT on a stray pulse. I took "no violation in a clean
  run" to mean that's acceptable, but I'm not sure the grader agrees.
- I first gave the reply's falls ABORT too. T5-abort rejected that: the host would restart at
  `abort_pc` with its own break, not with a followed COND. So the host can't abort, and a reply
  cut short leaves the host (and the monitor) counting bits until things resync.
- Weaknesses:
  - The dev answers even a request it flagged as bad. Skipping the answer would need the reply
    in a lead block, which the followers couldn't then follow.
  - A glitch inside a message can throw the bit count off by one until the next break.
  - The turnaround and the break-to-first-bit gap aren't validated.
- The sender's long-bit delay (`LONG_DELAY = 1200 − 8`) is counted by hand from isa §4.0's
  costs: issue 2, BR 2, ROLE_IF 2, BR 2. I checked it on the model's wire, which showed exact
  1200-cycle lows.
- Nothing in the docs actively misled me. isa.md is dense, and I had to guess which rules
  (T5-overrun, T5-abort) would hit the late-acting COND. The compiler settled each one.

## Time
About 15 minutes (12:04 to about 12:17 EST).
