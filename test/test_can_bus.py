"""Three RTL chips on one CAN bus (can_bus.v), the library's `can` in every role: `make BENCH=can`.

test/cosim/test_cosim_can.py compares one chip with the model, on a bus the model made. Here every bit
on the bus comes from the chips' own D pins, or from the test's `xd`, and a receiver written from the
Bosch specification (toolchain/tests/can_oracle.py) judges it."""
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, Timer
from cocotb.utils import get_sim_time

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "toolchain" / d) for d in ("", "tests")]
import can_oracle as oracle  # noqa: E402
from chip import CS_N, E_FIFO_COUNTS, E_HALTED, E_IRQ_ID, E_ROLE, E_RXDATA, E_STATUS, E_TXDATA  # noqa: E402
from chip import ENG0, IRQ, RUN, SOFT_RESET, Host, eng_read  # noqa: E402

from emu.compiler import compile_desc  # noqa: E402
from emu.isa import TX_DEPTH, Role  # noqa: E402
from emu.protocols import can  # noqa: E402

TX, RX, MON = Role.P0, Role.P1, Role.MON
IMG = compile_desc(can.build())
PERIODS = (25_000, 25_010, 24_900)      # ps: the chips' clocks, up to 0.44% apart
BIT = 2000                              # ns
DBG_HALT = 0x0008
loaded = []                             # the hosts, once their chips hold the program


def frame(ident, data=(), rtr=0, dlc=None):
    return dict(id=ident, rtr=rtr, dlc=len(data) if dlc is None else dlc, data=list(data))


def words(*frames):
    return [w for f in frames for w in can.words(f["id"], f["data"], f["rtr"], f["dlc"])]


def pushes(*frames):
    return [w for f in frames for w in can.pushes(f["id"], f["data"], f["rtr"], f["dlc"])]


def heard(*frames):
    return [dict(f, ack=True) for f in frames], []


async def together(*coros):
    for task in [cocotb.start_soon(c) for c in coros]:
        await task


async def bring_up(dut, roles, loop):
    """The three chips stopped, each with its role's pins; the program is loaded once a simulation."""
    dut.loop.value, dut.xd.value = loop, 1
    chips = [dut.a, dut.b, dut.c]
    for c, period in zip(chips, PERIODS):
        cocotb.start_soon(Clock(c.clk, period, unit="ps").start())
    first = not loaded
    if first:
        for c in chips:
            c.ena.value, c.ui_in.value, c.rst_n.value = 1, CS_N, 0
        await Timer(1, unit="us")
        for c in chips:
            c.rst_n.value = 1
        await Timer(1, unit="us")
        loaded[:] = [Host(c) for c in chips]

    async def one(host, role):
        tables, program = can.wired(IMG, role, 4, 1, 6).host_writes()
        if first:
            await host.write(*program)
        await host.write(RUN, [0])
        await host.write(SOFT_RESET, [1])
        await host.write(IRQ, [0xFF])
        await host.write(*tables)
        await host.write(ENG0 + E_ROLE, [int(role)])
    await together(*[one(h, r) for h, r in zip(loaded, roles)])
    return loaded


async def push(host, queue):
    """The host's words, while the engine runs too: never into a full FIFO, and none once it halted."""
    for w in queue:
        while await eng_read(host, E_FIFO_COUNTS) & 7 >= TX_DEPTH:
            if await eng_read(host, E_STATUS) & E_HALTED:
                return
            await ClockCycles(host.dut.clk, 50)
        await host.write(ENG0 + E_TXDATA, [w & 0xFF, w >> 8], pair=True)


async def start(hosts, queues):
    """RUN for all three at once, each sender with its first words."""
    await together(*[push(h, q[:TX_DEPTH]) for h, q in zip(hosts, queues)])
    await together(*[h.write(RUN, [1]) for h in hosts])
    await together(*[push(h, q[TX_DEPTH:]) for h, q in zip(hosts, queues)])


async def result(host):
    """What the host reads at the end: (the pushes, IRQ_ID, halted)."""
    rx = []
    while await eng_read(host, E_FIFO_COUNTS) >> 4:
        b = await host.read(ENG0 + E_RXDATA, 2, pair=True)
        rx.append(b[0] | b[1] << 8)
    return rx, await eng_read(host, E_IRQ_ID, 2), bool(await eng_read(host, E_STATUS) & E_HALTED)


def record(dut):
    """R's changes from now on, (ns, level), as the reference reads them."""
    edges = [(0, 1)]
    t0 = get_sim_time("ns")

    async def watch():
        while True:
            await dut.r.value_change
            edges.append((get_sim_time("ns") - t0, int(dut.r.value)))
    cocotb.start_soon(watch())
    return edges


def read(edges):
    return oracle.decode({"rxd": edges}, 10**9)


async def drive(dut, wave):
    """`xd` from now on: (ns, level) changes."""
    t = 0
    for at, level in wave:
        if at > t:
            await Timer(round((at - t) * 1000), unit="ps")
            t = at
        dut.xd.value = level


@cocotb.test()
@cocotb.parametrize(loop=[60, 185])
async def test_a_frame_is_acknowledged(dut, loop):
    """`a` sends, `b` acknowledges, `c` monitors."""
    frames = [frame(0x123, [0xF8, 0x3C, 0x00]), frame(0x5C5, rtr=1, dlc=5)]
    hosts = await bring_up(dut, (TX, RX, MON), loop)
    edges = record(dut)
    await start(hosts, (words(*frames), [], []))
    await Timer(200, unit="us")
    assert read(edges) == heard(*frames)
    assert [await result(h) for h in hosts] == [([0, 0], 0, False)] + [(pushes(*frames), 0, False)] * 2


@cocotb.test()
@cocotb.parametrize((("ours", "theirs", "bit"), [(0x123, 0x122, 10), (0x7C1, 0x781, 4), (0x7C1, 0x381, 0)]))
async def test_arbitration(dut, ours, theirs, bit):
    """`a` and `b` start together. `b` has the lower ID and wins at a's bit `bit` (a stuff bit follows
    bit 4): its frame is whole, and `a` stops there."""
    winner = frame(theirs, [2, 0xFF])
    hosts = await bring_up(dut, (TX, TX, RX), 185)
    edges = record(dut)
    await start(hosts, (words(frame(ours, [1])), words(winner), []))
    await Timer(250, unit="us")
    assert read(edges) == heard(winner)
    assert [await result(h) for h in hosts] == [([], can.LOST + bit, True), ([0], 0, False), (pushes(winner), 0, False)]


@cocotb.test()
@cocotb.parametrize((("at", "lost"), [(20, True), (31, True), (90, False)]))
async def test_a_frame_queued_on_a_busy_bus(dut, at, lost):
    """Another node sends two frames with lower IDs, 3 bits apart, on a slow clock. a's host queues a frame
    `at` bits after they begin: it loses to the second one, or goes out after it. Every frame is whole."""
    others, ours = [frame(0x100, [k, 0x5A]) for k in range(2)], frame(0x555)     # 8 pushes, a full FIFO
    hosts = await bring_up(dut, (TX, RX, MON), 100)
    edges = record(dut)
    await start(hosts, ([], [], []))
    node = cocotb.start_soon(drive(dut, oracle.waveform(others, "crystal_slow", 10**9, ack=1)["rxd"]))
    await Timer(at * BIT, unit="ns")
    await push(hosts[0], words(ours))
    await node
    await Timer(230, unit="us")
    sent = others + [ours] * (not lost)
    assert read(edges) == heard(*sent)
    (rx, irq, halted), *rest = [await result(h) for h in hosts]
    assert (rx, halted) == (([], True) if lost else ([0], False))
    assert can.LOST <= irq <= can.LOST + 12 if lost else irq == 0, irq
    assert [r[0] for r in rest] == [pushes(*sent)] * 2


@cocotb.test()
@cocotb.parametrize(late=[0, 8])
async def test_a_rejected_frame(dut, late):
    """Another node's error flag begins at the ACK slot or, 8 bits later, at the last bit of the end of
    frame: `a` stops, and never reports an ACK."""
    f = frame(0x123, [1, 2, 3])
    hosts = await bring_up(dut, (TX, RX, MON), 100)
    cocotb.start_soon(start(hosts, (words(f), [], [])))
    await FallingEdge(dut.da)
    await Timer((len(oracle.wire(f)) - 9 + late) * BIT, unit="ns")
    dut.xd.value = 0
    await Timer(6 * BIT, unit="ns")
    dut.xd.value = 1
    await Timer(20 * BIT, unit="ns")
    assert await result(hosts[0]) == ([], can.FLAGGED, True)


@cocotb.test()
async def test_a_debug_stop_holds_the_bus(dut):
    """can.py's limits: DBG_HALT leaves D as it was, dominant here, until RUN 0."""
    hosts = await bring_up(dut, (TX, RX, MON), 100)
    cocotb.start_soon(start(hosts, (words(frame(0, [0] * 8)), [], [])))
    await FallingEdge(dut.da)
    await Timer(3 * BIT, unit="ns")                                 # past the ID's first stuff bit
    await hosts[0].write(DBG_HALT, [1])
    await Timer(12 * BIT, unit="ns")                                # it stops at the end of an instruction
    for _ in range(20):
        assert not int(dut.da.value)
        await Timer(BIT, unit="ns")
    await hosts[0].write(RUN, [0])
    assert int(dut.da.value)
    await hosts[0].write(DBG_HALT, [0])
