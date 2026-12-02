# Formal proofs (SymbiYosys)

Unbounded proofs of the chip's small blocks against reference models written apart from the RTL
(verification.md §1, "Formal proofs"). Each block has a folder with its properties
(`*_formal.sv`) and a SymbiYosys file (`*.sby`). The RTL in `src/` is read unchanged.

| Block | Proves | Status |
|---|---|---|
| `host_spi/` | `src/host_spi.v` against a model of the host frame (architecture §4), for any mode-0 host with SCK <= clk/8 and any memory: each `wr` carries its byte and address (auto-increment or pair), `rd` and `sent` pulse where the frame says with the right `sent_addr`, MISO carries every read byte's bits given the bus's 32-clk contract (and is stable for 3 clk before each SCK rise on a data bit), is 0 through CMD, ADDR and the dummy byte, and `frame_end` follows CS | proven (12-02) |

**How each proof is built.**
- **The memory is symbolic.** One address `A` and byte `V` start anywhere and hold, so a property
  about the byte at `A` covers every address and value.
- **The proof is k-induction (yices, depth 12) and takes seconds.** Helper invariants tie the
  block's internal state to the reference's: counters, phases, addresses, and the byte on MISO.
  They also cover the timing that makes the bus contract hold. A byte's 8 SCK rises take
  >= 63 clk, so its address has settled when the next byte is latched. The invariants are proven
  with the rest, and they make the proof inductive. They read internal signals by hierarchical
  reference, so the frontend is slang (`read_slang`).
- **Reach tasks** guard against a vacuous pass. A proof can pass when its assumptions rule out
  the cases it names. Each `reach_*` task asserts that one such case never happens, and must
  FAIL: PDR finds the trace at any depth. The tasks are marked `expect fail`, so sby succeeds only
  when the proofs pass and every reach trace is found.
- **Planted bugs** show the properties are tight enough. With the helper invariants left out
  (`NO_HELPERS`), so that only the black-box properties count, PDR finds a trace for each of six
  planted host_spi bugs:
  - pair mode toggling bit 1 instead of bit 0;
  - a written byte losing its last bit;
  - `sent_addr` taking the next address;
  - the dummy byte carrying data;
  - `frame_end` on CS assert instead of deassert;
  - no `rd` after ADDR_L.
- **One thing to watch for:** slang drops `(* anyconst *)` and doesn't parse `$anyconst`. For a
  symbolic constant, use a register with no initial value that keeps its value.

## Running
Needs YosysHQ's OSS CAD Suite: yosys with its slang plugin, yosys-abc, sby, yices. On Windows,
unpack a release at least two weeks old and put its `bin` and `lib` first on PATH. Then, from a
block's folder:

```sh
sby -f host_spi.sby            # every task; exit 0 when each ends as expected (about a minute)
sby -f host_spi.sby prove      # one task
```
