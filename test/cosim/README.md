# Co-simulation: model vs RTL

Status: built (2026-11-10), owner: verification role. One image runs on the Python model
(`toolchain/emu`) and on the chip. On RTL, every trace-port pulse (architecture §5) is compared,
with its `(pc, now)` and fields, then the pins, and TB, r0–r7 and EVT, every cycle, then r0–r7 at
the end. The gate-level netlist has no trace port, so there the pins, ACT and r0–r7 at the end are
compared. Layer 3 of `docs/design/verification.md`.

## 1. How it works

The RTL plays one role on engine 0, or two: engines 0 and 1 together, started by one RUN write,
as LOOPBACK runs them (`replay(..., engine1=...)`). The model runs the whole protocol (every
party, and MON), and the other parties' wire is **replayed** into the RTL's `uio_in` cycle by
cycle. Up to the first mismatch the two runs see the same wire, so the replay is exact there, and
the harness stops at the first mismatch anyway.

```
image ─► model System.run (all parties) ─┬─► expected pulses (the RTL's engine)
                                         └─► stimulus: the other engines' wire, per cycle
reset ─► load over host SPI ─► ROLE, RUN ─► drive uio_in by clk count ─► pulses (RTL), pins
                                                    compare the pulses, the pins, then r0-r7
```

| Part | Where | Job |
|---|---|---|
| `expected(trace, e)` | `toolchain/emu/cosim.py` | model engine `e`'s records → pulses (§2) |
| `stimulus(trace, e)` | same | per tick, the wire of every engine except `e` (or the engines in `e`, both on the chip), with the model's glitches, mapped onto `uio_in` through `LINE.pin` |
| `compare(expected, observed)` | same | the first mismatch, with context (§3), or None |
| `pins(trace, e, ticks)`, `compare_pins` | same | per tick, the `(uio_oe, uio_out)` engine `e` (or the engines in `e`, together) must drive; the first tick and pins that differ (§2) |
| `act(trace, e, ticks)` | same | per tick, the ACT pin (architecture §8) |
| per-tick drives | `toolchain/emu/model/system.py` | `System.run` records each engine's drives per tick, and the drive after the run, so the wire can be rebuilt without engine `e` |
| monitor | `test/cosim/monitor.py` | every clk: records the pins and ACT, drives `uio_in`, and on RTL samples `tb.user_project.u_eng0.tr_*` (and with `both`, `u_eng1.tr_*`) into the same pulses |
| `replay(specs, e, glitches)` | `toolchain/emu/cosim.py` | runs the model and checks the rules below; returns the expected pulses and the stimulus |
| harness | `test/cosim/harness.py` | `cosim(dut, rep, role)`: reset, load, run, check the alignment, compare the pulses, the pins and ACT, then read back r0–r7 and the FIFOs. With `poll_rx=True` the host reads RXDATA throughout the run |
| tests | `test/cosim/test_cosim.py` | §4 |

The model side is plain Python, so pytest checks it without a simulator. The cocotb side imports
devOps's SPI host (`test/chip.py`) without editing it.

**Rules the harness enforces** (it raises before simulating if one is broken):
- The RTL's engine is model engine `e`, at clock `(1, 1)`, phase 0 and `engine=0`, so model tick = `now`.
  The other engines are external devices: any clock ratio or phase.
- **Both engines** (`engine1`): the chip's engine 1 is another model engine at clock `(1, 1)`,
  phase 1 and `engine=1`, as one RUN write starts it a clk behind (isa §4.0); its `now` is the
  tick less 1. Each engine's pulses, r0-r7, FIFOs and status are compared on their own; the pins
  are the two engines' drives together (`uio_oe` ORs them, `uio_out` is the NOR of their
  pull-lows, architecture §2), and ACT, ERR and IRQ OR the two. Both `run` inputs rise at
  `RUN_S0`. With `loopback` the harness sets PIN_CTRL.LOOPBACK: nothing off the chip may drive,
  `uio_in` is held at 0 to show the pads are cut off, and every pin must read as an input with
  `uio_out` still showing the pull-lows.
- **Time is counted in clk**, because the gate-level netlist has no `tr_now`. Edge `k`, counted
  from just before the RUN write, ends the cycle with tick `k − RUN_S0`. `RUN_S0 = 263` comes from
  `chip.py`'s SPI timing and the RTL's RUN path. Every RTL run checks it: the engine's `run` input
  first reads 1 at edge `RUN_S0` (the edge that ends s0), and `tr_now` equals the tick in every
  running cycle until HALT. Every run, gate level too, checks that ACT (`uo_out[7]`) first reads 1
  at edge `RUN_S0 + 2` (the cycle with `now = 2`). A failed check stops the test before anything
  is compared.
- **Stimulus.** `uio_in` during tick `w` is the stimulus at `w`: the harness writes it at the
  edge that ends tick `w − 1`. Before RUN, `uio_in` holds the tick-0 value. The RTL preloads its
  synchronizer with each line's idle level (isa §4.1) and reads the pin from s0 on.
- **Start-up:** both sides make the idle drives in `s0`, on the wire from `now = 1` (isa §2), so an
  owned idle-0 line reads the pull-up's 1 at `now = 2`. Test `idle 0 start` checks it.
- **Undriven lines read 1** on both sides (the model's `PULL`). Pins with no line read 1.
- **Glitches** only pull an OD line to 0, or touch a line the RTL isn't driving at that tick
  (checked tick by tick). The chip reads its own drive inside, so a glitch over it would reach the
  model and not the RTL.
- No PP contention in the model run.
- **Host words:** the model pushes each engine's host words at tick 0. For the RTL's engine the
  harness writes them to TXDATA before RUN (RUN keeps the TX FIFO), so at most 4, the TX depth.
  After the run it compares the TX and RX counts at 0x03 and reads RX out over RXDATA.
- **Late host words** (`Replay.late`, the RTL's engine 0 alone, no polling): more words
  the host writes during the run, each with the tick it enters the TX FIFO, where a POP or a
  src = FIFO step in that tick takes it (the model's `tx_in`). The harness starts each TXDATA
  write `TX_PUSH_LAT` (324) clk before, so the engine's `tx_push` is in the cycle before that
  tick, and RTL runs check the push cycles. A write takes `TX_WRITE_CLK` (334) clk, so the words
  are at least that far apart, and the first comes after the RUN write. Each must find room in
  the FIFO (`replay` checks): a host polling the counts would wait otherwise. With a RUN stop
  the host, which has one port, finishes a write it has started and writes no more, then RUN 0;
  each word it didn't write must have been due after the stop, and the model's TX count less
  those words is what the FIFO holds.
- **The debugger's writes** (`Replay.debug`; RTL, no polling, no RUN stop): DBG_HALT, BREAK_PC,
  DBG_STEP, DBG_EXEC and new tables or program words under a halt, each a `Debug` with its tick. The
  harness starts each SPI write so that it lands in that tick (`Script` lays a session out), and the
  model takes it in the same tick. The other parties run on during a stop, in both.
  - `CHECK` reads STATUS.host_err over the host port and clears it, so one run can refuse many
    commands and see each.
  - Taken from the RTL, not the spec, which doesn't give them (isa §4.0 and architecture §5 give the rest: where a
    stop lands, what it freezes, the 2 cycles of a resume or a step, what DBG_EXEC refuses). A case that fails on
    one of these is a question for the spec first:
    - a DBG_HALT or DBG_STEP acts from the cycle after its byte lands, a start sees BREAK_PC one
      cycle later still (`BREAK_LAT`), and DBG_EXEC's instruction acts two cycles after its last byte (`EXEC_LAT`);
    - NOW in a stop is the boundary's cycle plus 1. At a HALT it is the HALT's own start cycle;
    - an edge that the synchronizer shows only during a stop is missed by the let-go too (isa §4.7 has the detector);
    - a DBG_EXEC'd RAW GET reads the line as it is then: the synchronizer runs on during a stop;
    - an event of a DBG_EXEC instruction carries the PC the host reads and the frozen NOW;
    - BREAK_PC's low byte turns the breakpoint off until its high byte comes, 64 clk later.
  - Refused before simulating, since the spec leaves them open: a DBG_HALT clear in the two cycles
    where a break sets the bit, and an engine that stops or goes on between the bytes of a DBG_EXEC
    word or of the tables.

**Loading:** reset, then `Image.host_writes()` (the tables at 0x0400, the program at 0x1000),
ROLE at `0x2000`, the RTL engine's host words to TXDATA, RUN = 1. With both engines, engine 1's ROLE
and host words too (at `0x2100`), PIN_CTRL.LOOPBACK with `loopback`, and RUN = 3. Registers are 0
after reset, as in the model. With `reuse_program`, a program that the SRAM model still holds isn't
written again: that is about 80 % of a CAN case's simulated time, and a reset leaves the SRAM as it was.

## 2. Pulses

Each pulse is `(now, kind, pc, fields)`. Within one cycle, pulses sort by kind in the order
below, then by fields, so the order of signals inside a cycle doesn't matter.

| Kind | Fields | RTL | Model |
|---|---|---|---|
| issue | – | `tr_issue` | `starts` |
| step | op, do, value, tb | `tr_step` with `tr_op`, `tr_do`, `tr_value`, `tr_tb` | `records` (op COND 1, HOLD 2, XFER 3; `value` None = 0) |
| evt | kind code (isa §7) | each set bit of `tr_evt` | `events`, except MARK |
| mark | id | `tr_mark` with `tr_value` | `events` of kind MARK |
| br | taken | `tr_br` with `tr_taken` | `branches` |
| sample | line | `tr_sample` with `tr_line`, and `tr_sample2` with `tr_line2`, a duplex MON's data2 sample (`cosim`'s `sample2`, on by default since 12-28, so a spurious one fails any test) | `samples` |
| halt | – | the first cycle `tr_halted` reads 1. Time freezes at the halt, so its `tr_now` is the HALT's start cycle. | `halt_cycle` |
| halt (a debug stop) | – | the same: `tr_halted` rises at every stop. Its `tr_now` is the frozen NOW, its `tr_pc` the last instruction that started | `stops` |

`pc` is `tr_pc` in the pulse's cycle. Times compare modulo 2^24.

**End:** the model runs until it is quiescent. The chip runs until the model's last tick + 64.
A pulse on one side only is a mismatch, so extra RTL activity after the model goes quiet is
caught.

**Pins**, every clk from just before the RUN write to the end:
- `uio_oe` of every pin: a pin is driven iff the model engine drives the line on it (PP 0 or 1, OD
  0). Before RUN every pin is an input (architecture §2); past the model's end, its last drive
  holds.
- `uio_out` of every driven pin: the level. `uio_out` of an undriven pin never reaches the wire,
  so it isn't compared.
- This is the only check of the chip's own drives. The trace port shows when a step drives, not
  which pin or what level, and nothing on it shows HALT or an abort releasing the OD lines.
- ACT (`uo_out[7]`) every cycle: 1 from `now = 2` through the model HALT's start cycle + 1
  (architecture §8). At gate level it is the only view of when the engine halts, so a follower
  test that drives no pin and writes no register still checks something there.

**TB, r0-r7 and EVT** every cycle, on RTL: each engine's values as the host reads them, against
the model's after that many ticks (`EngineTrace.tbs`, `reg_log`, `evt_log`), from RUN's first cycle
(tick 0). TB is NOW less `tb_age_o` (architecture §4), with the 2^22 clamp as of NOW (`tb_seen`,
decisions 12-14). r0-r7 include the write still in flight (`wq_*`) and EVT its late bits
(`evt_late`): both land at the end of the cycle, and a stop lands them in its first stopped cycle.
A RUN stop in any cycle must show the model's state (decisions 12-04), and these are values the
trace port shows only at a step's end, or not at all (an untimed instruction's write), so this
checks every cycle what `test_random_stop` checks at one. Engine 1 too, in two-engine runs (its
NOW is the tick less 1, so from tick 1). During `fz.next` and `fz.end`, `rd` may read 0 or the
result (isa §4.6), and is compared at the op's end. With late host words (§1) this covers stalls
too: a POP or a src = FIFO step waiting for the host, the take and the re-base after it.

**Halted** every cycle, in runs with the debugger's writes: `tr_halted` against the ticks the model is
stopped or halted in (`EngineTrace.frozen`). The pulses carry the engine's time, which a stop freezes, so
they don't show when a resume lands. After the run the host also reads `host_err`, DBG_HALT, and each halted
engine's PC, NOW and TB.

**Status**, after the run, at gate level too: what the host reads, against `emu.cosim.status`
(isa §7), with nothing cleared during the run.
- **VIOL** has a bit per kind the model logged, except BUS.
- **FIRST_VIOL** (pc, kind) is the first fatal or timing kind, the lowest code in its cycle.
- **IRQ_ID** is the last MARK with IRQ's id.
- **The ERR pin** (`uo_out[2]`, any VIOL bit) and **the IRQ pin** (`uo_out[1]`) are checked as
  they stand at the end. When they rise isn't compared yet.

- `COSIM_GATES` must match the build: the harness stops if it is 1 and the design has a trace
  port, or 0 and it has none. The Makefile sets it in both modes, so a stale shell value can't
  turn off the trace checks.

**Registers:** the trace port has no register writes, so after the pulses agree the harness reads
r0–r7 over the host port and compares them with the model's final registers.

## 3. Failures

A failing test reports:
- the first differing pulse, expected against observed;
- the last 5 pulses that matched;
- the source line of that `pc` (`image.debug`);
- the waveform, `test/cosim/tb.fst`.

A pin mismatch reports the tick and each pin that differs (`driven 0`, `driven 1` or
`released`). It also names the instruction running in the cycle before, which made the drive.

A program the model can't run yet fails loudly (`NotImplementedError`), never silently. A known
model or RTL gap is a cocotb `expect_fail` test that must fail on exactly that gap's mismatch;
any other failure is an error `expect_fail` doesn't absorb. When the gap is fixed, the test
passes, cocotb reports that as a failure, and the mark comes off.

## 4. Tests

**The harness itself** (pytest, `toolchain/tests/test_cosim.py`). A comparator that can't fail is
worse than none:
- a planted one-cycle shift, a changed field, a dropped pulse and an extra pulse are each
  reported, at the right index;
- reordering pulses within a cycle is not reported;
- `expected()` and `stimulus()` on a small two-party model run, against values worked out by hand.

**No vacuous cases.** Every co-sim test first checks on the model that its scenario does what it
names: the event happens, the value changes, and each flag of a parametrized case changes what
is compared. Planted bugs, each caught (11-10): an RTL follower that ignores MSB, a flipped
register, a gap test failing on the wrong mismatch, the stimulus driver keyed on `running`, and an RTL
that preloads both sync flops at `s0` (hiding the start-up 1), and an RTL OD owner that stores
the bits it sent instead of the ones it read back. Pin bugs that pass the trace and register
checks (11-10):

| Planted bug | Tests that fail |
|---|---|
| HALT releases the PP lines too | 9 |
| an abort keeps the OD lines | 1 (od release) |
| timed-step drives land on the neighbouring pin | 8 |
| ACT stays 1 after HALT | 36 (every test that halts) |

An OD line driven high for its 1s also fails, in the OD readback test, through the trace.

**Co-sim** (cocotb, `test_cosim.py`), only features both sides have today:

| Test | RTL role | Covers |
|---|---|---|
| reset state | (none) | first in the module, at power-on: with reset asserted before the first clock edge, no signal has an X bit 3 cycles into the reset or 10 after it, but the SRAMs' read data (architecture §2: every flop is reset); then each engine's page and r0–r7 read their reset values, which every other test only compares with a page read after a reset |
| the shipped build | (none) | with no `CODEC` given, `make` builds project.v's defaults, which must be the build we submit (`SHIPPED`: CAPTURE, FUZZ, CODEC, CRC 1, DEBUG 7; decisions 12-26): a default flipped to 0 would only make the cases that need its block skip, and a planted `CODEC = 0` survived every mutation stage before this. Skipped when make's `CODEC` is given and at gate level |
| untimed | P0 | LI, every ALU op (results folded into one register), a BR NZ loop, MARK, RAW DELAY and GET, HALT |
| input at now 1 | P1 | `uio_in` during `now = 1` is the stimulus at tick 1 |
| idle 0 start | P0, P1 | the idle drive lands at `now = 1`: owner and follower read 1 at `now = 2`, then 0 |
| hold, cond | P0, P1 | HOLD and COND do and follow; EARLY, TIMEOUT, ABORT into `abort_pc` |
| hold follower at sample | P1 | a followed HOLD that starts exactly at its sample point is on time; one cycle later is OVERRUN |
| cond meas | P0, P1, MON | COND with MEAS, unbounded and bounded, against peers up to 2% slow: the step's trace value is the measurement MEAS writes; a TIMEOUT writes and traces 0xFFFF; an edge 70000 ticks into an unbounded window clamps to 0xFFFF (`test_cond_meas_clamp`) |
| xfer follower | P1 | unclocked XFER, every MSB/CHK/RESYNC combination, against a 2% slow sender with a glitch |
| cond do slack | P0 | a bounded COND done with nom 0 starts ISSUE cycles after its tb with no OVERRUN; with nom 1 the same start logs OVERRUN (isa §4.1) |
| cond rise stretch | P0 | COND RISE on a stretch lane's clock (isa §4.3), a glitch holding SCL low: `stretch` 9 ticks, with tb, MEAS (`e − tb`) and the window anchor at the real rise (b's frame after it is read through CHK); `timeout` and `abort` held past max (0xFFFF and `to`, read by BR TO; or abort_pc); `late` starts past its bound and times out at once (`late_abrt`: with ABORT) |
| clocked follower checks | P1 | a clocked XFER's follower (isa §4.3): CLK_PHASE from a 1-tick pulse on SCK, with and without ABORT; TIMEOUT with no clock, or with SCK held after its first edge, with and without ABORT, writing no dst and setting `to` (BR TO); an edge in the cycle max runs out wins |
| xfer stretch | P0 | the clock owner of a stretch lane, SCL held low after a release mid-byte or the last one (also with a push-pull data line, which the owner doesn't sample): the rest of the step and its tb shift, and on a push-pull data line each later launch with its edge (`shift_pp`); `sample`: SDA low before the release and let go while SCL is held, as an I2C target does, and the owner reads that bit as 1, at the real rise; held past max, TIMEOUT with no dst and `to` set, with and without ABORT |
| xfer owner late | P0 | an unclocked XFER's owner starting 30 cycles late: OVERRUN on each overdue bit, the bits (0101, an edge each) out one a cycle on the pins |
| shared step | P0, P1, MON | a SHARED HOLD 0 then 1 on an OD line: P0 and P1 each drive it, MON only follows |
| fifo src empty | P0, P1 | an owner's src = FIFO, empty (no host words): an unclocked XFER's owner waits (here forever); a clocked data owner without the clock can't, so UNDERRUN and ONES |
| bus cond bound | P1 | a bounded followed COND START with SELECT confirm 8: TIMEOUT at max + QUANT + confirm + E + 1, and a START confirmed in that last cycle completes |
| select stop mid xfer | P1 | a SELECT STOP mid-XFER, no ABORT: the gated MISO (and SCK, when gated) released and not driven again in the step; an ungated SCK keeps clocking |
| to cleared by next step | P1 | `to` set by a TIMEOUT is cleared when the next timed step starts |
| fifo src late | P0, P1 | the host writes TXDATA during the run: an unclocked XFER's owner, and a clocked one's that owns the clock too, waits for each of two words, checked every cycle, and runs the same way after each, one landing in each cycle parity; a clocked data owner without the clock underruns at its start, and a word that lands during that XFER is kept for the next. An RTL whose wait takes the word on own cycles only, or whose underrunning XFER takes a word that lands mid-transfer, fails it and passes `fifo src empty` |
| pop stall rebases once | P0 | a POP stalled until a host write mid-run: the next owned step re-bases, and a later late one doesn't (OVERRUN) |
| master runs no detector | P1 | b owns CS and makes a START and a STOP: P0 and MON detect them, the master (the RTL) logs neither in EVT (isa §4.7) |
| cond timeout reanchors | P1, P0 | a COND that times out re-anchors and drops the bits accumulated since the last anchor: a followed COND FALL nobody makes, and a stretch clock's COND RISE that starts past its bound; the next frame's CHK windows count from there, its edges (a glitch) on time |
| uart frame | tx, rx, mon | a UART frame with register src/dst, peers up to 2% slow and out of phase (model clocks only run slower) |
| glitch | rx | an out-of-window edge (EDGE, data kept), a flipped sample (data 0xA0), a glitch in the start bit (LEVEL) |
| raw evt | rx | TIMEOUT and LEVEL set their `evt` bits; RAW EVT reads `evt`, then clears the masked bits |
| od readback | tx, rx | on an OD line a glitch over a released 1 reaches `dst` in every role; the owner completes on its last readback |
| od release | rx | HALT and an abort release the OD lines and keep the PP drives, with the lines on pins 5, 2 and 6. It found the unused-slot collision that #24 fixes. |
| od letgo | rx | isa §4.3's OD let-go, the RTL driving OD data on the other party's clock: released ldelay after its last edge on a cpha 0 lane (ldelay 6, past EDGE_LAT); after a timeout with the clock idle at its launch level, held until a real launching edge; a duplex lane with both lines OD, its second line held from one XFER into the next and through a timeout; a release at completion (ldelay 0) in the cycle the RTL drives another line |
| od letgo stretched | P0 | the clock owner's OD let-go after a stretched last edge (cpha 0): released at tb + ldelay, tb the real rise |
| time clamp | tx | after a gap of about 4.2 M cycles, `tb` trails `now` by 2^22 (slow: `COSIM_SLOW=1`) |
| window at the clamp | P1 | a checked edge about 30 cycles past 2^22 after its anchor (the peer slightly slow), with the accumulated window's max exactly at the clamp: in the window, as the clamped anchor puts it; one of the two peer clocks puts the edge on each cycle parity (slow: `COSIM_SLOW=1`; compiled without the timing checks) |
| illegal | P0 | a reserved code halts as ILLEGAL |
| raw delay 0 | P0 | RAW DELAY 0 takes `U`, as RAW DELAY 1 does (isa §4.1; raw words: the compiler doesn't emit 0), seen in when ACT falls |
| mark irq | P0 | two MARKs with IRQ, then one without: IRQ_ID is the second's id and the IRQ pin is up (raw words: a description can't ask for IRQ yet) |
| role branches | P0 | `tr_br` pulses for ROLE_IF and RAW JPIN (both gaps in #13 were fixed in #14) |
| uart protocol | tx, rx, mon | the library UART (`emu/protocols/uart.py`) from the FIFOs: tx POPs its host's 4 words (the RTL's from TXDATA), rx and mon push them into RX (the RTL's read over RXDATA); peers up to 2% slow |
| uart late host | tx | the library UART's tx with one word before RUN and three written during the run, each after the last frame ends, in both cycle parities: the POP stalls for each and takes it on the next own cycle. An RTL whose stalled POP completes on any cycle fails it (TB differs at the take) and passes `uart protocol` in every role |
| uart late host stop | tx | `uart late host` stopped by the host while the POP waits for the next word, once after the first frame and once after the second (a TXDATA write in flight when the stop is due finishes first): what a stop leaves of a stall, PC, NOW, TB, r0-r7 and the FIFO counts, against the model cut there |
| crc | P0 | a GET before RESET (what reset left), then RESET, FEEDs of 1–16 bits and GETs mid-frame and after, for three configurations: CCITT, a reflected 16-bit one with an init and xorout a missing bit reverse would change, and width 5 (isa §4.4) |
| crc across runs | P0 | what only a run after a run shows (isa §4.4), at 10 alignments by k: A leaves a CCITT state with bit 15 set; the host writes width 5, then W, under A's configuration, GETs it whole (only RUN cuts); B, under CRC-8 with lsb_first, GETs it cut to 8 bits; after a SOFT_RESET, C GETs 0 ^ xorout; L loops RESET and 16-bit FEEDs and gets a SOFT_RESET mid-run, and C again sees no RESET or FEED pass outlive it; S loops FEEDs until the host stops it, then width 5 and W read its state whole. RTL mutation testing (12-24) found all of these unchecked: this test kills 13 of the 36 CRC mutants every other co-sim test missed, 17 more are equivalent (`toolchain/tests/rtl_mutation_equivalents.json`), and devOps's `test/test_crc.py` kills the last, a resume from DBG_HALT that doesn't cut |
| a30 (5 tests, 18 cases) | P1, MON | isa §4.3's boundary 0 with `max = INF` (A30, #231): a follower's edge at boundary 0 of an unclocked XFER with CHK or RESYNC. Case 18 (CHK + ABORT, the edge seen in the start cycle of a late XFER: EDGE and ABORT), its RESYNC form (the out-of-window edge doesn't re-anchor: OVERRUN at 16), case 91 (RESYNC on time: a's edge one cycle past the window, sample at 11), and two controls (the edge in window; `max` bounded). Each runs with today's model, which must match, and with the model's rule from before #216 put back, which must not; the controls run once, after checking both rules give the same model run |
| blind-trial attempt | P0, P1, MON | off unless `COSIM_TRIAL_TASK` (a pool task's directory) and `COSIM_TRIAL_IMAGE` (the graded image, JSON) are set, as `python -m emu.trial grade --rtl` sets them: the attempt in every role, both hosts writing as many whole frames as fit the FIFOs, and every role pushing what the task expects; where no whole frame fits, the RTL against the model only (`toolchain/trial/README.md`) |
| spi protocol | ctl, per, mon | the library SPI (`emu/protocols/spi.py`), a 2-byte frame in all four modes against peers 2% slow: the SELECT bus, the gated MISO, duplex XFERs from TXDATA to RXDATA; MON's MISO samples on `tr_sample2` (`sample2=True`) |
| i2c protocol | ctl, tgt, mon | the library I2C write (`emu/protocols/i2c.py`) with two data bytes, against peers up to 2% slow: COND START and STOP, the OD lane and its lets-go, the lead blocks. ack: the target and MON push the bytes. nack: the controller pushes 1, and MON's speculative data byte ends in a bus exit |
| i2c short ldelay | ctl, tgt | `ldelay` 1 and 4: the let-go counts down from the owner's edge, or `ldelay` − 3 from a detected one, down to 0 |
| wiegand protocol | reader, panel, mon | the library Wiegand at short timings (40-cycle pulses every 600 cycles), two H10301 frames against peers 2% slow. Its panel and monitor poll both lines with RAW JPIN, so the model never goes quiescent: built with `replay(settle=False)`, the run is stopped by the host (RUN 0) at tick 38000, after both frames, and compared with the model cut there, RX included |
| nec protocol | tx, rx, mon | the library NEC IR at a unit of 200 cycles (NEC's is 22500 at 40 MHz), a code and a repeat code against peers 2% slow: a leading burst of HOLD 0 steps and a bounded COND RISE, each bit and frame-or-repeat decided by a 1-bit XFER the remote drives from a register, the receivers' inverse checks in role blocks |
| rc5 protocol | tx, rx, mon | the library RC-5 IR at a half-bit of 200 cycles (RC-5's is 35556 at 40 MHz), three frames (all-ones, all-zeros, an extended command) against peers 2% slow: each bit's first half a 1-bit XFER, its mid-bit edge a COND FALL or RISE that re-anchors |
| swd protocol | host, target, mon | the library SWD at a 1 MHz SWCLK, against peers 2% slow: line reset and JTAG-to-SWD switch, then a read (the target's IDCODE) and a bad-parity request it doesn't answer, or one write; request and data parity checked, turnarounds releasing the open-drain SWDIO |
| microwire protocol | ctl, eeprom, mon | the library Microwire 93C46 at a 1 MHz SK against peers 2% slow: two READs (dummy 0, then the EEPROM's contents) and a WRITE with its busy-then-ready status check |
| dali protocol | ctl, gear, mon | the library DALI at a half bit of 100 cycles (DALI's is 16667 at 40 MHz) with queries, against peers 2% slow: three forward frames each answered by the gear's compiled-in byte on one open-drain line, Manchester halves sampled by XFERs with CHK and RESYNC re-anchoring on every edge, stop bits and the answer's start checked by level, the half-bit pairs checked in role blocks |
| i2s protocol | tx, rx, mon | the library I2S at 16 bits and an SCK half period of 13 cycles, two stereo frames against peers 2% slow: a clocked 15-bit XFER, a HOLD on WS (its change one bit before the MSB, checked by level) and a 1-bit XFER per sample; receivers sync on a WS rise then fall |
| cec protocol | initiator, follower, mon | the library HDMI-CEC at a unit of 20 cycles (CEC's 50 µs is 2000 at 40 MHz), against peers 2% slow: an acked message, then one nobody acks with a bad EOM, on one shared open-drain line; every bit timed from the initiator's fall, the follower taking over the ACK low and a SHARED XFER carrying the answer |
| j1850 protocol | tester, ECU, mon | the library SAE J1850 VPW at 4 cycles a µs (J1850's is 40 at 40 MHz), against peers 2% slow: two 1-byte frames, the CRC byte checked by the CRC unit, each answered by the ECU's in-frame response; each symbol one COND with `meas` checked against J1850's windows, long symbols padded by RAW DELAYs |
| spdif protocol | tx, rx, mon | the library S/PDIF at a half-cell of 40 cycles (48 kHz's is 6.5 at 40 MHz), two frames in a 2-frame block against peers 2% slow: biphase-mark cells, each boundary a COND whose kind a branch on the last level picks, a HOLD and a 1-bit XFER per cell, B/M/W preambles checked, each frame pushed whole with a status word |
| midi protocol | out, in, mon | the library MIDI at a bit of 200 cycles (31250 baud's is 1280 at 40 MHz) against peers 2% slow, four of its seven host words written during the run: UART 8N1 bytes, the sender dropping a running status in a role block, the receivers parsing each byte in another: a clock byte between a note's data bytes pushed first, a running-status note cut short by a program change (CUT) |
| spiflash protocol | ctl, flash, mon | the library SPI NOR flash at its shortest SCK half period (15 cycles), mode 0, against peers 2% slow: RDID and a 1-byte READ the flash serves from its TX FIFO, WREN and an SE with the controller's status polls (busy once, then ready), or a PP without WREN (ignored, one poll); CS a SELECT bus, MISO gated, the controller deciding per byte in a lead block whether to clock another, and CS's rise a bus exit for the flash and mon |
| quadrature protocol | enc, ctr, mon | the library quadrature encoder at its shortest step, 12 cycles (the default is 4000, 100 µs), against peers 2% slow: four moves (3, -5, 2 and 7 steps: three forward, one back), A and B stepped through the Gray sequence by RAW SETs from the encoder's role block, the counter and monitor polling both lines with RAW JPIN (one block of code per phase), each move's position pushed after 400 cycles still; they never go quiescent, so the host stops the run after the last push |
| servo protocol | ctl, servo, mon | the library RC servo PWM at 4 cycles a µs (a servo's is 40 at 40 MHz), widths 100-200 µs and a 600 µs gap, four widths (one sent in two frames) against peers 2% slow: each pulse a COND RISE, a HOLD and a COND FALL the controller reaches after a counted loop of RAW DELAYs, measured with `meas`; the gap an unclocked XFER of zeros and a measured COND RISE; the receivers divide, round, flag and push each new width |
| em4100 protocol | tag, reader, mon | the library EM4100 RFID at a half-bit of 80 cycles (RF/64's is 10240 at 40 MHz), one ID sent twice back to back against peers 2% slow: 64-bit Manchester frames, per bit a 1-bit XFER from a register, a COND whose kind a branch on the sample picks and a HOLD; the header found by a shift register outside role blocks, row and column parities and the stop bit checked, the tag's ID rotating through its own readback |
| sirc protocol | tx, rx, mon | the library Sony SIRC IR, two 20-bit frames at a unit of 100 cycles (SIRC's is 24000 at 40 MHz) against peers 2% slow: the start burst checked by HOLDs and a COND, each bit's burst width read by a 1-bit XFER 1.5 units after its fall, then a COND for its end or the next fall, the end checked by HOLDs, two words pushed a frame; the remote's period kept by a delay loop a unit a 0 bit |
| sbus protocol | tx, rx, mon | the library Futaba S.BUS at a bit of 120 cycles (100000 baud is 400 at 40 MHz), two 25-byte frames against peers 2% slow: an inverted 8E2 line, channel 1 from the host and the other 15 compiled in, each byte a COND RISE with `meas`, HOLDs on the start and stop bits and a 9-bit XFER with CHK; the 11-bit channels packed, unpacked and parity-checked with ALU steps between bytes, header and footer checked, 12 bits of quiet followed between frames |
| sent protocol | sensor, ECU, mon | the library SAE J2716 SENT at a tick of 44 cycles (3 µs is 120 at 40 MHz), one message against peers 2% slow: every edge a COND with `meas`, the sync checked by HOLDs with ABORT and a bounded COND, each nibble scaled by the sync in ALU steps (successive approximation, no divider), the CRC-4 by ALU steps (no CRC unit), the sensor's pulses padded by RAW DELAYs picked by branches in its role block |
| random program both engines | P0 and P1 on engines 0 and 1, swapped for k mod 4 >= 2 | `COSIM_RANDOM_BOTH` (12; 1 at gate level) random programs from `emu/gen`, the lines family on even k and the bus family on odd k, each the first accepted recipe from seed 3000 + 100 k whose parties each need at most 4 host words, its lines in a drawn order on drawn pins, both parties on the chip at the nominal clock: engine 1 through random frames, branches and HALTs, the engines halting at different times |
| random program | ctl, per, mon (k mod 3) | `COSIM_RANDOM` (24) random programs from `emu/gen`, each the first accepted recipe from its seed whose RTL party needs at most 4 host words, against peers at a tolerance corner. Every random program here (bus and lead ones too) declares its lines in an order and puts them on pins both drawn from its seed, so the RTL's line indices and LINE pin map vary: an RTL that puts line i on pin i, whatever the map, passes all 24 with the identity map and fails 22 of 24 so. 60 pass; a model whose followers see edges a cycle early (EDGE_LAT − 1), which passes every oracle on the model, fails 10 of 12 |
| random bus program | ctl, tgt, mon (k mod 3) | `COSIM_RANDOM_BUS` (12) random I2C programs from `emu/gen`'s bus family (plain drives on SDA and SCL by both parties, HALTs in role blocks), each the first accepted recipe from its seed. None has a lead block or an ABORT step: lead recipes compile about one in forty, so the first accepted one never is |
| random lead program | ctl, tgt, mon (k mod 3) | `COSIM_RANDOM_LEAD` (6) bus programs with lead blocks, each the first accepted recipe from seed 50000 + 1000 k whose run takes a bus exit to `abort_pc` (the RTL's role does; for ctl, which takes none, a peer). An RTL with no bus exits fails 4 of 6 (tgt and mon), and passes every random bus program |
| random fz program | the fuzzing party (P0 or P1) | `COSIM_RANDOM_FZ` (12; 1 at gate level) random programs from `emu/gen`'s fz family, each the first accepted recipe from seed 7000 + 100 k whose fuzzing party needs at most 4 host words and that runs a fz.next, the RTL as that party with the fuzz unit on. Before RUN the host clears the unit and writes a configuration and seed slots drawn from the seed (`fz.py`: a 1K, 2K or 4K bitmap, most slots full, all 32 in a third of cases); most cases glitch a HOLD the RTL follows, so it logs events while armed. After the run the unit's findings (count and raw ring), the IRQ register's bit 2, FZ_STATUS, LFSR[31:16], staged message (once a fz.next has run), corpus (K's bits, lengths, data) and bitmap must match the model's `FuzzUnit`, and at RTL its whole LFSR and fingerprint. 48 pass; an RTL save that writes K's nonempty bit 0 fails 9 of 12 |
| both engines | ctl and the other party on engines 0 and 1, both ways round | every library protocol (UART and 8O2, SPI modes 0 and 3, I2C write and register read, PS/2, 1-Wire, WS2812, HD44780, JTAG, MDIO read and write, DMX512, LIN) with both of its parties on the chip, nothing else on the wire: each engine's RX must be what its role pushes in the protocol's own test. With engine 1 the controller, LOOPBACK is set and `uio_in` held at 0. Gate level: I2C one way, SPI mode 0 the other with LOOPBACK. The simulation twin of bring-up layer 6 (architecture §5) |
| both engines status | P0 on engine 0, P1 on engine 1 | engine 0 halts at once; engine 1 runs on, raises an IRQ with a MARK and runs an FZ op, ILLEGAL on engine 1 (isa §4.6): ACT, ERR and IRQ come from engine 1 alone, and each engine's VIOL, FIRST_VIOL and IRQ_ID are its own. Planted bugs (12-05): engine 1's drives left off the pins fail 23 of the 30 protocol runs (the other 7: engine 1 drives nothing); LOOPBACK not cutting uio_in off fails the 9 LOOPBACK runs with an OD or gated line (on push-pull lines an engine's own drive wins); ACT, ERR or IRQ taken from engine 0 alone pass every protocol run, as their engines never halt or log, and fail this case |
| random unchecked | P0, P1 or MON (k mod 3) | `COSIM_RANDOM_UNCHECKED` (20; 1 at gate level) images the compiler would refuse (`emu/gen/unchecked.py`), family k mod 5 (lines, codec, spi, crc, i2c): on even k // 5 a recipe refused on a timing or level rule and built without those checks, on odd k an accepted one with 1 to 3 words changed (a step's owner, profile or CHK/RESYNC/ABORT, a RAW SET or REL for an untimed word, two timed steps swapped), each the first from seed 140000 + 100 k whose model run replays exactly, against peers at a tolerance corner. Raw images (`emu/usb_device.py`) live outside the compiler's checks, and every other random test is inside them. A step that breaks T4-profile's static bounds is never drawn: its timing is undefined (isa §6), and a clocked XFER of half period 0 differed (12-29) |
| random stop | P0, P1 or MON | `COSIM_RANDOM_STOP` (16; 2 at gate level) random programs from `emu/gen` (the lines family, then the I2C family), each stopped by the host mid-run with RUN 0 (architecture §4's RUN row). The harness compares the RTL with the model run cut after the last cycle the engine ran (`emu.cosim.cut`): the pulses, pins and ACT up to there, every line released after, and r0–r7, the FIFOs, VIOL, FIRST_VIOL, IRQ_ID, EVT, PC, NOW and TB. The stop lands RUN_S0 or RUN_S0 + 1 ticks after the write starts, on a ph = 0 cycle. Half the stops are drawn from the run, so most land inside a timed step; the other half are aimed so that the last running cycle, or the first stopped one, changes what the host reads. On `main` before #108 an aimed stop finds a register write lost; on #108's first version a step still completed in the first stopped cycle (2 of 32). Both are fixed: on `main` (12-11) 16 of 16 pass. A stop can't land before `STOP_MIN` (270): the host's RUN 0 write starts once its RUN 1 write returns, at `RUN_RET` (tick 6, checked in every run), so aims start there; an aim at 268 failed nightly seed base 80900000 (issue #203) |
| random crc program | P0 or P1 (k mod 2) | `COSIM_RANDOM_CRC` (9; 1 at gate level) random programs from `emu/gen`'s crc family (isa §4.4: RESET, FEED of 1–16 bits and GET in the owners' prep blocks; a catalogue configuration or a random width 1–16, poly, init, xorout and bit order), each the first accepted recipe from seed 70000 + 100 k in which the RTL's party sends a value its GET read, so the RTL's CRC reaches the wire. All pass; neither random test killed any of the 36 CRC mutants `crc` left (12-24): those sit across runs, at SOFT_RESET and at reset, which `crc across runs` covers |
| random crc both | P0 and P1 on engines 0 and 1, both ways round | `COSIM_RANDOM_CRC_BOTH` (4; 1 at gate level) crc-family programs with both parties on the chip (`random_both_case`, from seed 80000 + 100 k), each party sending a GET's value, so engine 1's CRC unit runs too (`test_crc` runs engine 0 only) |
| random spi | P0, P1 or MON | `COSIM_RANDOM_SPI` (12; 1 at gate level) random programs from `emu/gen`'s spi family: a SELECT bus on CS, a duplex lane (MOSI or MISO as its data line), MISO gated or not, every clock mode; MON's data2 samples are compared too (`sample2`) |
| random spi lead | P0, P1 or MON | `COSIM_RANDOM_SPI_LEAD` (6; at gate level k = 1, P1) programs from `emu/gen`'s spi_lead family, each the first accepted recipe from seed 50000 + 1000 k whose run takes a bus exit (the RTL's role does; for P0, CS's owner, which takes none, a peer): the controller's lead block ends a transaction with its STOP, and P1 and MON exit from the XFER after the block, MISO's gate shut, to `abort_pc` (the transaction's START again, or the next one's). On k = 4 the RTL, as P1, leaves by its own block instead, following the STOP away |
| random late host | P0 or P1 (k mod 2) | `COSIM_RANDOM_LATE` (8; 1 at gate level) random programs from `emu/gen`'s lines family, each the first accepted recipe from seed 9000 + 100 k where a POP or src = FIFO step of the RTL's waits for the host: k mod 3 words before RUN, the rest (up to 8) during the run, 334 to 533 clk apart, against peers at a tolerance corner. Its first run found a model bug: a run ended a tick early when the last word landed in a cycle a waiting POP doesn't retry in, so the RTL issued past the model's end (`test_system.py` now pins it) |
| capture on | MON or P1 | `COSIM_CAPTURE` (12; 1 at gate level) random programs, lines and I2C in turn, with the capture writer on engine 0 (MEM2_MODE 1, a Δt shift of k mod 3): column 2's records and CAP_LOST must be `emu/capture.py`'s for the model run. The first record's Δt counts from the CAP_CTRL write, so it isn't checked, nor the TIME_EXT records that carry it. A capture prescaler that starts one count off (planted) fails 4 of 12 |
| back to back | P1 for I2C, else P0 and P1 in turn | `COSIM_B2B` (4) triples of random programs, lines and I2C in turn, with no reset between: the model starts each run from the r0–r7, `evt`, TX words and IRQ_ID the last left, and the host clears VIOL and IRQ between runs (`cosim(fresh=False)`). `test_back_to_back_flags`: a timed-out COND and a CS glitch no step follows leave TIMEOUT, START and STOP in `evt`; the next run reads them and its followed START completes at once on the kept flag; `evt` cleared while stopped (planted) fails it |
| soft reset | P1 | SOFT_RESET after a run that leaves r0–r7, `evt`, IRQ_ID and the IRQ, VIOL and FIRST_VIOL, 2 TX words and a driven pin, then mid-run at 4 alignments with RX full: from the write on, no pin is driven beyond what was, then all are released; the page reads as after a chip reset; r0–r7, RUN, IRQ and the ERR and IRQ pins read 0; the next run matches the model from a fresh engine |
| invariants | (all) | last in the module: none of `tb.v`'s always-on invariants (test/test_inv.py's rules) fired in any co-sim test |
| rxdata polled | P0 | 8 PUSHes 1500 clk apart while the host reads RXDATA throughout the run (`poll_rx`), its gaps varying so the pushes land all through a read: the words it reads, less the empty reads' 0s, are the model's first words in order, and the rest are still in RX (architecture §4). Before devOps's RXDATA fix (#83), a push during a read of an empty RX tore the word or popped it unseen, and the host lost 4 of the 8 |
| the debug commands (`test_cosim_debug.py`) | P0, P1 on engines 0 and 1 | architecture §5, RTL only, on a chip with all of them (project.v's DEBUG = 7). DBG_HALT at each phase, before RUN, on both engines, inside a RAW DELAY, a HOLD, an XFER, a followed COND, a clocked follower and a stalled POP. BREAK_PC moved through every instruction that starts, on each that a branch, a role block or an abort leaves out, left on a loop's, and past pc 255. A program stepped from end to end. DBG_EXEC of every instruction it runs, on a stopped and on a halted engine, and of every kind it refuses. What a stop must keep: a held open-drain line, the START/STOP detector (I2C, SELECT) and its anchors, the timeout flag, the window since the anchor, the CRC state (with the width changed, or changed and put back, under the halt) and a CODEC lane's level and run (with `stuff_n` changed) |
| the library's CAN (`test_cosim_can.py`, not in `make`'s list) | tx, rx, mon | RTL only, on a build with the CODEC lanes. `toolchain/tests/can_bus.py` runs every node's bits on a bus of transceivers, on the model; what one node sees on R is then replayed into the RTL. Good frames, a missing ACK, arbitration lost and won, frames queued on a busy bus, another node's error flag, RUN in mid-frame, a glitch, a clock 0.5 % off, and a CRC, a stuff and a form error with and without error flags |
| the USB mouse (`emu/usb_device.py`; `test_cosim_usb_device.py`, not in `make`'s list) | P1 | RTL only, on a build with the CODEC lanes. `toolchain/tests/usb_host.py`'s host holds a session with the model; its side of the wire is then replayed into the RTL. Three sessions: every request the firmware answers without a STALL, with reports; corrupted packets and lost ACKs from a host 500 ppm fast with jitter; a suspend and a resume |
| random debug | P0, P1 or MON; both engines on k mod 3 = 2 | `COSIM_RANDOM_DEBUG` (24) random programs from `emu/gen` (lines, i2c, spi, crc) from seed 120000 + 100 k, each under a random session of up to 9 writes drawn one at a time, by whether the model's engine is stopped when the write lands |

Every test compares the pins, ACT and the status, at gate level too. The library protocol cases from PS/2 on run one role each at gate level (`gl_one`): RTL co-sim runs every role, and gate level looks for synthesis mismatches and X, which keeps `cosim_gl` inside its time. There, illegal and role branches check
only ACT: an ILLEGAL halts 2 cycles before the HALT behind it would.

**Later**, each its own PR:
1. Random programs with aborts other than bus exits, duplex and more host words than TX holds (emu/gen's next slice).
2. When ERR and IRQ rise, cycle by cycle (only their state after the run is compared).
3. Engine 1 alone (RUN = 2), so ACT's rise comes from engine 1: at gate level the only view of when engine 1 starts.
4. Late host words with polling, and for engine 1.
5. The debug commands at gate level, with a RUN stop or SOFT_RESET, and with the fuzz unit or the capture
   writer on; REG_DATA written during a stop.

## 5. Running

```sh
cd test/cosim && make
COSIM_SLOW=1 COCOTB_TEST_FILTER=test_time_clamp make WAVES=0   # the clamp test, without a waveform
COSIM_SEED_BASE=100000 COCOTB_TEST_FILTER=test_random make WAVES=0   # new random programs: the base is added to every first seed
COSIM_B2B=16 COCOTB_TEST_FILTER=test_back_to_back make WAVES=0       # more back-to-back triples (default 4)
make GATES=yes PDK_ROOT=<pdk> GL_NETLIST=<netlist.v>            # gate level (default: ../gate_level_netlist.v)
make COCOTB_TEST_MODULES=test_cosim_codec WAVES=0                  # the CODEC lanes (isa §4.10), on the shipped build
make COCOTB_TEST_MODULES=test_cosim_can,test_inv WAVES=0           # the library's CAN in every role, then tb.v's invariants
make COCOTB_TEST_MODULES=test_cosim_usb_device,test_inv WAVES=0    # the USB mouse's sessions, then tb.v's invariants
cd toolchain && python -m emu.mutate_rtl src/engine.v --sample 300 --stages directed,protocols --json out.json   # RTL mutants
```

- `emu/mutate_rtl.py` plants one bug at a time in a file under `src/` and runs these tests on it
  in stages (directed, protocols, library, fz, both: the whole module between them; a toolchain
  test keeps every co-sim test in exactly one), stopping at the first that fails. A new test
  belongs in the stage its name matches; `test_the_cosim_stages_split_the_cosim_module` says which.
  `test_cosim_codec.py`'s tests are the `codec` stage;
  `test_cosim_debug.py`'s are the `debug` stage. `test_cosim_can.py` and
  `test_cosim_usb_device.py` are in no stage.

- `make` builds the chip we ship: `CODEC` and `DEBUG` as `project.v` sets them (1 and 7 since #232),
  and `test_the_shipped_build` checks those defaults are the shipped ones. `CODEC=0` or `1` overrides
  the lanes through `../codec.v` (as `test/Makefile`), in `sim_build/rtl-codec<CODEC>`, and sets
  `COSIM_CODEC`; the harness checks the chip's `CODEC` matches. `test_cosim_codec.py` runs only with
  the lanes, but `test_without_the_codec`, which needs `CODEC=0` (CI's `cosim_codec` job runs both);
  `test_cosim.py` runs on either build. At gate level the netlist has project.v's values; the CODEC
  co-sim skips there, and the netlist's CODEC evidence is devOps's `test/test_accept_codec.py`.

- The Makefile builds devOps's `PROJECT_SOURCES`, read from `../Makefile` so co-sim builds what
  the RTL tests build, plus the SRAM models in `../sram/` and `../tb.v`, with `TOPLEVEL = tb`.
- `GATES=yes` builds the netlist with the IHP cell models, as `test/Makefile` does, and sets
  `COSIM_GATES=1` for the harness. The netlist is `tt_submission/<top>.v` from a gds run.
- **Icarus 12 leaves every IHP flop at X.** The cell models clock on the delayed nets of
  `$setuphold`, which Icarus 12 doesn't drive (even with `-gspecify`). CI uses TT's Icarus 13.
  To run gate level on Icarus 12, point `PDK_ROOT` at a copy whose `sg13cmos5l_stdcell.v` has its
  `wire delayed_…;` lines removed and `delayed_` deleted everywhere else.
- Check the result with `python ../check_results.py results.xml` (`make` exits 0 even when tests
  fail, and cocotb's own checker passes a run where no test ran). devOps wires both runs into CI: RTL next to `test/`, and gate level after
  `gl_test` copies the netlist.
