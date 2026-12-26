"""The bus (isa §4.7): the detector (I2C, SELECT), COND START/STOP done and followed, bus exits
and gated lines (isa §2), RAW EVT against a flag set in its own start cycle (isa §4.1), and the
detector across a debug stop (isa §4.0).

The co-sim cases also compare the RTL's own pins, cycle by cycle, with the model's drives
(`EngineTrace.drives`): a gated line's release and an exit's releases show only on the pins."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import EDGE_LAT, QUANT, BusKind, CondKind, Instr, Op, Owner, RawOp, cond_operand, encode

from chip import (ACT, COL1, DBG, E_EVT, E_NOW, E_REG_DATA, E_REG_SEL, E_ROLE, ENG0, GL, HALT, LINE, RUN, SOFT_RESET,
                  Bench, Host, eng_read, get_reg, line_byte, lines_with, model, nxt, reset, run_program, wait_halted,
                  words, write_tables)

BUS_KIND, BUS_AB, BUS_CONFIRM = 0x0454, 0x0455, 0x0456
DBG_HALT, DBG_STEP, E_BREAK = 0x0008, 0x0009, 0x10
CODEC = os.environ.get("CODEC") != "0"

if not GL:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "cosim"))
    from harness import cosim
    from emu.compiler import compile_desc
    from emu.cosim import replay
    from emu.desc import Description
    from emu.isa import Role
    from emu.model.system import EngineSpec, Glitch


async def cosim_pins(dut, rep, role, sample2=False):
    """Co-sim (trace and registers), then every pin of every line against the model's drives:
    released <-> oe 0; a level <-> oe 1 and that level (an OD line drives only 0)."""
    await reset(dut)            # the bench samples from here: no X
    bench = Bench(dut)
    await cosim(dut, rep, role, sample2=sample2)
    drives = rep.trace.engines[rep.engine].drives
    end = (rep.trace.engines[rep.engine].halt_cycle or len(drives)) - 1
    for t in range(1, min(end, len(drives))):
        for i, ln in enumerate(rep.image.lines):
            want = drives[t][i]
            out, oe = bench.pin(t, i if ln.pin is None else ln.pin)   # pin: default its index
            got = None if not oe else out
            assert got == want, f"line {i} at now {t}: RTL {got}, model {want}"


def i2c_write(confirm=None):
    """A master writes 0xA4 (MSB first) and the target ACKs, between a START and a STOP. The
    master holds sda low 40 cycles after START, so the targets have confirmed it (15 cycles)."""
    d = Description("i2cw", parties=("m", "t"))
    sda = d.line("sda", kind="od", owner="shared", idle=1)
    scl = d.line("scl", kind="od", owner="m", idle=1)
    d.bus("i2c", sda, scl, confirm=confirm)
    lane = d.lane("ln", sda, clk=scl, cpol=1, cpha=1, ldelay=3)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=40, min=30, max=0xFFFF)
    d.li("r0", 0xA4)
    d.cond("start", owner="m", prof=cnd, meas="r5")
    d.hold(sda, 0, owner="m", prof=setup)
    d.xfer(8, lane, owner="m", prof=bit, src="r0", dst="r1", msb_first=True, abort=True)
    d.xfer(1, lane, owner="t", prof=bit, src="zero", dst="r2", abort=True)
    d.cond("fall", scl, owner="m", prof=cnd)
    d.hold(sda, 0, owner="m", prof=bit)
    d.hold(scl, 1, owner="m", prof=bit)
    d.cond("stop", owner="m", prof=cnd, meas="r6")
    d.mark(1)
    d.halt()
    d.label("exit")
    d.mark(2)
    d.halt()
    d.abort_to("exit")
    return compile_desc(d)


def spi_select():
    """SELECT (CS) with a gated MISO: duplex 0xA4 / 0x3C between CS falling and rising. The
    target drives MISO only from its first driving step until its detector confirms CS rising."""
    d = Description("sel", parties=("m", "t"))
    cs = d.line("cs", owner="m", idle=1)
    sck = d.line("sck", owner="m", idle=0)
    mosi = d.line("mosi", owner="m", idle=1)
    miso = d.line("miso", owner="t", idle=1, gated=True)
    d.bus("select", cs)
    lane = d.lane("ln", mosi, clk=sck, cpol=0, cpha=1, data2=miso)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=20, min=10, max=0xFFFF)
    with d.only("m"):
        d.li("r0", 0xA4)
    with d.only("t"):
        d.li("r0", 0x3C)
    d.cond("start", owner="m", prof=cnd)
    d.hold(cs, 0, owner="m", prof=setup)
    d.xfer(8, lane, owner="m", prof=bit, src="r0", dst="r1", abort=True)
    d.cond("stop", owner="m", prof=cnd)
    d.mark(1)
    d.halt()
    d.label("exit")
    d.mark(2)
    d.halt()
    d.abort_to("exit")
    return compile_desc(d)


def kinds(rep):
    return [ev.kind for ev in rep.trace.engines[0].events]


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P0", "P1", "MON"])
async def test_i2c_write(dut, role):
    """START and STOP done by the master and followed by the others (MEAS from the flag's
    anchor), the address byte and the ACK, every pin as the model drives it."""
    r = Role[role]
    rep = model(i2c_write(), r)
    e = rep.trace.engines[0]
    assert e.regs[1] == 0xA4 and e.regs[2] == 0 and "MARK" in kinds(rep)
    if r != Role.P0:
        assert [k for _, k in e.bus_events] == ["START", "STOP"]
    await cosim_pins(dut, rep, r)


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P1", "MON"])
async def test_i2c_bus_exit(dut, role):
    """A START mid-byte (sda glitched low while scl is high, confirm 4): the followed XFER with
    ABORT makes a bus exit to abort_pc: a BUS record, no ABORT, no VIOL bit."""
    r = Role[role]
    rep = model(i2c_write(confirm=4), r, glitches=[Glitch(0, 80, 3, 0)])
    assert "BUS" in kinds(rep) and "ABORT" not in kinds(rep) and rep.trace.engines[0].regs[1] == 0
    await cosim_pins(dut, rep, r)


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P0", "P1", "MON"])
async def test_select_gated(dut, role):
    """SELECT with a gated MISO: the target drives it during the frame and releases it once its
    detector confirms CS rising; duplex dst = 0x3CA4 in every role."""
    r = Role[role]
    rep = model(spi_select(), r)
    assert rep.trace.engines[0].regs[1] == 0x3CA4
    if r == Role.P1:
        miso = [d[3] for d in rep.trace.engines[0].drives]
        assert 1 in miso or 0 in miso, "the target never drives MISO"
        assert miso[-1] is None, "MISO is not released after CS rises"
    await cosim_pins(dut, rep, r, sample2=True)


@cocotb.test(skip=GL)
async def test_select_exit(dut):
    """CS glitched high mid-frame: the target's XFER with ABORT exits; its gated MISO is released."""
    rep = model(spi_select(), Role.P1, glitches=[Glitch(0, 40, 6, 1)])
    assert "BUS" in kinds(rep)
    await cosim_pins(dut, rep, Role.P1)


@cocotb.test()
async def test_raw_evt_same_cycle(dut):
    """RAW EVT reads evt, then clears the masked bits (isa §4.1): a START flag confirmed in the
    cycle a RAW EVT starts wasn't read, so it must survive that RAW EVT's clear. RAW EVTs into r1-r4
    clear START every own cycle from 22; r5 reads it last. The START (sda falls while scl is
    high, confirm 1) is confirmed at w + 2 + 1, odd for w = 20 and even (a RAW EVT's start) for
    w = 21: either way exactly one read sees it."""
    SDA, SCL = 0, 1
    evt = Instr(Op.RAW, sub=int(RawOp.EVT), operand=0x01)
    prog = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=20)]
    prog += [Instr(Op.RAW, sub=int(RawOp.EVT), rd=k, operand=0x01) for k in (1, 2, 3, 4)]
    prog += [Instr(Op.RAW, sub=int(RawOp.EVT), rd=5, operand=0), HALT]
    lines = [line_byte(i, od=True, owner=2, idle=1) for i in range(8)]
    lines[SDA] = line_byte(SDA, od=True, owner=2, idle=1)
    lines[SCL] = line_byte(SCL, od=True, owner=0, idle=1)   # P0 owns scl: P1 runs the detector
    for w in (20, 21):
        await reset(dut)
        dut.uio_in.value = 1 << SDA | 1 << SCL
        host = Host(dut)
        bench = Bench(dut)
        await host.write(BUS_KIND, [1])
        await host.write(BUS_AB, [SDA | SCL << 3])
        await host.write(BUS_CONFIRM, [1])
        bench.at[w] = 1 << SCL                              # START: sda falls, scl high
        bench.at[w + 30] = 1 << SDA | 1 << SCL              # (a STOP well after the reads)
        await run_program(host, [encode(i) for i in prog], 1, lines)
        await wait_halted(host)
        reads = [await get_reg(host, k) & 1 for k in (1, 2, 3, 4)]
        last = await get_reg(host, 5) & 1
        assert sum(reads) + last == 1, f"w {w}: START read {reads} then {last}: lost or read twice"
        assert sum(reads) == 1, f"w {w}: the START (confirmed by 24) was read by none of r1-r4"


def i2c_scl_first(stretch):
    """An I2C write with SCL declared first, so SCL is line 0: a COND START/STOP's line field
    (0) then names SCL, while the step acts on bus_a (SDA)."""
    d = Description("i2cs", parties=("m", "t"))
    scl = d.line("scl", kind="od", owner="m", idle=1)
    sda = d.line("sda", kind="od", owner="shared", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("ln", sda, clk=scl, cpol=1, cpha=1, ldelay=3, stretch=stretch)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=40, min=30, max=0xFFFF)
    d.li("r0", 0xA4)
    d.cond("start", owner="m", prof=cnd, meas="r5")
    d.hold(sda, 0, owner="m", prof=setup)
    d.xfer(8, lane, owner="m", prof=bit, src="r0", dst="r1", msb_first=True, abort=True)
    d.xfer(1, lane, owner="t", prof=bit, src="zero", dst="r2", abort=True)
    d.cond("fall", scl, owner="m", prof=cnd)
    d.hold(sda, 0, owner="m", prof=bit)
    d.cond("rise", scl, owner="m", prof=cnd)
    d.cond("stop", owner="m", prof=cnd, meas="r6")
    d.mark(1)
    d.halt()
    d.label("exit")
    d.mark(2)
    d.halt()
    d.abort_to("exit")
    return compile_desc(d)


@cocotb.test(skip=GL)
@cocotb.parametrize(stretch=[False, True])
async def test_stop_with_scl_on_line0(dut, stretch):
    """A COND STOP the engine does releases bus_a (SDA). With SCL as line 0 and a stretch lane on
    it, the STOP must not wait for SCL's release as if it were a RISE on the clock (isa §4.3)."""
    await cosim_pins(dut, model(i2c_scl_first(stretch), Role.P0), Role.P0)


@cocotb.test(skip=GL)
async def test_select_confirm0(dut):
    """bus_confirm 0 on SELECT: a 1-cycle CS pulse sets the START and STOP flags as the model
    does, read by RAW EVT (verification's A14 item)."""
    d = Description("c0", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=0)
    with d.only("b"):
        d.raw_delay(60)
        d.raw_evt("r1", 0)
    d.halt()
    await cosim_pins(dut, model(compile_desc(d), Role.P1, glitches=[Glitch(0, 10, 1, 0)]), Role.P1)


@cocotb.test(skip=GL)
async def test_raw_rel_ends_letgo(dut):
    """A RAW REL of a PP clock releases the clocked OD byte's let-go with it (A14)."""
    d = Description("rr", parties=("a", "b"))
    clk = d.line("c", owner="a", idle=0)
    dat = d.line("d", "od", owner="a", idle=1)
    lane = d.lane("L", dat, clk=clk, cpol=0, cpha=1)
    d.xfer(2, lane, owner="a", prof=d.profile("H", nom=4, min=3, max=5), src="zero", dst="r1")
    with d.only("a"):
        d.raw_rel(clk)
        d.raw_delay(40)
    d.halt()
    rep = model(compile_desc(d, check_timing=False, check_levels=False), Role.P0)
    await cosim_pins(dut, rep, Role.P0)


@cocotb.test(skip=GL)
@cocotb.parametrize(role=["P0", "P1"])
async def test_late_bits_one_per_cycle(dut, role):
    """A 4-bit unclocked XFER that starts late: its owner drives, and its follower samples, one
    bit per cycle, never two at once (isa §4.3, A14)."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.li("r1", 0b0101)
    d.raw_delay(20)
    d.xfer(4, ln, owner="a", prof=d.profile("B", nom=2), src="r1", dst="r0")
    d.halt()
    r = Role[role]
    await cosim_pins(dut, model(compile_desc(d, check_timing=False), r), r)


# ---------------------------------------------------------------- a bus exit takes nothing
# A bus exit is decided before the step acts (isa §4.7): a src = FIFO or FZ XFER that exits in
# its start cycle pops no word or byte, and a follower that exits logs no sample.
def spi_fifo():
    """SELECT, duplex: the controller m and the target t each send two bytes from their TX FIFO
    (src = FIFO: m clocks them, t sends MISO in step), with an untimed gap between the bytes."""
    d = Description("sfifo", parties=("m", "t"))
    cs = d.line("cs", owner="m", idle=1)
    sck = d.line("sck", owner="m", idle=0)
    mosi = d.line("mosi", owner="m", idle=1)
    miso = d.line("miso", owner="t", idle=1)
    d.bus("select", cs)
    lane = d.lane("ln", mosi, clk=sck, cpol=0, cpha=1, data2=miso)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=20, min=10, max=0xFFFF)
    d.cond("start", owner="m", prof=cnd)
    d.hold(cs, 0, owner="m", prof=setup)
    d.xfer(8, lane, owner="m", prof=bit, src="fifo", dst="r1", abort=True)
    d.raw_delay(60)
    d.xfer(8, lane, owner="m", prof=bit, src="fifo", dst="r2", abort=True)
    d.cond("stop", owner="m", prof=cnd)
    d.mark(1)
    d.halt()
    d.label("exit")
    d.mark(2)
    d.halt()
    d.abort_to("exit")
    return compile_desc(d, check_timing=False)


SPI_FIFO_BYTE2 = 4   # COND START, HOLD, byte 1, DELAY, byte 2


def exit_at_start(rep, pc):
    """The model's engine made its bus exit in the start cycle of the step at `pc`."""
    e = rep.trace.engines[rep.engine]
    exits = [ev.cycle for ev in e.events if ev.kind == "BUS"]
    return exits == [now for p, now in e.starts if p == pc]


@cocotb.test(skip=GL)
@cocotb.parametrize(glitch=[False, True])
async def test_fifo_xfer_bus_exit(dut, glitch):
    """t (P1) with 0xA5 and 0x3C in TX. CS glitched high in the gap between the bytes: byte 2
    exits in its start cycle (STOP and START set), so only 0xA5 leaves TX and 0x3C stays for the
    host. Without the glitch both bytes go."""
    img = spi_fifo()
    gl = [Glitch(0, 240, 8, 1)] if glitch else []
    specs = [EngineSpec(img, Role.P1)] + [EngineSpec(img, r) for r in Role if r != Role.P1]
    rep = replay(specs, 0, glitches=gl, tx={0: [0xA5, 0x3C], 1: [0x11, 0x22]})
    e = rep.trace.engines[0]
    assert exit_at_start(rep, SPI_FIFO_BYTE2) if glitch else "BUS" not in kinds(rep)
    assert e.tx_left == int(glitch)
    await cosim_pins(dut, rep, Role.P1)


def late_follow():
    """t follows m's unclocked byte (ABORT) after a 60-cycle gap, so its first sample is due by
    the start cycle."""
    d = Description("late", parties=("m", "t"))
    cs = d.line("cs", owner="m", idle=1)
    dat = d.line("d", owner="m", idle=1)
    d.bus("select", cs)
    bit = d.profile("B", nom=12, min=10, max=14)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=20, min=10, max=0xFFFF)
    d.li("r0", 0xA4)
    d.cond("start", owner="m", prof=cnd)
    d.hold(cs, 0, owner="m", prof=setup)
    d.raw_delay(60)
    d.xfer(8, dat, owner="m", prof=bit, src="r0", dst="r1", abort=True)
    d.cond("stop", owner="m", prof=cnd)
    d.mark(1)
    d.halt()
    d.label("exit")
    d.mark(2)
    d.halt()
    d.abort_to("exit")
    return compile_desc(d, check_timing=False)


LATE_BYTE = 4   # LI, COND START, HOLD, DELAY, the byte


@cocotb.test(skip=GL)
async def test_bus_exit_no_sample(dut):
    """CS glitched high in the gap: t's follow exits in its start cycle, the cycle its first
    (late) sample is due without the glitch; the trace shows no sample there."""
    img = late_follow()
    plain = model(img, Role.P1)
    start = [now for p, now in plain.trace.engines[0].starts if p == LATE_BYTE]
    assert start and start[0] in [s.cycle for s in plain.trace.engines[0].samples]
    rep = model(img, Role.P1, glitches=[Glitch(0, 60, 8, 1)])
    assert exit_at_start(rep, LATE_BYTE)
    await cosim_pins(dut, rep, Role.P1)


# ---------------------------------------------------------------- a debug stop freezes the detector
# isa §4.0: a debug halt freezes `now`, `tb` and the detector. The expected values come from §4.0, §4.2 and
# §4.7 counted in the engine's own time, in which a stop is only the 2 cycles its resume costs.
A, B = 1, 2                      # the levels of the bus lines: bus_a on pin 0, bus_b on pin 1
CONFIRM, BOUND = 15, 60          # the confirm window; how long past the stop the COND waits for its flag
STOP_AT = 322                    # `now` of the boundary the engine stops at: 2, then a DELAY of 320
EDGES = {   # kind: bus_kind, the COND that follows it; the levels before the edge, after it, and with the window broken
    "i2c_start": (BusKind.I2C, CondKind.START, A | B, B, 0),
    "i2c_stop": (BusKind.I2C, CondKind.STOP, B, A | B, A),
    "select_start": (BusKind.SELECT, CondKind.START, A | B, B, A | B),
    "select_stop": (BusKind.SELECT, CondKind.STOP, B, A | B, B),
    "se0": (BusKind.SE0, CondKind.STOP, B, 0, A),
}
KINDS = [k for k in EDGES if k != "se0" or CODEC]   # the SE0 detector comes with the CODEC


async def load_bus(dut, kind, eng, pre):
    """Reset, and engine `eng` as party 1 on a `kind` bus of party 0's, with the program `pre`, then a followed COND
    on the event with MEAS into r1 (0xFFFF if it times out), then HALT."""
    bus_kind, cond, before, _, _ = EDGES[kind]
    await reset(dut)
    dut.uio_in.value = before
    host = Host(dut)
    prog = pre + [Instr(Op.COND, owner=Owner.P0, prof=1, operand=cond_operand(cond, meas_rd=1)), HALT]
    await host.write_words(COL1, words(prog))
    lines = {f"L{i}": line_byte(i, od=True, owner=0, idle=before >> i & 1) for i in range(2)}
    await host.write(LINE, lines_with(**lines))
    await write_tables(host, profs={1: (0, 1, STOP_AT + BOUND)})
    await host.write(BUS_KIND, [int(bus_kind), 0 | 1 << 3, CONFIRM])
    await host.write(ENG0 + 0x100 * eng + E_ROLE, [1])
    await host.write(ENG0 + 0x100 * eng + E_REG_SEL, [1])
    return host


async def result(host, eng):
    """(r1, NOW) once the program has run its HALT, in one frame."""
    await wait_halted(host, eng)
    v = await eng_read(host, E_REG_DATA, E_NOW + 3 - E_REG_DATA, eng)
    return v & 0xFFFF, v >> 8 * (E_NOW - E_REG_DATA)


def expected(c, start):
    """(r1, NOW) for a COND that starts at `start`, the event's edge detected in the engine's cycle `c` (None: no
    event). The COND's `tb` is 0, so MEAS gives the event's anchor, c - EDGE_LAT."""
    done = max(start, c + CONFIRM + 1) if c is not None else STOP_AT + BOUND + EDGE_LAT + QUANT + CONFIRM + 1
    return max(c - EDGE_LAT, 0) if c is not None else 0xFFFF, nxt(start, done)


async def stopped_run(host, eng, wave, end=None):
    """One run with a DBG_HALT that stops the engine at STOP_AT. `wave`: (cycle, levels) pairs, the cycle in which
    the detector first reads them, counted from RUN in clk. `end`: write this register (RUN or SOFT_RESET) during the
    stop. Returns the first cycle that runs after the stop."""
    dut, bit = host.dut, 1 << eng
    await host.write(SOFT_RESET, [bit])
    bench = Bench(dut)
    bench.at = {t - 2: v for t, v in wave}   # 2 cycles in the synchronizer
    await host.write(RUN, [bit])

    async def at(t):
        while bench.k_act is None:
            await ClockCycles(dut.clk, 1)
        await ClockCycles(dut.clk, max(1, t - bench.now_of(bench.k)))

    def running(t):                          # ACT is a flop: it shows a cycle's `running` in the next one
        return bench.samples[bench.k_act - 2 + t + 1][0] & ACT

    await at(16)
    await host.write(DBG_HALT, [bit])
    await at(STOP_AT + 40)
    if end is not None:
        await host.write(end, [bit if end == SOFT_RESET else 0])
    await host.write(DBG_HALT, [0])
    await at(STOP_AT + 450)
    bench.task.cancel()
    assert running(STOP_AT) and not running(STOP_AT + 1), "the engine didn't stop where the test needs it to"
    return next((t for t in range(STOP_AT + 1, STOP_AT + 440) if running(t)), None)


@cocotb.test()
@cocotb.parametrize(kind=KINDS, eng=[0, 1])
async def test_dbg_halt_freezes_the_detector(dut, kind, eng):
    """An edge whose confirm window a DBG_HALT cuts is still confirmed, at its own time: its window goes on after the
    resume from where it stopped. What the bus does during the stop is missed, but a window that no longer holds at the
    resume fails there. A run stopped or reset in the stop leaves nothing for the next."""
    _, _, before, after, broken = EDGES[kind]
    host = await load_bus(dut, kind, eng, [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=STOP_AT - 2)])
    s, start = STOP_AT, STOP_AT + 2          # the stop's boundary cycle; the COND's start after the resume
    r = await stopped_run(host, eng, [])     # the resume's first cycle, the same clk in every run
    assert await result(host, eng) == expected(None, start)
    quiet = r - s - 1                        # clks the stop lasts
    cases = [("bounces in the stop", s - 4, [(s - 4, after), (s + 1, broken), (r - 1, after)]),
             ("2 cycles before the stop", s - 2, [(s - 2, after)])]
    if not GL:
        cases += [("breaks in the stop", None, [(s - 4, after), (s + 1, broken)]),
                  ("breaks at the resume", None, [(s - 4, after), (r, broken)])]
        cases += [(f"at the stop {t - s:+}", t, [(t, after)]) for t in (s - CONFIRM, s - CONFIRM + 1, s)]
        cases += [("in the stop's first cycle", None, [(s + 1, after)]), ("in its last", None, [(r - 1, after)]),
                  ("in the resume's first cycle", r, [(r, after)])]
    bad = []
    for what, c, wave in cases:
        assert await stopped_run(host, eng, wave + [(s + 440, before)]) == r
        want = expected(c - quiet if c is not None and c > s else c, start)
        got = await result(host, eng)
        if got != want:
            bad.append(f"edge {what}: (r1, NOW) {got}, want {want}")
    for end in (RUN, SOFT_RESET):
        assert await stopped_run(host, eng, [(s - 4, after), (s + 20, before)], end) is None
        await host.write(RUN, [1 << eng])
        got = await result(host, eng)
        if got != expected(None, s):
            bad.append(f"a run after {end:#x} in the stop: (r1, NOW) {got}, want {expected(None, s)}")
    assert not bad, f"{kind}, the stop at {s}, {quiet} clk long:\n" + "\n".join(bad)


@cocotb.test()
@cocotb.parametrize(kind=KINDS, eng=[0, 1])
async def test_halted_at_run_keeps_the_edge(dut, kind, eng):
    """DBG_HALT set before RUN stops the engine at its first instruction, now = 2, the cycle it first reads the wires
    in: a bus already at the event's level then is a candidate, and it is confirmed after the resume."""
    _, _, _, after, _ = EDGES[kind]
    host = await load_bus(dut, kind, eng, [])
    dut.uio_in.value = after
    await host.write(DBG_HALT, [1 << eng])
    await host.write(RUN, [1 << eng])
    await wait_halted(host, eng)
    await host.write(DBG_HALT, [0])
    assert await result(host, eng) == expected(2, 4)


@cocotb.test(skip=DBG & 3 != 3)
@cocotb.parametrize(kind=KINDS, eng=[0, 1])
async def test_break_and_steps_in_the_confirm_window(dut, kind, eng):
    """A breakpoint 2 cycles after the edge, then four DBG_STEPs, each stopping the engine again 4 cycles of its time
    later: the window runs only while the engine does, so it ends in the last step."""
    nop = Instr(Op.NOP)
    host = await load_bus(dut, kind, eng, [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=STOP_AT - 2)] + [nop] * 4)
    c = STOP_AT - 2
    bench = Bench(dut)
    bench.at[c - 2] = EDGES[kind][3]
    await host.write(ENG0 + 0x100 * eng + E_BREAK, [1, 1 << 7])
    await host.write(RUN, [1 << eng])
    seen = []
    for k in range(5):
        if k:
            await host.write(DBG_STEP, [1 << eng])
        await wait_halted(host, eng)
        seen.append((await eng_read(host, E_NOW, 3, eng) - STOP_AT, await eng_read(host, E_EVT, 1, eng)))
    flag = 1 << (EDGES[kind][1] == CondKind.STOP)
    assert seen == [(1, 0), (5, 0), (9, 0), (13, 0), (17, flag)], f"(NOW past the breakpoint, EVT) per stop: {seen}"
    await host.write(DBG_HALT, [0])
    assert await result(host, eng) == expected(c, STOP_AT + 4 * 4 + 2)
