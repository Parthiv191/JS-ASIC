"""REPORT (architecture §7), in a build with it (`make REPORT=1`): the text on uo_out[6], read back by a UART
receiver that also checks every edge falls on a whole number of REPORT_DIV clk.

The records' reference is test_capture.py's (the model's trace, by isa §7); the findings' is the chip's own
FINDING register, which test_fuzz.py checks against the fuzz unit's model. The boot lines need `BOOT=1` too."""

import os
import re

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import AluOp, BrCond, FzOp, Instr, Op, Role, encode, li

from chip import (COL2, E_ROLE, ENG0, HALT, RUN, STATUS, Host, host_err, model, reset,
                  run_program, set_reg, wait_halted, words)
from test_bus import i2c_write, spi_select
from test_capture import (CAP_COUNT, CAP_CTRL, CAP_LOST, MEM2_BUSY, MEM2_MODE, T_BUS, T_DATA, T_EVENT, T_MARK,
                          T_MEAS, T_TIME_EXT, delay, mark, reference, run_replay, same, show, u16)
from test_fuzz import FZ, FZ_CTRL, FZ_LEN, LFSR_SEED, rtl_findings, wait_idle

BOOT = os.environ.get("BOOT") == "1"
REPORT_DIV = 0x16
REPORT_EN, ENABLE = 1 << 6, 1 << 0
TX = 1 << 6


class Uart:
    """An 8N1 receiver on uo_out[6]. `div` is the bit it expects, in clk; every edge is checked against it."""

    def __init__(self, dut, div):
        self.dut, self.div, self.text, self.k = dut, div, "", 0
        self.starts = []
        cocotb.start_soon(self._run())

    async def _level(self):
        await FallingEdge(self.dut.clk)
        self.k += 1
        return int(bool(int(self.dut.uo_out.value) & TX))

    async def _run(self):
        while True:
            if await self._level():
                continue
            self.starts.append(self.k)
            bits = [0] * 9
            bits[0] = [0] + [await self._level() for _ in range(self.div - 1)]
            for i in range(1, 9):
                bits[i] = [await self._level() for _ in range(self.div)]
            stop = [await self._level() for _ in range(self.div)]
            assert all(len(set(b)) == 1 for b in bits), "an edge inside a bit"
            assert not bits[0][0] and set(stop) == {1}, "a framing error"
            self.text += chr(sum(b[0] << i for i, b in enumerate(bits[1:])))

    async def idle(self, tries=10_000):
        """Wait until nothing has come for two characters."""
        n = -1
        for _ in range(tries):
            if n == (len(self.text), len(self.starts)) and len(self.text) == len(self.starts):
                return
            n = len(self.text), len(self.starts)
            await ClockCycles(self.dut.clk, 20 * self.div + 40)
        raise AssertionError("REPORT never went idle")

    def records(self):
        assert re.fullmatch(r"([0-9A-F]{8}\n)*", self.text), repr(self.text[:200])
        ws = [int(x, 16) for x in self.text.split()]
        return [(w >> 28, w >> 16 & 0xFFF, w & 0xFFFF) for w in ws]


async def rep_start(host, div=16, ctrl=REPORT_EN | ENABLE, mode=1):
    await host.write(REPORT_DIV, [div & 0xFF, div >> 8])
    await host.write(MEM2_MODE, [mode])
    await host.write(CAP_CTRL, [ctrl])


@cocotb.test()
async def test_default_rate(dut):
    """REPORT_DIV resets to 347, 115200 baud at 40 MHz (the reading built: the map's 434 is 50 MHz's), and
    CAP_CTRL and REPORT_DIV read back. Nothing is sent before report_en."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 347)
    assert await u16(host, REPORT_DIV) == 347
    await host.write(MEM2_MODE, [1])
    await host.write(CAP_CTRL, [ENABLE])
    await run_program(host, words([mark(0xBEF), HALT]))
    await wait_halted(host)
    await ClockCycles(dut.clk, 2000)
    assert not rx.starts
    await host.write(CAP_CTRL, [REPORT_EN])   # no enable: the log stays, and is printed
    assert await host.read(CAP_CTRL, 1) == [REPORT_EN]
    await rx.idle()
    (t, _, v), = rx.records()
    assert (t, v) == (T_MARK, 0xBEF) and await u16(host, CAP_COUNT) == 0
    gaps = {b - a for a, b in zip(rx.starts, rx.starts[1:])}
    assert gaps == {3470}, f"character spacing {gaps}"


RUNS = {
    "i2c_p1": (lambda: model(i2c_write(), Role.P1), Role.P1, {T_DATA, T_BUS, T_MEAS, T_MARK}),
    "i2c_mon": (lambda: model(i2c_write(), Role.MON), Role.MON, {T_DATA, T_BUS, T_MEAS, T_MARK}),
    "spi_mon": (lambda: model(spi_select(), Role.MON), Role.MON, {T_DATA, T_BUS}),
}


@cocotb.test()
@cocotb.parametrize(what=list(RUNS))
async def test_protocol_records(dut, what):
    """DATA, BUS, MEAS and MARK records of a protocol run, printed while it runs, are the model's."""
    make, role, types = RUNS[what]
    rep = make()
    want, want_lost = reference(rep, role)
    rxs = []

    async def attach():   # run_replay resets the chip: listen, and turn REPORT on once capture is
        while True:
            await FallingEdge(dut.clk)
            u = dut.user_project
            if int(u.rst_n_sync.value) and int(u.cap_ctrl.value) & 1:
                break
        u.g_rep.en.value, u.g_rep.u_rep.div.value = 1, 16
        rxs.append(Uart(dut, 16))
    cocotb.start_soon(attach())
    host = await run_replay(dut, rep, role, 0, len(want))
    await rxs[0].idle()
    recs = rxs[0].records()
    assert same(recs, want), f"REPORT\n{show(recs)}\nmodel\n{show(want)}"
    assert types <= {t for t, _, _ in recs} and await u16(host, CAP_LOST) == want_lost


@cocotb.test()
async def test_event_and_time_ext(dut):
    """EVENT (an ILLEGAL halt, kind 10) and TIME_EXT records."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 16)
    await rep_start(host)
    await run_program(host, words([mark(1), delay(4000), delay(4000), mark(2)]) + [0xFFFF_FFFF])
    await wait_halted(host)
    await rx.idle()
    recs = rx.records()
    want = [(T_MARK, None, 1), (T_TIME_EXT, 0, 1), (T_MARK, 3906, 2), (T_EVENT, None, 4 << 4 | 10)]
    assert same(recs, want), show(recs)


def counted(n, gap):
    """n MARKs carrying nothing but their Δt, then a last one. MARK, SUB, delay, BR."""
    return words([li(1, n), mark(7), *([delay(gap)] if gap else []),
                  Instr(Op.ALU, rd=1, ra=1, sub=int(AluOp.SUB), operand=1),
                  Instr(Op.BR, ra=1, sub=int(BrCond.NZ), operand=1), mark(9), HALT])


@cocotb.test()
async def test_fifo_wraps(dut):
    """Records slower than the UART (div 2, 180 clk a line, under the documented 16, to keep this short): 700 go
    through the 512-word column with none lost, in order. Column 2 stays busy until the last is out."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 2)
    await rep_start(host, div=2)
    await run_program(host, counted(700, 250))
    await ClockCycles(dut.clk, 700 * 256 + 100)
    await wait_halted(host)
    await rx.idle()
    recs = rx.records()
    gap = recs[1][1]
    assert 250 <= gap <= 258
    assert [r[::2] for r in recs] == [(T_MARK, 7)] * 700 + [(T_MARK, 9)]
    assert {r[1] for r in recs[1:700]} == {gap}, "a record is missing or out of order"
    assert await u16(host, CAP_LOST) == 0 and await u16(host, CAP_COUNT) == 0


@cocotb.test()
async def test_slower_than_the_records(dut):
    """The UART slower than the records: the column fills, later records are dropped and counted, and what is
    printed plus what is lost is all there was. The survivors stay in order: their Δt add up to the run's length
    (a dropped record leaves p alone)."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 16)
    await rep_start(host)
    await run_program(host, counted(3000, 0))
    await wait_halted(host, tries=500)
    assert int((await host.read(STATUS, 1))[0]) & MEM2_BUSY
    held = await u16(host, CAP_COUNT)
    assert held > 400
    # still draining: the host's own column 2 access and a change of mode are refused, and disturb no line
    assert await host.read(COL2, 4) == [0] * 4 and await host_err(host)
    await host.write(MEM2_MODE, [0])
    assert await host.read(MEM2_MODE, 1) == [1]
    await rx.idle(20_000)
    recs, lost = rx.records(), await u16(host, CAP_LOST)
    assert len(recs) + lost == 3001 and lost > 2000, f"{len(recs)} printed, {lost} lost"
    assert all(t == T_MARK for t, _, _ in recs)
    dt = [d for _, d, _ in recs[1:]]
    assert all(d % 6 == 0 for d in dt[:-1]) and sum(dt) <= 3000 * 6 + 4
    await host.write(CAP_CTRL, [REPORT_EN])   # capture itself holds column 2 while it is on
    assert not (await host.read(STATUS, 1))[0] & MEM2_BUSY


@cocotb.test()
async def test_restart_and_disable(dut):
    """A CAP_CTRL write with enable restarts the log under a running print: the line in flight finishes, the old
    records are gone. Clearing report_en stops after the line in flight, and the host can then read the rest."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 64)
    await rep_start(host, div=64)
    await run_program(host, words([mark(i) for i in range(1, 9)] + [HALT]))
    await wait_halted(host)
    await host.write(CAP_CTRL, [REPORT_EN | ENABLE])
    await run_program(host, words([mark(i) for i in range(0x21, 0x29)] + [HALT]))
    await wait_halted(host)
    while len(rx.text) < 9 * 4:
        await ClockCycles(dut.clk, 100)
    await host.write(CAP_CTRL, [0])
    await rx.idle()
    got = [v for _, _, v in rx.records()]
    k = next(i for i, v in enumerate(got) if v >= 0x20)
    assert 1 <= k <= 3 and got == list(range(1, k + 1)) + list(range(0x21, 0x21 + len(got) - k)), got
    n = await u16(host, CAP_COUNT)
    assert not (await host.read(STATUS, 1))[0] & MEM2_BUSY and n == 8 - (len(got) - k) > 0
    first = int(dut.user_project.rep_rp.value)
    rest = await host.read_words(COL2 + 4 * first, n)
    assert [w & 0xFFFF for w in rest] == list(range(0x29 - n, 0x29))


# ---------------------------------------------------------------- the fuzz unit's findings

def line_of(f):
    """isa §7's record type 5 for a FINDING register (kind 1-3, slot or 0x3F, iteration)."""
    kind, slot, it = f
    return f"{0x5 << 28 | (it & 0x1FF) << 7 | (slot & 0x1F) << 2 | kind - 1:08X}\n"


async def fuzz_setup(host, div=16):
    await host.write(FZ + FZ_CTRL, [1])
    await wait_idle(host)
    await host.write(FZ + FZ_LEN, [2])
    await host.write(FZ + LFSR_SEED, [0x34, 0x12])
    await rep_start(host, div, REPORT_EN, mode=0)


def fz(op, r=0):
    return Instr(Op.FZ, ra=r, sub=int(op)) if op == FzOp.TOK else Instr(Op.FZ, rd=r, sub=int(op))


@cocotb.test()
async def test_findings(dut):
    """New findings, one iteration a run; a hang; and a hang with every slot pinned: each line is the FINDING
    register's entry in isa §7's record form. An iteration that isn't new prints nothing."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 16)
    await fuzz_setup(host)
    want = ""
    prog = words([fz(FzOp.NEXT), fz(FzOp.TOK, 2), fz(FzOp.END, 1), HALT])
    for tok in (1, 2, 2, 3):
        n0 = (await rtl_findings(host))[0]
        await host.write(RUN, [0])
        await set_reg(host, 2, tok)
        await run_program(host, prog)
        await wait_halted(host)
        await wait_idle(host)
        n, log = await rtl_findings(host)
        if n > n0:
            want += line_of(log[1])
        await rx.idle()
        assert rx.text == want, f"{rx.text!r}, want {want!r}"
    assert want.count("\n") == 3

    d = Description("hang", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    with d.only("b"):
        d.fz_next("r0")
    d.hold(ln, 1, owner="a", prof=d.profile("H", nom=80, min=78, max=82), abort=True)
    d.halt()
    d.label("x")
    d.halt()
    d.abort_to("x")
    img = compile_desc(d, check_timing=False, check_levels=False)
    dut.uio_in.value = 0
    for pinned in (False, True):
        await host.write(RUN, [0])
        if pinned:
            for k in range(32):
                await host.write(FZ + 0x16, [k])
                await host.write(FZ + 0x18, [2, 0x11])
                await wait_idle(host)
        for addr, data in img.host_writes():
            await host.write(addr, data)
        await host.write(ENG0 + E_ROLE, [int(Role.P1)])
        await host.write(RUN, [1])
        await wait_halted(host)
        await wait_idle(host)
        kind, slot, it = (await rtl_findings(host))[1][1]
        assert kind == (3 if pinned else 2) and (slot == 0x3F) == pinned, (kind, slot, it)
        want += line_of((kind, slot, it))
        await rx.idle()
        assert rx.text == want, f"{rx.text!r}, want {want!r}"


@cocotb.test()
async def test_findings_faster_than_the_uart(dut):
    """12 new findings in a row, far faster than a line: the first is printed, those that come during a line are
    dropped, and FINDINGS_COUNT has them all (the reading built)."""
    await reset(dut)
    host, rx = Host(dut), Uart(dut, 16)
    await fuzz_setup(host)
    prog = words([li(3, 12), fz(FzOp.NEXT), fz(FzOp.TOK, 3), fz(FzOp.END, 1),
                  Instr(Op.ALU, rd=3, ra=3, sub=int(AluOp.SUB), operand=1),
                  Instr(Op.BR, ra=3, sub=int(BrCond.NZ), operand=1), HALT])
    await run_program(host, prog)
    await wait_halted(host)
    await wait_idle(host)
    n = (await rtl_findings(host))[0]
    await rx.idle()
    its = [int(x, 16) >> 7 & 0x1FF for x in rx.text.split()]
    dut._log.info(f"{n} findings, {len(its)} printed: iterations {its}")
    assert n >= 10 and its[0] == 1 and its == sorted(set(its)) and 1 <= len(its) < n


# ---------------------------------------------------------------- the boot's result

@cocotb.test(skip=not BOOT)
@cocotb.parametrize(what=["OK", "E1", "E2", "E3", "E4"])
async def test_boot_line(dut, what):
    """BOOT OK or BOOT E<n>, at the reset rate and with report_en 0. A good image that turns REPORT on prints its
    own records after it: standalone, with no host frame at all."""
    from test_boot import BAD, boot, image, simple
    prog = words([mark(0x234), HALT])
    good = image(simple(prog, extra=[(MEM2_MODE, b"\x01"), (CAP_CTRL, bytes([REPORT_EN | ENABLE]))]))
    data = {"OK": good, "E1": BAD["magic0"][0], "E2": BAD["version"][0], "E3": BAD["crc"][0],
            "E4": BAD["past_col1"][0]}[what]
    await boot(dut, data)
    rx = Uart(dut, 347)
    want = {"OK": 8 + 9}.get(what, 8)
    for _ in range(600):
        await ClockCycles(dut.clk, 1000)
        if len(rx.text) >= want:
            break
    await rx.idle()
    if what == "OK":
        assert re.fullmatch(r"BOOT OK\n3[0-9A-F]{3}0234\n", rx.text), repr(rx.text)
    else:
        assert rx.text == f"BOOT {what}\n", repr(rx.text)
