# Verification plan

Status: v1 (2026-11-09), owner: verification role. How we show the chip matches the spec
(`isa.md`, `architecture.md`) and the golden model (`toolchain/emu`). Each layer catches a
different kind of bug; a new layer earns its place by catching what the others miss.

## 1. Layers

| Layer | Catches | Status (11-09) | Where |
|---|---|---|---|
| Model tests, and cross-role tests where the two engines play opposite roles (pytest) | the model misreading the spec | Running in CI on Python 3.11 and 3.12. Encoding and image (#5), fetch and issue timing (isa §4.0), reserved codes, `BR ROLE` and registers across RUN at v1; clocked XFER (one data line or duplex, push-pull or OD with the let-go, with clock stretching) in every role, both phases, with CLK_PHASE, TIMEOUT and UNDERRUN, cross-checked against the compiler's completion offsets and T3 at 2% (`test_engine_clocked.py`); the bus detector, COND START/STOP, bus exits, MEAS and gated lines in `test_engine_bus.py`; lead blocks, with an I2C target's conditional ACK and a controller ending a frame early run on the model, in `test_lead.py`; the library SPI (any mode, duplex, gated MISO, CS as a SELECT bus), I2C (a controller write with the target's conditional ACK) and the I2C register read (a repeated START, the target sending from registers on the controller's clock, the controller's final NACK; 11-16) in every role permutation, at 2% drift and at the shortest period that compiles (the rule cross-check), in `test_spi.py`, `test_i2c.py` and `test_i2c_reg.py`. PS/2 and 1-Wire (12-03), likewise, in `test_ps2.py` and `test_onewire.py`. PS/2 is a device sending to a host, with the parity computed on the chip and a bad start, stop, parity or data bit flagged. 1-Wire is a Read ROM: reset and presence, write and read slots, and an empty bus. The library's 1-Wire device runs against controllers written apart with Arduino's, Maxim AN126's and 64 µs slots' timings, on a nominal clock and 2% slow, and an oracle reads every pulse off the wire against the datasheet's limits. The UART's parity and stop options (8E1, 8O1, 8N2, 5 to 9 data bits), DMX512 and LIN likewise (12-03, `test_uart_variants.py`, `test_dmx512.py`, `test_lin.py`). LIN's PID and checksum are checked against the spec's own examples, and a bad checksum and a short BREAK are caught. The DMX512 tests include a fixture's channel window over a full 512-slot universe, another start code, and consoles out of spec (a short BREAK or MARK AFTER BREAK); since 12-04 also packets of another length, a fixture started mid-packet and a framing error, each resynchronized on the next BREAK (co-sim too), and mostly-0 dimmer data where a slot taken for a BREAK must push nothing. JTAG and MDIO likewise (12-04, `test_jtag.py`, `test_mdio.py`), each also read off the wire by a reference written from its standard, not from the library: a TAP state machine replaying TMS, TDI and TDO at TCK's rises, and a Clause 22 decoder sampling MDIO at MDC's rises with setup and hold checked. MDIO's first version, sampled on the fall, passed every test where the library's roles talked to each other and was one MDC cycle late for a real PHY or STA: the review found it, and the decoder now would. WS2812 and HD44780 likewise (`test_ws2812.py`, `test_hd44780.py`): their first receivers decoded only the library's own controller, so their tests now drive the receivers with waveforms built apart from the library from real drivers' and datasheets' times (WS2812B, SK6812, FastLED, RP2040 PIO and SPI encodings; Arduino's LiquidCrystal, short E pulses, data set after E rises), and pin what isn't decoded (a 0 high 500-550 ns; HD44780 data moved within 300 ns of E's fall) | `toolchain/tests/`; cross-role: `test_system.py`, `test_protocols.py` |
| Held-out oracles: senders and decoders for every library protocol, written by agents that never saw the repository, from the standards, datasheets and real drivers only; the library runs against them three ways (their senders into our receivers, our wire into their decoders, their controllers' drives into our targets with their decoder on the shared wire) | a protocol misread the same way in the library and in its own tests | First round (12-04): 11 protocols, 648 oracle self-tests, 76 cases. It found four library bugs, all fixed: UART's second stop bit ran during the first; PS/2 held DATA low for its start bit through the whole gap and sent with CLK high under 50 µs; DMX512 packets came every 584 µs, under E1.11's 1204 µs. And four limits, now documented: LIN under 8.4 kbit/s, I2C fast mode above 385 kHz, 1-Wire's read slot (a 0.5 µs high between the controller's low and the device's 0), SPI's MISO latency. Documented limits it confirmed are pinned as strict xfails. Second round (12-05), their controllers into our targets (SPI, I2C write and register read, 1-Wire, JTAG, MDIO; 56 cases): it checks a target at other controllers' timing, where the compiler checks it only at the timing its description names, our own controller's. It found the MDIO PHY too slow for a 2.5 MHz MAC (fixed: it now takes 2.5 MHz with even halves, with no margin) and a model run that ended before its last forced low did (fixed), and three new limits, now documented and pinned: SPI's CS lead and CS high times, JTAG's TCK up to 909 kHz, and a 1-Wire monitor's read-slot sample at 12.5 µs. Their controllers also drive the RTL in co-sim (`test_their_controllers_into_our_targets`: SPI, I2C, MDIO at 2.5 MHz, JTAG and 1-Wire, 15 target and monitor cases, 3 at gate level), and at the compiler's own limits they cross-check the timing rules (the rule cross-check row) | `tests/test_heldout.py`, `tests/heldout/` |
| Rule coverage: every isa.md rule, failure kind, COND and XFER case mapped to a test | spec corners nobody tested | Checked by a test (11-11): every rule and event kind isa.md names has a test, and the rules the code raises match the ones isa.md names. No gaps since the FZ ops reached the compiler (11-12) | §2, `toolchain/tests/test_rule_coverage.py` |
| Co-sim: one image on the model and the RTL, every trace-port pulse and the pins every cycle compared (directed tests, then the protocol programs) | the RTL misreading the spec | Harness built (11-10): the model's peers are replayed into engine 0. Directed tests pass for untimed ops, HOLD, COND and unclocked XFER, and UART frames in every role with peers up to 2% slow and glitches. Registers are read back after each run, and `uio_oe`/`uio_out` are compared every cycle; the pin check found an image-format bug (#24). On main's engine (#13, #14) every test passes, including ILLEGAL and the ROLE_IF/RAW JPIN branches. With the FIFOs (#38) the library UART co-sims in every role, from TXDATA to RXDATA: M1's target (11-11). The library SPI and I2C co-sim in every role (11-12): SPI in all four modes, MON's duplex samples included; I2C ACKed and NACKed, with short `ldelay`s. The I2C register read co-sims in every role against peers up to 2% slow (11-16): a repeated START mid-transaction, the target's bytes on the controller's clock, a NACKed write or read address. PS/2 and 1-Wire co-sim in every role against peers 2% slow (12-03): PS/2 at its shortest half period, with a parity error, and (12-04) with its clock stalled mid-frame, which the receiver aborts and resynchronizes after; 1-Wire's Read ROM, and its controller on an empty bus; UART 8E1 and 8O2, a DMX512 packet, and two LIN frames (a classic checksum, then an enhanced one); JTAG's IDCODE read and MDIO reads and writes (12-04), MDIO also with no PHY; WS2812 at its shortest bit and HD44780's 4-bit start-up and writes at their shortest times at 2%. Random programs from `emu/gen` too: 60 clean, and a model latency bug that the model-only oracles miss fails 10 of 12. Next: engine 1 | `test/cosim/` (design in its README) |
| Constrained-random programs from the compiler (legal by its rules), with a shrinker that cuts a failure to its smallest program | cases nobody thought to write | First slice (11-12): random two-party descriptions. They use UART-style frames (idle 1 or 0, with or without an EARLY window) and clocked XFERs on PP and OD lines, owner-only prep blocks (LI, POP, ALU, delays), forward branches on wire values and whole-recipe loops. Each runs as P0, P1 and MON with clocks within the tolerance (corners half the time). Five oracles apply, `value` among them: every XFER carries what the recipe says, so bugs every role shares fail too. A failure is shrunk to its smallest recipe and kept in a regression corpus. The first 200 recipes found a rule gap: a COND whose owner left the line at the post-edge level makes no edge, so the followers hung or misread with no violation (new rule `R2-edge`). Since then the campaigns are clean, about 70% of recipes accepted (about 55% since 12-05's drawn bit windows). Planted bugs caught: followers' values flipped, the ALU writing 0, a POP dropping a word. A bus family (11-17, `--family i2c`), because the holes review found in #73–#76 were all plain drives on an I2C bus or HALT placements, which no recipe drew: I2C transactions (START, bytes and ACKs, a STOP or a repeated START) built from clocked XFERs and plain COND, HOLD and RAW drives on SDA, SCL and a spare line by either party, SHARED HOLDs, random edits and HALTs in role blocks; about one in seven compiles. A sixth oracle, `bus`, checks the wire (every SDA edge with SCL high is a COND START/STOP) and each follower's detector (it reports exactly its own). Its campaigns found three rule gaps and a model bug: an XFER on an OD line while the other party held it low (after the controller's START), which every role read as 0 with no violation (R2-edge now needs the others released); a RAW SET 0 on SCL right after a COND STOP, which made the followers drop it and hang (R1-bus: SCL stays high through the confirm window, counting the doer's time); a RAW pulse in a role block, which the followers, already in the next COND on that line, took as its edge (R2-edge); and an engine that halted while its detector held a candidate, which kept the run from ending. Its three reviews found more of each (what is left is open in isa §5 R1-bus, R2-edge, R3-lead and T5-abort), and that a planted HALT-as-NOP, or a detector logging twice in an engine that took a bus exit, went unseen: each party now halts where the recipe says, and an exit accounts for one detector event. Since the fixes, 12,000 recipes (1,577 accepted) are clean. With the level walk planted off, about half the accepted programs fail, some only `bus`. Open (no rule): a step owned by a party that may have halted hangs the others, so the generator never draws one. Lead blocks (11-17): two in five bus recipes draw them instead of HALTs, the library's pairing (the target's block before its ACK, the controller's NACK block after it) and blocks of either party at random, each leaving once (r7) or on a NACK (r0) by an exit drawn too, back to `abort_pc`, so bus exits and `abort_pc` run as well; about one in forty compiles. Exits are STOPs: a START exit's `abort_pc`, a START, would come with SDA low, and none compiled in 20,000 recipes, so a bus exit on a START (its flag still set at `abort_pc`, §4.7) isn't reached. With exits the parties' paths differ, so `agreement` takes each party's steps outside the blocks as a subsequence of MON's; `completion` takes as an end only a lead block's leader waiting, in its exit's followed COND or at `abort_pc`'s first step (any COND of the master's it follows there), for a master that has halted with no such COND made since; `bus` lets a detector's event go untaken only where its step ignores it (a STOP in a followed START, a START in a followed STOP without ABORT); and `value` sits these out. A planted detector that logs a bus exit's event twice, or P1's that drops its later STOPs, fails lead runs. Their campaigns found five holes, each a program that compiled and hung, misread or logged EARLY on the model: a followed exit COND's min, and a bus exit's `abort_pc` START's min (T5-abort); the leader away while the owner runs on from S, and the others' bus exit into `abort_pc`, which the level walk didn't follow (R2-edge); and, in plain bus programs, a HALT in a HOLD 0's slot and a HALT releasing SCL before an SDA let-go's release, a STOP no COND made (R2-edge; both compiled on main). Since the fixes, 12,000 bus recipes (1,027 accepted) and 24,000 lead recipes (633 accepted) are clean; with R3-lead planted off, a quarter of the accepted lead programs fail. A fuzzer family (12-04, `--family fz`): the lines family's recipes with the fuzzer added (isa §4.6). One party, either, fuzzes on engine 0: FZ ops in its prep blocks (so fz.next while armed, fz.end while disarmed and fz.tok either way occur), FZ ops in its blocks before frames it only follows, where the compiler must count their cycles for it to watch in time, and `src = FZ` in half its frames. On the model alone it runs with no unit, where fz.next and fz.end write 0 and `src = FZ` reads 0, so `value` stays exact; 860 runs are clean. A planted fz.tok 12 cycles slow fails it; fz.next or fz.end a few cycles off passes, as a follower that starts watching a few cycles late still samples UART bits in time, so co-sim checks those cycle by cycle. CHK and RESYNC (12-05): about a third of UART-style frames each, and on half the recipes a bit window drawn from 0 to the slack each side, so the windows straddle T2-window's CHK check. With that check left out of the compiler, campaigns fail with EDGE near tolerance corners (about 2 runs in 200 recipes), the first shrinking to a single CHK frame; with it, 12,000 lines recipes (6,487 accepted, 19,461 runs) and 4,000 fz recipes (1,697 accepted) are clean, about 4% of accepted CHK recipes sitting right at the rule's boundary. RESYNC re-anchors on the model, but the compiler gives it no credit outside CODEC lanes, so the model's oracles can't tell whether it works; co-sim's random programs, which now carry CHK and RESYNC frames, check it cycle by cycle on the RTL (all 54 random co-sim tests pass). Not yet generated: SELECT, duplex, gated lines, MEAS, CHK on clocked XFERs, aborts other than bus exits (so no hang while armed). A late host is (11-12): the host writes one word at a time, so POPs stall and T5-stall is cross-checked; it holds, and a POP that doesn't wait, invisible with an early host, fails. No coverage-guided weights yet. They also run in co-sim against the RTL (`test_random_program`), which catches what the model alone can't: a uniform follower-latency change passes every oracle on the model and fails 10 of 12 there; 12 random I2C programs co-sim clean (`test_random_bus_program`); random FZ programs (`test_random_fz_program`) run with the RTL as the fuzzing party, its unit on and set up from the seed (a configuration with a 1K, 2K or 4K bitmap, and most slots full, all 32 in a third of cases so a save evicts, a few pinned), and most runs glitch a HOLD the fuzzing party follows so it logs events while armed. After the run the unit's findings (count and raw ring), the IRQ register's bit 2, FZ_STATUS, the LFSR's top half, the staged message, the corpus (K's nonempty, pinned and energy bits, lengths, data) and the bitmap, and at RTL the whole LFSR and the fingerprint, must match the model's: 48 clean (12 in CI, 1 at gate level). Its review found the first version reached little of the unit (one finding at most, mostly empty picks, no events) and dropped K's nonempty bit: an RTL save that writes that bit 0 passed all 12, and now fails 9. The harness's expected IRQ pin now ORs in the unit's finding (architecture §4), and its monitor stops at the run window's end, before readbacks that read never-written column 2 words as X | `toolchain/emu/gen/`, `toolchain/tests/test_gen.py`, `toolchain/tests/gen_corpus/` |
| Rule cross-check: no program the compiler accepts breaks a timing rule on the model | wrong timing rules (isa §6, T1–T5) | Directed: each re-derived boundary runs on both the compiler and the model, e.g. the shortest accepted UART (P = 19) in all role assignments, at ±2% drift and on chip. Random (11-12): every accepted random program must run without a violation, contention or hang, with every role agreeing on each step's value (`emu/gen/check.py`), and on I2C (11-17) with no START or STOP on the wire that no COND made; `python -m emu.gen run [--family i2c]` is the campaign. Held-out (12-05): each library target built at its shortest accepted half period with no drift; the held-out controllers with every interval that long must be served on either parity of our clock, and a cycle faster not, on one parity at least: exact for SPI's modes 0 and 2, JTAG, MDIO's read and write and I2C's write and register read; SPI's modes 1 and 3 rely on our controller's own CS high (T5-watch credits a COND owner's own instructions) | `toolchain/tests/test_analysis.py`, `toolchain/emu/gen/`, `toolchain/tests/test_heldout.py` |
| Formal proofs (SymbiYosys): FIFOs, host SPI, fetch parity, the bus detector | handshake bugs simulation misses | Host SPI proven (12-02): `host_spi.v` against a model of the frame, for a host that keeps §4's timing at its pins (each synchronizer adding 0 or 1 clk; every pin rise is proven to reach host_spi with its MOSI bit) and a memory that answers an `rd` within 32 clk, by k-induction with helper invariants; reach tasks show the assumptions aren't vacuous, and nine planted bugs each fail a black-box property. Engine 0's fetch proven (12-02, `formal/fetch`): on the whole chip, with the step timing, branch outcomes and aborts free and the host reading column 1 while the engine runs, every instruction starts with the word column 1 holds at its pc, none is skipped or repeated, and fetches happen only on own cycles; by k-induction with helper invariants; reach tasks show the cases happen, and four planted fetch bugs each fail a property (two more are equivalent mutants). The bus detector proven (12-02, `formal/bus`): against a reference written from isa §4.7's table, the START and STOP flags are set in exactly the cycles it confirms, and each anchor is its candidate's cycle less EDGE_LAT, clamped at 2^22, for any pins, program and run pattern; five reach tasks, and six planted detector bugs each fail. The host port's FIFO paths (12-04, `formal/host_fifo`): on #108's RTL no counterexample in 50 minutes of PDR, every reach task found; the unbounded proof needs helper invariants. Not in CI: on 12-04 the bus and fetch proofs no longer elaborated after #91, #92 and #100, and were repaired (harness updates and four helper invariants, no RTL bug); `formal/check.sh` runs them all | `formal/` |
| Gate level: the cocotb tests on the synthesized netlist (CI `gl_test`) | synthesis mismatches, X propagation | Running on every push. Co-sim runs on the netlist too (`make GATES=yes`: pins and registers, aligned by clk count and checked on ACT), locally so far; devOps adds it to CI. On `main`'s netlist (12-02, gds run 44918951478 at b3606b3): 133 of 134 pass, 0 fail, the slow clamp test skipped (A12, the last M1 item) | `.github/workflows/gds.yaml`, `test/`, `test/cosim/` |
| FPGA (Basys 3): LOOPBACK (the two engines talk on-chip), then real devices (sensor, EEPROM, a microcontroller) | real timing, pads, electrical surprises | On the board (12-05): layers 2–6 pass, LOOPBACK 100 times in a row (F2). Beyond F2, under LOOPBACK, every check compares what the host can read after the run with the model's run of the same image on two engines (both engines' RX, r0–r7, FIFO counts, HALTED, VIOL, FIRST_VIOL; for an engine that halts, NOW, which stops at the HALT, so the HALT's cycle to the clk): co-sim's 15 two-engine cases (every library protocol) both ways, and 1,000 of `emu/gen`'s random programs in a row (F11). A one-clk skew between the engines changes that end state in 163 of 300 random programs, so the check sees timing. The fuzz unit's layer (F12) found two RTL bugs the simulations can't see (§5.8). With devOps's fix for the second (#108) and a one-line fix for the first, 200 of 200 fz programs match the model, the unit's findings, LFSR, corpus and bitmap included. 1 (TESTMODE) is by hand; 7 waits for the devices. The bitstream with engine 1 and the fuzz unit builds at 40 MHz with 3.2 ns of setup slack, 44% of the LUTs (12-04). The first board bug was the harness's: its UART bridge dropped a byte about every 170 in a long frame (fixed; `fpga/sim` now sends layer 4's 2048-byte frames, where it had sent 32) | `fpga/`, `host/` |
| Mutation testing: plant a bug, check that some test fails | checks too loose to fail | `emu/mutate.py` (11-12) plants one small bug at a time (a flipped comparison, a constant off by one, a swapped operator, a deleted statement) and runs the tests: a mutant no test kills is a test gap, or an equivalent mutant that changes nothing a program can see. The first full run on the model: `engine.py` 1479 mutants, 1332 killed, 142 survived, 5 timed out; `system.py` 133, 3 survived, 17 timed out; `bus.py` 19, none survived. Of the engine's 142, tests written for them (`test_mutation_gaps.py`) now kill 99, 42 are reviewed equivalents, and the last one was a real gap (below); of `system.py`'s 3, one is killed and 2 are equivalents. The tests pin: the event bits (the bus flags too) and RAW EVT's mask; a confirm-0 bus confirming in the candidate's own cycle; what an abort or a bus exit keeps, releases and restarts; the EARLY and TIMEOUT boundaries and values (COND, followed START and STOP, clocked, the owner's stretched XFER and COND RISE); the CHK window (from RUN, at boundary k, what accumulates, what re-anchors); RESYNC's end; owner lateness (ISSUE only at offset 0, one bit per cycle); completion against the compiler; `to` and the fall-through; the 24-bit clamp on the bus anchors; the let-go after a timeout or a RAW REL; the ALU's rb and shift mask; RAW SET and JPIN levels; the FZ auto-tokens. The reviewed equivalents (55 so far: 44 in the model, 11 in the analysis), each with its reason, are in `mutation_equivalents.json`, which a test keeps in step with the code. The last engine survivor was a real gap: a program could run past its last word (the compiler accepted one with no final HALT; the model halts there, the chip would run on through whatever the SRAM holds). The compiler now rejects it (`S-end`, #65), and a model test kills the mutant. The first `analysis.py` run (11-14) killed all 1090, falsely: the runner wrote each mutant back with `ast.unparse`, which requotes strings and drops comments, so `test_rule_coverage.py`, which greps the analysis for the rule ids it raises, failed on every one. A mutant now changes only its own node's text, and the checks that read the source skip in a mutation run (`EMU_MUTANT`), since a mutant they fail would hide a missing behaviour test. Rerun with the fixed runner, `analysis.py` (the compiler's checks) has 1090 mutants: 906 killed, 182 survived, 2 timed out (83.3%). The first pass, `test_mutation_analysis.py`, pins `check_timing` and the anchor states: each T rule's boundary (T1-unanchored's caps, T2's accumulated and clock-phase windows, T3, T4, T5-startup, T5-watch's confirm, T5-timeout) and the start times and drift the pair checks use. Over `check_timing`, the anchor walk and `_check_stalls`, 274 of 277 mutants are now killed and 3 are reviewed equivalents. It found a real gap: code only an abort reaches (after a HALT) got no T1 or T2 check, because the anchor walk started only at pc 0. It now starts at `abort_pc` too when a step has ABORT and pc 0 never reaches it. Rerun after that pass: 1091 mutants, 970 killed, 120 survived (3 of them equivalents), 1 timed out (89.0%). The second pass pins the pair checks and the paths between timed steps: T5-overrun at nom 0 and at nom, a COND's T2 window, a clock follower's first-edge timeout from its own start (also when the clock owner starts early and re-bases), each clock phase against max, T5-watch for a clock follower and for a HOLD's sample, `drift`'s rounding, a JPIN to an odd pc, a role block that halts, the 4096-path cap, an untimed loop, and T5-stall around role and lead blocks. Of its 50 mutants, 41 are now caught (40 killed, 1 timed out on the untimed loop) and 8 are reviewed equivalents. The review showed the last one, first logged as equivalent, to be a real gap: for a step in a lead block on a lane the other party clocks, the checker timed the clock owner's first edge from 0, not from its start of the block's successor, where it really clocks, so it accepted a bounded follower that times out on the model. Fixed with that review's further findings (S's bits and cpha, a stall on the way to S, a bounded exit STOP, and T3's drift up to the first edge for any late clock owner): each was a program that compiled and timed out on the model. The third pass (11-16) covers the level checks, `_steps` and the taint walk. After the I2C register read (#73), `analysis.py` has 1382 mutants; the run was stopped for low memory after 986: 869 killed, 3 timed out, 114 survived (4 of them reviewed equivalents). `test_mutation_levels.py` pins R2-edge's walk: which check rejects (the SCL rise, the OD RISE, an unpinned edge); each way of raising SCL; the release count (`max(ldelay, EDGE_LAT) + QUANT + 1` plus drift, each step's `nom` less drift and `QUANT`, never below 0); another lane's XFER on SCL; a clean clock rise; an OD XFER from ONES and an unclocked one from a register; RAW SET and REL levels; a gate's opening and a SELECT STOP's shut; and R1-bus's CS walk, whichever path it meets first. `test_mutation_analysis.py` adds the taint walk (an ALU's operands, registers at RUN, an XFER into r0), T3-latency's OD drivers, the 65th anchor state, and a COND's completion on a stretch clock against the model. Of the 110 open survivors, those tests kill 84 and 23 are reviewed equivalents; the other 3 were on a line the fix rewrote. It found a real gap: where paths met, a let-go held on one path and taken on the other became unknown, which the SCL check doesn't read as a let-go, so a program raising SCL there compiled and made a STOP on the model. Its fresh-context review found the same with a plain 0 drive on the other path (now a let-go meets anything as `_LGU`, unknown and may still release), and 5 mutants first logged as equivalent that weren't (a drive in a lead block's exit, whose successor the peripheral owns and runs past; S-end's step for an empty program). Of the 140 mutants in the code the fixes touched, 137 are killed and 3 are reviewed equivalents. Next: the 396 mutants the run didn't reach (`check_timing` 183, `_pair_checks` 123, the rest of the timing walk 90), then `compiler.py`, then the timed-out mutants (22 in the model, 1 in the analysis; 4 workers at most: 11 ran this machine out of memory). Before the runner, by hand: planted bugs in the image encoder (#5), the issue timing (step 3a) and the reserved-code rule (11-10), each caught by a test | `toolchain/emu/mutate.py`, `toolchain/tests/test_mutation_gaps.py`, `toolchain/tests/test_mutation_analysis.py`, `toolchain/tests/test_mutation_levels.py` |

## 2. Rule coverage

One row per rule isa.md names (§5, §6) and per event kind (§7), with the test files that name it.
`toolchain/tests/test_rule_coverage.py` builds this table from isa.md and the tests, and fails when:
- a rule or kind has no test;
- the compiler or the analysis raises a rule that isa.md doesn't name, or isa.md names one that
  nothing raises;
- a listed gap has closed;
- this table is stale (`cd toolchain && PYTHONPATH=. python tests/test_rule_coverage.py` prints it).

A name in a test shows that a test expects the rule, not that the test is strong: mutation testing
(§1) checks that. COND kinds and XFER cases are covered in the model's own test files (§1).

| Rule or kind | Tests |
|---|---|
| `R1-bus` | `test_engine_bus.py`, `test_gen.py`, `test_i2c_sda_rule.py`, `test_lead.py` |
| `R1-od-lane` | `test_compiler.py`, `test_engine_clocked.py` |
| `R1-owner` | `test_compiler.py`, `test_engine_clocked.py` |
| `R1-shared` | `test_compiler.py` |
| `R2-branch` | `test_analysis.py`, `test_engine_bus.py`, `test_engine_clocked.py`, `test_fz.py`, `test_mutation_analysis.py` |
| `R2-edge` | `test_edge_rule.py`, `test_gen.py`, `test_hold_level.py`, `test_i2c_sda_rule.py`, `test_lead.py`, `test_od_xfer_release.py`, `test_raw_edge_in_block.py` |
| `R3-escape` | `test_compiler.py`, `test_lead.py` |
| `R3-fz` | `test_fz.py` |
| `R3-lead` | `test_lead.py` |
| `R3-raw-drive` | `test_compiler.py` |
| `R3-timed-in-role` | `test_compiler.py`, `test_lead.py` |
| `S-bus` | `test_engine_bus.py`, `test_engine_clocked.py` |
| `S-end` | `test_analysis.py`, `test_raw_edge_in_block.py` |
| `S-flags` | `test_compiler.py`, `test_engine_bus.py` |
| `S-label` | `test_compiler.py` |
| `S-lane` | `test_engine_clocked.py` |
| `S-line` | `test_engine_bus.py` |
| `S-range` | `test_compiler.py`, `test_engine_clocked.py` |
| `S-table` | `test_compiler.py` |
| `T1-sample` | `test_analysis.py`, `test_mutation_analysis.py` |
| `T1-unanchored` | `test_analysis.py`, `test_mutation_analysis.py` |
| `T2-window` | `test_analysis.py`, `test_engine_timed.py`, `test_gen.py`, `test_mutation_analysis.py` |
| `T3-latency` | `test_analysis.py`, `test_lead.py`, `test_mutation_analysis.py` |
| `T4-profile` | `test_analysis.py`, `test_mutation_analysis.py` |
| `T5-abort` | `test_analysis.py`, `test_engine_bus.py`, `test_fz.py`, `test_lead.py`, `test_mutation_analysis.py` |
| `T5-overrun` | `test_analysis.py`, `test_hold_level.py`, `test_mutation_analysis.py` |
| `T5-stall` | `test_analysis.py`, `test_engine_clocked.py`, `test_lead.py` |
| `T5-startup` | `test_mutation_analysis.py`, `test_startup.py` |
| `T5-timeout` | `test_analysis.py`, `test_mutation_analysis.py` |
| `T5-watch` | `test_analysis.py`, `test_engine_bus.py`, `test_fz.py`, `test_hold_level.py`, `test_i2c_sda_rule.py`, `test_mutation_analysis.py` |
| `OVERRUN` | `test_analysis.py`, `test_engine_timed.py`, `test_hold_level.py`, `test_mutation_gaps.py` |
| `EARLY` | `test_cosim.py`, `test_dmx512.py`, `test_engine_bus.py`, `test_engine_timed.py`, `test_fuzz_unit.py`, `test_lead.py`, `test_lin.py`, `test_mutation_gaps.py`, `test_raw_edge_in_block.py`, `test_startup.py` |
| `TIMEOUT` | `test_cosim.py`, `test_engine_bus.py`, `test_engine_clocked.py`, `test_engine_timed.py`, `test_fuzz_devices.py`, `test_fuzz_unit.py`, `test_fz.py`, `test_lead.py`, `test_mutation_analysis.py`, `test_mutation_gaps.py`, `test_ps2.py`, `test_ws2812.py` |
| `LEVEL` | `test_cosim.py`, `test_dmx512.py`, `test_engine_timed.py`, `test_hold_level.py`, `test_lead.py`, `test_mutation_gaps.py`, `test_protocols.py`, `test_uart_variants.py` |
| `EDGE` | `test_engine_timed.py`, `test_gen.py`, `test_mutation_gaps.py`, `test_raw_edge_in_block.py` |
| `CLK_PHASE` | `test_engine_clocked.py`, `test_mutation_gaps.py` |
| `ABORT` | `test_cosim.py`, `test_dmx512.py`, `test_engine_bus.py`, `test_engine_clocked.py`, `test_engine_timed.py`, `test_fuzz_devices.py`, `test_fz.py`, `test_mutation_gaps.py`, `test_protocols.py`, `test_ps2.py`, `test_uart_variants.py`, `test_ws2812.py` |
| `OVERFLOW` | `test_cosim.py`, `test_engine_core.py`, `test_mutation_gaps.py`, `test_system.py` |
| `UNDERRUN` | `test_engine_clocked.py`, `test_mutation_gaps.py`, `test_spi.py` |
| `BUS` | `test_cosim.py`, `test_engine_bus.py`, `test_fz.py`, `test_gen.py`, `test_i2c.py`, `test_i2c_reg.py`, `test_lead.py`, `test_mutation_gaps.py`, `test_spi.py` |
| `ILLEGAL` | `test_engine_core.py`, `test_fz.py` |

## 3. Rules

- Golden values come from the docs and are built apart from the code under test (explicit
  shifts, hand-written bytes), so the code and its test can't share a misreading.
- Run mutants with `python -B`. A same-length edit made within one second can leave a stale
  `.pyc`, so a restored file still runs the mutant (seen 11-09).
- When a bug gets through, name the layer that should have caught it and add that check here.
  - 11-09: the compiler accepted a program that overran on the model (an owner's HOLD completes
    up to ISSUE late). The rule cross-check should catch this, so every timing-rule change now gets
    a test that runs both sides of its boundary on the compiler and the model.

## 4. Core on the FPGA: the pass list (M2, Dec 13; the gate is Dec 15)

M2 is met when every row passes on the Basys 3 (`fpga/`) with a bitstream built from `main` at the
40 MHz sign-off clock. A row passes when the host reads the expected bytes, `VIOL` stays 0 and the
ERR LED stays off, 100 times in a row. Devices are 3.3 V; I2C has 2.2–4.7 kΩ pull-ups (architecture
§8). Speeds are the library's checked ones (`emu/protocols`, each `SPEC.space`).

| # | What | Roles | Speeds | Needs | Status (12-05) |
|---|---|---|---|---|---|
| F1 | Bring-up layers 1–5 (architecture §5): TESTMODE, host port, GPIO override, program SRAM, one engine | — | — | the board | 2–5 pass, 100 in a row; 1 is by hand |
| F2 | LOOPBACK: engines 0 and 1 in opposite roles, both ways, on the library's UART, SPI (modes 0–3), I2C write and I2C register read (ACK and NACK) | P0 and P1 | UART 115200 and 2.1 Mbaud; SPI 0.8 and 2 MHz; I2C 100 kHz, 385 kHz and 1 MHz | the board | passes: all 15 cases both ways, 100 times in a row (`bringup.py loopback --repeat 100`, 20 minutes), each engine's RX against the model's run of the same roles; `fpga/sim` runs that code through the bridge on 4 of them, both ways, with no pad driven |
| F3 | UART to and from a microcontroller (`bringup.py uart-tx`, `uart-rx`) | P0, P1 | 115200, 1 Mbaud | a microcontroller | not run on the board; `fpga/sim` runs both, `uart-rx` against a UART sender model |
| F4 | I2C controller: a register read with a repeated START (`i2c-read`), a write, and a NACK from an absent address | P0 | 100, 400 kHz | an EEPROM or sensor | not run on the board; `fpga/sim` runs `i2c-read` against an EEPROM model (ACK, and NACK at an absent address) |
| F5 | I2C target: a microcontroller writes and reads the chip as a device; the chip never stretches SCL (isa §4.3) | P1 | 100, 400 kHz | a microcontroller | not run on the board; `fpga/sim` runs `i2c-target` and `i2c-target-read` at 100 kHz against an I2C controller model (a write, a NACK at another address, a register read with a repeated START), every ACK checked, SCL never held low |
| F6 | SPI controller with CS: a flash's JEDEC ID (`spi-jedec`) in modes 0 and 3 | P0 | 1, 2 MHz | an SPI flash | not run on the board; `fpga/sim` runs `spi-jedec` in mode 0 against a flash model |
| F7 | SPI target with CS: a microcontroller as the controller | P1 | 1 MHz | a microcontroller | not run on the board; `fpga/sim` runs `spi-target` against an SPI controller model |
| F8 | Monitor: the chip follows F3–F7's links without driving, and reads the same bytes | MON | as the link | F3–F7's setups | not run on the board; `fpga/sim` runs `monitor` on a UART link from a sender model and on SPI and I2C links between two models, with the chip driving no pin |
| F9 | MEASURE L1: COND MEAS of a microcontroller's pulse width and response latency, within the profile's tolerance | P1, MON | 1 µs to 1 ms | a microcontroller | not run on the board (`bringup.py measure`); `fpga/sim` runs it against a pulse source on JB pin 1: 1, 10 and 100 us measured to the cycle (40, 400, 4000 clk). Response latency has no layer yet |
| F10 | Capture log, DBG_HALT and readback on an F3–F8 run | any | — | as that row | waits for D8 |
| F11 | Beyond Core: LOOPBACK with what the host reads after the run against the model (`bringup.py library`, `random`): co-sim's 15 two-engine cases, and `emu/gen`'s random two-party programs (the lines and bus families) | P0 and P1 | the library's co-sim speeds; drawn | the board | passes: the 30 library runs; 1,000 random programs in a row (16,000 register values, 883 RX words, 1,995 HALT cycles, one RX OVERFLOW the model expects) |
| F12 | Beyond Core: the fuzz unit (Novel), `emu/gen`'s fz programs with the unit set up over the host port (`bringup.py fuzz`), its findings, LFSR, status, staged message, corpus and bitmap against the model's | the fuzzing party on engine 0 | drawn | the board | fails on `main`'s RTL: two bugs (§5.8). A scratch build of `main` with #108 (devOps's fix for the second) and the one-line fix for the first passes 200 of 200 (659 `fz.next`, 192 findings, 184 saves). `all` and 300 random programs pass on it too (12-05). F12 passes on `main` once both fixes land |

## 5. Bugs each layer caught

For the writeup (§6). Compiled 12-03 from `docs/design/verification.md`, `decisions.md`, merged and open PR bodies and
comments, `.github/ci-failures.md`, the git history and the Delta review-thread summaries. Only
defects count (spec, model, compiler, RTL, flow, tests or the checks themselves), not features or
gaps closed by new tests. Rows are most significant first. "(open PR)" means the PR is not merged
yet. Where a doc names the layer that should have caught a bug, the row says so.

Shorthand: **OD** open-drain; **let-go** an engine holding an OD data line after a clocked transfer
until the next clock edge; **COND / HOLD / XFER** the wait, hold and transfer steps; **S** a lead
block's successor step; **MON** the monitor role; **"compiled"** the compiler accepted it with
every rule on.

### 1. Model tests and cross-role tests (pytest)

| Bug | How it showed up | PR |
|---|---|---|
| Compiler (T5-watch) rejected every I2C program whose target starts its followed START after the edge, though the sticky flag catches it | Building the library I2C in every role: nothing compiled | [#42](https://github.com/Parthiv191/JS-ASIC/pull/42) |
| R2-edge's level walk knew a clocked OD byte's let-go only for a ZERO source, so it rejected a valid repeated START and final STOP | The new I2C register-read library failed to compile | [#73](https://github.com/Parthiv191/JS-ASIC/pull/73) |
| Model: a clock follower waiting for its first edge (no max) wasn't idle, so runs never ended | New PS/2 model tests ran to the tick budget | [#103](https://github.com/Parthiv191/JS-ASIC/pull/103) (open PR) |

### 2. Rule coverage

| Bug | How it showed up | PR |
|---|---|---|
| The compiler raised `S-label`, `S-range` and `S-table`, which isa.md never named (spec and code out of step) | First run of `test_rule_coverage.py` | [#44](https://github.com/Parthiv191/JS-ASIC/pull/44) |

### 3. Co-sim (model against RTL)

| Bug | How it showed up | PR |
|---|---|---|
| RTL: the let-go tracker missed a launching edge in its take cycle, so SDA stayed low for good; compiled programs reach it | Per-cycle pin check: `pin 1: expected released, observed driven 0` in `test_cosim_cond_rise_stretch` | [#50](https://github.com/Parthiv191/JS-ASIC/pull/50) (fix), [#25](https://github.com/Parthiv191/JS-ASIC/pull/25), [#53](https://github.com/Parthiv191/JS-ASIC/pull/53) |
| Image format: an unused LINE slot on a remapped line's pin made a push-pull line OD, so HALT or an abort released it | New `test_od_release` pin check | [#24](https://github.com/Parthiv191/JS-ASIC/pull/24), [#25](https://github.com/Parthiv191/JS-ASIC/pull/25) |
| Model recorded 0 as every COND's trace value; the spec says the MEAS value. Escaped because no co-sim test had a COND with MEAS | devOps's co-sim cases on the clocked-XFER RTL | [#50](https://github.com/Parthiv191/JS-ASIC/pull/50), [#53](https://github.com/Parthiv191/JS-ASIC/pull/53) |
| Model drove gated lines at start-up (isa §2 says released) and disagreed with the RTL on an idle-0 line's first cycles | Co-sim `idle 0 start` test | [#16](https://github.com/Parthiv191/JS-ASIC/pull/16), [#17](https://github.com/Parthiv191/JS-ASIC/pull/17) |
| Model released a cpha-0 let-go in its completion cycle when another let-go was pending (inconsistent with its own rule) | devOps's co-sim on #50 | [#50](https://github.com/Parthiv191/JS-ASIC/pull/50), [#53](https://github.com/Parthiv191/JS-ASIC/pull/53) |
| isa §4.5 said a MARK with IRQ logs `IRQ(id)`; model and RTL log `MARK`, and no description could ask for IRQ | Adding the host-visible status comparison to co-sim | [#89](https://github.com/Parthiv191/JS-ASIC/pull/89), [#90](https://github.com/Parthiv191/JS-ASIC/pull/90) |

Not counted: co-sim's expected-fail tests tracked the RTL treating reserved codes as NOPs and giving
no branch pulse for ROLE_IF/JPIN ([#13](https://github.com/Parthiv191/JS-ASIC/pull/13),
[#14](https://github.com/Parthiv191/JS-ASIC/pull/14)), but the spec decided those after the RTL was
written ([#15](https://github.com/Parthiv191/JS-ASIC/pull/15)). Co-sim missed the RXDATA race
(section 6) because it read RX only after a run; it now polls during the run
([#94](https://github.com/Parthiv191/JS-ASIC/pull/94)).

### 4. Constrained-random programs (`emu/gen`) with the shrinker

Each was a program that compiled and then went wrong on the model. These are also the rule
cross-check's random half.

| Bug | How it showed up | PR |
|---|---|---|
| Rule gap (new rule R2-edge): a COND whose owner had left the line at the post-edge level makes no edge; followers hung, or read wrong data with no violation | 7 failures in the first 200 recipes, shrunk to a 1-bit XFER ending in 0 then a start bit | [#58](https://github.com/Parthiv191/JS-ASIC/pull/58) |
| An XFER on an OD line while the other party held it low (after a COND START) read 0 in every role, no violation | Only the `value` oracle saw it (I2C family) | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |
| A RAW SET 0 on SCL right after a COND STOP: the followers dropped the STOP and waited forever (new R1-bus confirm window) | I2C campaign, hang | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |
| A RAW pulse on SCL in a role block: followers took it as the next COND's edge, then logged EARLY | I2C campaign | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |
| Model: an engine that halted while its detector held a candidate kept the run from ever ending | I2C campaign | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |
| Two min bounds: a lead block's followed exit COND, and a START reached at `abort_pc` by an abort or bus exit, both needed min 0 (R3-lead, T5-abort) | Lead-block family: EARLY for an on-time owner | [#79](https://github.com/Parthiv191/JS-ASIC/pull/79) |
| Level walk ignored a leader that may be away while the owner runs on from S, so a RAW SET 0 made a stray START | Lead-block family, `bus` oracle | [#79](https://github.com/Parthiv191/JS-ASIC/pull/79) |
| Level walk didn't follow the others' bus exit into `abort_pc`, so a COND found its line already low on the second pass; hang | Lead-block family | [#79](https://github.com/Parthiv191/JS-ASIC/pull/79) |
| A HALT in a HOLD 0's slot (followers sampled a released line: LEVEL), and a HALT releasing SCL while an SDA let-go may still release (a STOP no COND made); both compiled on main | Plain bus programs | [#79](https://github.com/Parthiv191/JS-ASIC/pull/79) |
| Test helper: `runs_clean` couldn't see P1 and MON misreading, so two earlier tests passed on broken programs | The new bus oracle | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |

Should have caught earlier: #77 and #79 say every hole the reviews found in
[#73](https://github.com/Parthiv191/JS-ASIC/pull/73)–[#76](https://github.com/Parthiv191/JS-ASIC/pull/76)
and [#78](https://github.com/Parthiv191/JS-ASIC/pull/78) belonged to this layer, which didn't yet
draw plain bus drives, HALTs or lead blocks. The late COND STOP on a stretch lane (section 10, #83)
escaped it too: the generators don't draw clock stretching
([#84](https://github.com/Parthiv191/JS-ASIC/pull/84)).

### 5. Rule cross-check (accepted programs never break a timing rule on the model)

| Bug | How it showed up | PR |
|---|---|---|
| An idle-0 clock's start-up drive reached a follower in its XFER's start cycle when the clock owner ran a tick late; the follower finished an edge early and misread, no violation | The 2% SPI cross-check with each side slow | [#29](https://github.com/Parthiv191/JS-ASIC/pull/29) |

Escaped this layer: the HOLD completion rule in [#8](https://github.com/Parthiv191/JS-ASIC/pull/8)
(section 10). verification.md §3 names this layer as the one that should have caught it, and every
timing-rule change since runs both sides of its boundary on the compiler and the model.

### 6. Formal proofs (SymbiYosys)

| Bug | How it showed up | PR |
|---|---|---|
| RTL RXDATA race: a read starting at the high byte returned the head's high byte and popped the whole word; a push during a read of an empty RX gave the host 0x0000 and popped the word | `formal/host_fifo` (PDR) traces from reset on its first runs; found independently by devOps's 12-02 review | [#95](https://github.com/Parthiv191/JS-ASIC/pull/95) (open PR), [#94](https://github.com/Parthiv191/JS-ASIC/pull/94), [#83](https://github.com/Parthiv191/JS-ASIC/pull/83) |
| RTL, after #83's fix: the RXDATA snapshot outlives its frame (a cut read or unsent read-ahead), so a later read at 0x2033 returns a stale byte and pops a word the host never sees. Fix suggested in #94; not on main as of 12-03 | `formal/host_fifo` on main, under 2 min | [#94](https://github.com/Parthiv191/JS-ASIC/pull/94), [#95](https://github.com/Parthiv191/JS-ASIC/pull/95) |
| Verification's own first patch for the above left a stale "word taken" flag after a cut frame | `formal/host_fifo` | [#95](https://github.com/Parthiv191/JS-ASIC/pull/95) |
| The check itself: the first fetch proof passed vacuously (an optimisation turned the held symbolic address into a free x) | A planted bug got through | [#96](https://github.com/Parthiv191/JS-ASIC/pull/96) |
| The check itself: the bus detector's reference used an 8-bit age that wrapped at confirm 253 + 3; the RTL matched isa §4.7 | Proof failure traced to the reference | [#98](https://github.com/Parthiv191/JS-ASIC/pull/98) |

The host SPI, fetch and bus-detector proofs found no RTL bug.

### 7. Gate level (CI `gl_test`, `cosim_gl`)

| Bug | How it showed up | PR |
|---|---|---|
| Synthesis built the LANE byte write as a bit index, so writing LANE byte 1 cleared byte 0's clock flag. Latent since the LANE registers: RTL tests only wrote lane 0 byte 0 | Every hand-written clocked test failed at gate level | [#48](https://github.com/Parthiv191/JS-ASIC/pull/48) (fix), [#50](https://github.com/Parthiv191/JS-ASIC/pull/50) (run 43101189092) |
| (11-03, before PRs) Synthesis put the synchronous reset in front of the D pin, so a counter stayed X in simulation and never reset | `gl_test` failed 3 of 6 UART tests | commit [a200102](https://github.com/Parthiv191/JS-ASIC/commit/a200102) |

### 8. FPGA bring-up (Basys 3)

| Bug | How it showed up | PR |
|---|---|---|
| The fuzz unit's save writes a slot's LP entry with a zero-width replication (`fuzz.v`, `{(6 - PB){1'b0}}` with PB = 6). Yosys and Icarus drop it; Vivado sizes it wrong, so on the FPGA every save into an odd slot wrote the entry 2 bits up (length 17 at buffer 32 read back as length 4 at buffer 0), and later picks from that slot sent the wrong seed | `bringup.py fuzz`: exactly the 46 of 100 programs that save into an odd slot; a 10-line Vivado test reproduces it; a scratch build with the line rewritten passes them all | devOps fixing, asked in [#108](https://github.com/Parthiv191/JS-ASIC/pull/108) (FPGA only: the chip's flow is Yosys) |
| `src = FZ` before the first `fz.next` sent what the stream held: neither FZ_CTRL bit resets it, so after a clear the first byte is the last program's prefetched one and the rest come from staging's buffer (power-up garbage on silicon). The model, and now isa §4.6, read 0 | `bringup.py fuzz`: a program whose first frame sends `src = FZ` got a different byte each run, and zeroing staging's buffer from the host didn't change it | [#46](https://github.com/Parthiv191/JS-ASIC/pull/46) (the spec, isa §4.6), [#108](https://github.com/Parthiv191/JS-ASIC/pull/108) (the fix: passes on the board and in `fpga/sim`, open PR) |
| The board's random layer compared the chip with a model whose host read RX every tick; the board's host reads after the run, so a 9th word overflowed on the chip, as it should, but not in the model | Program 108 of the first 1,000-program board run (engine 1 RX 8 words and VIOL OVERFLOW, the model 9 and none) | [#46](https://github.com/Parthiv191/JS-ASIC/pull/46) |
| The test harness's UART-to-SPI bridge dropped about one byte in 170 in long frames | First board session, on layer 4's 2048-byte SRAM frames | [#46](https://github.com/Parthiv191/JS-ASIC/pull/46) |

The bridge should have been caught by `fpga/sim`, which sent only 32-byte frames; it now sends
2048. The RX one by the host tests, but their stand-in chip answers with the model's own state, so
it can't disagree: a test now pins the overflowing program. The two fuzz unit bugs got past every
simulation: co-sim starts each run from a chip reset with simulated SRAM reading 0, and gate level
runs Yosys's netlist, not Vivado's. The second reproduces in `fpga/sim` once two programs run back
to back, as the board runs them: that is now a test there, expected to fail until the fix.
That test went stale before any fix ran against it. #114 changed `emu/gen` after the test's pair was
picked, so the first program stopped being drawn and the test errored. One host test's case count
also fell below its limit. CI runs neither `fpga/sim` nor `host/`'s tests. A host test now pins the
pair against `emu/gen`. The repro raises an error rather than an assertion when its setup fails,
because expect_fail would accept an assertion as the expected failure.

### 9. Mutation testing (`emu/mutate.py`)

| Bug | How it showed up | PR |
|---|---|---|
| Compiler accepted a program with no final HALT; the model halts at the end, but the chip would run on through whatever the SRAM holds (new rule S-end) | The one real survivor among the engine's 142 | [#64](https://github.com/Parthiv191/JS-ASIC/pull/64), [#65](https://github.com/Parthiv191/JS-ASIC/pull/65) |
| Code reached only by an abort (after a HALT) got no T1/T2 timing check: an XFER rejected in the main loop compiled there | `analysis.py` survivors, first pass | [#68](https://github.com/Parthiv191/JS-ASIC/pull/68) |
| A step in a lead block on the other party's clock was timed from 0, not from the clock owner's start of S, so a bounded follower that times out compiled | A survivor first logged as equivalent; its review showed it real | [#69](https://github.com/Parthiv191/JS-ASIC/pull/69), [#72](https://github.com/Parthiv191/JS-ASIC/pull/72) |
| R2-edge's walk turned a let-go held on one path and pending on the other into "unknown", so a HOLD 1 raising SCL compiled and made a STOP | A surviving mutant was the fix | [#74](https://github.com/Parthiv191/JS-ASIC/pull/74) |
| R2-edge got gated lines wrong both ways: accepted a RAW SET 0 then COND FALL that hangs the follower, and rejected a clean loop | Reading `check_levels` before its mutation pass | [#70](https://github.com/Parthiv191/JS-ASIC/pull/70) |
| isa text let an unclocked owner's late bits share one cycle, and named only an edge the owner drives as a let-go's release | Tests for the third pass needed rules the spec didn't give | [#64](https://github.com/Parthiv191/JS-ASIC/pull/64) |
| The runner itself: rewriting with `ast.unparse` requoted strings, so the rule-coverage test failed every mutant and the `analysis.py` score read a false 100% | A 100% score treated as a red flag | [#67](https://github.com/Parthiv191/JS-ASIC/pull/67) |
| The runner itself: a time limit from one clean run classed most parallel survivors as hangs | First full run | [#62](https://github.com/Parthiv191/JS-ASIC/pull/62) |

Not counted: about 99 engine and 200 analysis survivors that were test gaps, now killed by tests.

### 10. Fresh-context code reviews

Most are reviews verification ran on its own PRs; #83's and the depth review are devOps's. Each
finding was reproduced on the model or in simulation unless marked.

| Bug | How it showed up | PR |
|---|---|---|
| R3-lead: ten holes in lead-block exits. Worst: an exit's clock edge launched the target's bit, so the target took the controller's next address as its own byte and the controller read its address back wrong, with no event; also deadlocks and parties a frame behind | Three reviews (4, 4, then 2 programs that compiled and failed). #79 says random programs should have caught them | [#78](https://github.com/Parthiv191/JS-ASIC/pull/78) |
| Library SPI/I2C: a STOP 2–14 cycles after a START replaced its candidate and hung the followers; after a NACK the controller popped data bytes as addresses (a write to 0x48 on the wire); idle-bus noise lost a transaction | Review of the protocols PR | [#42](https://github.com/Parthiv191/JS-ASIC/pull/42) |
| RTL: a COND STOP on a stretch lane with SCL as line 0 finished 3 cycles late; SOFT_RESET in an odd cycle let the engine restart and drive its pins for 2 cycles; the RXDATA race (also formal). By reading: a bus exit left `s_fwait` set; two ages unclamped | devOps's 12-02 review, reproduced in RTL simulation | [#83](https://github.com/Parthiv191/JS-ASIC/pull/83) |
| R2-edge's first version tracked only the doer's own drive: 8 accepted shapes hung or misread (another party pulling an OD line low, a repeated START while the ACK let-go holds SDA, a gated line released by a SELECT STOP, ...). The oracles also couldn't see bugs all roles share | Review of the random-programs PR | [#58](https://github.com/Parthiv191/JS-ASIC/pull/58) |
| An idle-0 line reads its pull-up's 1 when instruction 0 starts, so a clocked XFER at pc 0 read 3 or 7 for 6 with no violation (new rule T5-startup) | Review of the random-programs PR | [#59](https://github.com/Parthiv191/JS-ASIC/pull/59) |
| R2-edge's let-go walk: released at the edge itself, missed HOLDs and edges the owner didn't make, looped forever on 0-length steps, ignored RAW drives and short-H XFERs on SCL: STOPs with SCL high, or hangs | Three reviews of the I2C register-read PR | [#73](https://github.com/Parthiv191/JS-ASIC/pull/73) |
| Library I2C: the STOP pulled SDA low 2 cycles after SCL fell (breaks data hold; a slow SCL fall makes it a START); a target kept sending after an early NACK and lost the STOP; a stretching target misread without `stretch` | Same reviews | [#73](https://github.com/Parthiv191/JS-ASIC/pull/73) |
| Fuzzer tokens (bus-fuzzer §3): an SPI controller got no token from the device's reply, a follower got its own byte back, drift jitter looked like new behaviour; and an I2C target running `fz.end` after a bus exit missed the address and NACKed | Review of the FZ PR | [#57](https://github.com/Parthiv191/JS-ASIC/pull/57) |
| Spec flaw: with cpha 0 the let-go landed on the next step's bit-0 capture, silently corrupting a new owner's first bit; T3 missed parties holding a let-go | Review of the OD clocked-lane PR | [#31](https://github.com/Parthiv191/JS-ASIC/pull/31) |
| Clock stretching: launches moved SDA while SCL was high (false STOP, lost bits); a stretched HOLD shifted only its owner (false LEVEL); owner and followers timed out in different cycles | Review of the stretching PR | [#32](https://github.com/Parthiv191/JS-ASIC/pull/32) |
| Bus detector model: crash on an I2C repeated START; a shared SCL let both parties detect their own START; an ABORT step at `abort_pc` looped on bus exits; no MEAS on a stretch timeout | Review of the bus PR | [#33](https://github.com/Parthiv191/JS-ASIC/pull/33) |
| Lead blocks: an exit path could complete S for the others (a 1-bit S finished by the STOP's SCL pulse); a wrong T5-stall clause; an `only()` block could restart its roles alone; two legal programs rejected | Review of the lead-blocks PR | [#40](https://github.com/Parthiv191/JS-ASIC/pull/40) |
| Gated lines: a halted target held MISO through the next STOP; an idle-0 gated line's first rise was invisible; a master-owned gated line never released | Review of the gated-lines PR | [#39](https://github.com/Parthiv191/JS-ASIC/pull/39) |
| One let-go tracker per engine with two OD lanes: taking a let-go released SDA while SCL was high, a STOP (new rule R1-od-lane) | Review of the model answers PR | [#53](https://github.com/Parthiv191/JS-ASIC/pull/53) |
| Duplex: a clock line reused as data2 hung the followers; a clock owner on data2 whose FIFO wait T5-stall missed; a SHARED duplex that skipped analysis | Review of the duplex PR | [#30](https://github.com/Parthiv191/JS-ASIC/pull/30) |
| Clocked XFER: false TIMEOUTs on accepted programs; two re-base rules put cpha-1 edges H apart after a POP | Review of the clocked-XFER PR | [#29](https://github.com/Parthiv191/JS-ASIC/pull/29) |
| Compiler assumed an owner's HOLD completes on time, accepting `cond; hold; 3 nops; hold`, which overruns by 4 (the rule cross-check should have caught it) | Final review of the fetch-timing PR | [#8](https://github.com/Parthiv191/JS-ASIC/pull/8) |
| T5-stall accepted a bounded clocked XFER after a stall (followers time out) and skipped MON; the model's HALT released nothing (isa: OD lines released) | Review of the FIFO model PRs | [#19](https://github.com/Parthiv191/JS-ASIC/pull/19) |
| Lead block on the other party's clock: S shorter or another cpha, a stalling clock owner, a bounded exit STOP, and any late clock owner (first-edge drift) compiled and timed out | Reviews of the fix for #69's survivor | [#72](https://github.com/Parthiv191/JS-ASIC/pull/72) |
| SELECT: a COND RISE or RAW SET 1 on CS released the peripheral's gated line unseen and hung the controller; an idle-0 CS made a START at start-up; a RAW SET 1 at `abort_pc` raised CS mid-frame | Reviews of #70 and #71 | [#70](https://github.com/Parthiv191/JS-ASIC/pull/70), [#71](https://github.com/Parthiv191/JS-ASIC/pull/71) |
| I2C SDA with SCL high: `START; HOLD sda 1` and `COND RISE sda` made a STOP; also a HALT releasing SDA, an XFER with SCL as data, and MON's RAW (R3-raw-drive was enforced on push-pull lines only) | Review of #74, then #75's reviews | [#74](https://github.com/Parthiv191/JS-ASIC/pull/74), [#75](https://github.com/Parthiv191/JS-ASIC/pull/75) |
| A HOLD 1 on an OD line another party holds low (LEVEL); a SHARED HOLD owner starting late (OVERRUN); MON untimed on a SHARED HOLD; an owner's RAW in its HOLD's slot | Reviews of #75 and #76 | [#76](https://github.com/Parthiv191/JS-ASIC/pull/76) |
| A let-go met with a plain 0 drive gave the same stray STOP; 5 "equivalent" mutants were real test gaps; the `model_goes_wrong` helper missed a stray STOP | Review of the third mutation pass | [#74](https://github.com/Parthiv191/JS-ASIC/pull/74) |
| R1-bus confirm window and RAW-edge rule: a HOLD, lead-block steps, a lead step's start time and the doer's own followed steps were miscounted; three more RAW-edge cases | Three reviews of the I2C random-programs PR | [#77](https://github.com/Parthiv191/JS-ASIC/pull/77) |
| Lead-block level walk: the bus exit's state into `abort_pc`, an away leader's RAW in a block both run, the owner's halt at `abort_pc`; T5-abort for S's data owner; the bus oracle's sticky flags | Two reviews of the lead random-programs PR | [#79](https://github.com/Parthiv191/JS-ASIC/pull/79) |
| Formal host SPI proof weaker than claimed: MISO checked only at SCK rises (a 4-clk lag passed), a stale fetch address passed, bits lost before the synchronizers failed nothing | Two review rounds | [#88](https://github.com/Parthiv191/JS-ASIC/pull/88) |
| Tests that couldn't fail: 0xA5 reads the same reversed (hid MSB bugs), CHK/RESYNC cases changed nothing, registers never compared, a glitch assertion always true, a stale setting could switch gate-level trace checks off | Reviews of the co-sim and clocked-XFER PRs | [#16](https://github.com/Parthiv191/JS-ASIC/pull/16), [#25](https://github.com/Parthiv191/JS-ASIC/pull/25), [#29](https://github.com/Parthiv191/JS-ASIC/pull/29) |
| Planted RTL bugs in the pin map, line order and host-visible status survived every test; no random bus program actually had a lead block (a handoff said 4 did) | devOps's verification-depth review | [#84](https://github.com/Parthiv191/JS-ASIC/pull/84), [#89](https://github.com/Parthiv191/JS-ASIC/pull/89) |
| The board's fuzz layer set the unit up with FZ_CTRL's clear only, not its reset, so one program's findings, iteration count and IRQ carried into the next (co-sim starts each run from a chip reset) | Review of the FPGA host layers | [#46](https://github.com/Parthiv191/JS-ASIC/pull/46) |
| Layer 7's host layers loaded without SOFT_RESET, so one run's RX words and VIOL bits carried into the next (a stale word could pass `i2c-target-read` with no microcontroller); `fpga/sim`'s I2C controller model ignored data ACKs, so a chip that didn't ACK would pass where a real microcontroller stops; F5 said the chip stretches SCL, which isa §4.3 rules out | Review of the layer 7 host layers and models | [#118](https://github.com/Parthiv191/JS-ASIC/pull/118) |
| S-end's first version missed the empty program and rejected valid programs (walked all roles at once) | Review of the S-end PR | [#65](https://github.com/Parthiv191/JS-ASIC/pull/65) |
| A 65th seeded anchor state at `abort_pc` tripped the cap on a COND that re-anchors anyway (false rejection) | Review of the first analysis pass | [#68](https://github.com/Parthiv191/JS-ASIC/pull/68) |
| Mutation runner: a dropped keyword default shifted `desc.py`'s defaults in every mutant, plus three splice bugs | Review of the runner fix (checked all 6938 mutants) | [#67](https://github.com/Parthiv191/JS-ASIC/pull/67) |
| One mutant logged as equivalent wasn't (a 1-cycle CS pulse lost); isa §6 lacked the formulas the checker and tests use | Reviews of mutation passes | [#64](https://github.com/Parthiv191/JS-ASIC/pull/64), [#69](https://github.com/Parthiv191/JS-ASIC/pull/69) |
| v0 model and compiler (before PRs): a profile index 0 silently became IDLE, BR TO ran as BR NZ, an encode failure became a silent NOP; an OD owner stored what it sent, a timed-out follower logged OVERRUN forever, ABORT on an unclocked XFER did nothing | Two audits, 11-02 and 11-04 | commits [8456129](https://github.com/Parthiv191/JS-ASIC/commit/8456129), [06223f7](https://github.com/Parthiv191/JS-ASIC/commit/06223f7) |
| CI: only the gds job had a timeout, and a queued `main` run could be replaced, against what `gds.yaml` claimed | devOps's pipeline review | [#82](https://github.com/Parthiv191/JS-ASIC/pull/82) |

### 11. Held-out oracles (`tests/test_heldout.py`)

| Bug | How it showed up | PR |
|---|---|---|
| Library MDIO: the PHY's work between the STA's XFERs (its address check, the turnaround and data values, a monitor's header) outlasted a half period at a MAC's 2.5 MHz, so it answered a clock late and lost step for good. The compiler accepted it, as it checks a target only at the description's half period, 25 cycles by default (800 kHz) | Their STAs' drives into our PHY (12-05) | (this PR) |
| Library UART: the second of two stop bits ran during the first, so frames came a bit early | Their receivers flagged the short stop (12-04) | [#109](https://github.com/Parthiv191/JS-ASIC/pull/109) |
| Library PS/2: the device held DATA low for its start bit through the whole gap, and sent with CLK high for under 50 µs | Their host's decoder (12-04) | [#109](https://github.com/Parthiv191/JS-ASIC/pull/109) |
| Library DMX512: packets came every 584 µs, under E1.11's 1204 µs from BREAK to BREAK | Their fixture's decoder (12-04) | [#109](https://github.com/Parthiv191/JS-ASIC/pull/109) |
| Model: a run stopped as quiescent on the tick its last forced low ended, before the line came back, so a follower waiting for that rise never saw it. Mutation testing had made the fix as a mutant in [#62](https://github.com/Parthiv191/JS-ASIC/pull/62) and its review logged it as equivalent ("nothing changes but the tick count"): no test had a follower waiting on a forced low's end | Their I2C controller's STOP was missing from the decoded wire (12-05) | (this PR) |

### Other checks (outside the layers above)

| Bug | How it showed up | PR |
|---|---|---|
| Fuzzer spec: a 16-bit LFSR with one step per draw gave correlated draws, and the unit replayed ~5,200 mutations forever | devOps's fuzzer-model campaigns (unlock in 1 of 5 seeds) | [#34](https://github.com/Parthiv191/JS-ASIC/pull/34) |
| RTL: a waiting `src = FIFO` owner fell into the follower path | devOps's own RTL tests while building the FIFOs | [#38](https://github.com/Parthiv191/JS-ASIC/pull/38) |
| Fuzz unit RTL: a SLOT_META write in capture mode rescanned stale SRAM and could evict a pinned hang; `fz.next` at `abort_pc` sent a stale length byte; reset kept old findings; a FINDING read could silently return a stale word | devOps's fuzz-unit tests | [#100](https://github.com/Parthiv191/JS-ASIC/pull/100) (open PR) |
| Model lacked the OD owner readback isa §6 requires | devOps's independent reading of isa while building the RTL | [#14](https://github.com/Parthiv191/JS-ASIC/pull/14), [#18](https://github.com/Parthiv191/JS-ASIC/pull/18) |
| Flow: gds passed with 18 slew and 3 cap violations on the SRAM pins (checkers only warned); global-route overflow passed silently until made fatal, which then caught engine 0's congestion | Reading gds reports; the new overflow check | commit [8ae1587](https://github.com/Parthiv191/JS-ASIC/commit/8ae1587), [#10](https://github.com/Parthiv191/JS-ASIC/pull/10), [#13](https://github.com/Parthiv191/JS-ASIC/pull/13) |
| RTL: an OD owner's 1-bit XFER that drives and reads back in its start cycle ended at the wrong `tb` (unconfirmed: found during devOps's timing rework; how isn't recorded) | New test `test_xfer_od_late_single_bit` | [#14](https://github.com/Parthiv191/JS-ASIC/pull/14) |
| RTL: RAW EVT lost a flag set in its own start cycle, latent until the bus detector (unconfirmed: credited to a verification note; how it was found isn't recorded) | `test_raw_evt_same_cycle` fails on the old RTL | [#48](https://github.com/Parthiv191/JS-ASIC/pull/48), [#51](https://github.com/Parthiv191/JS-ASIC/pull/51) |
| Spec said `RAW DELAY n` needs n ≥ U while compiler, model and RTL all accept 1 (unconfirmed how found) | Spec relaxed to match | [#66](https://github.com/Parthiv191/JS-ASIC/pull/66) |

### Counts

A row can hold several closely related holes (for example #78's ten), so these count table rows.

| Layer | Bugs (rows) | Of which in the chip's RTL or flow |
|---|---|---|
| Model and cross-role tests | 3 | 0 |
| Rule coverage | 1 | 0 |
| Co-sim | 6 | 1 |
| Constrained-random programs | 10 | 0 |
| Rule cross-check (directed) | 1 | 0 |
| Formal | 5 | 2 |
| Gate level | 2 | 2 |
| FPGA | 4 | 2 (the fuzz unit: one in the FPGA flow only) |
| Mutation testing | 8 | 0 |
| Fresh-context reviews | 36 | 2 (#83, #82) |
| Held-out oracles | 5 | 0 |
| Other checks | 8 | 5 |
| **Total** | **89** | **14** |

Most finds are compiler timing and level rules (programs the compiler accepted that hung or misread
on the model), because the model and compiler were built and attacked first. The RTL bugs came from
co-sim's pin check, gate level, formal, one RTL review and devOps's own RTL tests.
