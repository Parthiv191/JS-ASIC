# Formal proofs (SymbiYosys)

Unbounded proofs of the chip's blocks against reference models written apart from the RTL
(verification.md §1, "Formal proofs"). Each block has a folder with its properties
(`*_formal.sv`) and a SymbiYosys file (`*.sby`). The RTL in `src/` is read unchanged, except
for `letgo_halt/`, whose properties sit in `src/engine.v` under `LG_HALT_FORMAL` (plain
`read_verilog` has no hierarchical references; nothing else defines it).

**Which build each folder proves.** *Shipped* is `project.v`'s own parameters: CODEC = 1 (the CODEC
lanes and the SE0 detector), DEBUG = 7 (BREAK_PC, DBG_STEP, DBG_EXEC), CRC = 1, and the fuzz unit on
engine 0. *Off* is the same with CODEC = 0 and DEBUG = 0, the one-line cut. A folder that builds the
engine alone sets the parameters itself, since `engine.v`'s defaults are the off ones.

| Folder | Shipped | Off | Debug commands |
|---|---|---|---|
| `fetch/` | `prove`, every reach task | `prove_off` | free: the free host sends them in any order |
| `bus/` | `prove`, `bmc_real`, every reach task | `prove_off` | free. `prove` lets a debug stop come at any time; `bmc_real` and `reach_frozen_real` make the stops with the real commands, for 16 cycles from reset |
| `letgo_halt/` | `prove_e0`, `prove_e1`, `cover`, `cover_dbg` | `prove_off_e0`, `prove_off_e1` | free: the claim is about a stopped engine |
| `uart_txn/` | `bmc_e000` … `bmc_e111`, `reach` | `bmc_off` | none stops an engine, as a halt breaks the frame that U2 and U3 follow. What a running engine must ignore is free: a stray DBG_STEP, DBG_EXEC's word, and a BREAK_PC that is disabled, or enabled past the program (address 256 up) |
| `host_fifo/` | every task | none | free, and engine 0's pushes and pops are free too, DBG_EXEC's among them |
| `host_spi/`, `fuzz_budget/` | the block has neither parameter | same | none reaches the block |

| Block | Proves | Status |
|---|---|---|
| `host_spi/` | `src/host_spi.v` against a model of the host frame (architecture §4). Each SCK rise the host makes in a frame reaches host_spi as one rise with the host's MOSI bit, so the reference reads the bytes the host sent. Each `wr` carries its byte and address (auto-increment or pair). `rd` pulses where the frame says, and in a read `addr` holds the next byte to fetch from its `rd` through the byte (project.v decodes it 4 clk after `rd`). `sent` pulses after each read byte's last bit, with its `sent_addr`. `tx_valid` and `tx_addr` name the byte shifting out. MISO, on every cycle of a frame, is 0 through CMD, ADDR and the dummy byte, then carries each read byte's bits. `frame_end` follows CS | proven (12-02) |
| `fetch/` | Engine 0's fetch (isa §4.0) on the whole chip: column 1, its port shared with the host (`mem_port` in project.v), and the prefetch register. **F1:** engine 0 reads column 1 only on its own cycles (`ph` = 0). **F2:** every instruction starts with the word column 1 holds at its pc. **F3:** no instruction is skipped or repeated: each start's pc is 0 after RUN, `abort_pc` after an abort, or else the successor the last instruction presented, and a word is fetched between any two starts. This holds for every step timing and branch outcome, and with the host reading column 1 while the engine runs | proven (12-02; 12-26 for both builds) |
| `bus/` | Engine 0's bus detector (isa §4.7) against a reference written from §4.7's table, for I2C, SELECT and SE0 in every role. **B1:** the START and STOP flags are set in exactly the cycles the reference confirms. A candidate is an edge of `bus_a`, on I2C only while `bus_b` read 1 now and a cycle ago. It is confirmed when its window holds for the next `bus_confirm` cycles (I2C: `bus_b` stays 1; SELECT: `bus_a` keeps its level; SE0: both lines stay 0). A new edge replaces it, except in its confirm cycle. The master line's owner doesn't detect; SE0, whose candidate is the first cycle with both lines 0, has none. With CODEC = 0 `bus_kind` 3 sets nothing. A debug stop freezes the detector (isa §4.0): a pending candidate keeps its count through it, and an edge during it isn't seen. HALT, ILLEGAL and RUN 0 end it. **B2:** each anchor is the confirmed candidate's cycle less EDGE_LAT, as an age that clamps at 2^22 | proven (12-26, both builds, with the detector's debug-stop fix in `src/engine.v`) |
| `host_fifo/` | The host port's FIFO paths, TXDATA and RXDATA (architecture §4), on the whole chip: `src/project.v` with `host_spi.v` and `engine.v`. **RXDATA:** RX pops only as a high byte finishes, and the word it pops is the word the host got, low byte and high byte. A read that pops nothing returned 0, and RX had no word for its low byte when that was fetched. RX keeps its order. **TXDATA:** only an accepted high-byte write pushes, and it pushes {that byte, the last low byte written}. A high-byte write while TX is full sets `host_err`. TX keeps its order | #83 fixed the RXDATA race, and #108 the snapshot that outlived its frame (below): on `main` since 12-04, PDR finds no counterexample in 50 minutes (to frame 148) and every reach task fails as it must. The unbounded proof needs helper invariants |
| `fuzz_budget/` | The fuzz unit's FZ op costs (bus-fuzzer §3, §7.2 #16), from every state the unit can be idle in: `fz.next` gives its rd by cycle 47 of its 48 and is idle by 48; `fz.end` gives its rd by 39 of its 40 and is idle by 41 (cycles counted from the op's start, as `test_fuzz.py`'s `budget_probe` counts them). A hang's save is idle by 18 from the abort, which bus-fuzzer §7.2 #17's legal-path argument rests on. The slowest paths are exact: `fz.next` rd at 32 and idle at 47 (1 cycle to spare), `fz.end` rd at 9 and idle at 24, the hang 18 | proven (12-10), BMC from any idle state |
| `letgo_halt/` | DBG_HALT and the OD let-go tracker (decisions 12-10, 12-11): engine 0 (and engine 1, without the fuzz unit) alone, every input free. **L1:** a let-go entry (`lg_rq`) never lands in a DBG_HALT-frozen cycle, so the tracker's freeze needs no case for one. Covers reach an entry and a halt with a let-go still held. | Passes (k-induction, seconds); in `check.sh` |
| `uart_txn/` | A whole UART transaction on three engines (plan D1): `engine.v` three times as P0 (the transmitter), P1 (the receiver) and MON on one pin net, each running the library UART at 20 cycles a bit as the toolchain compiles it (`gen.py` writes `image.vh`; `tests/test_formal_images.py` fails if it is stale), from its own ROM with `prog_mem`'s 1-cycle read. P0's host pushes one byte, any byte (anyconst). **U1:** MON and the receiver never drive a pin, and the transmitter drives only the line's pin. **U2:** no engine logs a violation. **U3:** each receiver holds at most one RX word, the byte sent, and by the frame's end exactly one. The UART line is on any pin (anyconst), with the line table the compiler writes for that pin (`gen.py`'s `LINE_CFG_P`), and `bmc_e<tx><rx><mon>` puts the transmitter, the receiver and MON on engine index 0 or 1, all 8 placements (index 1 runs on the other phase); `bmc_off` is `bmc_e000` with CODEC and DEBUG off. `reach` must fail: a whole frame arrives. Planted bugs: one that corrupts only byte 0x5A's RX word fails U3 with 0x5A as the counterexample, and one where every engine reads pin 7 for pin 6 fails U3 with the line on pin 6 (12-27; the fixed pins 0 and 5 the tasks had before miss it). One where a timed step's pin select (`c_pin`) takes pin 7 for pin 6 moves all three engines to pin 7, so U2 and U3 still pass: `U1_tx` fails it (devOps's review of #240). Three fail `bmc_e000` and pass `bmc_off`: a CODEC lane that stuffs with `stuff_n` = 0 (U3), BREAK_PC's enable ignored (U2), and a DBG_STEP acting on a running engine (U2) | BMC to the frame's end (260 cycles) with abc's bmc3 on the bit-blasted design: about 1 min a task alone with the pin free (12-27; 18 s with it fixed). `check.sh` runs the 10 four at a time: 13 min 50 s on CI, against 22 min 27 s one by one. Bounded to one frame on one clock: drift between the engines and longer runs are open |
| `uart_txn/` drift (`uart_drift.sby`) | The receiving half of the transaction under clock drift (plan D1). Drift is relative, so the transmitter becomes a line source on the engines' clock: one 8N1 frame of any byte at a constant rate within 1.95% of nominal (`j` of -20..20 in 1024ths), any sub-cycle phase, starting at either engine phase, as a crystal's ppm error would be; the receiver and MON are engines running the compiled library UART. **U1-U3** as above; `S_rate` checks the source itself (ten bits within 2%). With `uart_txn.sby`, which shows the transmitting engine's frame exact on its clock, this covers a transaction between chips 2% apart. `reach` must fail: a frame arrives at the slowest rate | BMC to the frame's end (300 cycles), abc bmc3: `bmc` 24 min, `bmc_e1` 17, `reach` 17 (12-22); the shipped build passes too, and `bmc_off` (12-26, on CI's runner: `bmc` 25 min alone, the others 32-40 min, run together). The nightly runs all four tasks at once; `check.sh` doesn't (too long for the formal job). Its first counterexample was the source's own bug (a signed rate read unsigned: a line 5.8% slow, where the receivers rightly logged LEVEL and aborted), which `S_rate` now catches |

**What is assumed.** For host_spi:
- **The host keeps §4's timing at its pins.**
  - It runs mode 0, and each SCK level lasts >= 4 clk.
  - CS falls >= 1 clk before the first SCK rise, rises only while SCK is low, and stays high
    >= 4 clk between frames.
  - MOSI moves only while SCK is low, >= 2 clk before the next rise.
  - Each of the chip's synchronizers adds 0 or 1 clk on its own, so host_spi may see a 3-clk SCK
    level and CS within a clk of an SCK edge.
  - The channel assertions check that every pin rise still reaches host_spi intact. Relax the CS
    lead to under a clk and they fail: the first bit is lost.
- **The memory answers an `rd` within 32 clk**, as host_spi.v's header contract says: the byte at
  the `rd`'s address holds until the next `rd`. The model gives it 33 clk, which is lenient.
- **Where §4 is silent, the reference copies the RTL:** each pulse's latency (`wr`, `rd` and
  `sent` one clk after the bit that makes them, `frame_end` two after CS), and MISO being 0 outside
  data.

**How each proof is built.**
- **The memory is symbolic.** One address `A` and byte `V` start anywhere and hold, so a property
  about the byte at `A` covers every address and value.
- **The proof is k-induction (yices, depth 12) and takes seconds.** Helper invariants tie the
  block's internal state to the reference's: counters, phases, addresses, and the byte on MISO.
  They also cover the timing that makes the bus contract hold. A byte's 8 SCK rises take at
  least 6 clk each, so the byte fetched at one byte's end has had 32 clk by the next end, where
  it is latched. The invariants are proven with the rest, and they make the proof inductive.
  They read internal signals by hierarchical reference, so the frontend is slang (`read_slang`).
- **Reach tasks** guard against a vacuous pass. A proof can pass when its assumptions rule out
  the cases it names. Each `reach_*` task asserts that one such case never happens, and must
  FAIL: PDR finds the trace at any depth. The tasks are marked `expect fail`, so sby succeeds only
  when the proofs pass and every reach trace is found.
- **Planted bugs** show the properties are tight enough. With the helper invariants left out
  (`NO_HELPERS`), so that only the black-box properties count, PDR finds a trace for each of nine
  planted host_spi bugs. The last three come from the review; earlier versions of these
  properties missed all three:
  - pair mode toggling bit 1 instead of bit 0;
  - a written byte losing its last bit;
  - `sent_addr` taking the next address;
  - the dummy byte carrying data;
  - `frame_end` on CS assert instead of deassert;
  - no `rd` after ADDR_L;
  - MISO lagging its shift by 4 clk, which a real host would sample as the previous bit;
  - a read's address advancing 1 clk after its `rd`, so the `rd` names the old byte;
  - a read's address changing between `rd`s, where project.v still decodes it.
- **One thing to watch for:** slang drops `(* anyconst *)` and doesn't parse `$anyconst`. For a
  symbolic constant, use a register with no initial value that keeps its value.
- **Another, for PDR:** PDR reads an AIG, which a script must bit-blast. Make each register with no
  initial value one with any initial value first (`formalff -ff2anyinit`, sby's own order), and run
  no optimisation pass before that. `opt_dff` folds a held register with no initial value into an
  x, which a later `setundef` frees on every cycle. A symbolic constant then stops being constant,
  and a proof can pass vacuously. A first version of the fetch proof did: a planted bug got through.

### bus
**What is assumed.**
- **The pins, the program, RUN, SOFT_RESET and every debug input are free.**
- **The tables start anywhere.** LINE and the bus's kind, lines and confirm count change on any cycle
  the engine isn't running, a debug stop with a candidate pending included. The role changes on any
  cycle: architecture §4 puts a ROLE write while the engine runs outside the contract, but
  `project.v` doesn't refuse one, so the proof covers it.
- **The time base is free.** `bus.sby` cuts four registers and nets out of `engine.v`: `started`,
  `halt_r` (a HALT or ILLEGAL), `dbg_h` (a debug stop) and `start`. The fetch and execute logic then
  drops out, and the detector must be right for any run, halt, debug stop and RUN pattern. The
  reference reads the four, and `stop_op` (the decode of a HALT or a reserved code), and derives from isa what each means for `now` and the detector. It
  assumes nothing about them, not even that `halt_r` and `dbg_h` exclude each other (formal/fetch
  proves that, H10).
- **`bmc_real` cuts nothing.** The whole engine runs any program under its real debug commands for 16
  cycles from reset, against the same reference, and asserts that `halt_r` and `dbg_h` exclude each other. The
  lanes, profiles and `abort_pc` are tied to 0, and the TX FIFO stays empty.
- **What the detector reads** is each pin through its synchronizer, and the same a cycle earlier
  (`sync_p`, which #83 preloads at RUN, so a level from before RUN makes no edge). Both keep sampling
  in a debug stop, so a level that changed during one makes no edge at the resume.

**How it is built.**
- **The proof is k-induction (yices, depth 8)** with helper invariants that tie the RTL's pending
  candidate to the reference's. It takes seconds, and covers the 2^22 clamp, which no trace from
  reset reaches.
- **Reach tasks**, each expected to fail, show that these cases happen:
  - an I2C START confirmed;
  - a SELECT STOP confirmed;
  - a confirm after a window of 2 or more cycles;
  - a confirm in the cycle a new edge comes;
  - a window that fails;
  - a candidate confirmed after a debug stop inside its window;
  - the whole engine, stopped by its real debug commands, with a candidate pending
    (`reach_frozen_real`, 16 cycles from reset);
  - an SE0 confirmed after a window of 2 or more cycles.
- **Planted bugs.** With the helper invariants left out, so that only B1 and B2 count, a bounded run from reset finds a
  trace for each of these six within 9 cycles:
  - I2C without the "`bus_b` read 1 a cycle ago" check;
  - a confirm one cycle early;
  - an anchor off by one;
  - the master line's owner detecting;
  - a new edge dropping the pending candidate in its confirm cycle;
  - SELECT not checking that `bus_a` keeps its level.

  Three more are about stops, and fail both builds:
  - a candidate's count running on through a debug stop;
  - a candidate kept through a HALT;
  - the detector running during a debug stop.

  Two more need the shipped build: `prove` fails on each from reset, and `prove_off` passes both.
  - an SE0 that lasts giving a second STOP;
  - a DBG_EXEC making the detector miss that cycle.
- **What it found** (12-26). The RTL dropped a candidate pending at a debug stop: `detects` includes
  `running`, and without it `cand_v` clears. So a START or STOP whose window held a DBG_HALT, a
  breakpoint or a step was lost. `bmc_real` fails on it within 9 cycles of reset. The reference had
  missed it by gating itself on `dut.running`, as the RTL does. Co-sim found it first.
- **My reference had one bug, now fixed.** Its age was 8 bits wide, so it wrapped at a confirm
  count of 253 + EDGE_LAT, where the RTL's is 24 bits wide.

### fetch
**What is assumed.**
- **The host's pins are free.** It writes and reads column 1, the tables, RUN and SOFT_RESET in
  any order and at any speed, and it reads column 1 while the engine runs.
- **What decides when an instruction starts and where control goes next is free.** `fetch.sby`
  cuts these out of `engine.v`:
  - the step timing (`busy`, `skip`, the POP stall);
  - the branch outcomes (`taken`, ROLE_IF's `in_role`, RAW JPIN's pin);
  - aborts, in any cycle a timed step is in flight or starts (a bus exit may come in a step's
    start cycle; nothing else aborts).

  So the fetch must be right for every timing and every target, not only those the rest of the
  engine makes.
- **Column 1 is `sram_sym.v`.** It follows one bit: bit B of the word at address A, all three
  anywhere. It holds a read's result until the next read, as the macro does. Every other bit, and
  any other read, returns anything. So the proof carries one bit of data, not 32.

**How it is built.**
- **The whole chip, with cut points.** `read_slang` flattens the design, and `cutpoint` frees the
  nets above.
- **The proof is k-induction (yices, depth 8), and takes seconds.** Helper invariants tie the
  prefetch register, the SRAM's output register and the reference's next pc together. They are
  proven with the rest. PDR alone didn't converge. Since #91 (DBG_HALT) and #100 (a fatal abort
  while armed waits `FZ_HANG_CYCLES` before its fetch, longer than the depth), four more say what
  the engine keeps apart: a pending abort has dropped the prefetch, and its pc is `abort_pc`; no
  abort is pending under a HALT or a DBG_HALT; a DBG_HALT keeps its prefetch, with no fetch in
  flight.
- **Reach tasks**, each expected to fail, show that these cases happen:
  - an instruction starts at A;
  - the first start after an abort is at A;
  - a fetch shares its cycle with a host read of column 1, and its start is at A;
  - a branch is taken;
  - the first start after RUN rises is at A.
- **Guided reach tasks** show what the debug commands do. Their traces take about 300 steps, too deep
  for a search over free pins, so the harness sends the host's frames (`GUIDED`) and makes every
  instruction take 2 cycles. The program and its branches stay free. That is one choice of what `prove`
  leaves free, so each trace is still one of `prove`'s chip:
  - `reach_exec`: stopped before the word at A, the engine runs a DBG_EXEC word that differs from it,
    then DBG_HALT clears and the refetched word at A starts;
  - `reach_refused`: the same with a word the engine refuses;
  - `reach_rerun`: after the program's own HALT and a DBG_EXEC, RUN 0 → 1 starts the word at 0;
  - `reach_rewrite`: the host changes the word at A while the engine is stopped before it, and the new
    word starts after the resume;
  - `reach_step`: halted before its first instruction, DBG_STEP runs that one and stops again;
  - `reach_break`: a breakpoint stops a running program before the word at A, and the resume starts it.

  Every task here follows engine 0. Engine 1's fetch isn't proven.
- **What F3 doesn't check.** It takes the successor from the RTL's own `next_pc`, not from isa: with
  `pc + 1` planted as `pc + 2`, `prove` still passes. The simulations check that value.
- **Planted bugs.** With the helper invariants left out (`NO_HELPERS`), so that only F1–F3 count,
  each of these four fails the property named:
  - the prefetch register loading a clk early (F2);
  - the host's column-1 read winning the SRAM port over a fetch (F2, BMC at depth 140: PDR spent
    its time on the proof);
  - a fetch on the other phase (F1);
  - RUN starting at address 1 (F3).

  Two more, in the resume, fail the property named at the start that `reach_exec`'s trace ends on:
  - a resume that keeps the prefetch and doesn't fetch again, so DBG_EXEC's word runs (F2);
  - a resume that fetches the next word instead (F3).

  Two more plants turned out harmless in this design, so they are equivalent mutants, not misses:
  - **Not dropping an aborted step's successor.** `abort_pend` blocks every start until
    `abort_pc`'s word has replaced it.
  - **Not clearing `pf_valid` at a start.** Every start fetches its successor (HALT and ILLEGAL
    halt instead), and the successor lands on the next, non-own clk.

### host_fifo
**What is assumed: almost nothing.**
- **The host's pins are free.** Frames come in any shape and at any speed (a byte can take 16 clk,
  where §4 asks for at least 64), and can be cut anywhere, CS glitches included. That covers every
  host §4 allows, and more.
- **Engine 0 pushes any word into RX at any cycle, and pops TX at any cycle when TX has a word.**
  The last part holds by construction: each term of `engine.v`'s `tx_pop` includes `tx_ne`.
- **The SRAM columns return anything.**

**How it is built.**
- **The whole chip, with cut points.** `read_slang` flattens the design. `cutpoint` makes engine 0's
  FIFO requests (`rx_push`, `rx_wval`, `tx_pop`) and its other outputs free, so the rest of the
  engine drops out and about 2,000 cells are left.
- **What the host gets is read inside host_spi.** It is the byte host_spi loads at each byte
  boundary, which formal/host_spi proves MISO then carries. The RXDATA check follows each byte the
  host gets, and the RX count when that byte was fetched (a byte ahead).
- **Following one word.** Each FIFO's order check follows one word, picked freely as it is pushed.
  It counts the words ahead of it and asserts that it is the head when it pops.
- **PDR, with no helper invariants.** Nothing in the check depends on how the RTL implements the
  rule, so it can check devOps's fix as it is.
- **Reach tasks**, each expected to fail, show that the free host and engine reach:
  - a whole word reaching the host;
  - a read that finds RX empty, with a push landing before the read ends;
  - a second word in one pair-mode stream;
  - a TXDATA word reaching the engine;
  - a high-byte write while TX is full.

**What it found** (12-02). Each trace came from PDR, starting at reset, within minutes:
- **On the RTL before #83:**
  - **A read that starts at RXDATA's high byte** (0x2033) returned the head's high byte, then
    popped the whole word. Its low byte never reached the host.
  - **A push during a read that found RX empty.** The host got 0x0000, but the high byte's end
    popped the word anyway. The trace had reads starting at 0x2033 assumed away (`-D NO_HI_FIRST`).
- **In the first version of #94's suggested patch:** a frame cut just after a fetch. The fetch's
  capture, 4 clk later, set the patch's word-taken flag after the frame had ended. The next frame
  then popped a word whose low byte it never sent.
- **On `main` (#83's fix):** the same thing through `rx_snapped`, which no frame boundary clears.
  A read cut after its fetch of 0x2032, or a read-ahead fetch of 0x2032 that is never sent, leaves
  a valid snapshot behind. A later read starting at 0x2033 returns that word's high byte and pops
  the head, even after a SOFT_RESET, so its low byte, or a whole newer word, never reaches the host.
  #108 fixed it.

**The AIG.** PDR reads an AIG, so `host_fifo.sby` bit-blasts the design itself.
- **First, a register with no initial value becomes one with any initial value**
  (`formalff -ff2anyinit`, sby's own order).
- **No optimisation pass may run before that.** `opt_dff` folds a held register with no initial
  value into an x, which a later `setundef` frees on every cycle. A symbolic constant then stops
  being constant, and a proof can pass vacuously: in the fetch proof, a planted bug got through.

### fuzz_budget
The engine waits out an FZ op's fixed cost and takes its rd before starting the successor (isa
§4.6), so the unit must finish inside that cost on every path: a late rd or a busy sequencer when
the successor's `src = FZ` pop comes would give the program a wrong value. `test_fuzz.py` asserts
the budgets on the paths its campaigns take, with the slowest `fz.next` built by hand (4 pick
rounds, a SPLICE that splits a word, 4 point ops). This proof tries every path.

**What is assumed.**
- **The unit starts in any idle state:** `busy` 0, on, and armed for `fz.end`. Every other
  register is free: the LFSR, the mask, FZ_LEN 1–32, fixed or wire mode, the bitmap size, the
  token queue.
- **Column 2 returns anything,** except that an LP word's lengths and buffers are at most 32 (all
  the unit and SLOT_META write there). So the corpus, the slot keys and the bitmap are anything.
- **Engine 0 before the op:** `src = FZ` pops at most every 2 cycles, and steps that complete at
  most every other cycle with up to 2 auto-tokens each, after the queue has drained what it held
  at the start; no hang. During the op it runs nothing (the engine waits out the cost).

**How it is built.** The unit alone, read by plain `read_verilog` (no slang), and BMC (yices) to
depth 66: the op's command comes at cycle 14 and both bounds are past by 62. Under a minute.
- **Tasks `next`, `end` and `hang`** assert the budgets, and the hang's save idle by 18 cycles
  after the abort: the engine fetches abort_pc 15–16 cycles after it, and T5-abort puts a timed
  step before any FZ op there, so the earliest legal `fz.next` arrives after 18 (§7.2 #17).
- **Tasks `next_cover`, `end_cover` and `hang_cover`** reach the slowest rd and the slowest first idle
  (`WORST_*` in the harness), so the bounds are tight and the assumptions leave the worst paths
  in. With `-D RD_BY=` or `-D IDLE_BY=` one below those, `next` and `end` fail.
- **Planted bugs:** one extra copy job in `fz.next` (`njobs + 1`) takes it to idle at 48, still
  inside the budget, and fails at `-D IDLE_BY=47`; two extra jobs fail `next`.
- **What it found:** `fz.next`'s worst case is the hand-built one, to the cycle, and the hang's
  save is 18 in every state, as measured. `fz.end`'s is 24,
  one more than any campaign reached (23): a save with two tokens still queued. The harness lets
  a step's tokens come one cycle later than the engine can, so 24 may be one high.
- **Not covered:** when the engine's first `fz.next` after a hang can come (the engine's side of
  §7.2 #17: `test_fuzz_next_after_hang_legal`), FZ_CTRL bit 1's reset, and 16 slots.

### letgo_halt
DBG_HALT freezes the let-go tracker with the engine's time (decisions 12-10). devOps's review of
#125 found three ways a let-go *entry* taken in the halt's first frozen cycle went wrong (a count
one cycle early, an edge that still counted, an old line released under the debugger). None can
happen: `lg_rq` follows a step's start or completion, `dbg_h` rises only after a step boundary,
which needs no step busy, and a step can't start while DBG_HALT is set. This proves it.

**How it is built.** `engine.v` is the top, read by plain `read_verilog -D LG_HALT_FORMAL`;
reset in the first cycle, every input free after it (instructions, pins, profiles, the fuzz
unit's replies, the host). k-induction (yices, depth 6), with three helper invariants a busy
step implies (started; not halted by HALT or DBG_HALT). Seconds.
- **Tasks `prove_e0` and `prove_e1`:** engine 0 with the fuzz unit's ports, engine 1 without, each as
  it ships. `prove_off_e0` and `prove_off_e1` have CODEC = 0 and DEBUG = 0.
- **Task `cover`:** reaches an entry and a halt with a let-go held.
- **Task `cover_dbg`** (`letgo_dbg_cover.sv`, bound into the engine by slang): with a let-go held, a
  breakpoint stops the engine, DBG_STEP runs an instruction, and DBG_EXEC runs one while halted.
- **Planted bugs:** `bound` without `~busy` (a halt could land as a step completes) fails the
  property at step 7 from reset. A breakpoint that stops the engine inside a step fails the shipped
  tasks and passes the off ones.
- **Its simulation twin:** `test_dbg_halt_letgo_releases_in_the_engines_time` (test_engine1)
  sweeps the DBG_HALT write so the halt lands before the XFER, during the let-go's count and
  after it, for ldelay 1, 2, 3 and 5: the release comes at the unhalted cycle plus the halted
  cycles before it (plus the resume's 2 when the halt came before the XFER).

## Running
Needs YosysHQ's OSS CAD Suite: yosys with its slang plugin, yosys-abc, sby, yices. On Windows,
unpack a release at least two weeks old and put its `bin` and `lib` first on PATH. Then, from a
block's folder:

```sh
sby -f host_spi.sby            # every task; exit 0 when each ends as expected (a few minutes)
sby -f host_spi.sby prove      # one task
sby -f fetch.sby               # about 7 minutes, but stop reach_host (below)
sby -f bus.sby                 # about a minute
sby -f host_fifo.sby           # no counterexample in 50 min of PDR; the proof doesn't converge (stop it)
sby -f fuzz_budget.sby        # under a minute; needs no slang (YoWASP's yowasp-sby runs it too)
sby -f letgo_halt.sby         # seconds (from letgo_halt/); only cover_dbg needs slang
./check.sh                     # every proof and reach task (host_fifo's reach tasks only)
```

## Keeping them current
CI's `formal` job runs `check.sh` on every push (#119). On 12-04 two of the three proofs no longer elaborated: #91 changed
engine.v's ports, #92 and #100 added `capture.v` and `fuzz.v`, and engine.v now uses two names
before declaring them (slang needs `--allow-use-before-declare`). Repaired, they pass again on
`main`, and no RTL bug was behind any of it: the harnesses had to learn the anchor ages that a
stopped engine parks at 1 (#100), the RX push that lands a clk later (#92), and the helper
invariants above. `check.sh` runs every proof and reach task but two: host_fifo's proof, which
doesn't converge yet, and fetch's `reach_host` (a fetch that shares its cycle with a host read of
column 1, then its start at A). That one was found in seconds on 12-02; since #91 refuses the
host's column 1 reads while an engine runs (they still take the port, and lose), PDR has found
no trace in 47 minutes (to frame 96). Open: whether the case is still reachable, and if not,
which case the task should name now.

A cut in `project.v` (CODEC or DEBUG off) also needs fetch's guided tasks taken out of `check.sh`, and the
engine folders' parameters changed.
