"""The capture writer (isa §7; architecture §3, §4, §7): the selected engine's records in column 2.

Expected records come from the spec, not the RTL. Straight-line programs are timed by isa §4.0
(instruction 0 at now = 2, U = 2 per untimed instruction, RAW DELAY n rounded up to a multiple of
U). Protocol runs replay the model (the co-sim harness's stimulus) and `reference` turns the
model's trace into records by isa §7 and the writer's choices (decisions.md, 12-02):
- DATA for a completed XFER with a value whose data lines the engine doesn't all drive;
- per cycle, in order: TIME_EXT (when Δt >= 4096), BUS, EVENT by kind, DATA / MEAS / MARK;
- the 2-entry queue takes two a cycle when its second entry is empty, else one, and a TIME_EXT
  only with its record; the rest are counted in CAP_LOST and leave p alone;
- column 2 holds 512 records; later ones are dropped and counted.
The first record's Δt counts from the CAP_CTRL write, so it isn't checked."""

import os
import sys
from collections import defaultdict
from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import AluOp, BrCond, Instr, Op, RawOp, Role, encode, li, role_if_operand

from chip import (COL1, COL2, E_ROLE, ENG0, ERR_CLR, RUN, STATUS_HOST_ERR, Host, reset, run_program,
                  wait_halted)

GL = os.environ.get("GATES") == "yes"

STATUS, MEM2_MODE, CAP_CTRL, CAP_COUNT, CAP_LOST = 0x03, 0x0A, 0x10, 0x12, 0x14
MEM2_BUSY = 1 << 3
T_DATA, T_BUS, T_EVENT, T_MARK, T_MEAS, T_TIME_EXT = 0, 1, 2, 3, 4, 15
K_OVERRUN, K_LEVEL = 0, 3
HALT = Instr(Op.HALT)

if not GL:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "cosim"))
    from harness import RUN_S0
    from monitor import Monitor
    from emu.compiler import compile_desc
    from emu.cosim import EVENT_CODES, compare, replay
    from emu.desc import Description
    from emu.isa import unpack_cond
    from emu.model.system import EngineSpec, Glitch
    from test_bus import i2c_write, spi_select


def mark(i):
    return Instr(Op.MARK, operand=i)


def delay(n):
    return Instr(Op.RAW, sub=int(RawOp.DELAY), operand=n)


async def u16(host, addr):
    return int.from_bytes(bytes(await host.read(addr, 2)), "little")


async def cap_start(host, engine=0, shift=0):
    await host.write(MEM2_MODE, [1])
    await host.write(CAP_CTRL, [1 | engine << 1 | shift << 2])


async def cap_read(host):
    """Stop the capture; column 2's records as (type, Δt, value), and CAP_LOST."""
    await host.write(CAP_CTRL, [0])
    n = await u16(host, CAP_COUNT)
    words = await host.read_words(COL2, n) if n else []
    return [(w >> 28, w >> 16 & 0xFFF, w & 0xFFFF) for w in words], await u16(host, CAP_LOST)


def same(got, want):
    """Records equal, a None Δt in `want` matching any."""
    return len(got) == len(want) and all(
        g[0] == w[0] and g[2] == w[2] and (w[1] is None or g[1] == w[1]) for g, w in zip(got, want))


def show(recs):
    return "\n".join(f"  {t:>2} dt {'-' if d is None else d:>4} {v:#06x}" for t, d, v in recs)


async def run_straight(dut, prog, shift=0):
    await reset(dut)
    host = Host(dut)
    await cap_start(host, shift=shift)
    await run_program(host, [encode(i) for i in prog])
    await wait_halted(host)
    return host


# ---------------------------------------------------------------- Δt (straight-line programs)

@cocotb.test()
@cocotb.parametrize(shift=[0, 1, 2])
async def test_mark_dt(dut, shift):
    """MARK records carry their id; Δt = (t - p) >> shift, p the last record's cycle. Gaps of 2
    (U) four times, 4 (a NOP between) and 12 (DELAY 9 costs 10): with shift 2 each gap of 2 is 0,
    which a free-running prescaler would make 1 every other time."""
    prog = [mark(1), mark(2), mark(3), mark(4), mark(5), Instr(Op.NOP), mark(6), delay(9), mark(7), HALT]
    host = await run_straight(dut, prog, shift)
    recs, lost = await cap_read(host)
    gaps = [None, 2, 2, 2, 2, 4, 12]
    want = [(T_MARK, None if g is None else g >> shift, i + 1) for i, g in enumerate(gaps)]
    assert same(recs, want) and lost == 0, f"shift {shift}:\n{show(recs)}\nwant\n{show(want)}"


@cocotb.test()
@cocotb.parametrize(shift=[0, 1])
async def test_time_ext(dut, shift):
    """MARK 1 at now 2, two DELAY 4000, MARK 2 at 8004: a gap of 8002. Shift 0: 8002 >= 4096, so
    a TIME_EXT (Δt 0, value 8002 >> 12 = 1) goes first and MARK 2 carries 8002 & 0xFFF = 3906.
    Shift 1: 4001, no TIME_EXT."""
    host = await run_straight(dut, [mark(1), delay(4000), delay(4000), mark(2), HALT], shift)
    recs, lost = await cap_read(host)
    want = [(T_MARK, None, 1)] + ([(T_TIME_EXT, 0, 1), (T_MARK, 3906, 2)] if shift == 0 else [(T_MARK, 4001, 2)])
    assert same(recs, want) and lost == 0, f"shift {shift}:\n{show(recs)}"


# ---------------------------------------------------------------- column 2 full, restart

@cocotb.test()
async def test_full_then_restart(dut):
    """600 MARKs, 6 cycles apart (MARK, SUB, BR NZ): column 2 keeps the first 512, CAP_LOST counts
    the other 88. A CAP_CTRL write with enable restarts at word 0 with both counts 0."""
    prog = [li(1, 600), mark(7), Instr(Op.ALU, rd=1, ra=1, sub=int(AluOp.SUB), operand=1),
            Instr(Op.BR, ra=1, sub=int(BrCond.NZ), operand=1), HALT]
    host = await run_straight(dut, prog)
    recs, lost = await cap_read(host)
    assert len(recs) == 512 and lost == 88, f"CAP_COUNT {len(recs)}, CAP_LOST {lost}"
    assert same(recs, [(T_MARK, None, 7)] + [(T_MARK, 6, 7)] * 511)
    await host.write(CAP_CTRL, [1])
    assert await u16(host, CAP_COUNT) == 0 and await u16(host, CAP_LOST) == 0


# ---------------------------------------------------------------- MEM2_MODE, busy, host access

@cocotb.test()
async def test_mem2_busy(dut):
    """Column 2 is busy while capture is on: STATUS.mem2_busy, changing MEM2_MODE and writing
    column 2 are refused (host_err), and column 2 reads 0. With MEM2_MODE 0 nothing is captured."""
    await reset(dut)
    host = Host(dut)

    async def status():
        return (await host.read(STATUS, 1))[0]

    await host.write_words(COL2, [0x11223344])
    assert await host.read_words(COL2, 1) == [0x11223344]
    # enabled with MEM2_MODE 0: not busy, and a program's MARKs land nowhere
    await host.write(CAP_CTRL, [1])
    await run_program(host, [encode(mark(5)), encode(HALT)])
    await wait_halted(host)
    assert not await status() & MEM2_BUSY and await u16(host, CAP_COUNT) == 0
    assert await host.read_words(COL2, 1) == [0x11223344]
    # on
    await cap_start(host)
    assert await status() & (MEM2_BUSY | STATUS_HOST_ERR) == MEM2_BUSY
    assert (await host.read(CAP_CTRL, 2)) == [0x01, 0x00]
    await host.write(MEM2_MODE, [0])
    assert await status() & STATUS_HOST_ERR and (await host.read(MEM2_MODE, 1))[0] == 1, "MEM2_MODE changed while busy"
    await host.write(ERR_CLR, [1])
    await host.write(MEM2_MODE, [1])                      # the same value is no change
    assert not await status() & STATUS_HOST_ERR
    await host.write_words(COL2, [0xAABBCCDD])
    assert await status() & STATUS_HOST_ERR, "a column 2 write while busy was not refused"
    await host.write(ERR_CLR, [1])
    assert await host.read_words(COL2, 1) == [0], "column 2 doesn't read 0 while busy"
    assert await status() & STATUS_HOST_ERR, "a refused column 2 read sets host_err (rule 5, decisions 12-11)"
    await host.write(ERR_CLR, [1])
    await host.write(CAP_CTRL, [0x7E])                    # report_en (not built), shift 15, engine 1, off
    assert (await host.read(CAP_CTRL, 1))[0] == 0x3E and not await status() & MEM2_BUSY
    await host.write(MEM2_MODE, [0])
    assert not await status() & STATUS_HOST_ERR and (await host.read(MEM2_MODE, 1))[0] == 0
    assert await host.read_words(COL2, 1) == [0x11223344], "the refused write landed"


# ---------------------------------------------------------------- engine select

@cocotb.test()
async def test_engine_select(dut):
    """Both engines run one image: P0 marks 0x10, P1 marks 0x11 (ROLE_IF). CAP_CTRL.engine picks
    whose records are captured."""
    def role_if(role):
        return Instr(Op.ROLE_IF, operand=role_if_operand(1 << int(role), 1))
    prog = [role_if(Role.P0), mark(0x10), role_if(Role.P1), mark(0x11), HALT]
    for e in (0, 1):
        await reset(dut)
        host = Host(dut)
        await host.write_words(COL1, [encode(i) for i in prog])
        await host.write(ENG0 + E_ROLE, [0])
        await host.write(ENG0 + 0x100 + E_ROLE, [1])
        await cap_start(host, engine=e)
        await host.write(RUN, [3])
        await wait_halted(host, 0)
        await wait_halted(host, 1)
        recs, lost = await cap_read(host)
        assert same(recs, [(T_MARK, None, 0x10 + e)]) and lost == 0, f"engine {e}:\n{show(recs)}"


# ---------------------------------------------------------------- protocol runs against the model

def follows_data2(img, ins, role):
    """A duplex XFER's data2, which the engine doesn't own (isa §4.3)."""
    lane = img.lanes[ins.line]
    return (lane.clk is not None and lane.data2 is not None and
            (role == Role.MON or int(img.lines[lane.data2].owner) != int(role)))


def reference(rep, role, shift=0):
    """The records isa §7 makes from the model's trace of the RTL's engine, and CAP_LOST."""
    et, ins = rep.trace.engines[rep.engine], rep.image.instrs()
    by = defaultdict(list)   # cycle -> (order, type, value)
    for t, kind in et.bus_events:
        by[t].append((0, T_BUS, int(kind == "STOP")))
    for ev in et.events:
        if ev.kind == "MARK":
            by[ev.cycle].append((20, T_MARK, ev.measured))
        elif ev.kind != "BUS":            # a bus exit makes no record
            k = EVENT_CODES[ev.kind]
            by[ev.cycle].append((1 + k, T_EVENT, ev.pc << 4 | k))
    for r in et.records:
        i = ins[r.pc]
        if r.op == "XFER" and r.value is not None and (r.mode == "follow" or follows_data2(rep.image, i, role)):
            by[r.cycle].append((20, T_DATA, r.value))
        elif r.op == "COND" and unpack_cond(i.operand)[1]:
            by[r.cycle].append((20, T_MEAS, r.value))
    out, lost, p, queued, hv, last = [], 0, None, 0, False, None
    for t in sorted(by):
        assert p is not None or t < 3000, "the first record would need a TIME_EXT"
        hv = hv and t == last + 1           # the second entry moves on in the next cycle
        dt = None if p is None else (t - p) >> shift
        cands = [(ty, v) for _, ty, v in sorted(by[t])]
        if dt is not None and dt >= 4096:
            cands.insert(0, (T_TIME_EXT, min(dt >> 12, 0xFFFF)))
        slots = min(1 if hv else 2, 512 - queued)
        if cands[0][0] == T_TIME_EXT and slots < 2:
            slots = 0
        acc = cands[:slots]
        lost += len(cands) - len(acc)
        first = True
        for ty, v in acc:
            if ty == T_TIME_EXT:
                out.append((ty, 0, v))
            else:
                out.append((ty, (None if dt is None else dt & 0xFFF) if first else 0, v))
                first = False
        if acc:
            p, queued = t, queued + len(acc)
        hv, last = len(acc) == 2 or (hv and len(acc) == 1), t
    return out, lost


def model(img, role, glitches=()):
    specs = [EngineSpec(img, role)] + [EngineSpec(img, r) for r in Role if r != role]
    return replay(specs, 0, glitches=glitches)


async def run_replay(dut, rep, role, shift, n):
    """The co-sim harness's run (test/cosim/harness.py) with capture on before RUN: the model's
    other engines replayed into uio_in, and the trace port checked against the model. Column 2's
    first n + 1 words are filled with a non-record (type 13) first: the SRAM model powers up as X,
    and the read-ahead past the last record would put X on MISO, which the Monitor reads."""
    await reset(dut)
    dut.uio_in.value = rep.stimulus[0]
    host = Host(dut)
    await host.write_words(COL2, [0xDEADBEEF] * (n + 1))
    for addr, data in rep.image.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(role)])
    await cap_start(host, shift=shift)
    mon = Monitor(dut, rep.stimulus, RUN_S0, False, sample2=True)
    await host.write(RUN, [1])
    while mon.tick <= rep.trace.ticks + 64:
        await RisingEdge(dut.clk)
    m = compare(rep.expected, mon.pulses)
    assert m is None, f"the RTL didn't run as the model did: {m}"
    return host


async def check_model(dut, rep, role, shift=0):
    want, want_lost = reference(rep, role, shift)
    host = await run_replay(dut, rep, role, shift, len(want))
    recs, lost = await cap_read(host)
    assert same(recs, want) and lost == want_lost, \
        f"{role.name}: RTL (CAP_LOST {lost})\n{show(recs)}\nmodel (CAP_LOST {want_lost})\n{show(want)}"
    return recs, lost


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P0", "P1", "MON"])
async def test_i2c_write(dut, role):
    """START, an address byte, the ACK and STOP (test_bus.i2c_write). The master owns SCL, so it
    runs no detector: BUS records only for P1 and MON. DATA: the byte for those who follow it,
    the ACK for those who follow that. MEAS from both bus CONDs; MARK 1."""
    r = Role[role]
    recs, _ = await check_model(dut, model(i2c_write(), r), r)
    types = [t for t, _, _ in recs]
    assert types.count(T_MEAS) == 2 and types[-1] == T_MARK
    assert ([(t, v) for t, _, v in recs if t == T_BUS] == ([] if r == Role.P0 else [(T_BUS, 0), (T_BUS, 1)]))
    data = [v for t, _, v in recs if t == T_DATA]
    assert data == {Role.P0: [0], Role.P1: [0xA4], Role.MON: [0xA4, 0]}[r], f"DATA {data}"


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P0", "P1", "MON"])
async def test_select_duplex(dut, role):
    """A duplex SPI byte under SELECT (test_bus.spi_select): each role follows at least one data
    line, so each gets one DATA record, packed (0x3C << 8 | 0xA4)."""
    r = Role[role]
    recs, _ = await check_model(dut, model(spi_select(), r), r, shift=1)
    assert [v for t, _, v in recs if t == T_DATA] == [0x3CA4]


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P1", "MON"])
async def test_i2c_bus_exit(dut, role):
    """A START mid-byte: the cut XFER makes no DATA record, and the bus exit makes no EVENT."""
    r = Role[role]
    recs, _ = await check_model(dut, model(i2c_write(confirm=4), r, glitches=[Glitch(0, 80, 3, 0)]), r)
    assert not any(t == T_DATA and v == 0xA4 for t, _, v in recs) and T_EVENT not in [t for t, _, _ in recs]


@cocotb.test(skip=GL)
@cocotb.parametrize(cs_fall=[None, 8, 9])
async def test_queue_drop(dut, cs_fall):
    """A HOLD (pc 4) followed late (now 10, past its midpoint) with ABORT, its line glitched low:
    OVERRUN, LEVEL and ABORT in one cycle, 8 after MARK 1 (now 2). The 2-entry queue takes the
    first two in kind order and drops ABORT (CAP_LOST 1). A SELECT START confirmed in that cycle
    (cs falls at tick 8) goes first, so LEVEL is dropped too (CAP_LOST 2); one confirmed the
    cycle after (tick 9) gets the second entry as it moves on (Δt 1). MARK 9 at abort_pc ends it."""
    d = Description("drop", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=0)
    d.mark(1)
    for _ in range(3):
        d.nop()
    d.hold(ln, 1, owner="a", prof=d.profile("H", nom=2, min=2, max=2), abort=True)
    d.halt()
    d.label("x")
    d.mark(9)
    d.halt()
    d.abort_to("x")
    img = compile_desc(d, check_timing=False, check_levels=False)
    glitches = [Glitch(0, 0, 40, 0)] + ([] if cs_fall is None else [Glitch(1, cs_fall, 30, 0)])
    recs, lost = await check_model(dut, model(img, Role.P1, glitches), Role.P1)
    overrun, level, start = (T_EVENT, 8, 4 << 4 | K_OVERRUN), (T_EVENT, 0, 4 << 4 | K_LEVEL), (T_BUS, 1, 0)
    want = {None: ([overrun, level], 1), 8: ([(T_BUS, 8, 0), (T_EVENT, 0, 4 << 4 | K_OVERRUN)], 2),
            9: ([overrun, level, start], 1)}[cs_fall]
    assert recs[1:-1] == want[0] and lost == want[1], show(recs)
    assert recs[0][::2] == (T_MARK, 1) and recs[-1][::2] == (T_MARK, 9)
