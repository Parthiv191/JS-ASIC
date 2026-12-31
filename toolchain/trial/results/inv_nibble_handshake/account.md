# Account: inv_nibble_handshake

## What `attempt.py` is

Written from scratch. It doesn't call or copy a library protocol. I read `hd44780.py` (RAW SET
per data bit, with a branch per bit) and `wiegand.py` (receivers that poll with RAW JPIN in
role blocks, with no timed steps) to see what the toolchain accepts. I used their ideas, not
their code.

Design: each role runs untimed code in its own role block and loops inside it. Nothing is a
timed step, so no role can log a timing violation.

- **src**: POP a word. For each nibble: wait for ack low (JPIN), set fst and d3..d0 with RAW SET,
  RAW DELAY 60 (≥ 62 cycles of setup in all), raise stb, wait for ack high, drop stb.
- **snk**: wait for stb high, RAW GET the five lines, raise ack, wait for stb low, drop ack.
  The source holds the data until it sees our ack, so the snk has no race.
- **mon**: this was the hard part (below). It polls: read one line, check stb, read the next,
  check stb, and so on. stb is sampled every 4 cycles, and every line's latest read is from
  within 18 cycles before stb rose. Words are built in the CRC unit used as a shift register
  (poly 1, init 0: from a reset, 16 one-bit feeds leave the state equal to the bits fed). A
  small state machine, generated in Python, handles bursts of equal nibbles. It keeps checking
  stb while it feeds the CRC, and counts any strobe it sees meanwhile as a repeat of the same
  data.

## What was hard / what I was unsure of

- **The monitor against a fast external pair.** With 50 ns responses, stb can be high for only
  4 cycles, and the source may change the data as stb falls. A COND RISE on stb followed by
  RAW GETs reads the lines too late: the 3rd to 5th reads land after the fall. No timed step
  captures 5 lines at one edge (a duplex clocked XFER takes 2), and edges during untimed
  instructions are not latched. So the monitor has to read the data before stb rises, which
  rules out waiting in a COND, and so it polls.
- **Equal nibbles.** The card says setup counts from the "last change". So if two nibbles are
  equal, a source may raise stb 50 ns after ack falls: a nibble every 8 cycles, at word
  positions 1→2→3. My first monitor lost those. The fix was the state machine above, with one
  timing rule: at most one non-check instruction between two stb checks. I wrote a static
  checker (`gapcheck.py`) to confirm the rule holds on every path inside a word. The paths that
  break it are all where the next strobe is ≥ 40 cycles away (fst changes).
- **Tightest margin.** In one case the monitor has about 1 cycle to spare: a burst, then a data
  change, with every response at 50 ns and setup at exactly 1.0 µs. The monitor must be back in
  its poll within ~26 cycles of stb falling, so it can read every line again before the next
  strobe. Random sweeps found no failure, but the margin is small.
- **Unsure:** what the hidden oracle's senders actually do. I don't know whether its "fast"
  profile uses 50 ns for both parties, or whether it skips setup for equal nibbles. My stand-in
  oracle covers both, plus slow (0.9 ms) and random profiles. `trial.check_task` showed the
  real task must have a `probe` (replay_oracle is False), presumably a reactive partner. I
  tested my src against Python sinks answering in 2 cycles up to 0.9 ms, and my snk against
  Python sources (`reactive.py`). All passed.
- **Not tested:** the `rtl` check. There is no co-sim in this folder. The program uses only
  basic ops (RAW GET/SET/JPIN, BR, ALU AND, CRC RESET/FEED/GET, PUSH/POP, NOP).
- **Known limits:** the monitor counts strobes, not ack rising with stb high. The two are the
  same in a clean run. It needs stb high and low for ≥ 4 cycles each, so 25 ns responses (out
  of spec) lose nibbles. Polling engines never go quiescent, so the grader's model runs go to
  `max_ticks`, which is slow (as with the library's Wiegand).

## What misled me

- **Labels.** A `d.label()` placed just before a role block's first step resolves to the
  block's ROLE_IF word, not to that step. So a loop back to it re-runs the ROLE_IF, 2 extra
  cycles, which broke the 4-cycle polling. I found it in the disassembly and fixed it with a
  leading `nop` in each block. Neither `desc.py` nor the ISA doc mentions this.
- Nothing in the docs was wrong as far as I could see. `isa.md` is long, but the parts I needed
  (§4.0 costs, §4.1 sampling latency, §5 R3 rules) were accurate against the model.

## Testing (all on the model)

- `test_attempt.py`: the roles check as `trial.check_roles` runs it (nominal, and sender,
  receiver or monitor slow by 2 %), plus a wire decoder of my own (setup ≥ 40, ordering rules).
- `t2.py`, `sweep.py`: recorded fast, slow and random source/sink waveforms forced onto the
  lines into the monitor alone, as `check_from_oracle` does. The last runs had 0 failures out
  of 250 random and 0 out of 400 stress runs (responses 2–6 cycles, setup 40–42).
- `faketask/`: a stand-in task and oracle, so the whole `emu.trial grade` path could run.
  compile, roles, to_oracle and from_oracle all pass; rtl was not run.

## Time

About 45 minutes (12:15 to about 13:00 by the machine clock).
