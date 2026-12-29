"""Runs one model replay against the chip and fails on the first difference (README.md).

RTL: the trace-port pulses, the pins every cycle, then r0-r7, the FIFOs and the status the host
reads (VIOL, FIRST_VIOL, IRQ_ID, and the ERR and IRQ pins). Gate level
(COSIM_GATES=1, set by `make GATES=yes`): synthesis removes the trace port, so the pins, r0-r7 and
the FIFOs. A replay with `engine1` runs both of the chip's engines, each checked as above, the
pins and ACT for the two together."""
import os
from dataclasses import replace
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))                  # devOps's chip.py (imported, not edited)
sys.path.insert(0, str(HERE.parents[1] / "toolchain"))

import cocotb  # noqa: E402
from cocotb.triggers import ClockCycles, RisingEdge  # noqa: E402

from chip import (E_EVT, E_FIFO_COUNTS, E_FV_KIND, E_FV_PC, E_HALTED, E_IRQ_ID, E_NOW, E_PC, E_ROLE, E_RUNNING,  # noqa: E402
                  E_RXDATA, E_STATUS, E_TB, E_TXDATA, E_VIOL, ENG0, ERR_CLR, IRQ, LOOPBACK, PIN_CTRL, RUN, STATUS, STATUS_HOST_ERR,
                  Host, eng_read, get_reg, host_err, reset)
from emu.cosim import (ACT_FROM, HOST_BYTE, MASK24, Mismatch, PinMismatch, Replay, act, compare, compare_pins, cut,  # noqa: E402
                       expected, pins, status)
from emu.isa import FZ_END_CYCLES, FZ_NEXT_CYCLES, NUM_REGS, TIME_CLAMP, FzOp, Op, Role, decode  # noqa: E402
from emu.model.system import Debug, DebugOp  # noqa: E402

from monitor import Monitor  # noqa: E402

GATES = os.environ.get("COSIM_GATES") == "1"
# the chip has the CODEC lanes: co-sim's Makefile sets COSIM_CODEC (project.v's CODEC unless make's
# CODEC overrides it); test/'s Makefile, whose test_codec.py runs co-sim through this harness, exports CODEC
CODEC = os.environ.get("COSIM_CODEC", os.environ.get("CODEC")) == "1"
# the chip has every debug command (architecture §5, project.v's DEBUG); test/'s Makefile exports DBG
DEBUG = os.environ.get("COSIM_DEBUG", os.environ.get("DBG")) == "7"

# Rising edges from the Monitor's start (just before the RUN write) to the edge that ends s0 (the
# cycle with now = 0). It depends on chip.py's SPI timing and the RTL's RUN path; every RTL run
# checks it against the engine's `run` input and tr_now, every run against ACT (README §1).
RUN_S0 = 263

# The tick at which the host's RUN write returns (its CS-high gap ends), so the earliest a next
# host write can start. A RUN 0 write takes effect RUN_S0 ticks after it starts, on an even tick
# (isa §4.0), so a RUN stop never lands before STOP_MIN. Every run checks RUN_RET.
RUN_RET = 6
STOP_MIN = RUN_S0 + RUN_RET + (RUN_S0 + RUN_RET) % 2

# A late host word (Replay.late): the host starts its TXDATA write (one pair-mode word, 5 bytes)
# TX_PUSH_LAT clk before the cycle the word is pushed in (the engine's tx_push), the cycle before the
# tick it enters the FIFO; the write takes TX_WRITE_CLK clk with its CS-high gap. Both follow
# chip.py's SPI timing; every RTL run checks the push cycles.
TX_PUSH_LAT = 324
TX_WRITE_CLK = 334

# A write of n data bytes, one frame: its byte k (from 0) lands (its register loads at the end of that
# cycle) `land(k)` clk after the frame starts, and the frame takes write_clk(n) clk with its CS-high gap
def land(k: int) -> int:
    return HOST_BYTE * (4 + k) + 4


def write_clk(n: int) -> int:
    return HOST_BYTE * (3 + n) + 14


DBG_HALT, DBG_STEP, E_BREAK, E_EXEC = 0x08, 0x09, 0x10, 0x20   # architecture §4

# From a debugger write's landing to the tick of its model `Debug` (the spec gives neither): BREAK_PC is
# compared through a flop, so a start sees it a cycle later than DBG_HALT; DBG_EXEC's instruction acts two
# cycles after the word's last byte. A DBG_EXEC'd register write or drive checks EXEC_LAT. Only a break whose
# write lands at the start it stops checks BREAK_LAT: test_break_moved, one side on each engine.
BREAK_LAT, EXEC_LAT = 1, 2

# The gaps (clk) between the RXDATA reads of a polling host, in turn, so its reads meet the
# engine's pushes at many phases. A read is one pair-mode word: about 400 clk with chip.py's host.
POLL_GAPS = (0, 37, 101, 13, 211, 59)

# `ph` (project.v: engine e fetches on cycles with ph = e) at the Monitor's start in a run after
# a reset. RUN takes effect on the next ph = 0 cycle, so a run without a reset waits for this ph
# first, or its s0 lands one edge late. RTL only (the netlist has no `ph`).
PH0: list[int | None] = [None]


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
    """A drive on the wire in tick t was made in cycle t - 1: name the instruction running then
    (in each of the chip's engines, whose now is the tick less its index, isa §4.0)."""
    made = []
    for c, i in enumerate(rep.chip):
        starts = [pc for pc, now in rep.trace.engines[i].starts if now <= m.tick - 1 - c]
        if starts:
            who = f"engine {c}'s instruction" if rep.engine1 is not None else "the instruction"
            made += [f"  made in tick {m.tick - 1}, by {who} at", *_source(rep, starts[-1:])]
    return "\n".join([str(m), *made, "  waveform: test/cosim/tb.fst"])


def _check_alignment(mon: Monitor) -> None:
    """Every engine's run input rises at RUN_S0, engine 0's s0 (engine 1's s0 is its next own
    cycle, isa §4.0); then ACT, for any engine running, from now = ACT_FROM."""
    errs = []
    if not GATES:
        for c, (edge, bad) in enumerate(zip(mon.run_edges, mon.bad_nows)):
            who = f"engine {mon.index[c]}: " if len(mon.index) > 1 else ""
            if edge != RUN_S0:
                errs.append(f"{who}run first read 1 at edge {edge}, not RUN_S0 = {RUN_S0}")
            elif bad is not None:
                errs.append(f"{who}tr_now is not its now in a running cycle: (tick, tr_now) = {bad}")
    k = RUN_S0 + ACT_FROM  # the edge that ends the cycle with now = ACT_FROM
    first = mon.act.find(1) + 1
    if first != k:
        errs.append(f"ACT first read 1 at edge {first or None}, not {k} (now = {ACT_FROM})")
    if errs:
        raise CosimMismatch("co-sim alignment (README §1):\n  " + "\n  ".join(errs))


def tb_seen(tb: int, now: int) -> int:
    """TB as the host reads it: NOW less `tb`'s age, which saturates at 2^22, so it shows isa §4.1's
    clamp as of NOW, the cycle being read (after a RUN stop the first stopped cycle, as NOW reads,
    decisions 12-11; frozen at a HALT), where the model's `tb` after `now` ticks has it as of the
    last cycle run (decisions 12-14)."""
    return max(tb, now - TIME_CLAMP) & MASK24


def _walk(want: list, got: list, upto: int, c: int, also=()):
    """(tick, the model's value, the RTL's) at each tick where either log changes, and at the ticks
    `also`, from tick `c` up to `upto`: each log holds a value from its tick on."""
    ticks = sorted({t for t, _ in want} | {t for t, _ in got} | set(also) | {c})   # c: engine 1's first
    wi = gi = 0
    for t in ticks:
        if t > upto:
            break
        while wi + 1 < len(want) and want[wi + 1][0] <= t:
            wi += 1
        while gi + 1 < len(got) and got[gi + 1][0] <= t:
            gi += 1
        if t < c or not got or got[gi][0] > t:
            continue
        yield t, want[wi][1], got[gi][1]


def _check_state(mon: Monitor, rep: Replay, upto: int, c: int = 0) -> None:
    """Engine `c`'s TB, r0-r7 and EVT at every tick up to `upto`, as the host would read them
    (architecture §4), against the model's after that many ticks: what a RUN stop there would show
    (decisions 12-04), checked at every tick of every run, not only where a stop lands. TB through
    `tb_seen`; r0-r7 with the write in flight and EVT with its late bits, both of which land at the
    end of the cycle (a stop lands them in its first stopped cycle). From RUN's first cycle (tick 0;
    engine 1's NOW is the tick less 1, isa §4.0, so tick 1 for it)."""
    et = rep.trace.engines[rep.engine if c == 0 else rep.engine1]

    def fail(what: str, t: int) -> None:
        pc = next((p for p, n in reversed(et.starts) if n < et.now_at(t)), 0)   # set in its last cycle
        raise CosimMismatch(f"{'engine 1: ' if c else ''}{what} at tick {t} (a RUN stop there would show "
                            f"it), in the instruction that started last:\n" + "\n".join(_source(rep, {pc})))
    for t, w, g in _walk(et.tbs, mon.tbs if c == 0 else mon.tbs1, upto, c):
        w = tb_seen(w, et.now_at(t))
        if w != g:
            fail(f"TB {g:#x}, the model {w:#x},", t)
    # fz.next and fz.end write rd := 0 in their start cycle and the unit's result by their last
    # (isa §4.6): in between rd reads 0 or the result, which the model writes at the start
    fz = []
    for pc, now in et.starts:
        ins = decode(rep.image.words[pc])
        if ins.op == Op.FZ and ins.sub in (FzOp.NEXT, FzOp.END):
            cost = FZ_NEXT_CYCLES if ins.sub == FzOp.NEXT else FZ_END_CYCLES
            tick = et.cycle_tick[now]
            fz.append((tick + 1, tick + cost, ins.rd))
    for t, w, g in _walk(et.reg_log, mon.regs if c == 0 else mon.regs1, upto, c, [e for _, e, _ in fz]):
        bad = [i for i in range(len(w)) if w[i] != g[i]
               and not (g[i] == 0 and any(s <= t < e and rd == i for s, e, rd in fz))]
        if bad:
            i = bad[0]
            fail(f"r{i} {g[i]:#06x}, the model {w[i]:#06x},", t)
    for t, w, g in _walk(et.evt_log, mon.evts if c == 0 else mon.evts1, upto, c):
        if w != g:
            fail(f"EVT {g:#04x}, the model {w:#04x},", t)


def _check_build(dut, debug: bool = False) -> None:
    """COSIM_GATES must match the build: a stale COSIM_GATES=1 on RTL would skip the trace. So must
    COSIM_CODEC, on RTL (the netlist has no parameters left)."""
    rtl = hasattr(dut.user_project, "u_eng0")
    if rtl == GATES:
        raise RuntimeError(f"COSIM_GATES={int(GATES)}, but the design {'has a' if rtl else 'has no'} "
                           "trace port: run make, or make GATES=yes for the netlist")
    if rtl and int(dut.user_project.CODEC.value) != int(CODEC):
        raise RuntimeError(f"COSIM_CODEC={int(CODEC)}, but the RTL has CODEC={int(dut.user_project.CODEC.value)}: "
                           "run make CODEC=0 or 1, which sets both")
    if debug and rtl and int(dut.user_project.DEBUG.value) != 7:
        raise RuntimeError(f"the debugger's writes need every debug command, but the RTL has "
                           f"DEBUG={int(dut.user_project.DEBUG.value)}")


def _check_halts(mon: Monitor, rep: Replay, c: int) -> None:
    """Engine `c` reads halted (HALT, ILLEGAL or stopped for the debugger) in exactly the ticks the model
    is: the pulses carry the engine's time, which a stop freezes, so they don't show when it ends."""
    et = rep.trace.engines[rep.chip[c]]
    want = [(0, 0)]
    for a, b in et.frozen:
        want += [(a, 1), (b, 0)]
    if et.halt_cycle is not None:
        want.append((et.cycle_tick[et.halt_cycle] + 1, 1))
    elif et.stopped:
        want.pop()
    got = [h for h in mon.halts[c] if h[0] <= rep.trace.ticks]
    if got != want:
        k = next((k for k, (w, g) in enumerate(zip(want, got)) if w != g), min(len(want), len(got)))
        raise CosimMismatch(f"engine {c}: halted differs, (tick, level) at change {k}: expected "
                            f"{want[k:k + 3]}, observed {got[k:k + 3]}")


def frames(op: DebugOp, value, engine: int, image) -> tuple[list[tuple[int, bytes | None]], int]:
    """The host's frames for one debugger command on a chip that holds `image`, and the clk from the start of
    the first to the tick of the model's `Debug`. A frame is a write, (address, bytes), or with None for the
    bytes a read of one byte."""
    base, lat = ENG0 + 0x100 * engine, 0
    if op in (DebugOp.HALT, DebugOp.STEP):
        out = [(DBG_HALT if op == DebugOp.HALT else DBG_STEP, bytes([value]))]
    elif op == DebugOp.BREAK:   # to turn it off, the high byte alone
        out, lat = [(base + E_BREAK + 1, b"\0") if value is None
                    else (base + E_BREAK, (1 << 15 | value).to_bytes(2, "little"))], BREAK_LAT
    elif op == DebugOp.EXEC:
        out, lat = [(base + E_EXEC, value.to_bytes(4, "little"))], EXEC_LAT
    elif op == DebugOp.CHECK:
        out = [(STATUS, None), (ERR_CLR, b"\1")]
    else:
        out = changed(image, value)
    return out, duration(out[:-1]) + land(len(out[-1][1]) - 1) + lat


def duration(fs) -> int:
    return sum(write_clk(2 if data is None else len(data)) for _, data in fs)   # a read: a dummy byte, then its byte


def _debug_writes(rep: Replay) -> list[tuple[int, list[tuple[int, bytes | None]]]]:
    """Each debugger write during the run: the tick its first frame starts, and its frames."""
    out, image = [], rep.image
    for d in (d for d in rep.debug if d.tick > 0):
        fs, lat = frames(d.op, d.value, d.engine, image)
        out.append((d.tick - lat, fs))
        image = d.value if d.op == DebugOp.LOAD else image
    return out


class Script:
    """A debugger's writes for `replay(debug=script.out)`, each starting `gap` clk after the one before it
    ends. `before`: DBG_HALT and BREAK_PC, (op, value, engine) each, written before RUN."""

    def __init__(self, image, *before):
        self.image, self.free = image, RUN_RET + 1   # the first tick a write can start in
        self.out = [Debug(0, *b) for b in before]

    def add(self, op: DebugOp, value, engine: int = 0, gap: int = 0) -> int:
        """Returns its tick."""
        fs, lat = frames(op, value, engine, self.image)
        start = self.free + gap
        self.out.append(Debug(start + lat, op, value, engine))
        self.free = start + duration(fs)
        if op == DebugOp.LOAD:
            self.image = value
        return start + lat


def changed(old, new) -> list[tuple[int, bytes]]:
    """The host writes that turn image `old` into `new`, each from its first to its last changed word."""
    out = []
    for (addr, a), (_, b) in zip(old.host_writes(), new.host_writes()):
        if len(a) != len(b):
            raise ValueError("a table write under DBG_HALT: the program's length must stay")
        diff = [k for k in range(len(a)) if a[k] != b[k]]
        if diff:
            lo, hi = diff[0] & ~3, min(len(b), (diff[-1] | 3) + 1)
            out.append((addr + lo, bytes(b[lo:hi])))
    return out


def check_debug(rep: Replay) -> None:
    """A write of several bytes acts byte by byte. An engine that stops or goes on between the bytes of a
    DBG_EXEC, or while the tables are being written, isn't modelled."""
    for d, (start, _) in zip([d for d in rep.debug if d.tick > 0], _debug_writes(rep)):
        if d.op not in (DebugOp.EXEC, DebugOp.LOAD):
            continue
        for e in [d.engine] if d.op == DebugOp.EXEC else range(len(rep.chip)):
            et = rep.trace.engines[rep.chip[e]]
            h = None if et.halt_cycle is None else et.cycle_tick[et.halt_cycle]
            on = {(h is not None and t > h) or any(a <= t < b for a, b in et.frozen)
                  or (et.stopped and t >= rep.trace.ticks) for t in range(start + land(0), d.tick + 1)}
            if len(on) != 1:
                raise ValueError(f"engine {e} stops or goes on within the {d.op.value} write at tick {d.tick}")


async def _check_debug_state(host, rep: Replay) -> None:
    """What a debugger reads after the run: host_err, DBG_HALT, and per engine running, halted and, of
    one that is halted, PC, NOW and TB (architecture §4, §5)."""
    errs = []

    def check(what: str, got: int, want: int) -> None:
        if got != want:
            errs.append(f"{what} {got:#x}, the model {want:#x}")
    ets = [rep.trace.engines[i] for i in rep.chip]
    check("host_err", await host_err(host), rep.trace.host_err)
    check("DBG_HALT", (await host.read(DBG_HALT, 1))[0], sum(et.dbg_halt << c for c, et in enumerate(ets)))
    for c, et in enumerate(ets):
        halted = et.halted or et.stopped
        check(f"engine {c}: STATUS", await eng_read(host, E_STATUS, 1, c) & (E_RUNNING | E_HALTED),
              E_HALTED if halted else E_RUNNING)
        if halted:
            now = et.now_at(rep.trace.ticks)
            check(f"engine {c}: PC", await eng_read(host, E_PC, 2, c), et.starts[-1][0] if et.starts else 0)
            check(f"engine {c}: NOW", await eng_read(host, E_NOW, 3, c), now & MASK24)
            check(f"engine {c}: TB", await eng_read(host, E_TB, 3, c), tb_seen(et.tbs[-1][1], now))
    if errs:
        raise CosimMismatch("what the debugger reads after the run differs:\n  " + "\n  ".join(errs))


def _in_column1(dut, words: list[int]) -> bool:
    """Whether column 1's SRAM model already holds this program."""
    mem = dut.user_project.u_col1.u_pm.u_sram.i_SRAM_1P_behavioral_bm_bist.memory
    return all(mem[k].value == w for k, w in enumerate(words))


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


async def _check_status(dut, host, rep: Replay, fuzz_irq: bool = False, irq_id_kept: int = 0,
                        trace=None) -> None:
    """What the host sees after the run (isa §7, architecture §4): each engine's VIOL, FIRST_VIOL,
    IRQ_ID and EVT over the host port, and the ERR (uo_out[2]) and IRQ (uo_out[1]) pins, which OR the
    engines'. Nothing clears them in a run. `fuzz_irq`: the fuzz unit raised its IRQ bit (a
    finding), which the IRQ pin ORs in. `irq_id_kept`: engine 0's IRQ_ID from an earlier run,
    which it keeps until a MARK with IRQ replaces it (isa §4.5; only reset and SOFT_RESET clear it).
    `trace`: the model run to compare with, if not `rep`'s (a cut one, after a RUN stop)."""
    trace = rep.trace if trace is None else trace
    errs, err_pin, irq_pin = [], False, fuzz_irq
    for c, i in enumerate(rep.chip):
        who = f"engine {c}: " if rep.engine1 is not None else ""
        want = status(trace, i, rep.image)
        err_pin, irq_pin = err_pin or want.err, irq_pin or want.irq
        got_viol = await eng_read(host, E_VIOL, 2, c)
        got_irq_id = await eng_read(host, E_IRQ_ID, 2, c)
        got_first = (await eng_read(host, E_FV_PC, 2, c), await eng_read(host, E_FV_KIND, 1, c)) if got_viol else None
        if got_viol != want.viol:
            errs.append(f"{who}VIOL {got_viol:#06x}, the model {want.viol:#06x}")
        if want.first is not None and got_first != want.first:
            errs.append(f"{who}FIRST_VIOL (pc, kind) {got_first}, the model {want.first}")
        if not want.irq and c == 0:
            want = replace(want, irq_id=irq_id_kept)
        if got_irq_id != want.irq_id:   # 0 with no IRQ since reset
            errs.append(f"{who}IRQ_ID {got_irq_id:#05x}, the model {want.irq_id:#05x}")
        got_evt = await eng_read(host, E_EVT, 1, c)
        if got_evt != trace.engines[i].evt:
            errs.append(f"{who}EVT {got_evt:#04x}, the model {trace.engines[i].evt:#04x}")
    uo = int(dut.uo_out.value)
    got_pins = ((uo >> 2) & 1, (uo >> 1) & 1)
    if got_pins != (int(err_pin), int(irq_pin)):
        errs.append(f"(ERR, IRQ) pins {got_pins}, the model {(int(err_pin), int(irq_pin))}")
    if errs:
        events = [[(ev.kind, ev.pc, ev.cycle) for ev in trace.engines[i].events] for i in rep.chip]
        raise CosimMismatch("status after the run differs:\n  " + "\n  ".join(errs)
                            + f"\n  model events: {events[0] if len(events) == 1 else events}")


async def _stopped(dut, host: Host, mon: Monitor, rep: Replay, stop_at: int, margin: int,
                   pushing: list) -> int:
    """A RUN stop mid-run (architecture §4's RUN row): the host writes RUN 0 once the model tick
    `stop_at` has passed, and everything is compared with the model run cut after the last cycle
    the engine ran (`emu.cosim.cut`): the pulses up to it, the pins (released from the first
    stopped cycle on), ACT, and what the host reads after it: r0-r7, the FIFOs, VIOL, FIRST_VIOL,
    IRQ_ID, EVT, PC, NOW and TB.

    With late host words (`rep.late`) the host has one port: it finishes a TXDATA write it has
    started (`pushing`), writes no more, then writes RUN 0. Each word it didn't write must have
    been due after the stop, so the cut model run, which pushes it at its tick, never sees it."""
    while mon.tick < stop_at:
        await RisingEdge(dut.clk)
    for start in [t for t in mon.hooks if t > mon.tick]:
        del mon.hooks[start]
    for task in pushing:
        await task
    written = len(pushing)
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
    unwritten = [t for t, _ in rep.late[written:]]
    if unwritten and unwritten[0] <= end:
        raise ValueError(f"stop_at {stop_at}: the stop landed at tick {end}, after the late host word due at "
                         f"tick {unwritten[0]}, which the host didn't write (one port): stop earlier or later")
    if not GATES and mon.tx_pushes != [t - 1 for t, _ in rep.late[:written]]:
        raise CosimMismatch(f"the harness's TXDATA writes pushed in the cycles of ticks {mon.tx_pushes}, "
                            f"not {[t - 1 for t, _ in rep.late[:written]]} (TX_PUSH_LAT)")
    et_full = rep.trace.engines[rep.engine]
    if et_full.halt_cycle is not None and end > et_full.halt_cycle or end >= rep.trace.ticks:
        raise ValueError(f"stop_at {stop_at}: the stop landed at tick {end}, after the model's run ended "
                         f"(HALT {et_full.halt_cycle}, {rep.trace.ticks} ticks)")
    c = cut(rep, end)
    if not GATES:
        _check_state(mon, rep, end)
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
    # the model's tx_left counts words still with the host too: late ones not due by the stop
    tx_in = et.tx_left - len(unwritten)
    if (tx_left, rx_n) != (tx_in, len(et.rx)):
        errs.append(f"FIFO counts TX {tx_left}, RX {rx_n}; the model TX {tx_in}, RX {len(et.rx)}")
    elif rx_n:
        b = await host.read(ENG0 + E_RXDATA, 2 * rx_n, pair=True)
        words = [b[2 * i] | b[2 * i + 1] << 8 for i in range(rx_n)]
        if words != et.rx:
            errs.append(f"RX {[hex(w) for w in words]}, the model {[hex(w) for w in et.rx]}")
    # PC: the last instruction that started; NOW: the tick after the last running cycle (architecture §4)
    pc = et.starts[-1][0] if et.starts else 0
    for name, off, want_v in (("PC", E_PC, pc), ("NOW", E_NOW, end & MASK24), ("TB", E_TB, tb_seen(c.tb, end))):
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


async def cosim(dut, rep: Replay, role: Role, margin: int = 64, sample2: bool = True,
                poll_rx: bool = False, before_run=None, after_run=None, fuzz_irq: bool = False,
                loopback: bool = False, fresh: bool = True, tx_kept: int = 0, irq_id_kept: int = 0,
                stop_at: int | None = None, reuse_program: bool = False) -> int | None:
    """`sample2` (the default) also compares a duplex MON's data2 samples (tr_sample2,
    architecture §5), so a spurious one fails any test; off, the RTL's are not read (a gate-level
    build has no trace port, so none there).
    `stop_at`: the host writes RUN 0 once tick `stop_at` has passed (`_stopped`); returns the tick
    after the last running cycle.
    `poll_rx`: the host reads RXDATA throughout the run, as a host streaming RX would.
    `rep.late`: the host writes these TX words during the run, each so it enters the FIFO in its
    tick, as in the model run (one engine, no polling; with `stop_at`, none after the stop is due).
    `before_run(host)` runs after the reset, before the image is loaded; `after_run(host)` after
    every other check, and returns a list of what differs (the fuzz unit's state, fz.py).
    `fuzz_irq`: the model's fuzz unit logged a finding, so the IRQ pin is high too.
    With `rep.engine1`, one RUN write starts both engines (engine 1 plays its spec's role).
    `loopback` sets PIN_CTRL.LOOPBACK (architecture §2): the engines see only each other, every
    pin is an input, and uio_out still shows the pull-lows. uio_in is held at 0 to show the pads
    are cut off, so nothing outside the chip may drive in the model run.
    `fresh` False: no reset, so the chip keeps what the last run left (isa §1, architecture §4):
    r0-r7 and `evt` (the model run must start from them: EngineSpec.regs, .evt), the TX FIFO
    (its first `tx_kept` words of `rep.tx`, which aren't written again) and IRQ_ID
    (`irq_id_kept`). The harness stops the engines and clears VIOL and IRQ, as a host would.
    One engine on the chip, RTL only.
    `reuse_program`: a program the SRAM still holds from an earlier test isn't written again, which is
    most of a short run's time. A reset doesn't touch the SRAM (it resets flops only, architecture §2). RTL only."""
    _check_build(dut, bool(rep.debug))
    both = rep.engine1 is not None
    if poll_rx and both:
        raise ValueError("poll_rx: one engine at a time")
    if loopback and (not both or set(rep.stimulus) != {0xFF}):
        raise ValueError("loopback: both engines on the chip, and nothing else driving (no peer, no glitch)")
    stim = [0] * len(rep.stimulus) if loopback else rep.stimulus
    if stop_at is not None and (both or loopback or poll_rx):
        raise ValueError("stop_at: one engine, no LOOPBACK, no polling")
    if not rep.settled and stop_at is None:
        raise ValueError("the model run never went quiescent (replay(settle=False)): the host must stop it, stop_at")
    starts = [t - 1 - TX_PUSH_LAT for t, _ in rep.late]
    if rep.debug and (poll_rx or stop_at is not None or not fresh or 16 * Host(dut).half != HOST_BYTE):
        raise ValueError("the debugger's writes: no polling, no RUN stop, after a reset, at the host's usual SCK")
    check_debug(rep)
    writes = _debug_writes(rep)
    plan = sorted([(s, TX_WRITE_CLK) for s in starts] + [(s, duration(fs)) for s, fs in writes])
    late = next((b[0] - a[0] - a[1] for a, b in zip([(0, RUN_RET + 1)] + plan, plan) if b[0] - a[0] < a[1]), None)
    if writes and late is not None:
        raise ValueError(f"the debugger's writes: one starts {-late} clk before the last one ends")
    if rep.late and (both or loopback or poll_rx):
        raise ValueError("late host words: one engine, no LOOPBACK, no polling")
    gap = next((b - a for a, b in zip(starts, starts[1:]) if b - a < TX_WRITE_CLK), None)
    if gap is not None:
        raise ValueError(f"late host words {gap} clk apart: a TXDATA write takes {TX_WRITE_CLK}")
    if not fresh and (GATES or both or loopback or PH0[0] is None):
        raise ValueError("a run without a reset: RTL, one engine, after a run with a reset")
    if fresh:
        await reset(dut)
        dut.uio_in.value = stim[0]
        host = Host(dut)
    else:   # stop first, then the new stimulus; a 0 -> 1 RUN starts it again; VIOL is W1C
        host = Host(dut)
        await host.write(RUN, [0])
        await host.write(ENG0 + E_VIOL, [0xFF, 0xFF])
        await host.write(IRQ, [0b111])
        dut.uio_in.value = stim[0]
    if before_run is not None:
        await before_run(host)
    tables, program = rep.image.host_writes()
    await host.write(*tables)
    if not (reuse_program and _in_column1(dut, rep.image.words)):
        await host.write(*program)
    roles = [role] + ([rep.trace.engines[rep.engine1].role] if both else [])
    for c, (r, words) in enumerate(zip(roles, (rep.tx, rep.tx1))):
        await host.write(ENG0 + 0x100 * c + E_ROLE, [int(r)])
        if c == 0:
            words = words[tx_kept:]   # already in the FIFO
        if words:  # the model pushes them at tick 0; RUN keeps the TX FIFO (architecture §4)
            await host.write(ENG0 + 0x100 * c + E_TXDATA, [b for w in words for b in (w & 0xFF, w >> 8)], pair=True)
    if loopback:
        await host.write(PIN_CTRL, [LOOPBACK])
    for d in (d for d in rep.debug if d.tick <= 0):
        for addr, data in frames(d.op, d.value, d.engine, rep.image)[0]:
            await host.write(addr, data)
    ets = [rep.trace.engines[i] for i in rep.chip]
    if poll_rx and any(e.kind == "OVERFLOW" for e in ets[0].events):
        raise ValueError("poll_rx: the model's RX overflows, which a polling host would prevent")
    if not GATES:
        if fresh:
            PH0[0] = int(dut.user_project.ph.value)
        else:
            while int(dut.user_project.ph.value) != PH0[0]:
                await RisingEdge(dut.clk)
    mon = Monitor(dut, stim, RUN_S0, GATES, sample2=sample2, both=both,
                  now_at=[et.now_at for et in ets] if rep.debug else None)
    pushing: list = []

    errs_read: list[bool] = []

    async def send(fs):
        for addr, data in fs:
            if data is None:
                errs_read.append(bool((await host.read(addr, 1))[0] & STATUS_HOST_ERR))
            else:
                await host.write(addr, data)
    for start, fs in writes:
        mon.hooks.setdefault(start, []).append(lambda f=fs: pushing.append(cocotb.start_soon(send(f))))
    for start, (_, w) in zip(starts, rep.late):
        mon.hooks.setdefault(start, []).append(lambda w=w: pushing.append(
            cocotb.start_soon(host.write(ENG0 + E_TXDATA, [w & 0xFF, w >> 8], pair=True))))
    await host.write(RUN, [3 if both else 1])
    if starts and mon.tick >= starts[0]:
        raise ValueError(f"late host word at tick {rep.late[0][0]}: the host is still writing RUN at tick "
                         f"{mon.tick}, and the write must start at {starts[0]}")
    if mon.tick != RUN_RET:
        raise CosimMismatch(f"the RUN write returned at tick {mon.tick}, not RUN_RET = {RUN_RET}: "
                            f"has the host's SPI timing changed?")
    if stop_at is not None:
        return await _stopped(dut, host, mon, rep, stop_at, margin, pushing)
    polled: list[int] = []
    stop: list[bool] = []
    poller = cocotb.start_soon(_poll(dut, host, polled, stop)) if poll_rx else None
    while mon.tick <= rep.trace.ticks + margin:
        await RisingEdge(dut.clk)
    if poller is not None:
        stop.append(True)
        await poller
    for task in pushing:
        await task
    mon.stop()
    if rep.late and not GATES and mon.tx_pushes != [t - 1 for t, _ in rep.late]:
        raise CosimMismatch(f"the harness's TXDATA writes pushed in the cycles of ticks {mon.tx_pushes}, "
                            f"not {[t - 1 for t, _ in rep.late]} (TX_PUSH_LAT)")
    _check_alignment(mon)
    if not GATES:
        for c in range(len(ets)):
            if rep.debug:
                _check_halts(mon, rep, c)
            _check_state(mon, rep, rep.trace.ticks, c)
        for c, exp in enumerate((rep.expected, rep.expected1)[:len(ets)]):
            m = compare(exp, mon.pulses_of[c])
            if m is not None:
                raise CosimMismatch((f"engine {c}: " if both else "") + report(m, rep), m)
    first = 1 - RUN_S0  # edge 1's tick
    want = pins(rep.trace, rep.chip, range(first, first + len(mon.pins)))
    if loopback:  # every pin an input; uio_out is the NOR of the pull-lows (architecture §2)
        want = [(0, ~(oe & ~lvl) & 0xFF) for oe, lvl in want]
        bad = next((k for k, (w, g) in enumerate(zip(want, mon.pins)) if w != g), None)
        if bad is not None:
            raise CosimMismatch(f"LOOPBACK pins at tick {first + bad}: (uio_oe, uio_out) expected "
                                f"{tuple(map(hex, want[bad]))}, observed {tuple(map(hex, mon.pins[bad]))}")
    else:
        pm = compare_pins(want, mon.pins, first)
        if pm is not None:
            raise CosimMismatch(pin_report(pm, rep), pin=pm)
    # ACT every cycle: at gate level the only view of when the engines halt
    want_act = act(rep.trace, rep.chip, range(first, first + len(mon.act)))
    bad = next((k for k, (w, g) in enumerate(zip(want_act, mon.act)) if w != g), None)
    if bad is not None:
        raise CosimMismatch(f"ACT differs at tick {first + bad}: expected {want_act[bad]}, observed "
                            f"{mon.act[bad]} (model HALT at {[et.halt_cycle for et in ets]})")
    pops = 0
    for c, et in enumerate(ets):
        who = f"engine {c}: " if both else ""
        # the trace port has no register writes: read r0-r7 back over the host port
        got = [await get_reg(host, i, c) for i in range(NUM_REGS)]
        if got != et.regs:
            diff = [f"  r{i}: expected {w:#06x}, observed {g:#06x}" for i, (w, g) in enumerate(zip(et.regs, got)) if w != g]
            raise CosimMismatch(f"{who}registers after the run differ:\n" + "\n".join(diff))
        # the FIFOs: the words left in TX, and RX read out over RXDATA (architecture §4); a polling
        # host has taken the first ones already
        counts = await eng_read(host, E_FIFO_COUNTS, 1, c)
        tx_left, rx_n = counts & 0x7, counts >> 4
        pops = len(et.rx) - rx_n if poll_rx else 0
        if poll_rx:
            _check_polled(polled, pops, et.rx)
        if (tx_left, rx_n) != (et.tx_left, len(et.rx) - pops):
            raise CosimMismatch(f"{who}FIFO counts after the run: TX {tx_left}, RX {rx_n}; the model has TX "
                                f"{et.tx_left}, RX {len(et.rx)}" + (f", less {pops} polled" if poll_rx else ""))
        if rx_n:
            b = await host.read(ENG0 + 0x100 * c + E_RXDATA, 2 * rx_n, pair=True)
            got = [b[2 * i] | b[2 * i + 1] << 8 for i in range(rx_n)]
            if got != et.rx[pops:]:
                raise CosimMismatch(f"{who}RX FIFO after the run: expected {[hex(w) for w in et.rx[pops:]]}, "
                                    f"observed {[hex(w) for w in got]}")
    await _check_status(dut, host, rep, fuzz_irq, irq_id_kept)
    if rep.debug:
        if errs_read != rep.trace.errs_read:
            raise CosimMismatch(f"host_err as the debugger read it during the run: {errs_read}, the model {rep.trace.errs_read}")
        await _check_debug_state(host, rep)
    if after_run is not None:
        bad = await after_run(host)
        if bad:
            raise CosimMismatch("after the run:\n" + "\n".join(f"  {b}" for b in bad))
    n_pulses = " + ".join(str(len(e)) for e in (rep.expected, rep.expected1)[:len(ets)])
    what = "pins, ACT" if GATES else f"{n_pulses} pulses, pins, ACT"
    if loopback:
        what += " (LOOPBACK)"
    if poll_rx:
        what += f", RXDATA polled {len(polled)} times ({pops} words)"
    dut._log.info(f"co-sim: {what}, r0-r7, the FIFOs and the status match "
                  f"({' + '.join(str(len(et.rx)) for et in ets)} RX words), {mon.clk} clk, "
                  f"model end at tick {rep.trace.ticks}")
