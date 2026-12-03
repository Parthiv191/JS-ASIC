"""The fuzz unit (fuzz.v) against its golden model, toolchain/emu/fuzz/unit.py, draw for draw.

Each iteration is one RUN of engine 0 (the RTL) against a device on the model, as in
emu/fuzz/campaign.py: the model replays it with a persistent `FuzzUnit` on its engine 0, and the
RTL runs it with its own unit, which keeps its state between RUNs. Per iteration:
- the co-sim compares the trace (the FZ ops' 48 / 40 cycles, a hang's 12 more, the src = FZ bytes
  on the wire, the replies), the pins, ACT and r0-r7 (fz.next's length, fz.end's verdict);
- the LFSR state (draw count and sequence) and the fingerprint, by hierarchy;
- the findings log and count, over the host port.
Every few iterations and at the end: the corpus (length, energy, pinned and data of every slot)
and the bitmap, read raw from column 2.

SRAM_STORE 1, 32 slots, a 4096-bit bitmap (FuzzConfig(bitmap_bits=4096))."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "toolchain"))
sys.path.insert(0, str(HERE / "cosim"))

from chip import COL2, ENG0, E_ROLE, RUN, Host, reset  # noqa: E402

GL = os.environ.get("GATES") == "yes"

FZ = 0x4000
FZ_CTRL, FZ_STATUS, FZ_LEN, FZ_MODE, LFSR_SEED = 0x00, 0x01, 0x02, 0x03, 0x04
FINDINGS_COUNT, MASK, FINDING, SLOT_SEL, SLOT_META = 0x06, 0x08, 0x0C, 0x16, 0x18
ST_BUSY, ST_READY, ST_LOST = 1, 2, 4
K_BASE, LP_BASE, BM_BASE = 0x110, 0x120, 0x180   # column 2 words (fuzz.v)
KIND = {"new": 1, "hang": 2, "hang not saved": 3}

if not GL:
    from harness import RUN_S0, CosimMismatch, pin_report, report  # noqa: E402
    from monitor import Monitor  # noqa: E402
    from emu.compiler import compile_desc  # noqa: E402
    from emu.cosim import act, compare, compare_pins, pins, replay  # noqa: E402
    from emu.desc import Description  # noqa: E402
    from emu.fuzz.unit import FuzzConfig, FuzzUnit  # noqa: E402
    from emu.isa import Role  # noqa: E402
    from emu.model.system import EngineSpec  # noqa: E402
    from emu.protocols import slack  # noqa: E402


# ---------------------------------------------------------------- the device under fuzz
def fz_device(nbytes: int):
    """ctl (engine 0, the fuzzer) runs fz.next r0, then per message byte sends it (src = FZ) on tx;
    dev takes it into r2 and, after a loop of (byte & 15) rounds, answers on rx with byte ^ 0xA5.
    ctl follows rx's start edge with ABORT and a bounded window (its latency is a COND token) and
    the reply (a data token). On a byte with low nibble 15, dev waits 60 rounds instead: ctl times
    out, a fatal abort while armed, a hang (dev then waits on tx forever, which is idle). Then ctl
    runs fz.end r1. abort_pc halts."""
    P = 20
    d = Description("fz_dev", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    s = slack(P, 20000)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    lat = d.profile("LAT", nom=1, min=0, max=150)
    d.abort_to("out")
    with d.only("ctl"):
        d.fz_next("r0")
    for i in range(nbytes):
        d.cond("fall", tx, owner="ctl")
        d.hold(tx, 0, owner="ctl", prof=bit)
        d.xfer(8, tx, owner="ctl", prof=bit, src="fz", dst="r2")
        d.hold(tx, 1, owner="ctl", prof=bit)
        with d.only("dev"):
            d.alu("and", "r3", "r2", 0x0F)
            d.alu("eq", "r4", "r3", 0x0F)
            d.br(f"nh{i}", "z", "r4")
            d.li("r3", 60)
            d.label(f"nh{i}")
            d.label(f"loop{i}")
            d.br(f"go{i}", "z", "r3")
            d.alu("sub", "r3", "r3", 1)
            d.br(f"loop{i}")
            d.label(f"go{i}")
            d.alu("xor", "r5", "r2", 0xA5)
        d.cond("fall", rx, owner="dev", prof=lat, abort=True)
        d.hold(rx, 0, owner="dev", prof=bit)
        d.xfer(8, rx, owner="dev", prof=bit, src="r5", dst="r3")
        d.hold(rx, 1, owner="dev", prof=bit)
    with d.only("ctl"):
        d.fz_end("r1")
    d.halt()
    d.label("out")
    d.halt()
    return compile_desc(d, check_timing=False)


# ---------------------------------------------------------------- host access
async def fz_read(host, off, n=1):
    return await host.read(FZ + off, n)


async def u16(host, off):
    b = await fz_read(host, off, 2)
    return b[0] | b[1] << 8


async def wait_idle(host):
    for _ in range(100):
        if not (await fz_read(host, FZ_STATUS))[0] & ST_BUSY:
            return
    raise AssertionError("the fuzz unit stays busy")


async def fz_setup(host, cfg, seeds):
    """FZ_CTRL.clear, the config registers, and the seed slots (raw data, then SLOT_META)."""
    await host.write(FZ + FZ_CTRL, [1])
    for _ in range(100):
        if (await fz_read(host, FZ_STATUS))[0] & ST_READY:
            break
    else:
        raise AssertionError("FZ_STATUS.ready never set")
    await host.write(FZ + FZ_LEN, [cfg.length])
    await host.write(FZ + FZ_MODE, [(cfg.length_mode == "wire") | ((cfg.bitmap_bits // 1024).bit_length() - 1) << 1])
    await host.write(FZ + LFSR_SEED, [cfg.seed & 0xFF, cfg.seed >> 8])
    await host.write(FZ + MASK, list(cfg.mask.to_bytes(4, "little")))
    for slot, (data, energy, pinned) in seeds.items():
        buf = bytes(data) + bytes(32 - len(data))
        await host.write_words(COL2 + 4 * 8 * slot, [int.from_bytes(buf[4 * i:4 * i + 4], "little") for i in range(8)])
        await host.write(FZ + SLOT_SEL, [slot])
        await host.write(FZ + SLOT_META, [len(data), energy | pinned << 4])
        await wait_idle(host)


async def rtl_corpus(host):
    """[(length, energy, pinned, data)] per slot, from K, LP and the buffers in column 2."""
    kb = bytes(await host.read(COL2 + 4 * K_BASE, 32))
    lp = bytes(await host.read(COL2 + 4 * LP_BASE, 64))
    out = []
    for k in range(32):
        key, ln, phys = kb[k], lp[2 * k] & 0x3F, lp[2 * k + 1] & 0x3F
        assert bool(key & 0x20) == (ln != 0), f"slot {k}: K's nonempty bit {key:#x} vs length {ln}"
        data = bytes(await host.read(COL2 + 4 * 8 * phys, ln)) if ln else b""
        out.append((ln, key & 0xF, bool(key & 0x10), data))
    return out


def model_corpus(unit):
    return [(unit.length[k], unit.energy[k], unit.pinned[k], bytes(unit.data[k][:unit.length[k]]))
            for k in range(32)]


async def rtl_findings(host):
    n = await u16(host, FINDINGS_COUNT)
    b = await fz_read(host, FINDING, 8)
    log = []
    for i in range(2):
        w = int.from_bytes(bytes(b[4 * i:4 * i + 4]), "little")
        log.append((w >> 24 & 3, w >> 16 & 0x3F, w & 0xFFFF))
    return n, log


def model_findings(unit):
    log = [(KIND[f.kind], 0x3F if f.slot is None else f.slot, f.iteration & 0xFFFF) for f in unit.log]
    return unit.findings_count & 0xFFFF, [(0, 0, 0)] * (2 - len(log)) + log


# ---------------------------------------------------------------- one iteration, co-simulated
class Mon(Monitor):
    """The co-sim monitor, stoppable: each iteration gets its own. Until engine 0 runs again it
    still shows the last iteration's HALT, which isn't this run's."""

    def __init__(self, *a, **k):
        orig, got = cocotb.start_soon, []

        def grab(c):
            t = orig(c)
            got.append(t)
            return t
        cocotb.start_soon = grab
        try:
            super().__init__(*a, **k)
        finally:
            cocotb.start_soon = orig
        self.task = got[0]
        self.stale = True

    def _trace(self, tick):
        if self.stale and int(self.eng.run.value) and not int(self.eng.tr_halted.value):
            self.stale = False
            self.halted = False
        if self.stale:
            self.halted = True
        super()._trace(tick)


PH0 = [None]   # ph at the monitor's start that puts s0 at RUN_S0 (calibrated once)


async def run_iteration(dut, host, rep, margin=64):
    """RUN engine 0 on the image already loaded and compare it with the model run `rep`, as the
    co-sim harness does, without a reset (the unit keeps its state)."""
    await host.write(RUN, [0])
    dut.uio_in.value = rep.stimulus[0]
    fz = dut.user_project
    while PH0[0] is not None and int(fz.ph.value) != PH0[0]:
        await RisingEdge(dut.clk)
    ph = int(fz.ph.value)
    mon = Mon(dut, rep.stimulus, RUN_S0, False)
    await host.write(RUN, [1])
    while mon.tick <= rep.trace.ticks + margin:
        await RisingEdge(dut.clk)
    mon.task.cancel()
    if PH0[0] is None:
        assert mon.run_edge in (RUN_S0, RUN_S0 + 1), mon.run_edge
        PH0[0] = ph if mon.run_edge == RUN_S0 else 1 - ph
        if mon.run_edge != RUN_S0:
            return False   # misaligned: the caller reruns the iteration
    assert mon.run_edge == RUN_S0, f"s0 at edge {mon.run_edge}"
    assert mon.bad_now is None, f"tr_now != tick at {mon.bad_now}"
    m = compare(rep.expected, mon.pulses)
    if m is not None:
        raise CosimMismatch(report(m, rep), m)
    first = 1 - RUN_S0
    pm = compare_pins(pins(rep.trace, 0, range(first, first + len(mon.pins))), mon.pins, first)
    if pm is not None:
        raise CosimMismatch(pin_report(pm, rep), pin=pm)
    want_act = act(rep.trace, 0, range(first, first + len(mon.act)))
    bad = next((k for k, (w, g) in enumerate(zip(want_act, mon.act)) if w != g), None)
    assert bad is None, f"ACT differs at tick {first + bad}"
    return True


async def campaign(dut, cfg, seeds, iters, nbytes=2, check_every=8, stats=None):
    """Run `iters` iterations on the RTL and the model; compare after each."""
    from chip import get_reg
    img = fz_device(nbytes)
    unit = FuzzUnit(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, bytes(data), energy, pinned)
    await reset(dut)
    host = Host(dut)
    await fz_setup(host, cfg, seeds)
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    u = dut.user_project.g_fz.u_fz
    assert int(u.lfsr.value) == unit.lfsr, "LFSR after the seed write"
    ops = set()
    for it in range(1, iters + 1):
        before = (unit.stats.hangs, unit.stats.evictions, unit.stats.empty_picks, unit.stats.not_saved)
        lfsr0 = unit.lfsr
        rep = replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
        ops.update(t.split()[0] for t in unit.trace)
        hung = unit.stats.hangs != before[0]
        if not await run_iteration(dut, host, rep):
            raise AssertionError("first iteration misaligned; rerun needs a fresh model state")
        got = int(u.lfsr.value)
        assert got == unit.lfsr, f"iteration {it}: LFSR {got:#010x}, model {unit.lfsr:#010x} (from {lfsr0:#010x})"
        if not hung:
            assert int(u.fp.value) == unit.fingerprint, \
                f"iteration {it}: fingerprint {int(u.fp.value):#06x}, model {unit.fingerprint:#06x}"
        await wait_idle(host)
        assert await rtl_findings(host) == model_findings(unit), \
            f"iteration {it}: findings {await rtl_findings(host)}, model {model_findings(unit)}"
        assert not (await fz_read(host, FZ_STATUS))[0] & ST_LOST, f"iteration {it}: token_lost"
        if it % check_every == 0 or it == iters:
            got_c, want_c = await rtl_corpus(host), model_corpus(unit)
            for k, (g, w) in enumerate(zip(got_c, want_c)):
                assert g == w, f"iteration {it}: slot {k}: RTL {g}, model {w}"
            dut._log.info(f"iteration {it}: corpus matches ({sum(1 for c in want_c if c[0])} slots), "
                          f"{unit.findings_count} findings, {unit.stats.hangs} hangs, coverage {unit.coverage}")
    bm = bytes(await host.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    assert bm == bytes(unit.bitmap), "the bitmap differs"
    if stats is not None:
        stats.update(ops=ops, s=unit.stats, log=unit.history)
    return unit


@cocotb.test(skip=GL)
async def test_fuzz_campaign(dut):
    """60 iterations of a 3-byte message, fixed length, byte 0 masked: every draw, pick,
    mutation, fingerprint, bitmap verdict, save, eviction, hang and finding matches the model.
    The model side must have exercised each branch, or the comparison proves little."""
    cfg = FuzzConfig(seed=0xACE1, length=3, mask=0xFFFFFFFE, bitmap_bits=4096)
    st = {}
    await campaign(dut, cfg, {0: (b"\x00\x00\x00", 15, False)}, 60, nbytes=3, stats=st)
    s, ops = st["s"], st["ops"]
    dut._log.info(f"ops {sorted(ops)}; {s}")
    for op in ("delete", "dup", "splice", "masked", "flip", "interesting", "add", "random"):
        assert op in ops, f"the model never ran a {op}"
    assert s.new > 10 and s.hangs >= 2 and s.empty_picks >= 1, s
