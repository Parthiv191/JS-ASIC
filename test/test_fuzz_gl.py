"""The fuzz unit seen only through the host port and the pins, so these tests also run at gate level.

test_fuzz compares the unit draw for draw through the RTL's trace port and hierarchy, which the
netlist doesn't have. Here the reference is the model, toolchain/emu/fuzz/unit.py, run by the
co-sim's replay (pure Python):
- test_fuzz_gl_clear: what FZ_CTRL.clear leaves in column 2, FZ_STATUS, and for how many cycles
  the unit is off, timed by an fz.next on engine 0;
- test_fuzz_gl_campaign: a campaign in one RUN, then the bytes on the wire, every pin and ACT,
  engine 0's registers, the readable configuration and LFSR, FINDINGS_COUNT and FINDING,
  STAGE_DATA, the corpus and the bitmap;
- test_fuzz_gl_reset: what FZ_CTRL bit 1 clears and keeps, then a campaign against the model;
- test_fuzz_gl_reset_finding: FZ_CTRL bit 1 also clears FINDING[0..1];
- test_fuzz_gl_read_before_next: src = FZ before the first fz.next after a clear reads 0;
- test_fuzz_gl_slot_meta_mode1: a SLOT_META write while column 2 is the capture writer's;
- test_fuzz_gl_read_busy: STAGE_DATA or FINDING read while the unit holds column 2: refused
  with host_err, and a retry reads it.
Expected values come from the model and fuzz-area.md. Only the clear test's offsets
(CLEAR_END, BUSY_AT) were found on the RTL: they also hold the SPI and RUN timing."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from chip import (ACT, COL1, COL2, ENG0, ERR_CLR, E_ROLE, IRQ, RUN, STATUS_HOST_ERR, Bench, Host, get_reg, reset,
                  set_reg, wait_halted)
from emu.compiler import compile_desc
from emu.cosim import act, compare_pins, pins, replay
from emu.desc import Description
from emu.fuzz.unit import FuzzConfig, FuzzUnit
from emu.isa import FzOp, Instr, Op, RawOp, Role, encode
from emu.model.system import EngineSpec
from emu.protocols import slack
from test_fuzz import (BM_BASE, FINDING, FINDINGS_COUNT, FZ, FZ_CTRL, FZ_LEN, FZ_MODE, FZ_STATUS, K_BASE, LFSR_SEED,
                       LP_BASE, SLOT_META, SLOT_SEL, ST_BUSY, ST_READY, fz_read, fz_setup, model_corpus,
                       model_findings, rtl_corpus, rtl_findings, u16, wait_idle)

ST_ARMED = 8
STAGE_SEL, STAGE_DATA = 0x14, 0x15
MEM2_MODE = 0x000A   # global: 0 the fuzz unit, 1 the capture writer (architecture §3)
STATUS = 0x0003      # global STATUS: host_err is bit 2
FZ_IRQ = 1 << 2      # the fuzz unit's bit of the global IRQ register (bus-fuzzer §7.2 #12)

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


# ---------------------------------------------------------------- runs with no device
ECHO = 2   # FZ_LEN in the runs below


def fz_echo(iters, head=False, tail=False):
    """ctl alone: `iters` times fz.next r0, then ECHO 8-bit XFERs on tx from src = FZ, each sent
    byte's low 2 bits queued with fz.tok (16 fingerprints, so some messages are not new), then
    fz.end r1, shifted into r6. Every step is ctl's own, so the RTL needs no stimulus. `head`:
    fz.end r5 first; `tail`: fz.next r0 last, which leaves the unit armed."""
    d = Description("fz_echo", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    if head:
        with d.only("ctl"):
            d.fz_end("r5")
    if iters:
        d.li("r7", iters)
        d.label("top")
        with d.only("ctl"):
            d.fz_next("r0")
        for _ in range(ECHO):
            d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst="r3")
            with d.only("ctl"):
                d.alu("and", "r4", "r3", 3)
                d.fz_tok("r4")
        with d.only("ctl"):
            d.fz_end("r1")
            d.alu("shl", "r6", "r6", 1)
            d.alu("or", "r6", "r6", "r1")
        d.alu("sub", "r7", "r7", 1)
        d.br("top", "nz", "r7")
    if tail:
        with d.only("ctl"):
            d.fz_next("r0")
    d.halt()
    return compile_desc(d, check_timing=False)


async def echo_setup(dut, cfg, seeds):
    """Reset, FZ_CTRL.clear and the seeds; then word 0 of every other buffer (slots and staging's
    spare) is written 0, so a copy from an empty slot reads no X at gate level."""
    await reset(dut)
    host = Host(dut)
    await fz_setup(host, cfg, seeds)
    for k in range(33):
        if k not in seeds:
            await host.write_words(COL2 + 4 * 8 * k, [0])
    unit = FuzzUnit(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, bytes(data), energy, pinned)
    return host, unit


async def run_owned(host, img, unit):
    """Replay `img` with `unit` on engine 0 (P0), RUN it on the chip, and compare r0-r7."""
    rep = replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
    await host.write(RUN, [0])
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    for i in range(8):
        await set_reg(host, i, 0)
    await host.write(RUN, [1])
    await wait_halted(host)
    await wait_idle(host)
    regs = [await get_reg(host, i) for i in range(8)]
    assert regs == rep.trace.engines[0].regs, f"r0-r7 {regs}, model {rep.trace.engines[0].regs}"
    return rep


async def check_unit(host, unit):
    """FZ_STATUS, FINDINGS_COUNT and FINDING, the LFSR's top half, STAGE_DATA for the last staged
    message, every slot and the bitmap, against the model."""
    st = (await fz_read(host, FZ_STATUS))[0]
    assert st == ST_READY | (ST_ARMED if unit.armed else 0), f"FZ_STATUS {st:#x}, model armed {unit.armed}"
    f = await rtl_findings(host)
    assert f == model_findings(unit), f"findings {f}, model {model_findings(unit)}"
    lf = await u16(host, LFSR_SEED)
    assert lf == unit.lfsr >> 16, f"LFSR top half {lf:#06x}, model {unit.lfsr >> 16:#06x}"
    staged = []
    for i in range(unit.msg_len):
        await host.write(FZ + STAGE_SEL, [i])
        staged += await fz_read(host, STAGE_DATA)
    assert bytes(staged) == unit.staged(), f"STAGE_DATA {bytes(staged).hex()}, model {unit.staged().hex()}"
    for k, (g, w) in enumerate(zip(await rtl_corpus(host), model_corpus(unit))):
        assert g == w, f"slot {k}: chip {g}, model {w}"
    bm = bytes(await host.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    assert bm == bytes(unit.bitmap), f"the bitmap: chip {bm.hex()}, model {bytes(unit.bitmap).hex()}"


# ---------------------------------------------------------------- FZ_CTRL bit 1
@cocotb.test()
async def test_fuzz_gl_reset(dut):
    """FZ_CTRL bit 1 (bus-fuzzer §7.2 #15). A run logs findings, raises the IRQ and halts after an
    fz.next, so the unit is left armed. The reset clears armed, FINDINGS_COUNT, the iteration
    count and the IRQ; it keeps ready, the LFSR, the configuration, the corpus and the bitmap.
    An fz.end after it does nothing (rd 0, no bitmap bit, no finding). A further campaign then
    matches a model whose LFSR ran on and whose iteration and findings counts restart at 0."""
    cfg = FuzzConfig(seed=0x1234, length=ECHO, bitmap_bits=1024)
    host, unit = await echo_setup(dut, cfg, {0: (bytes(ECHO), 15, False)})
    await run_owned(host, fz_echo(6, tail=True), unit)
    assert unit.armed and unit.findings_count >= 2, (unit.armed, unit.findings_count)
    await check_unit(host, unit)
    assert (await host.read(IRQ, 1))[0] & FZ_IRQ, "no IRQ after the findings"
    config = await fz_read(host, FZ_LEN, 4) + await fz_read(host, 0x08, 4)   # FZ_LEN to LFSR_SEED, MASK

    await host.write(FZ + FZ_CTRL, [2])
    unit.armed, unit.findings_count, unit.log = False, 0, []   # the reset, on the model
    unit.stats.iterations = 0
    assert (await fz_read(host, FZ_STATUS))[0] == ST_READY, "FZ_STATUS after the reset"
    assert await u16(host, FINDINGS_COUNT) == 0, "FINDINGS_COUNT after the reset"
    assert not (await host.read(IRQ, 1))[0] & FZ_IRQ, "the IRQ after the reset"
    assert await fz_read(host, FZ_LEN, 4) + await fz_read(host, 0x08, 4) == config, "the configuration or LFSR"
    await check_unit(host, unit)

    rep = await run_owned(host, fz_echo(0, head=True), unit)
    assert rep.trace.engines[0].regs[5] == 0
    await check_unit(host, unit)
    await run_owned(host, fz_echo(8), unit)
    await check_unit(host, unit)
    assert unit.findings_count >= 1 and unit.log[-1].iteration <= 8, unit.log


@cocotb.test()
async def test_fuzz_gl_reset_finding(dut):
    """After FZ_CTRL bit 1, FINDING[0..1] read 0 as well: the reset clears the findings ring in
    column 2 (§7.2 #15, decided by verification on #100), as the model's log is empty and
    SRAM_STORE 0's flops are zeroed. The next finding goes to FINDING[0] again."""
    cfg = FuzzConfig(seed=0x1234, length=ECHO, bitmap_bits=1024)
    host, unit = await echo_setup(dut, cfg, {0: (bytes(ECHO), 15, False)})
    await run_owned(host, fz_echo(3), unit)
    assert unit.findings_count >= 2
    before = await fz_read(host, FINDING, 8)
    assert any(before), "no finding logged before the reset"
    await host.write(FZ + FZ_CTRL, [2])
    after = await fz_read(host, FINDING, 8)
    assert after == [0] * 8, f"FINDING after the reset: {bytes(after).hex()} (before {bytes(before).hex()})"
    unit.findings_count, unit.log = 0, []   # the reset, on the model
    unit.stats.iterations = 0
    for _ in range(8):   # one iteration a RUN, until the first finding past the reset
        await run_owned(host, fz_echo(1), unit)
        if unit.findings_count:
            break
    assert unit.findings_count == 1, unit.log
    await check_unit(host, unit)
    assert (await fz_read(host, FINDING + 4, 4)) == [0] * 4, "FINDING[1] after the first finding past the reset"


# ---------------------------------------------------------------- src = FZ before any fz.next
@cocotb.test()
async def test_fuzz_gl_read_before_next(dut):
    """src = FZ before the first fz.next after FZ_CTRL.clear reads 0 (bus-fuzzer §7.2 #6), as the
    model's fresh unit: ctl runs a disarmed fz.end (R3-fz wants an FZ op), then 6 src = FZ XFERs
    into r2-r7. Staging after a clear is the spare buffer, written nonzero here, and the seed in
    slot 29 makes the key word the unit read last (the scan after SLOT_META) nonzero too."""
    cfg = FuzzConfig(seed=0x1D, length=8, bitmap_bits=1024)
    host, unit = await echo_setup(dut, cfg, {29: (bytes(range(1, 9)), 15, False)})
    await host.write_words(COL2 + 4 * 8 * 32, [int.from_bytes(bytes(0x80 | 4 * i + j for j in range(4)), "little")
                                               for i in range(8)])
    d = Description("fz_unstaged", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    with d.only("ctl"):
        d.fz_end("r1")
    for r in ("r2", "r3", "r4", "r5", "r6", "r7"):
        d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst=r)
    d.halt()
    await run_owned(host, compile_desc(d, check_timing=False), unit)


# ---------------------------------------------------------------- SLOT_META in MEM2_MODE 1
PRIME = 0x130            # two unused column 2 words (fuzz.v's regions): a read of the first
                         # also reads the second ahead, so A_DOUT ends on the second
GHOST_K = 0x2F2F2F20     # as K: slots 4j nonempty, unpinned, energy 0; the rest energy 15


@cocotb.test()
async def test_fuzz_gl_slot_meta_mode1(dut):
    """A SLOT_META write while MEM2_MODE = 1 (column 2 is the capture writer's) changes nothing:
    not column 2, and not the slot the unit saves into once back in MEM2_MODE 0. Slot 0 holds a
    pinned hang input, slot 1 a seed, the rest are empty, so the next new message goes to slot 2.
    The host's last column 2 read before the write returned GHOST_K, so A_DOUT holds it: a scan
    that took it for K would pick slot 0 and evict the pinned input. (Without the priming, A_DOUT
    holds whatever word the host's read-ahead fetched last.)"""
    cfg = FuzzConfig(seed=0x2468, length=ECHO, bitmap_bits=1024)
    seeds = {0: (b"\x5a\xa5", 1, True), 1: (bytes(ECHO), 15, False)}
    host, unit = await echo_setup(dut, cfg, seeds)
    await host.write(MEM2_MODE, [1])
    meta = await host.read_words(COL2 + 4 * K_BASE, 10) + await host.read_words(COL2 + 4 * LP_BASE, 16)
    await host.write_words(COL2 + 4 * PRIME, [GHOST_K, GHOST_K])
    assert await host.read_words(COL2 + 4 * PRIME, 1) == [GHOST_K]
    await host.write(FZ + SLOT_SEL, [3])
    await host.write(FZ + SLOT_META, [ECHO, 15])
    await wait_idle(host)
    await host.write(MEM2_MODE, [0])
    assert (await host.read(MEM2_MODE, 1))[0] == 0, "MEM2_MODE back to 0 was refused"
    got = await host.read_words(COL2 + 4 * K_BASE, 10) + await host.read_words(COL2 + 4 * LP_BASE, 16)
    assert got == meta, "the SLOT_META write in MEM2_MODE 1 reached column 2"
    await run_owned(host, fz_echo(1), unit)
    assert unit.log[-1].slot == 2, unit.log
    await check_unit(host, unit)


# ---------------------------------------------------------------- STAGE_DATA and FINDING while busy
SENTINEL = 0xEEEEEEEE   # a column 2 word the host reads before each probe


@cocotb.test()
@cocotb.parametrize(reg=["stage", "finding"])
async def test_fuzz_gl_read_busy(dut, reg):
    """STAGE_DATA (byte x % 8) or FINDING[0] (byte x % 4) read while the unit runs an fz.next and an
    fz.end, the read's start swept over 140 cycles across both ops. A read that collides with the
    unit's own column 2 access is refused (§7.2 #19, decided by verification on #100): it sets
    host_err and returns 0 for FINDING (architecture §4 rule 8) or, for STAGE_DATA, the host path's
    last column 2 word (SENTINEL, read just before each probe). Every other read sets no host_err (a read-ahead that collides doesn't either, as the
    host never gets that byte) and returns what the register held before the probe or after it;
    a STAGE_DATA read in fz.next may also return a byte of the message mid-mutation (when the
    last fz.end saved nothing, fz.next rewrites staging's buffer in place), but never SENTINEL's.
    After a refusal, ERR_CLR and a retry read the register's value."""
    msg = 8
    cfg = FuzzConfig(seed=0x0DD5, length=msg, bitmap_bits=1024)
    seeds = {k: (bytes((29 * k + 7 * i + 3) & 0xFF for i in range(msg)), 1 + k % 15, False) for k in range(4)}
    await reset(dut)
    host = Host(dut)
    await fz_setup(host, cfg, seeds)
    for k in range(4, 33):
        await host.write_words(COL2 + 4 * 8 * k, [0, 0])
    await host.write_words(COL2 + 4 * PRIME, [SENTINEL, SENTINEL])
    prog = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=PROBE_DELAY), Instr(Op.FZ, rd=0, sub=int(FzOp.NEXT)),
            Instr(Op.FZ, rd=1, sub=int(FzOp.END)), Instr(Op.HALT)]
    await host.write_words(COL1, [encode(i) for i in prog])
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])

    async def read(x):
        if reg == "stage":
            return (await fz_read(host, STAGE_DATA))[0]
        return (await fz_read(host, FINDING + x % 4))[0]

    async def host_err():
        return bool((await host.read(STATUS, 1))[0] & STATUS_HOST_ERR)

    refused, midway, changed = [], [], 0
    # gate level samples every 3rd offset (still hitting refusals) to keep gl_test well inside its
    # timeout; the RTL run sweeps all 140 (READ_BUSY_STEP overrides)
    step = int(os.environ.get("READ_BUSY_STEP", "3" if os.environ.get("GATES") == "yes" else "1"))
    for x in range(BUSY_AT - 40, BUSY_AT + 100, step):
        if reg == "stage":
            await host.write(FZ + STAGE_SEL, [x % msg])
        before = await read(x)
        assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL]
        assert not await host_err(), f"offset {x}: host_err before the probe"
        r0, got = await probe(dut, host, x, lambda: read(x))
        assert r0 == msg
        err = await host_err()
        if err:
            refused.append(x)
            await host.write(ERR_CLR, [1])
        after = await read(x)   # with the unit idle: the retry, after a refusal
        assert not await host_err(), f"offset {x}: a read with the unit idle set host_err"
        changed += before != after
        if err:   # a refused FINDING reads 0 (architecture §4 rule 8), STAGE_DATA the last column 2 word
            want = SENTINEL & 0xFF if reg == "stage" else 0
            assert got == want, \
                f"offset {x}: host_err, but the read returned {got:#04x}, not {want:#04x}: a read-ahead set it"
        elif got not in (before, after):
            assert reg == "stage" and got != SENTINEL & 0xFF, \
                f"offset {x}: read {got:#04x} with no host_err (before {before:#04x}, after {after:#04x})"
            midway.append((x, got, before, after))
    dut._log.info(f"{reg}: {len(refused)} of {len(range(BUSY_AT - 40, BUSY_AT + 100, step))} offsets refused the read: {refused}; mid-mutation bytes "
                  f"(offset, got, before, after): {midway}; the value changed in {changed} probes")
    assert changed, "the probes never changed the register"
    assert refused, "no read collided with the unit's column 2 access"
