# Formal proofs (SymbiYosys)

Unbounded proofs of the chip's blocks against reference models written apart from the RTL
(verification.md §1, "Formal proofs"). Each block has a folder with its properties
(`*_formal.sv`) and a SymbiYosys file (`*.sby`). The RTL in `src/` is read unchanged.

| Block | Proves | Status |
|---|---|---|
| `host_spi/` | `src/host_spi.v` against a model of the host frame (architecture §4). Each SCK rise the host makes in a frame reaches host_spi as one rise with the host's MOSI bit, so the reference reads the bytes the host sent. Each `wr` carries its byte and address (auto-increment or pair). `rd` pulses where the frame says, and in a read `addr` holds the next byte to fetch from its `rd` through the byte (project.v decodes it 4 clk after `rd`). `sent` pulses after each read byte's last bit, with its `sent_addr`. `tx_valid` and `tx_addr` name the byte shifting out. MISO, on every cycle of a frame, is 0 through CMD, ADDR and the dummy byte, then carries each read byte's bits. `frame_end` follows CS | proven (12-02) |
| `fetch/` | Engine 0's fetch (isa §4.0) on the whole chip: column 1, its port shared with the host (`mem_port` in project.v), and the prefetch register. **F1:** engine 0 reads column 1 only on its own cycles (`ph` = 0). **F2:** every instruction starts with the word column 1 holds at its pc. **F3:** no instruction is skipped or repeated: each start's pc is 0 after RUN, `abort_pc` after an abort, or else the successor the last instruction presented, and a word is fetched between any two starts. This holds for every step timing and branch outcome, and with the host reading column 1 while the engine runs | proven (12-02) |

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

### fetch
**What is assumed.**
- **The host's pins are free.** It writes and reads column 1, the tables, RUN and SOFT_RESET in
  any order and at any speed, and it reads column 1 while the engine runs.
- **What decides when an instruction starts and where control goes next is free.** `fetch.sby`
  cuts these out of `engine.v`:
  - the step timing (`busy`, `skip`, the POP stall);
  - the branch outcomes (`taken`, ROLE_IF's `in_role`, RAW JPIN's pin);
  - aborts, at any cycle while running.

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
  proven with the rest. PDR alone didn't converge.
- **Reach tasks**, each expected to fail, show that these cases happen:
  - an instruction starts at A;
  - the first start after an abort is at A;
  - a fetch shares its cycle with a host read of column 1, and its start is at A;
  - a branch is taken;
  - the first start after RUN rises is at A.
- **Planted bugs.** With the helper invariants left out (`NO_HELPERS`), so that only F1–F3 count,
  each of these four fails the property named:
  - the prefetch register loading a clk early (F2);
  - the host's column-1 read winning the SRAM port over a fetch (F2, BMC at depth 140: PDR spent
    its time on the proof);
  - a fetch on the other phase (F1);
  - RUN starting at address 1 (F3).

  Two more plants turned out harmless in this design, so they are equivalent mutants, not misses:
  - **Not dropping an aborted step's successor.** `abort_pend` blocks every start until
    `abort_pc`'s word has replaced it.
  - **Not clearing `pf_valid` at a start.** Every start fetches its successor (HALT and ILLEGAL
    halt instead), and the successor lands on the next, non-own clk.

## Running
Needs YosysHQ's OSS CAD Suite: yosys with its slang plugin, yosys-abc, sby, yices. On Windows,
unpack a release at least two weeks old and put its `bin` and `lib` first on PATH. Then, from a
block's folder:

```sh
sby -f host_spi.sby            # every task; exit 0 when each ends as expected (a few minutes)
sby -f host_spi.sby prove      # one task
sby -f fetch.sby               # about a minute
```
