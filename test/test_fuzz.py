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
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, RisingEdge

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "toolchain"))
sys.path.insert(0, str(HERE / "cosim"))

from chip import COL2, ENG0, E_ROLE, RUN, Host, get_reg, reset, set_reg  # noqa: E402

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
    runs fz.end r1. After the first reply ctl also queues it with fz.tok. abort_pc halts."""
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
        if i == 0:
            with d.only("ctl"):
                d.fz_tok("r3")   # the first reply again, as an explicit token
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
    """FINDINGS_COUNT and the log, oldest first: FINDING[k] holds the entries numbered k mod 2."""
    n = await u16(host, FINDINGS_COUNT)
    b = await fz_read(host, FINDING, 8)
    log = []
    for i in range(2):
        w = int.from_bytes(bytes(b[4 * i:4 * i + 4]), "little")
        log.append((w >> 24 & 3, w >> 16 & 0x3F, w & 0xFFFF))
    log = log if n % 2 == 0 else log[::-1]
    return n, [e if k >= 2 - min(n, 2) else (0, 0, 0) for k, e in enumerate(log)]


def model_findings(unit):
    log = [(KIND[f.kind], 0x3F if f.slot is None else f.slot, f.iteration & 0xFFFF) for f in unit.log]
    return unit.findings_count & 0xFFFF, [(0, 0, 0)] * (2 - len(log)) + log


# ---------------------------------------------------------------- one iteration, co-simulated
if not GL:   # the co-sim monitor needs the RTL's trace port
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
    for i in range(8):   # r0-r7 keep their values across RUNs; the model starts each from 0
        await set_reg(host, i, 0)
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
    # r0-r7: fz.next's length and fz.end's verdict among them (the trace port has no register writes)
    got = [await get_reg(host, i) for i in range(8)]
    assert got == rep.trace.engines[0].regs, f"r0-r7 {got}, model {rep.trace.engines[0].regs}"
    return True


async def budget_probe(dut, worst):
    """The cycles each FZ op's work takes in the unit, from the op's start cycle s (the unit sees
    it at s + 1): to its rd result and to the sequencer's idle; and a hang's save, from the abort
    to idle. isa §4.6: the successor of fz.next starts at s + 48, of fz.end at s + 40; abort_pc
    after a hang at the abort + 3 or 4 + 12."""
    u = dut.user_project.g_fz.u_fz
    op, t0, res = None, 0, None
    clk = 0
    while True:
        await RisingEdge(dut.clk)
        clk += 1
        if int(u.cmd_v.value) and int(u.cmd.value) != 1:
            op, t0, res = ("next", "end")[int(u.cmd.value) == 2], clk - 1, None
        elif int(u.hang.value):
            op, t0, res = "hang", clk - 1, None
        if op and int(u.res_v.value) and res is None:
            res = clk - t0
            worst[op + " rd"] = max(worst.get(op + " rd", 0), res)
        if op and int(u.st.value) == 0 and not int(u.busy.value) and clk - t0 > 1:
            worst[op + " idle"] = max(worst.get(op + " idle", 0), clk - t0)
            op = None


async def campaign(dut, cfg, seeds, iters, nbytes=2, check_every=8, stats=None, img=None, between=None,
                   unit_cls=None):
    """Run `iters` iterations of `img` (default: fz_device) on the RTL and the model (a `unit_cls`,
    default FuzzUnit); compare after each. `between(it, host, unit)` runs after iteration `it`'s checks."""
    img = img or fz_device(nbytes)
    unit = (unit_cls or FuzzUnit)(cfg)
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
    worst = {}
    probe = cocotb.start_soon(budget_probe(dut, worst))
    ops, log = set(), []
    for it in range(1, iters + 1):
        before = (unit.stats.hangs, unit.stats.evictions, unit.stats.empty_picks, unit.stats.not_saved)
        lens = list(unit.length)
        lfsr0 = unit.lfsr
        rep = replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
        ops.update(t.split()[0] for t in unit.trace)
        hung = unit.stats.hangs != before[0]
        log.append(dict(lens=lens, trace=list(unit.trace), events=None if hung else unit.events,
                        tokens=list(unit.tokens)))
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
        if between is not None:
            await between(it, host, unit)
    probe.cancel()
    bm = bytes(await host.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    assert bm == bytes(unit.bitmap), "the bitmap differs"
    dut._log.info(f"worst cycles from the op's start (or the abort): {worst}")
    # res_v in cycle s + k reaches rd through the engine's write stage by s + k + 1: in time for
    # the successor at s + 48 / s + 40 when k <= 47 / 39. After fz.end the sequencer must be idle
    # by s + 41, where the next op's command could arrive.
    assert worst.get("next rd", 0) <= 47 and worst.get("next idle", 0) <= 48, worst
    assert worst.get("end rd", 0) <= 39 and worst.get("end idle", 0) <= 41, worst
    if stats is not None:
        stats.update(ops=ops, s=unit.stats, log=unit.history, worst=worst, iters=log)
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


@cocotb.test(skip=GL)
async def test_fuzz_pinned(dut):
    """Every slot pinned: a new fingerprint is logged as new with no slot, a hang as "hang not
    saved", and the corpus keeps its data (only energies decay). After iteration 6 the host unpins
    slot 7 through SLOT_META (engine 0 stopped): the next save must land there, so the victim is
    rescanned after a host write."""
    cfg = FuzzConfig(seed=0x5EED, length=3, bitmap_bits=4096)
    seeds = {k: (bytes([k, 0x10 + k, 0x20 + k]), 1 + k % 15, True) for k in range(32)}

    async def unpin(it, host, unit):
        if it == 6:
            await host.write(FZ + SLOT_SEL, [7])
            await host.write(FZ + SLOT_META, [unit.length[7], unit.energy[7]])
            await wait_idle(host)
            unit.pinned[7] = False

    st = {}
    await campaign(dut, cfg, seeds, 14, nbytes=3, check_every=2, stats=st, between=unpin)
    kinds = [(f.kind, f.slot, f.iteration) for f in st["log"]]
    dut._log.info(f"findings {kinds}")
    assert any(k == "new" and sl is None and i <= 6 for k, sl, i in kinds), "no new-with-no-slot"
    assert any(k == "hang not saved" for k, _, _ in kinds), "no hang not saved"
    assert any(sl == 7 and i > 6 for _, sl, i in kinds), "nothing saved into the unpinned slot"


def fz_burst():
    """ctl: fz.next, 20 one-bit src = FZ XFERs back to back (one every 2 cycles, the fastest the
    engine issues them), then a COND that dev drives far too late: a timeout with ABORT, a hang
    mid-message. At abort_pc 14 more src = FZ XFERs (4 one-bit, then 10 eight-bit) read on from
    the same staging (disarmed), two of them past its 32 bytes, which read 0."""
    d = Description("fz_burst", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    lat = d.profile("LAT", nom=4, min=0, max=8)
    d.abort_to("out")
    with d.only("ctl"):
        d.fz_next("r0")
    for _ in range(20):   # dev follows them; only ctl's side is on the RTL
        d.xfer(1, tx, owner="ctl", prof=b, src="fz", dst="r2")
    with d.only("dev"):
        d.raw_delay(80)   # dev answers far too late: ctl's COND times out
    d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    with d.only("ctl"):
        d.fz_end("r1")
    d.halt()
    d.label("out")
    for _ in range(4):
        d.xfer(1, tx, owner="ctl", prof=b, src="fz", dst="r3")
    for _ in range(10):
        d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst="r3")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_burst(dut):
    """The src = FZ prefetch at full rate, across a hang and past the message, in three
    consecutive hang iterations (32-byte messages, so every byte comes from column 2). Seed 39
    with every slot at energy 1 makes the first fz.next the slowest path: 4 pick rounds, a SPLICE
    whose cut splits a word (9 copy jobs), and 4 point ops that all act."""
    cfg = FuzzConfig(seed=39, length=32, bitmap_bits=4096)
    seeds = {k: (bytes((37 * k + 11 * i + 5) & 0xFF for i in range(32)), 1, False) for k in range(32)}
    st = {}
    await campaign(dut, cfg, seeds, 3, check_every=1, stats=st, img=fz_burst())
    assert st["s"].hangs == 3, st["s"]
    dut._log.info(f"worst: {st['worst']}")


def fz_wire():
    """Wire mode (bus-fuzzer §3.1): ctl's first src = FZ XFER sends the length, which dev takes
    as its count; ctl copies fz.next's length into the same register, and both loop that many
    times over one byte out (src = FZ) and one reply back (byte ^ 0x3C)."""
    P = 20
    d = Description("fz_wire", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    s = slack(P, 20000)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)

    def frame(line, owner, src, dst):
        d.cond("fall", line, owner=owner)
        d.hold(line, 0, owner=owner, prof=bit)
        d.xfer(8, line, owner=owner, prof=bit, src=src, dst=dst)
        d.hold(line, 1, owner=owner, prof=bit)

    with d.only("ctl"):
        d.fz_next("r6")
    frame(tx, "ctl", "fz", "r6")           # the length: dev's count; ctl's r6 already holds it
    d.label("loop")
    frame(tx, "ctl", "fz", "r2")
    with d.only("dev"):
        d.alu("xor", "r5", "r2", 0x3C)
    frame(rx, "dev", "r5", "r3")
    d.alu("sub", "r6", "r6", 1)
    d.br("loop", "nz", "r6")
    with d.only("ctl"):
        d.fz_end("r1")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_wire(dut):
    """Wire mode, byte 3 masked: lengths change with DELETE, DUP and SPLICE, src = FZ sends the
    length first, and everything matches the model. Two campaigns of 16 iterations:
    - seed 0xBEEF from 2- and 5-byte seeds: DUP and SPLICE change the length;
    - seed 2 from 5- and 9-byte seeds: its first iteration deletes inside a 5-byte parent, so the
      shortened length is a multiple of 4, where DELETE reads one source word past its output."""
    st = {}
    cfg = FuzzConfig(seed=0xBEEF, length=4, length_mode="wire", mask=0xFFFFFFF7, bitmap_bits=4096)
    await campaign(dut, cfg, {0: (b"\x12\x34", 15, False), 1: (b"\x56\x78\x9a\xbc\xde", 15, False)},
                   16, check_every=4, stats=st, img=fz_wire())
    lens = {len(f.data) for f in st["log"]}
    dut._log.info(f"ops {sorted(st['ops'])}; message lengths saved {sorted(lens)}")
    assert {"dup", "splice"} <= st["ops"] and len(lens) >= 3, (st["ops"], lens)
    cfg = FuzzConfig(seed=2, length=4, length_mode="wire", mask=0xFFFFFFF7, bitmap_bits=4096)
    await campaign(dut, cfg, {0: (b"\x12\x34\x56\x78\x9a", 15, False), 1: (bytes(range(1, 10)), 15, False)},
                   16, check_every=4, stats=st, img=fz_wire())
    deletes = [it for it in st["iters"] for t in it["trace"] if t.startswith("delete")
               and it["lens"][int(it["trace"][0].split()[1])] % 4 == 1]
    assert deletes, "no wire DELETE that leaves a multiple of 4 bytes"


def fz_send():
    """ctl: fz.next, then all 32 staged bytes out (8-bit src = FZ XFERs, tight timing: the
    OVERRUNs it logs are the event mask), then a 16-bit reply from dev (two tokens), fz.end."""
    d = Description("fz_send", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    bit = d.profile("BIT", nom=20, min=19, max=21)
    with d.only("ctl"):
        d.fz_next("r0")
    with d.only("dev"):
        d.li("r5", 0x5AA5)
    for _ in range(32):
        d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst="r2")
    d.cond("fall", rx, owner="dev")
    d.hold(rx, 0, owner="dev", prof=bit)
    d.xfer(16, rx, owner="dev", prof=bit, src="r5", dst="r3")
    d.hold(rx, 1, owner="dev", prof=bit)
    with d.only("ctl"):
        d.fz_end("r1")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_send(dut):
    """32-byte messages sent whole (every staged byte is checked on the wire), from 32 distinct
    seed slots: DELETE and DUP below the last word (the cross-word carry), a nonzero event mask
    folded at every fz.end (the tight XFERs' OVERRUNs), and a 16-bit reply (a two-token step)."""
    cfg = FuzzConfig(seed=1, length=32, bitmap_bits=4096)
    seeds = {k: (bytes((37 * k + 11 * i + 5) & 0xFF for i in range(32)), 1 + (7 * k) % 15, False) for k in range(32)}
    st = {}
    await campaign(dut, cfg, seeds, 8, check_every=2, stats=st, img=fz_send())
    acted = {t.split()[0] for it in st["iters"] for t in it["trace"]
             if t.split()[0] in ("delete", "dup") and int(t.split()[1]) < 28}
    assert acted == {"delete", "dup"}, acted
    assert all(it["events"] for it in st["iters"]), [it["events"] for it in st["iters"]]
    assert all(it["tokens"][-2:] == [0xA5, 0x5A] for it in st["iters"]), [it["tokens"] for it in st["iters"]]


# ---------------------------------------------------------------- forced collisions on column 2
# fuzz.v's sequencer states that use column 2 (S_SCAN yields to the src = FZ refill already):
# S_IDLE (fz.next's first key read), the pick, the copy, the point ops and their writes (in S_OP
# and S_FIN), the bitmap, the decay and the save
S_PK, S_EBR, S_DR = 5, 20, 23
PORT_STATES = (0, S_PK, 6, 9, 12, 14, 15, 16, S_EBR, 22, S_DR, 25, 26, 27, 28, 29, 31)


async def steal(dut, states, hits):
    """Force a src = FZ pop into the cycles where the sequencer uses column 2 in one of `states`.
    For several states, only every other cycle counted from the sequencer's start, odd cycles in
    odd iterations and even ones in even, so that both cycles of back-to-back accesses get hit and
    pops stay >= 2 cycles apart (as an engine's are). No program makes this collision (the engine
    waits out an FZ op's fixed cost, and a hang's 12 cycles), so the unit must still match the
    model. `hits` counts the forced pops per state."""
    u = dut.user_project.g_fz.u_fz
    nexts, n, prev, forced = 0, 0, 0, False
    while True:
        await FallingEdge(dut.clk)
        if forced:
            u.pop.value = Release()
        st = int(u.st.value)
        n = 0 if prev == 0 and st != 0 else n + 1   # cycles since the sequencer left S_IDLE
        prev = st
        nexts += int(u.cmd_v.value) and int(u.cmd.value) == 0
        # from the 2nd fz.next on: until the 1st copies into it, the staging buffer is unwritten
        if (forced or nexts < 2 or st not in states or not int(u.s_en.value)
                or (st == 0 and not int(u.nx_go.value)) or (len(states) > 1 and (n + nexts) % 2)):
            forced = False
            continue
        u.pop.value = Force(1)
        forced = True
        hits[st] = hits.get(st, 0) + 1


@cocotb.test(skip=GL)
@cocotb.parametrize(at=["pick", "bitmap", "decay", "all"])
async def test_fuzz_port_steal(dut, at):
    """src = FZ pops forced while the sequencer uses column 2: in the pick's LP read (S_PK), the
    bitmap read (S_EBR), the decay's key read (S_DR), or every state that uses the port. Each
    sequencer access must keep the port (or wait for it): the picks, copies, verdicts, energies,
    saves and bitmap still match the model. 32-byte messages of which ctl sends 2, so the refill
    of a pop always reads staging from column 2."""
    states = {"pick": (S_PK,), "bitmap": (S_EBR,), "decay": (S_DR,), "all": PORT_STATES}[at]
    cfg = FuzzConfig(seed=0x51D, length=32, bitmap_bits=4096)
    # 3 first-byte pairs (the 2 bytes sent), so fingerprints repeat and S_DR runs
    seeds = {k: (bytes([0x12 + 0x11 * (k % 3), 0x40 + k % 3]) + bytes((37 * k + 11 * i + 5) & 0xFF for i in range(2, 32)),
                 1 + (7 * k) % 15, False) for k in range(32)}
    hits = {}
    thief = cocotb.start_soon(steal(dut, states, hits))
    try:
        await campaign(dut, cfg, seeds, 16 if at == "all" else 10, check_every=2)
    finally:
        thief.cancel()
        dut._log.info(f"forced pops per state: {hits}")
    want = set(states) - {31}   # S_FW: a hang with every slot pinned
    assert want <= set(hits), f"no pop forced in states {sorted(want - set(hits))}"


def fz_tok_only():
    """ctl: fz.next, fz.tok of a constant, fz.end. ctl follows no step, so fz.tok's is the
    iteration's only token."""
    d = Description("fz_tok_only", parties=("ctl", "dev"))
    d.line("tx", owner="ctl", idle=1)
    with d.only("ctl"):
        d.fz_next("r0")
        d.li("r3", 0x5A)
        d.fz_tok("r3")
        d.fz_end("r1")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_tok_with_step(dut):
    """An fz.tok in the cycle a step's 2 auto-tokens reach the unit (forced: the engine starts no
    instruction while a step runs, so no program does it). All 3 tokens reach the fingerprint, the
    step's first: the step completed before fz.tok started, which is the model's order. The model
    gets the same 2 tokens just before fz.tok's."""
    u = dut.user_project.g_fz.u_fz

    def pair(it):   # the forced auto-tokens of iteration `it`
        return (0x30 + 7 * it) & 0xFF, (0xC3 ^ it) & 0xFF

    class StepThenTok(FuzzUnit):
        def tok(self, b):   # called only by fz.tok here: the step's pair comes first
            if self.armed:
                for t in pair(self.stats.iterations):
                    super().tok(t)
            super().tok(b)

    forced = []

    async def step_tokens():
        it = 0
        while True:
            await FallingEdge(dut.clk)
            if int(u.cmd_v.value) and int(u.cmd.value) == 0:
                it += 1
            if int(u.cmd_v.value) and int(u.cmd.value) == 1:
                a, b = pair(it)
                u.tk_n.value, u.tk0.value, u.tk1.value = Force(2), Force(a), Force(b)
                forced.append(it)
                await FallingEdge(dut.clk)
                u.tk_n.value, u.tk0.value, u.tk1.value = Release(), Release(), Release()

    cfg = FuzzConfig(seed=0x70C, length=4, bitmap_bits=4096)
    inj = cocotb.start_soon(step_tokens())
    st = {}
    await campaign(dut, cfg, {0: (b"\x01\x02\x03\x04", 15, False)}, 6, check_every=3, stats=st,
                   img=fz_tok_only(), unit_cls=StepThenTok)
    inj.cancel()
    assert forced == list(range(1, 7)), forced
    assert all(len(it["tokens"]) == 3 for it in st["iters"]), [it["tokens"] for it in st["iters"]]
