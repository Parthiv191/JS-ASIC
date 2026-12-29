# Testbench

cocotb tests for `tt_um_prot_emu_SAP`, wrapped by `tb.v`; `make` runs the modules in the
Makefile's `COCOTB_TEST_MODULES`. See the
[Tiny Tapeout testing guide](https://tinytapeout.com/hdl/testing/) for background.

| Module | Checks |
|---|---|
| `test.py` | bring-up layers 1-4 (architecture §5) through the pins: TESTMODE and pads, host SPI, GPIO override and LOOPBACK, SRAM through the host |
| `test_engine.py`, `test_engine1.py` | layers 5 and 6: engine 0 running a program from column 1; engine 1 and LOOPBACK between the engines |
| `test_timed.py`, `test_clocked.py` | timed steps (isa §4.1-4.3) and clocked XFER, with their violations |
| `test_bus.py` | the bus (isa §4.7): the detector, also across a debug stop, COND START/STOP, bus exits, gated lines |
| `test_codec.py` | the CODEC lanes (isa §4.10) and the SE0 bus (§4.7) directed and against the model; in a build without them (`make CODEC=0`), that their bits do nothing |
| `test_accept_codec.py` | the CODEC lanes and the SE0 bus again, written from the spec before its author saw the hardware or the model (`accept_ref.py`: the programs, their references, and which statement each asks; `python accept_model.py` runs them on the Python model). The Makefile's `CODEC` says whether the chip has the lanes, and the test fails if it disagrees |
| `test_fifo.py` | the FIFOs (isa §1, §4.9): PUSH, POP, XFER to and from a FIFO, TXDATA and RXDATA |
| `test_host_regs.py`, `test_host_path.py` | register map and reset rules; the host read path and column 2's clients |
| `test_capture.py` | the capture writer (isa §7) |
| `test_fz.py` | FZ ops with no fuzz unit (isa §4.6) |
| `test_crc.py` | the CRC unit (isa §4.4), and CRC as ILLEGAL without it (`make CUT=crc`) |
| `test_accept_crc.py` | the CRC unit again, written from the spec before its author saw the hardware or the model (`accept_ref.py`: the references, and which statement each test asks) |
| `test_fuzz.py`, `test_fuzz_gl.py` | the fuzz unit against `toolchain/emu/fuzz/unit.py`: draw for draw at RTL; through the host port and pins (also at gate level) |
| `test_debug.py` | the Plus debug commands (architecture §5); in a build without some of them (`make DBG=<bits>`), that the ones left out do nothing |
| `test_chaos.py` | random host activity during a run |
| `test_can_bus.py` | not in the list: `make BENCH=can` builds three chips on one CAN bus (`can_bus.v`) in place of `tb.v` and runs it alone. The library's `can` sends, acknowledges, monitors, loses arbitration, waits for a busy bus and stops at an error flag |
| `test_inv.py` | runs last: fails if any `tb.v` invariant fired |

`chip.py` holds the shared helpers.

`reset()` holds `rst_n` low for 10 cycles. The design releases its reset two
clocks after `rst_n` rises (`src/project.v`).

## SRAM models

`sram/` holds the IHP PDK's behavioural models of the SRAM macro; see
[sram/README.md](sram/README.md). The Makefile adds them and `-DFUNCTIONAL` to
both RTL and gate-level runs.

## How to run

Set up `.venv` with the setup line in the [README](../README.md). Then, from this folder (CI runs this with Icarus):

```sh
export PATH=$PWD/../.venv/bin:$PATH
make -B COCOTB_TEST_MODULES=test,test_inv   # one suite, then the invariant check
make -B                                     # every suite
python check_results.py results.xml         # make passes a run where no test ran; this fails it
make BENCH=can                              # three chips on one CAN bus: test_can_bus.py
make -B SIM=verilator EXTRA_ARGS=--timing   # Verilator needs --timing for the models' delays
```

cocotb needs Verilator 5.036 or later. Ubuntu 24.04's package is 5.020, which it refuses.

Gate-level simulation needs a netlist and the PDK's cell models:

1. Download the `tt_submission` artifact of a `gds` run (`gh run download <run-id> -n tt_submission`;
   gds is skipped on branches that change no hardware, so take a run from `main` or a hardware branch)
   and copy its `tt_um_prot_emu_SAP.v` to `gate_level_netlist.v` (gitignored).
2. Point `PDK_ROOT` at a directory holding
   `ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/{sg13cmos5l_stdcell.v,sg13cmos5l_udp.v}`
   and `ihp-sg13cmos5l/libs.ref/sg13cmos5l_io/verilog/sg13cmos5l_io.v`,
   from the IHP-Open-PDK revision in [sram/README.md](sram/README.md).

```sh
make -B GATES=yes PDK_ROOT=/path/to/pdk
```

Use Icarus for gate-level runs. It is 4-state, so it shows X propagation that
Verilator's 2-state simulation hides. CI's `gl_test` job does the same.

CI splits the slow suites (`gl_test`, `cosim_gl`, `test_fuzz`, `test16`) into shards with
[shard.py](shard.py): shard `k` of `N` (`k` from 0, the matrix entry minus 1) runs every Nth test,
then `test_inv` (`cosim_gl` has none: its invariant test skips at gate level). To rerun a failed shard:

```sh
COCOTB_SHARD=2/8 make -B GATES=yes PDK_ROOT=/path/to/pdk COCOTB_TEST_MODULES=<the Makefile's list, with shard before test_inv>
```

If you wish to save the waveform in VCD format instead of FST format, edit tb.v
to use `$dumpfile("tb.vcd");` and then run:

```sh
make -B FST=
```

This will generate `tb.vcd` instead of `tb.fst`.

## How to view the waveform file

Using GTKWave

```sh
gtkwave tb.fst tb.gtkw
```

Using Surfer

```sh
surfer tb.fst
```
