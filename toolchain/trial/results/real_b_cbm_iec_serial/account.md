# Account: IEC serial bus (byte transfer with EOI)

## What attempt.py is

**Started from nothing.** It doesn't call or copy a library protocol. No library protocol is
IEC. I read `ps2.py` and `cec.py` to learn the DSL's conventions, and `cec.py`'s docstring
pointed me to the key constraint (below), but no code came from them.

`build()` returns a description with two open-drain lines, `clk` (owner talker) and `data`
(declared `shared`, since both parties pull it). It has **no timed steps**. Each role (talker,
listener, monitor) is a single role block that loops forever and bit-bangs the protocol at the
RAW tier:
- RAW SET/REL to pull and release lines;
- RAW JPIN polling loops (4 cycles a turn) to wait for edges;
- RAW DELAY for its own timing;
- RAW GET to read each bit right after `clk` rises.

The talker POPs one word per byte. The listener and the monitor PUSH `byte | EOI<<8`. The
listener detects EOI by watching `clk` for 205 µs after `data` really reads high following its
B2, using a counted JPIN loop. If `clk` hasn't fallen by then, it pulls `data` at 240 µs for
80 µs. The monitor runs the same watch but drives nothing. It follows every event in order (M1,
M2, B1, B2, B3 or EOI, 8 bits, B5, B6, end), so it doesn't depend on the sender's timing. Every
time I chose sits well inside its window.

## Why the RAW tier (what was hard)

The hard part was the ISA's model, not IEC. Outside role blocks, every role runs the same
sequence of timed steps. A branch there may only test "clean" registers (R2-branch), and
anything popped or read off an open-drain line is tainted. IEC's sequence of steps depends on
the data:
- the EOI byte adds a listener pulse on `data` and the talker withholds its `clk` fall;
- a message end and start add the idle bus, M1 and M2.

My first design used timed COND steps for the bits and RAW code for the parts that depend on
the data. The compiler rejected it with R2-edge errors:
- a RAW edge could be taken for the edge of a step another party "already waits in". The
  compiler assumes the other parties skip the block and sit in the next timed step; it doesn't
  credit them with being busy in their own polling blocks;
- after RAW drives, the levels are unknown, so a later COND do "may make no edge".

I also looked at:
- **Lead blocks.** Without a bus they can't hold timed steps: `_check_lead` rejects any timed
  step on a path to the fall-through exit, and the other exit needs a bus COND START/STOP.
- **A bounded COND timeout plus `BR TO` for the EOI decision.** A follower's TIMEOUT is logged
  as a violation, which the card forbids, and the owner always performs its own step anyway.
- **An I2C or SE0 bus detector.** It conflicts with IEC (B2 is a data edge while `clk` is high).

Polling turned out simpler and more robust. It reacts within about 0.1–0.3 µs, and the monitor
becomes a real decoder.

## Testing (all on the model)

- `test_attempt.py`: the grader's `check_roles` with a stand-in task. It passes nominal and with
  the sender, the receiver or the monitor 2% slow.
- `stress.py`:
  - a window checker run on our own wire: every card window is met, and so is the decode;
  - a waveform generator with random timing in the card's windows, C64-style data release
    between bits, and all-low-edge or all-high-edge timings, replayed into the monitor alone.
    Every case decodes with no violation.
- `probe.py`: reactive Python counterparts, with random or extreme timing inside the windows,
  that also check our side's windows. They run against our listener and against our talker,
  with our monitor on the same wire, at nominal and at 2% slow. Everything passes, with no
  window problems.
- `grade_local.py`: `emu.trial.grade` with my generator and checker standing in for the
  held-out oracle. compile, roles, to_oracle and from_oracle all pass. `rtl` wasn't run (no
  RTL or co-sim here).

## Unsure

- **The real oracle and probe are unknown.** `check_task` refuses `replay_oracle=False`
  without a probe, so the real task must have a probe (or replays into the listener too). If
  it replays a recorded listener-side waveform into our listener, our listener's own pulls on
  `data` mix with the recording. With the fastest recorded timings that broke the decode in my
  test, since our listener answers later than the recording. I think the card's "the listener
  answers" means monitor-only replay, but I can't confirm it.
- **Run length.** The program never goes quiescent: receivers poll forever. Runs last until
  `max_ticks`, which is slow in Python but correct. A byte takes about 0.85 ms, so 2M ticks
  covers about 50 bytes.
- **RTL behaviour of a pure-RAW program.** I couldn't run the co-sim.

## Docs and toolchain that misled me or cost time

- isa §4.1's failure table makes a COND timeout without ABORT look like a usable branch (it
  sets `to`, and `BR TO` exists). The model logs it as a TIMEOUT violation, so it's unusable
  for a decision that's part of the protocol (IEC's EOI). No library protocol uses `BR TO`.
- R2-edge's model of RAW drives ("the others already wait in a later timed step") is stricter
  than what actually happens when those others are busy in their own role blocks. I only
  learned this from the compiler's output.
- The README's `python3 -m venv` instructions don't apply here (`run.sh` is the way). Reading
  background-task output from the temp folder was denied, so I reran things in the foreground.

## Time

About 45 minutes: 12:38 to 13:20 (EST), plus this write-up.
