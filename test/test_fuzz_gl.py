"""The fuzz unit seen only through the host port and the pins, so these tests also run at gate level.

test_fuzz compares the unit draw for draw through the RTL's trace port and hierarchy, which the
netlist doesn't have. Here the reference is the model, toolchain/emu/fuzz/unit.py, run by the
co-sim's replay (pure Python):
- test_fuzz_gl_clear: what FZ_CTRL.clear leaves in column 2, FZ_STATUS, and for how many cycles
  the unit is off, timed by an fz.next on engine 0;
- test_fuzz_gl_campaign: a campaign in one RUN, then the bytes on the wire, every pin and ACT,
  engine 0's registers, the readable configuration and LFSR, FINDINGS_COUNT and FINDING,
  STAGE_DATA, the corpus and the bitmap.
Expected values come from the model and fuzz-area.md. Only the clear test's offsets
(CLEAR_END, BUSY_AT) were found on the RTL: they also hold the SPI and RUN timing."""

import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from chip import ACT, COL1, COL2, ENG0, E_ROLE, RUN, Bench, Host, get_reg, reset, set_reg, wait_halted
from emu.compiler import compile_desc
from emu.cosim import act, compare_pins, pins, replay
from emu.desc import Description
from emu.fuzz.unit import FuzzConfig, FuzzUnit
from emu.isa import FzOp, Instr, Op, RawOp, Role, encode
from emu.model.system import EngineSpec
from emu.protocols import slack
from test_fuzz import (BM_BASE, FZ, FZ_CTRL, FZ_LEN, FZ_MODE, FZ_STATUS, K_BASE, LP_BASE, ST_BUSY, ST_READY, fz_read,
                       fz_setup, model_corpus, model_findings, rtl_corpus, rtl_findings, wait_idle)

ST_ARMED = 8
STAGE_SEL, STAGE_DATA = 0x14, 0x15

# ---------------------------------------------------------------- FZ_CTRL.clear
# The probe: RAW DELAY, fz.next r0, HALT. fz.next's rd is FZ_LEN while the unit is on and 0 while
# it is off (FZ_STATUS.ready low). The clear frame starts x cycles after ACT first reads 1. At
# x = CLEAR_END the probe's fz.next comes CLEAR_OFF cycles after the clear's write lands, the
# clear's last off cycle: one for the queued clear, then its 154 column 2 writes (K 8, FL 2, LP 16,
# BM 128 words). At CLEAR_END - 1 it comes a cycle later and finds the unit on. CLEAR_END also
# holds the SPI frame and the RUN path, which the host can't time apart. The clear's first edge
# isn't timed: with the write next to the probe's fz.next, two frame offsets a cycle apart
# landed their write in the same cycle (seen on the RTL, cause not known).
PROBE_DELAY, PROBE_LEN = 440, 5
CLEAR_END, CLEAR_OFF = 21, 155
BUSY_AT = 244   # an FZ_STATUS read frame started here samples inside the probe's fz.next
JUNK = 0xA5A5A5A5


async def probe(dut, host, x, frame):
    """RUN the probe on engine 0 and start the host frame `frame()` x cycles after ACT first
    reads 1. Returns r0 and the frame's result."""
    await host.write(RUN, [0])
    await set_reg(host, 0, 0xBEEF)
    await host.write(RUN, [1])
    while not int(dut.uo_out.value) & ACT:
        await RisingEdge(dut.clk)
    await ClockCycles(dut.clk, x)
    got = await frame()
    await wait_halted(host)
    await wait_idle(host)
    return await get_reg(host, 0), got


@cocotb.test()
async def test_fuzz_gl_clear(dut):
    """Reset leaves the unit off. A clear sets ready, zeroes K, FL and the bitmap and makes LP
    the identity map, over junk the host wrote. The probe finds the unit off mid-clear and at
    the clear's last cycle, and on a cycle later. FZ_STATUS read during an fz.next shows busy."""
    await reset(dut)
    host = Host(dut)
    assert (await fz_read(host, FZ_STATUS))[0] == 0, "FZ_STATUS after reset"
    for word, n in ((K_BASE, 1), (K_BASE + 7, 3), (LP_BASE, 1), (LP_BASE + 15, 1), (BM_BASE, 1), (BM_BASE + 127, 1)):
        await host.write_words(COL2 + 4 * word, [JUNK] * n)   # K_BASE + 7: K's last word and FL
    await host.write(FZ + FZ_CTRL, [1])
    assert (await fz_read(host, FZ_STATUS))[0] == ST_READY, "FZ_STATUS after a clear"
    assert await host.read_words(COL2 + 4 * K_BASE, 10) == [0] * 10, "K and FL after a clear"
    lp = bytes(await host.read(COL2 + 4 * LP_BASE, 64))
    assert lp == bytes(b for k in range(32) for b in (0, k)), f"LP after a clear: {lp.hex()}"
    bm = await host.read_words(COL2 + 4 * BM_BASE, 1) + await host.read_words(COL2 + 4 * (BM_BASE + 127), 1)
    assert bm == [0, 0], f"the bitmap's first and last words after a clear: {bm}"
    await host.write(FZ + FZ_MODE, [0b101])   # wire mode, a 4K bitmap
    assert (await fz_read(host, FZ_MODE))[0] == 0b101, "FZ_MODE reads back"
    await host.write(FZ + FZ_MODE, [0])

    await host.write(FZ + FZ_LEN, [PROBE_LEN])
    prog = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=PROBE_DELAY), Instr(Op.FZ, rd=0, sub=int(FzOp.NEXT)),
            Instr(Op.HALT)]
    await host.write_words(COL1, [encode(i) for i in prog])
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    got = {x: (await probe(dut, host, x, lambda: host.write(FZ + FZ_CTRL, [1])))[0]
           for x in (CLEAR_END - 1, CLEAR_END, CLEAR_END + CLEAR_OFF // 2)}
    assert list(got.values()) == [PROBE_LEN, 0, 0], f"fz.next's rd by clear offset: {got}"

    r0, status = await probe(dut, host, BUSY_AT, lambda: fz_read(host, FZ_STATUS))
    assert r0 == PROBE_LEN
    assert status[0] == ST_ARMED | ST_READY | ST_BUSY, f"FZ_STATUS during fz.next: {status[0]:#x}"
    assert (await fz_read(host, FZ_STATUS))[0] == ST_ARMED | ST_READY, "FZ_STATUS after fz.next"


# ---------------------------------------------------------------- a campaign
P = 8            # cycles per bit on the wire
ITERS = 16       # the last one hangs
MSG = 3          # FZ_LEN: bytes per message


def fz_loop():
    """ctl loops: fz.next r0, then MSG frames on tx (a start bit, 8 data bits from src = FZ, LSB
    first, a stop bit), each answered by dev on rx and queued again with fz.tok, then fz.end r1,
    whose verdict it shifts into r6. dev answers byte & 1 after (byte & 3) rounds, so
    fingerprints repeat and some iterations are not new. In iteration ITERS it waits 40 rounds,
    past ctl's window: ctl times out, a hang, and abort_pc halts."""
    d = Description("fz_loop", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    bit = d.profile("BIT", nom=P, min=P - slack(P, 20000), max=P + slack(P, 20000))
    lat = d.profile("LAT", nom=1, min=0, max=60)
    d.abort_to("out")
    with d.only("dev"):
        d.li("r7", ITERS)
    d.label("top")
    with d.only("ctl"):
        d.fz_next("r0")
    with d.only("dev"):
        d.alu("sub", "r7", "r7", 1)
    d.li("r4", MSG)
    d.label("byte")
    d.cond("fall", tx, owner="ctl")
    d.hold(tx, 0, owner="ctl", prof=bit)
    d.xfer(8, tx, owner="ctl", prof=bit, src="fz", dst="r2")
    d.hold(tx, 1, owner="ctl", prof=bit)
    with d.only("dev"):
        d.alu("and", "r3", "r2", 3)
        d.br("wait", "nz", "r7")
        d.li("r3", 40)
        d.label("wait")
        d.br("go", "z", "r3")
        d.alu("sub", "r3", "r3", 1)
        d.br("wait")
        d.label("go")
        d.alu("and", "r5", "r2", 1)
    d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    d.hold(rx, 0, owner="dev", prof=bit)
    d.xfer(8, rx, owner="dev", prof=bit, src="r5", dst="r3")
    d.hold(rx, 1, owner="dev", prof=bit)
    with d.only("ctl"):
        d.fz_tok("r3")
    d.alu("sub", "r4", "r4", 1)
    d.br("byte", "nz", "r4")
    with d.only("ctl"):
        d.fz_end("r1")
        d.alu("shl", "r6", "r6", 1)
        d.alu("or", "r6", "r6", "r1")
    d.br("top")
    d.label("out")
    d.halt()
    return compile_desc(d, check_timing=False)


class Recorder(FuzzUnit):
    """The model's unit, keeping the message each fz.next staged, the ops it ran, and the empty
    slots it copied from (picked, or a SPLICE's donor)."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sent, self.ops, self.blank = [], set(), set()

    def next(self):
        empty = [not n for n in self.length]
        n = super().next()
        self.sent.append(self.staged())
        for op, *args in (t.split() for t in self.trace):
            self.ops.add(op)
            if op in ("pick", "splice") and empty[int(args[0])]:
                self.blank.add(int(args[0]))
        return n


def wire_bytes(levels):
    """The frames on one pin's levels, one per cycle: a fall, then 8 data bits LSB first after
    a start bit, each sampled mid-bit."""
    out, t = [], 1
    while t < len(levels):
        if levels[t - 1] and not levels[t]:
            out.append(sum(levels[t + P * (i + 1) + P // 2] << i for i in range(8)))
            t += 10 * P
        else:
            t += 1
    return bytes(out)


def pin_levels(samples, pin):
    """A pin's level per cycle from (uio_oe, uio_out) pairs; released reads 1, as tx idles."""
    return [out >> pin & 1 if oe >> pin & 1 else 1 for oe, out in samples]


@cocotb.test()
async def test_fuzz_gl_campaign(dut):
    """ITERS iterations of fz_loop with one seed slot, MASK freezing byte 0 and a 1024-bit
    bitmap. The messages on tx are the ones the model staged, and every pin and ACT match the
    model's cycle for cycle. Over the host port, the configuration reads back as written, and
    after the run these match the model: r0 (fz.next's length), r1 and r6 (fz.end's verdicts),
    r2 (the last byte sent), FZ_STATUS, the LFSR's top half, FINDINGS_COUNT and FINDING, the
    last staged message through STAGE_DATA, every slot's K, LP and data, and the bitmap."""
    cfg = FuzzConfig(seed=0xBEEF, length=MSG, mask=0xFFFFFFFE, bitmap_bits=1024)
    seeds = {0: (bytes(MSG), 15, False)}
    img = fz_loop()
    unit = Recorder(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, data, energy, pinned)
    rep = replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
    s = unit.stats
    assert (s.iterations, s.hangs) == (ITERS, 1) and 4 <= s.new < ITERS - 1 and s.empty_picks >= 1, s
    assert unit.ops >= {"delete", "dup", "splice", "flip", "interesting", "add", "random", "masked"}, unit.ops
    sent = b"".join(unit.sent[:-1]) + unit.sent[-1][:1]   # the hang comes at the last message's first reply
    tx_pin = rep.trace.lines[0].pin or 0
    end = rep.trace.ticks + 64
    want_pins = pins(rep.trace, 0, range(end))
    assert wire_bytes(pin_levels(want_pins, tx_pin)) == sent, "the decoder misreads the model's own wire"
    stim = rep.stimulus
    assert len(set(stim[:3])) == 1, "Bench drives uio_in from now = 3"

    await reset(dut)
    host = Host(dut)
    await fz_setup(host, cfg, seeds)
    mode, mask = 0, list(cfg.mask.to_bytes(4, "little"))   # FZ_MODE: fixed length, 1K bitmap
    want = [MSG, mode, cfg.seed & 0xFF, cfg.seed >> 8, 0, 0, *mask]
    assert await fz_read(host, FZ_LEN, 10) == want, "FZ_LEN, FZ_MODE, LFSR_SEED, FINDINGS_COUNT, MASK"
    for k in sorted(unit.blank):   # the copy masks these bytes, but the netlist would read X
        await host.write_words(COL2 + 4 * 8 * k, [0])   # an empty slot is still its own buffer
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    dut.uio_in.value = stim[0]
    bench = Bench(dut)
    bench.at = {t: stim[t] for t in range(3, len(stim)) if stim[t] != stim[t - 1]}
    await host.write(RUN, [1])
    while bench.k_act is None or len(bench.samples) < bench.k_act - 2 + end:
        await RisingEdge(dut.clk)
    bench.task.cancel()   # MISO may read X later, past a host read
    run = bench.samples[bench.k_act - 2:bench.k_act - 2 + end]   # ticks 0 .. end - 1
    got_pins = [(oe, out) for _, out, oe in run]

    got = wire_bytes(pin_levels(got_pins, tx_pin))
    assert got == sent, f"on the wire {got.hex()}, staged by the model {sent.hex()}"
    pm = compare_pins(want_pins, got_pins, 0)
    assert pm is None, str(pm)
    got_act = [uo >> 7 & 1 for uo, _, _ in run]
    assert got_act == act(rep.trace, 0, range(end)), "ACT differs: the run's length or its halt"

    regs = rep.trace.engines[0].regs
    for i in (0, 1, 2, 6):
        r = await get_reg(host, i)
        assert r == regs[i], f"r{i}: {r:#x}, model {regs[i]:#x}"
    await wait_idle(host)
    assert (await fz_read(host, FZ_STATUS))[0] == ST_READY, "FZ_STATUS after the hang"
    lf, n = unit.lfsr >> 16, unit.findings_count
    want = [MSG, mode, lf & 0xFF, lf >> 8, n & 0xFF, n >> 8, *mask]
    got = await fz_read(host, FZ_LEN, 10)
    assert got == want, f"FZ_LEN, FZ_MODE, the LFSR, FINDINGS_COUNT, MASK: {got}, model {want}"
    f = await rtl_findings(host)
    assert f == model_findings(unit), f"findings {f}, model {model_findings(unit)}"
    staged = []
    for i in range(MSG):
        await host.write(FZ + STAGE_SEL, [i])
        staged += await fz_read(host, STAGE_DATA)
    assert bytes(staged) == unit.staged(), f"STAGE_DATA {bytes(staged).hex()}, model {unit.staged().hex()}"
    for k, (g, w) in enumerate(zip(await rtl_corpus(host), model_corpus(unit))):
        assert g == w, f"slot {k}: chip {g}, model {w}"
    bm = bytes(await host.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    assert bm == bytes(unit.bitmap), f"the bitmap: chip {bm.hex()}, model {bytes(unit.bitmap).hex()}"
    dut._log.info(f"{s}; {len(sent)} bytes on the wire; r6 {regs[6]:#06x}; coverage {unit.coverage}")
