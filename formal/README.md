# Formal proofs (SymbiYosys)

Unbounded proofs of the chip's small blocks against reference models written apart from the RTL
(verification.md §1, "Formal proofs"). Each block has a folder with its properties
(`*_formal.sv`) and a SymbiYosys file (`*.sby`). The RTL in `src/` is read unchanged.

| Block | Proves | Status |
|---|---|---|
| `host_spi/` | `src/host_spi.v` against a model of the host frame (architecture §4). Each SCK rise the host makes in a frame reaches host_spi as one rise with the host's MOSI bit, so the reference reads the bytes the host sent. Each `wr` carries its byte and address (auto-increment or pair). `rd` pulses where the frame says, and in a read `addr` holds the next byte to fetch from its `rd` through the byte (project.v decodes it 4 clk after `rd`). `sent` pulses after each read byte's last bit, with its `sent_addr`. `tx_valid` and `tx_addr` name the byte shifting out. MISO, on every cycle of a frame, is 0 through CMD, ADDR and the dummy byte, then carries each read byte's bits. `frame_end` follows CS | proven (12-02) |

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

## Running
Needs YosysHQ's OSS CAD Suite: yosys with its slang plugin, yosys-abc, sby, yices. On Windows,
unpack a release at least two weeks old and put its `bin` and `lib` first on PATH. Then, from a
block's folder:

```sh
sby -f host_spi.sby            # every task; exit 0 when each ends as expected (a few minutes)
sby -f host_spi.sby prove      # one task
```
