# Formal proofs (SymbiYosys)

Unbounded proofs of the chip's blocks against reference models written apart from the RTL
(verification.md §1, "Formal proofs"). Each block has a folder with its properties
(`*_formal.sv`) and a SymbiYosys file (`*.sby`). The RTL in `src/` is read unchanged.

| Block | Proves | Status |
|---|---|---|
| `host_spi/` | `src/host_spi.v` against a model of the host frame (architecture §4). Each SCK rise the host makes in a frame reaches host_spi as one rise with the host's MOSI bit, so the reference reads the bytes the host sent. Each `wr` carries its byte and address (auto-increment or pair). `rd` pulses where the frame says, and in a read `addr` holds the next byte to fetch from its `rd` through the byte (project.v decodes it 4 clk after `rd`). `sent` pulses after each read byte's last bit, with its `sent_addr`. `tx_valid` and `tx_addr` name the byte shifting out. MISO, on every cycle of a frame, is 0 through CMD, ADDR and the dummy byte, then carries each read byte's bits. `frame_end` follows CS | proven (12-02) |
| `host_fifo/` | The host port's FIFO paths, TXDATA and RXDATA (architecture §4), on the whole chip: `src/project.v` with `host_spi.v` and `engine.v`. **RXDATA:** RX pops only as a high byte finishes, and the word it pops is the word the host got, low byte and high byte. A read that pops nothing returned 0, and RX had no word for its low byte when that was fetched. RX keeps its order. **TXDATA:** only an accepted high-byte write pushes, and it pushes {that byte, the last low byte written}. A high-byte write while TX is full sets `host_err`. TX keeps its order | **fails on `main`** (12-02): #83 fixed the RXDATA race, but its snapshot outlives its frame (below). With #94's follow-up patch, PDR finds no counterexample through frame 146 and every reach task fails as it must; the unbounded proof needs helper invariants |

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
  #94 has a follow-up patch.

**The AIG.** PDR reads an AIG, so `host_fifo.sby` bit-blasts the design itself.
- **First, a register with no initial value becomes one with any initial value**
  (`formalff -ff2anyinit`, sby's own order).
- **No optimisation pass may run before that.** `opt_dff` folds a held register with no initial
  value into an x, which a later `setundef` frees on every cycle. A symbolic constant then stops
  being constant, and a proof can pass vacuously: in the fetch proof, a planted bug got through.

## Running
Needs YosysHQ's OSS CAD Suite: yosys with its slang plugin, yosys-abc, sby, yices. On Windows,
unpack a release at least two weeks old and put its `bin` and `lib` first on PATH. Then, from a
block's folder:

```sh
sby -f host_spi.sby            # every task; exit 0 when each ends as expected (a few minutes)
sby -f host_spi.sby prove      # one task
sby -f host_fifo.sby           # fails on main's RTL until the RXDATA fix (#94)
```
