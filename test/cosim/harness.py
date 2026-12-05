"""Runs one model replay against the chip and fails on the first difference (README.md).

RTL: the trace-port pulses, the pins every cycle, then r0-r7, the FIFOs and the status the host
reads (VIOL, FIRST_VIOL, IRQ_ID, and the ERR and IRQ pins). Gate level
(COSIM_GATES=1, set by `make GATES=yes`): synthesis removes the trace port, so the pins, r0-r7 and
the FIFOs."""
import os
from dataclasses import replace
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))                  # devOps's chip.py (imported, not edited)
sys.path.insert(0, str(HERE.parents[1] / "toolchain"))

import cocotb  # noqa: E402
from cocotb.triggers import ClockCycles, RisingEdge  # noqa: E402

from chip import (E_EVT, E_FIFO_COUNTS, E_FV_KIND, E_FV_PC, E_IRQ_ID, E_NOW, E_PC, E_ROLE, E_RXDATA, E_TB,  # noqa: E402
                  E_TXDATA, E_VIOL, ENG0, RUN, Host, eng_read, get_reg, reset)
from emu.cosim import (ACT_FROM, MASK24, Mismatch, PinMismatch, Replay, act, compare, compare_pins, cut,  # noqa: E402
                       expected, pins, status)
from emu.isa import NUM_REGS, Role  # noqa: E402

from monitor import Monitor  # noqa: E402

GATES = os.environ.get("COSIM_GATES") == "1"

# Rising edges from the Monitor's start (just before the RUN write) to the edge that ends s0 (the
# cycle with now = 0). It depends on chip.py's SPI timing and the RTL's RUN path; every RTL run
# checks it against the engine's `run` input and tr_now, every run against ACT (README §1).
RUN_S0 = 263

# The gaps (clk) between the RXDATA reads of a polling host, in turn, so its reads meet the
# engine's pushes at many phases. A read is one pair-mode word: about 400 clk with chip.py's host.
POLL_GAPS = (0, 37, 101, 13, 211, 59)


class CosimMismatch(AssertionError):
    """A co-sim failure. `mismatch` is the first differing pulse, `pin` the first differing pin
    cycle; both are None when the alignment or the registers read back after the run differ."""

    def __init__(self, text: str, mismatch: Mismatch | None = None, pin: PinMismatch | None = None):
        super().__init__(text)
        self.mismatch, self.pin = mismatch, pin


def _source(rep: Replay, pc_set) -> list[str]:
    return [f"  pc {pc}: {rep.image.debug.get(pc, '?')}" for pc in sorted(pc_set)]


def report(m: Mismatch, rep: Replay) -> str:
    pcs = {p.pc for p in (m.expected, m.observed) if p is not None}
    return "\n".join([str(m), *_source(rep, pcs), "  waveform: test/cosim/tb.fst"])


def pin_report(m: PinMismatch, rep: Replay) -> str:
    """A drive on the wire in tick t was made in cycle t - 1: name the instruction running then."""
    starts = [pc for pc, now in rep.trace.engines[rep.engine].starts if now <= m.tick - 1]
    made = [f"  made in cycle {m.tick - 1}, by the instruction at", *_source(rep, starts[-1:])] if starts else []
    return "\n".join([str(m), *made, "  waveform: test/cosim/tb.fst"])


def _check_alignment(mon: Monitor) -> None:
    errs = []
    if not GATES:
        if mon.run_edge != RUN_S0:
            errs.append(f"s0 ended at edge {mon.run_edge}, not RUN_S0 = {RUN_S0}")
        elif mon.bad_now is not None:
            errs.append("tr_now is not the tick in a running cycle: (tick, tr_now) = %s" % (mon.bad_now,))
    k = RUN_S0 + ACT_FROM  # the edge that ends the cycle with now = ACT_FROM
    first = mon.act.find(1) + 1
    if first != k:
        errs.append(f"ACT first read 1 at edge {first or None}, not {k} (now = {ACT_FROM})")
    if errs:
        raise CosimMismatch("co-sim alignment (README §1):\n  " + "\n  ".join(errs))


def _check_build(dut) -> None:
    """COSIM_GATES must match the build: a stale COSIM_GATES=1 on RTL would skip the trace."""
    rtl = hasattr(dut.user_project, "u_eng0")
    if rtl == GATES:
        raise RuntimeError(f"COSIM_GATES={int(GATES)}, but the design {'has a' if rtl else 'has no'} "
                           "trace port: run make, or make GATES=yes for the netlist")


async def _poll(dut, host: Host, got: list[int], stop: list[bool]) -> None:
    """Read RXDATA a word at a time until `stop`, whether or not RX holds a word."""
    k = 0
    while not stop:
        b = await host.read(ENG0 + E_RXDATA, 2, pair=True)
        got.append(b[0] | b[1] << 8)
        await ClockCycles(dut.clk, 1 + POLL_GAPS[k % len(POLL_GAPS)])
        k += 1


def _check_polled(polled: list[int], pops: int, rx: list[int]) -> None:
    """architecture §4: each RXDATA read returns the head word and pops it, or 0 and pops nothing
    (RX empty when its low byte was read). So the host's reads, less the empty ones, are the first
    `pops` words the model pushed, in order. A real 0 word reads like an empty one; programs that
    poll push few."""
    if not 0 <= pops <= len(rx) or [w for w in polled if w] != [w for w in rx[:pops] if w]:
        raise CosimMismatch(f"RXDATA read while the engine ran: the host got {[hex(w) for w in polled]} "
                            f"and RX popped {pops} words; the model pushed {[hex(w) for w in rx]}")


async def _check_status(dut, host, rep: Replay, fuzz_irq: bool = False, trace=None) -> None:
    """What the host sees after the run (isa §7, architecture §4): VIOL, FIRST_VIOL, IRQ_ID and EVT
    over the host port, and the ERR (uo_out[2]) and IRQ (uo_out[1]) pins. Nothing clears them in a
    run. `fuzz_irq`: the fuzz unit raised its IRQ bit (a finding), which the IRQ pin ORs in.
    `trace`: the model run to compare with, if not `rep`'s (a cut one, after a RUN stop)."""
    trace = rep.trace if trace is None else trace
    want = status(trace, rep.engine, rep.image)
    want = replace(want, irq=want.irq or fuzz_irq)
    want_evt = trace.engines[rep.engine].evt
    got_evt = await eng_read(host, E_EVT)
    got_viol = await eng_read(host, E_VIOL, 2)
    got_irq_id = await eng_read(host, E_IRQ_ID, 2)
    got_first = (await eng_read(host, E_FV_PC, 2), await eng_read(host, E_FV_KIND)) if got_viol else None
    uo = int(dut.uo_out.value)
    got_pins = ((uo >> 2) & 1, (uo >> 1) & 1)
    errs = []
    if got_viol != want.viol:
        errs.append(f"VIOL {got_viol:#06x}, the model {want.viol:#06x}")
    if want.first is not None and got_first != want.first:
        errs.append(f"FIRST_VIOL (pc, kind) {got_first}, the model {want.first}")
    if want.irq and got_irq_id != want.irq_id:
        errs.append(f"IRQ_ID {got_irq_id:#05x}, the model {want.irq_id:#05x}")
    if got_pins != (int(want.err), int(want.irq)):
        errs.append(f"(ERR, IRQ) pins {got_pins}, the model {(int(want.err), int(want.irq))}")
    if got_evt != want_evt:
        errs.append(f"EVT {got_evt:#06x}, the model {want_evt:#06x}")
    if errs:
        events = [(ev.kind, ev.pc, ev.cycle) for ev in trace.engines[rep.engine].events]
        raise CosimMismatch("status after the run differs:\n  " + "\n  ".join(errs) + f"\n  model events: {events}")

async def _stopped(dut, host: Host, mon: Monitor, rep: Replay, stop_at: int, margin: int) -> int:
    """A RUN stop mid-run (architecture §4's RUN row): the host writes RUN 0 once the model tick
    `stop_at` has passed, and everything is compared with the model run cut after the last cycle
    the engine ran (`emu.cosim.cut`): the pulses up to it, the pins (released from the first
    stopped cycle on), ACT, and what the host reads after it: r0-r7, the FIFOs, VIOL, FIRST_VIOL,
    IRQ_ID, EVT, PC, NOW and TB."""
    while mon.tick < stop_at:
        await RisingEdge(dut.clk)
    await host.write(RUN, [0])
    for _ in range(margin):
        await RisingEdge(dut.clk)
    mon.stop()
    _check_alignment(mon)
    first = 1 - RUN_S0  # edge 1's tick
    # ACT(t) is the running state of cycle t - 1 (architecture §8): its last 1 is the tick after the
    # last running cycle, the tick the cut model run ends at
    on = [first + k for k, a in enumerate(mon.act) if a]
    if not on:
        raise CosimMismatch("ACT never read 1")
    end = on[-1]
    if end % 2:
        raise CosimMismatch(f"the first stopped cycle has tick {end}: a RUN write takes effect on a ph = 0 cycle, an even tick (isa §4.0)")
    if not GATES and mon.last_running is not None and mon.last_running + 1 != end:
        raise CosimMismatch(f"the engine last ran in tick {mon.last_running}, but ACT last read 1 at tick {end}")
    et_full = rep.trace.engines[rep.engine]
    if et_full.halt_cycle is not None and end > et_full.halt_cycle or end >= rep.trace.ticks:
        raise ValueError(f"stop_at {stop_at}: the stop landed at tick {end}, after the model's run ended "
                         f"(HALT {et_full.halt_cycle}, {rep.trace.ticks} ticks)")
    c = cut(rep, end)
    if not GATES:
        m = compare(expected(c.trace, rep.engine), mon.pulses)
        if m is not None:
            raise CosimMismatch(f"after a RUN stop at tick {end}:\n" + report(m, rep), m)
    # pins: the model's up to the stop (the last running cycle's drive is on the wire in tick end),
    # then every line released
    want = pins(c.trace, rep.engine, range(first, end + 1))
    pm = compare_pins(want, mon.pins[:len(want)], first)
    if pm is not None:
        raise CosimMismatch(f"after a RUN stop at tick {end}:\n" + pin_report(pm, rep), pin=pm)
    held = [(first + k, oe) for k, (oe, _) in enumerate(mon.pins) if first + k > end and oe]
    if held:
        raise CosimMismatch(f"RUN stopped the engine after tick {end - 1}, but it still drives pins "
                            f"(tick, uio_oe) {held[0]}")
    want_act = [int(ACT_FROM <= first + k <= end) for k in range(len(mon.act))]
    bad = next((k for k, (w, g) in enumerate(zip(want_act, mon.act)) if w != g), None)
    if bad is not None:
        raise CosimMismatch(f"ACT differs at tick {first + bad}: expected {want_act[bad]}, observed {mon.act[bad]}")
    et = c.trace.engines[rep.engine]
    errs = []
    got = [await get_reg(host, i) for i in range(NUM_REGS)]
    if got != et.regs:
        errs += [f"r{i}: {g:#06x}, the model {w:#06x}" for i, (w, g) in enumerate(zip(et.regs, got)) if w != g]
    counts = await eng_read(host, E_FIFO_COUNTS)
    tx_left, rx_n = counts & 0x7, counts >> 4
    if (tx_left, rx_n) != (et.tx_left, len(et.rx)):
        errs.append(f"FIFO counts TX {tx_left}, RX {rx_n}; the model TX {et.tx_left}, RX {len(et.rx)}")
    elif rx_n:
        b = await host.read(ENG0 + E_RXDATA, 2 * rx_n, pair=True)
        words = [b[2 * i] | b[2 * i + 1] << 8 for i in range(rx_n)]
        if words != et.rx:
            errs.append(f"RX {[hex(w) for w in words]}, the model {[hex(w) for w in et.rx]}")
    # PC: the last instruction that started; NOW: the tick after the last running cycle (architecture §4)
    pc = et.starts[-1][0] if et.starts else 0
    for name, off, want_v in (("PC", E_PC, pc), ("NOW", E_NOW, end & MASK24), ("TB", E_TB, c.tb & MASK24)):
        got_v = await eng_read(host, off, 2 if off == E_PC else 3)
        if got_v != want_v:
            errs.append(f"{name} {got_v:#x}, the model {want_v:#x}")
    if errs:
        raise CosimMismatch(f"after a RUN stop at tick {end} (the last running cycle {end - 1}):\n  "
                            + "\n  ".join(errs))
    await _check_status(dut, host, rep, trace=c.trace)
    dut._log.info(f"co-sim: a RUN stop at tick {end} (asked at {stop_at}): {'' if GATES else 'pulses, '}pins, ACT, "
                  f"r0-r7, the FIFOs, PC, NOW, TB and the status match the model cut there "
                  f"({len(et.rx)} RX words; the full run has {rep.trace.ticks} ticks)")
    return end


async def cosim(dut, rep: Replay, role: Role, margin: int = 64, sample2: bool = False,
                poll_rx: bool = False, before_run=None, after_run=None, fuzz_irq: bool = False,
                stop_at: int | None = None) -> int | None:
    """`sample2` also compares a duplex MON's data2 samples (tr_sample2, architecture §5).
    `stop_at`: the host writes RUN 0 once tick `stop_at` has passed (`_stopped`); returns the tick
    after the last running cycle.
    `poll_rx`: the host reads RXDATA throughout the run, as a host streaming RX would.
    `before_run(host)` runs after the reset, before the image is loaded; `after_run(host)` after
    every other check, and returns a list of what differs (the fuzz unit's state, fz.py).
    `fuzz_irq`: the model's fuzz unit logged a finding, so the IRQ pin is high too."""
    _check_build(dut)
    await reset(dut)
    dut.uio_in.value = rep.stimulus[0]
    host = Host(dut)
    if before_run is not None:
        await before_run(host)
    for addr, data in rep.image.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(role)])
    if rep.tx:  # the model pushes them at tick 0; RUN keeps the TX FIFO (architecture §4)
        await host.write(ENG0 + E_TXDATA, [b for w in rep.tx for b in (w & 0xFF, w >> 8)], pair=True)
    et = rep.trace.engines[rep.engine]
    if poll_rx and any(e.kind == "OVERFLOW" for e in et.events):
        raise ValueError("poll_rx: the model's RX overflows, which a polling host would prevent")
    mon = Monitor(dut, rep.stimulus, RUN_S0, GATES, sample2=sample2)
    await host.write(RUN, [1])
    if stop_at is not None:
        return await _stopped(dut, host, mon, rep, stop_at, margin)
    polled: list[int] = []
    stop: list[bool] = []
    poller = cocotb.start_soon(_poll(dut, host, polled, stop)) if poll_rx else None
    while mon.tick <= rep.trace.ticks + margin:
        await RisingEdge(dut.clk)
    if poller is not None:
        stop.append(True)
        await poller
    mon.stop()
    _check_alignment(mon)
    if not GATES:
        m = compare(rep.expected, mon.pulses)
        if m is not None:
            raise CosimMismatch(report(m, rep), m)
    first = 1 - RUN_S0  # edge 1's tick
    want = pins(rep.trace, rep.engine, range(first, first + len(mon.pins)))
    pm = compare_pins(want, mon.pins, first)
    if pm is not None:
        raise CosimMismatch(pin_report(pm, rep), pin=pm)
    # ACT every cycle: at gate level the only view of when the engine halts
    want_act = act(rep.trace, rep.engine, range(first, first + len(mon.act)))
    bad = next((k for k, (w, g) in enumerate(zip(want_act, mon.act)) if w != g), None)
    if bad is not None:
        raise CosimMismatch(f"ACT differs at tick {first + bad}: expected {want_act[bad]}, observed "
                            f"{mon.act[bad]} (model HALT at {rep.trace.engines[rep.engine].halt_cycle})")
    # the trace port has no register writes: read r0-r7 back over the host port
    want = rep.trace.engines[rep.engine].regs
    got = [await get_reg(host, i) for i in range(NUM_REGS)]
    if got != want:
        diff = [f"  r{i}: expected {w:#06x}, observed {g:#06x}" for i, (w, g) in enumerate(zip(want, got)) if w != g]
        raise CosimMismatch("registers after the run differ:\n" + "\n".join(diff))
    # the FIFOs: the words left in TX, and RX read out over RXDATA (architecture §4); a polling
    # host has taken the first ones already
    counts = await eng_read(host, E_FIFO_COUNTS)
    tx_left, rx_n = counts & 0x7, counts >> 4
    pops = len(et.rx) - rx_n if poll_rx else 0
    if poll_rx:
        _check_polled(polled, pops, et.rx)
    if (tx_left, rx_n) != (et.tx_left, len(et.rx) - pops):
        raise CosimMismatch(f"FIFO counts after the run: TX {tx_left}, RX {rx_n}; the model has TX "
                            f"{et.tx_left}, RX {len(et.rx)}" + (f", less {pops} polled" if poll_rx else ""))
    if rx_n:
        b = await host.read(ENG0 + E_RXDATA, 2 * rx_n, pair=True)
        got = [b[2 * i] | b[2 * i + 1] << 8 for i in range(rx_n)]
        if got != et.rx[pops:]:
            raise CosimMismatch(f"RX FIFO after the run: expected {[hex(w) for w in et.rx[pops:]]}, observed "
                                f"{[hex(w) for w in got]}")
    await _check_status(dut, host, rep, fuzz_irq)
    if after_run is not None:
        bad = await after_run(host)
        if bad:
            raise CosimMismatch("after the run:\n" + "\n".join(f"  {b}" for b in bad))
    what = "pins, ACT" if GATES else f"{len(rep.expected)} pulses, pins, ACT"
    if poll_rx:
        what += f", RXDATA polled {len(polled)} times ({pops} words)"
    dut._log.info(f"co-sim: {what}, r0-r7, the FIFOs and the status match ({len(et.rx)} RX words), {mon.clk} clk, "
                  f"model end at tick {rep.trace.ticks}")
