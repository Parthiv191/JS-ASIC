"""The fuzz unit (fuzz.v) against its golden model, toolchain/emu/fuzz/unit.py, draw for draw.

Each iteration is one RUN of engine 0 (the RTL) against a device on the model, as in
emu/fuzz/campaign.py: the model replays it with a persistent `FuzzUnit` on its engine 0, and the
RTL runs it with its own unit, which keeps its state between RUNs. Per iteration:
- the co-sim compares the trace (the FZ ops' 48 / 40 cycles, a hang's 12 more, the src = FZ bytes
  on the wire, the replies), the pins, ACT and r0-r7 (fz.next's length, fz.end's verdict);
- the LFSR state (draw count and sequence) and the fingerprint, by hierarchy;
- the findings log and count, over the host port.
Every few iterations and at the end: the last staged message through STAGE_DATA, the corpus
(length, energy, pinned and data of every slot) and the bitmap, read raw from column 2.

SRAM_STORE 1, 32 slots and a 4096-bit bitmap; `make FZ_SLOTS=16` builds fuzz.v with 16 slots and
runs these with an 8192-bit bitmap, against the model with its SLOTS set to 16."""

import dataclasses
import os
import sys
from pathlib import Path

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "toolchain"))
sys.path.insert(0, str(HERE / "cosim"))

from chip import (COL2, ENG0, E_HALTED, E_NOW, E_ROLE, E_STATUS, E_VIOL, IRQ, RUN, Host, eng_read, get_reg,  # noqa: E402
                  reset, set_reg)

GL = os.environ.get("GATES") == "yes"

FZ = 0x4000
FZ_CTRL, FZ_STATUS, FZ_LEN, FZ_MODE, LFSR_SEED = 0x00, 0x01, 0x02, 0x03, 0x04
FINDINGS_COUNT, MASK, FINDING, STAGE_SEL, STAGE_DATA, SLOT_SEL, SLOT_META = 0x06, 0x08, 0x0C, 0x14, 0x15, 0x16, 0x18
ST_BUSY, ST_READY, ST_LOST, ST_ARMED = 1, 2, 4, 8
MEM2_MODE = 0x0A   # global: 0 = column 2 is the fuzz unit's, 1 = capture's (architecture §4)
NSLOTS = int(os.environ.get("FZ_SLOTS", "32"))
K_BASE, LP_BASE, BM_BASE = (0x090, 0x098, 0x100) if NSLOTS == 16 else (0x110, 0x120, 0x180)   # column 2 words (fuzz.v)
BM_BITS = 8192 if NSLOTS == 16 else 4096   # the largest bitmap with room in column 2 (§7.2 #1)
KIND = {"new": 1, "hang": 2, "hang not saved": 3}
FZ_IRQ = 1 << 2   # the fuzz unit's bit of the global IRQ register (bus-fuzzer §7.2 #12); W1C

if not GL:
    from harness import RUN_S0, CosimMismatch, pin_report, report  # noqa: E402
    from monitor import Monitor  # noqa: E402
    from emu.compiler import compile_desc  # noqa: E402
    from emu.cosim import act, compare, compare_pins, pins, replay  # noqa: E402
    from emu.desc import Description  # noqa: E402
    import emu.fuzz.unit  # noqa: E402
    from emu.fuzz.unit import FuzzConfig, FuzzUnit  # noqa: E402
    emu.fuzz.unit.SLOTS = NSLOTS   # the model reads it at call time
    from emu.isa import FZ_HANG_CYCLES, INF, Role  # noqa: E402
    from emu.model.system import EngineSpec, Glitch  # noqa: E402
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
    kb = bytes(await host.read(COL2 + 4 * K_BASE, NSLOTS))
    lp = bytes(await host.read(COL2 + 4 * LP_BASE, 2 * NSLOTS))
    out = []
    for k in range(NSLOTS):
        key, ln, phys = kb[k], lp[2 * k] & 0x3F, lp[2 * k + 1] & 0x3F
        assert bool(key & 0x20) == (ln != 0), f"slot {k}: K's nonempty bit {key:#x} vs length {ln}"
        data = bytes(await host.read(COL2 + 4 * 8 * phys, ln)) if ln else b""
        out.append((ln, key & 0xF, bool(key & 0x10), data))
    return out


async def rtl_staged(host, n):
    """STAGE_DATA[0..n-1] through STAGE_SEL: the last staged message (bytes past its length are
    unspecified, §7.2 #9)."""
    out = []
    for i in range(n):
        await host.write(FZ + STAGE_SEL, [i])
        out += await fz_read(host, STAGE_DATA)
    return bytes(out)


def model_corpus(unit):
    return [(unit.length[k], unit.energy[k], unit.pinned[k], bytes(unit.data[k][:unit.length[k]]))
            for k in range(NSLOTS)]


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
    after a hang at the abort + 3 or 4 + 12. Also the most tokens waiting in the queue at once
    (isa §4.6: at most 3)."""
    u = dut.user_project.g_fz.u_fz
    op, t0, res = None, 0, None
    clk = 0
    while True:
        await RisingEdge(dut.clk)
        clk += 1
        worst["queue"] = max(worst.get("queue", 0), int(u.tqn.value))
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
                   unit_cls=None, role=None, max_queue=3, budget=True, device=True):
    """Run `iters` iterations of `img` (default: fz_device) on the RTL and the model (a `unit_cls`,
    default FuzzUnit), engine 0 as `role` (default P0) and engine 1 as the other party; compare
    after each. `between(it, host, unit)` runs after iteration `it`'s checks. FZ_STATUS.token_lost
    must read the model unit's `token_lost` (False if it has none). `budget`: assert the FZ ops'
    cycle budgets (else they are in `stats["worst"]` only). `device=False`: the other party is
    absent, so its lines stay idle."""
    role = role or Role.P0
    other = Role.P1 if role == Role.P0 else Role.P0
    img = img or fz_device(nbytes)
    unit = (unit_cls or FuzzUnit)(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, bytes(data), energy, pinned)
    await reset(dut)
    host = Host(dut)
    await fz_setup(host, cfg, seeds)
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(role)])
    u = dut.user_project.g_fz.u_fz
    assert int(u.SLOTS.value) == NSLOTS == len(unit.length), "the RTL's or the model's slot count"
    assert int(u.lfsr.value) == unit.lfsr, "LFSR after the seed write"
    worst = {}
    probe = cocotb.start_soon(budget_probe(dut, worst))
    ops, log = set(), []
    for it in range(1, iters + 1):
        before = (unit.stats.hangs, unit.stats.evictions, unit.stats.empty_picks, unit.stats.not_saved)
        lens = list(unit.length)
        lfsr0 = unit.lfsr
        rep = replay([EngineSpec(img, role, fuzz=unit)] + ([EngineSpec(img, other)] if device else []), 0)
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
        st = (await fz_read(host, FZ_STATUS))[0]
        assert bool(st & ST_LOST) == getattr(unit, "token_lost", False), f"iteration {it}: FZ_STATUS {st:#x}"
        assert bool(st & ST_ARMED) == unit.armed, f"iteration {it}: FZ_STATUS {st:#x}, model armed {unit.armed}"
        if it % check_every == 0 or it == iters:
            got_c, want_c = await rtl_corpus(host), model_corpus(unit)
            for k, (g, w) in enumerate(zip(got_c, want_c)):
                assert g == w, f"iteration {it}: slot {k}: RTL {g}, model {w}"
            staged = await rtl_staged(host, unit.msg_len)
            assert staged == unit.staged(), f"iteration {it}: STAGE_DATA {staged.hex()}, model {unit.staged().hex()}"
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
    if budget:
        assert worst.get("next rd", 0) <= 47 and worst.get("next idle", 0) <= 48, worst
        assert worst.get("end rd", 0) <= 39 and worst.get("end idle", 0) <= 41, worst
    assert worst["queue"] <= max_queue, worst
    if stats is not None:
        stats.update(ops=ops, s=unit.stats, log=unit.history, worst=worst, iters=log)
    return unit


@cocotb.test(skip=GL)
async def test_fuzz_campaign(dut):
    """60 iterations of a 3-byte message, fixed length, byte 0 masked: every draw, pick,
    mutation, fingerprint, bitmap verdict, save, eviction, hang and finding matches the model.
    The model side must have exercised each branch, or the comparison proves little."""
    cfg = FuzzConfig(seed=0xACE1, length=3, mask=0xFFFFFFFE, bitmap_bits=BM_BITS)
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
    cfg = FuzzConfig(seed=0x5EED, length=3, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([k, 0x10 + k, 0x20 + k]), 1 + k % 15, True) for k in range(NSLOTS)}

    async def unpin(it, host, unit):
        if it == 6:
            await host.write(FZ + SLOT_SEL, [7])
            await host.write(FZ + SLOT_META, [unit.length[7], unit.energy[7]])
            await wait_idle(host)
            unit.load(7, bytes(unit.data[7][:unit.length[7]]), unit.energy[7], False)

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
    cfg = FuzzConfig(seed=39, length=32, bitmap_bits=BM_BITS)
    seeds = {k: (bytes((37 * k + 11 * i + 5) & 0xFF for i in range(32)), 1, False) for k in range(NSLOTS)}
    st = {}
    await campaign(dut, cfg, seeds, 3, check_every=1, stats=st, img=fz_burst())
    assert st["s"].hangs == 3, st["s"]
    dut._log.info(f"worst: {st['worst']}")


@cocotb.test(skip=GL)
async def test_fuzz_irq_on_every_finding(dut):
    """The IRQ register's fuzz bit rises with every finding, new or hang, and writing 1 clears it
    (bus-fuzzer §7.2 #12). After each iteration it reads 1 exactly when the model logged a finding
    since the last clear. Found by mutation testing: no RTL test read the IRQ after a new finding,
    so a unit that raised it only for hangs passed."""
    cfg = FuzzConfig(seed=0xACE1, length=3, mask=0xFFFFFFFE, bitmap_bits=BM_BITS)
    seen = {"n": 0, "raised": 0}

    async def irq(it, host, unit):
        got = bool((await host.read(IRQ, 1))[0] & FZ_IRQ)
        want = unit.findings_count != seen["n"]
        assert got == want, f"iteration {it}: fuzz IRQ {got}, model findings {seen['n']} -> {unit.findings_count}"
        if got:
            seen["raised"] += 1
            await host.write(IRQ, [FZ_IRQ])
            assert not (await host.read(IRQ, 1))[0] & FZ_IRQ, f"iteration {it}: the IRQ after its clear"
        seen["n"] = unit.findings_count

    st = {}
    await campaign(dut, cfg, {0: (b"\x00\x00\x00", 15, False)}, 12, nbytes=3, check_every=12, stats=st,
                   between=irq)
    hung = {f.iteration for f in st["log"] if f.kind != "new"}
    new_only = {f.iteration for f in st["log"] if f.kind == "new"} - hung
    assert new_only and seen["raised"], f"no iteration with a new finding and no hang: {st['log']}"


def fz_abort_after_end():
    """ctl: fz.next, two src = FZ XFERs and fz.end, then a COND that dev drives far too late: a
    fatal abort with the unit disarmed, which isn't a hang (bus-fuzzer §3): no save, no finding
    and no FZ_HANG_CYCLES."""
    d = Description("fz_abort_after_end", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    lat = d.profile("LAT", nom=4, min=0, max=8)
    d.abort_to("out")
    with d.only("ctl"):
        d.fz_next("r0")
    for _ in range(2):
        d.xfer(1, tx, owner="ctl", prof=b, src="fz", dst="r2")
    with d.only("ctl"):
        d.fz_end("r1")
    with d.only("dev"):
        d.raw_delay(80)   # ctl's COND times out
    d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    d.halt()
    d.label("out")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_abort_while_disarmed(dut):
    """A fatal abort after fz.end is no hang: the findings, the corpus and the abort's cycles match
    the model, whose unit ignores it. Found by mutation testing: a unit that saved a hang on any
    fatal abort passed every other test."""
    cfg = FuzzConfig(seed=0x5EED, length=3, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([k, 0x10 + k, 0x20 + k]), 1 + k % 15, False) for k in range(4)}
    aborts = []

    async def viol(it, host, unit):   # engine 0's VIOL: TIMEOUT (2) and ABORT (6); W1C, so each read is its own iteration's
        aborts.append(await eng_read(host, E_VIOL, 2) & 0x44 == 0x44)
        await host.write(ENG0 + E_VIOL, [0xFF, 0xFF])

    st = {}
    await campaign(dut, cfg, seeds, 4, nbytes=3, check_every=1, stats=st, img=fz_abort_after_end(), between=viol)
    assert st["s"].hangs == 0 and aborts and all(aborts), (st["s"], aborts)



def fz_arm():
    """ctl: fz.next, then HALT without fz.end: the RUN ends with the unit armed."""
    d = Description("fz_arm", parties=("ctl", "dev"))
    d.line("tx", owner="ctl", idle=1)
    with d.only("ctl"):
        d.fz_next("r0")
    d.halt()
    return compile_desc(d, check_timing=False)


def fz_late_abort():
    """No FZ op: ctl follows a COND that dev drives far too late, a fatal abort into a HALT. It is
    a hang only if the unit is armed and on when the RUN starts."""
    d = Description("fz_late_abort", parties=("ctl", "dev"))
    rx = d.line("rx", owner="dev", idle=1)
    lat = d.profile("LAT", nom=4, min=0, max=8)
    d.abort_to("out")
    with d.only("dev"):
        d.raw_delay(80)
    d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    d.halt()
    d.label("out")
    d.halt()
    return compile_desc(d, check_timing=False)


async def rerun(dut, host, img, unit):
    """One more co-simulated RUN of `img` on engine 0 with the model's `unit` (None: the unit is
    off, so engine 0 runs as one without a unit). Checks the findings and FZ_STATUS.armed against
    the model; returns VIOL's ABORT bit and NOW at the HALT."""
    await host.write(RUN, [0])
    await host.write(ENG0 + E_VIOL, [0xFF, 0xFF])
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    rep = replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
    assert await run_iteration(dut, host, rep), "misaligned after the campaign"
    assert await eng_read(host, E_STATUS) & E_HALTED, "engine 0 should have halted"
    aborted = await eng_read(host, E_VIOL, 2) & 0x40 != 0
    now = await eng_read(host, E_NOW, 3)
    if unit is not None:
        await wait_idle(host)
        assert await rtl_findings(host) == model_findings(unit), (await rtl_findings(host), model_findings(unit))
        st = (await fz_read(host, FZ_STATUS))[0]
        assert bool(st & ST_ARMED) == unit.armed, f"FZ_STATUS {st:#x}, model armed {unit.armed}"
    return aborted, now


@cocotb.test(skip=GL)
@cocotb.parametrize(off=["mem2", "clear"])
async def test_fuzz_armed_only_while_on(dut, off):
    """The unit is armed only while it is on (isa §4.6, decisions 12-11). A RUN ends armed (fz.next
    with no fz.end), then the host turns the unit off:
    - "mem2": MEM2_MODE 1. FZ_STATUS.armed reads 0, and a fatal abort costs no FZ_HANG_CYCLES, as
      on engine 0 without a unit. MEM2_MODE 0 again doesn't re-arm the unit: the same abort is
      still no hang.
    - "clear": FZ_CTRL.clear (and the seeds again). FZ_STATUS reads ready only, and the next fatal
      abort before an fz.next saves no pinned hang and costs no FZ_HANG_CYCLES.
    Then fz.next re-arms it, and the same abort is a hang again: 12 cycles later at NOW, and a
    pinned save. Found by the #133 review: `armed` outlived the unit."""
    cfg = FuzzConfig(seed=0x5EED, length=3, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([k, 0x10 + k, 0x20 + k]), 1 + k % 15, False) for k in range(4)}
    unit = await campaign(dut, cfg, seeds, 1, img=fz_arm())
    assert unit.armed
    host = Host(dut)
    await host.write(RUN, [0])
    late = fz_late_abort()
    if off == "mem2":
        await host.write(MEM2_MODE, [1])
        unit.off()
        st = (await fz_read(host, FZ_STATUS))[0]
        assert not st & ST_ARMED, f"FZ_STATUS {st:#x} with MEM2_MODE 1"
        aborted, now_off = await rerun(dut, host, late, None)
        assert aborted
        await host.write(RUN, [0])
        await host.write(MEM2_MODE, [0])
    else:
        await fz_setup(host, cfg, seeds)
        iters = unit.stats.iterations   # a clear keeps the iteration count; the LFSR seed is rewritten
        unit = FuzzUnit(cfg)
        for slot, (data, energy, pinned) in seeds.items():
            unit.load(slot, bytes(data), energy, pinned)
        unit.stats.iterations = iters
    st = (await fz_read(host, FZ_STATUS))[0]
    assert st == ST_READY, f"FZ_STATUS {st:#x}: on and disarmed"
    aborted, now_on = await rerun(dut, host, late, unit)
    assert aborted and unit.stats.hangs == 0
    assert await rtl_corpus(host) == model_corpus(unit), "a fatal abort while disarmed saved a slot"
    if off == "mem2":
        assert now_on == now_off, (now_on, now_off)
    await rerun(dut, host, fz_arm(), unit)
    assert unit.armed
    aborted, now_hang = await rerun(dut, host, late, unit)
    assert aborted and unit.stats.hangs == 1 and not unit.armed
    assert await rtl_corpus(host) == model_corpus(unit) and any(unit.pinned), "the hang's pinned save"
    assert now_hang == now_on + FZ_HANG_CYCLES, (now_hang, now_on)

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
      shortened length is a multiple of 4, where DELETE reads one source word past its output.
    At 16 slots the draws differ: seeds 11 and 1 do the same."""
    s1, s2 = (0xBEEF, 2) if NSLOTS == 32 else (11, 1)
    st = {}
    cfg = FuzzConfig(seed=s1, length=4, length_mode="wire", mask=0xFFFFFFF7, bitmap_bits=BM_BITS)
    await campaign(dut, cfg, {0: (b"\x12\x34", 15, False), 1: (b"\x56\x78\x9a\xbc\xde", 15, False)},
                   16, check_every=4, stats=st, img=fz_wire())
    lens = {len(f.data) for f in st["log"]}
    dut._log.info(f"ops {sorted(st['ops'])}; message lengths saved {sorted(lens)}")
    assert {"dup", "splice"} <= st["ops"] and len(lens) >= 3, (st["ops"], lens)
    cfg = FuzzConfig(seed=s2, length=4, length_mode="wire", mask=0xFFFFFFF7, bitmap_bits=BM_BITS)
    await campaign(dut, cfg, {0: (b"\x12\x34\x56\x78\x9a", 15, False), 1: (bytes(range(1, 10)), 15, False)},
                   16, check_every=4, stats=st, img=fz_wire())
    deletes = [it for it in st["iters"] for t in it["trace"] if t.startswith("delete")
               and it["lens"][int(it["trace"][0].split()[1])] % 4 == 1]
    assert deletes, "no wire DELETE that leaves a multiple of 4 bytes"


@cocotb.test(skip=GL)
async def test_fuzz_wire_delete_keeps_the_last_byte(dut):
    """Wire mode: a DELETE drawn on a 1-byte message does nothing, so no message ever has length
    0 (bus-fuzzer §3.1; the model's _shift). Four 1-byte seeds, nothing masked (a wire structural
    op needs its position through byte 31 unmasked), LFSR seed 2: iterations 1 and 5 draw that
    DELETE, at 32 and at 16 slots. Found by mutation testing: dropping fuzz.v's guard (n_q == 1)
    survived every other test."""
    import emu.fuzz.unit as fu
    hits = []

    class Spy(FuzzUnit):   # the model skips that DELETE without a trace entry: count it here
        def _shift(self, op, p):
            if op == fu.DELETE and self.msg_len == 1 and self._mutable(p, fu.SLOT_BYTES):
                hits.append(self.stats.iterations)
            super()._shift(op, p)

    cfg = FuzzConfig(seed=2, length=4, length_mode="wire", mask=0xFFFFFFFF, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([0x11 * (k + 1)]), 15, False) for k in range(4)}
    await campaign(dut, cfg, seeds, 8, check_every=1, img=fz_wire(), unit_cls=Spy)
    assert {1, 5} <= set(hits), f"iterations with a DELETE drawn on a 1-byte message: {hits}"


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
    cfg = FuzzConfig(seed=1, length=32, bitmap_bits=BM_BITS)
    seeds = {k: (bytes((37 * k + 11 * i + 5) & 0xFF for i in range(32)), 1 + (7 * k) % 15, False) for k in range(NSLOTS)}
    st = {}
    await campaign(dut, cfg, seeds, 8, check_every=2, stats=st, img=fz_send())
    acted = {t.split()[0] for it in st["iters"] for t in it["trace"]
             if t.split()[0] in ("delete", "dup") and int(t.split()[1]) < 28}
    assert acted == {"delete", "dup"}, acted
    assert all(it["events"] for it in st["iters"]), [it["events"] for it in st["iters"]]
    assert all(it["tokens"][-2:] == [0xA5, 0x5A] for it in st["iters"]), [it["tokens"] for it in st["iters"]]


def fz_reads(n, staged=True):
    """ctl: n 8-bit src = FZ XFERs on tx, dev following, between fz.next and fz.end; with
    `staged` False, after a lone fz.end instead (disarmed, it does nothing; R3-fz wants an FZ op)."""
    d = Description("fz_reads", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    with d.only("ctl"):
        if staged:
            d.fz_next("r0")
        else:
            d.fz_end("r1")
    for _ in range(n):
        d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst="r2")
    if staged:
        with d.only("ctl"):
            d.fz_end("r1")
    d.halt()
    return compile_desc(d, check_timing=False)


def nonzero_seeds(length):
    """Every slot a seed of nonzero bytes, so no pick is empty and a stray byte shows on the wire."""
    return {k: (bytes((37 * k + 11 * i + 5) & 0xFF | 1 for i in range(length)), 15, False) for k in range(NSLOTS)}


@cocotb.test(skip=GL)
@cocotb.parametrize(mode=["fixed", "wire"], length=[8, 32])
async def test_fuzz_long_read(dut, mode, length):
    """100 src = FZ XFERs in one iteration (a fixed frame padded with zeros), more than a 6-bit
    count of them holds: every byte past the message reads 0 (isa §4.6), however many follow."""
    cfg = FuzzConfig(seed=0x1D, length=length, length_mode=mode, bitmap_bits=BM_BITS)
    await campaign(dut, cfg, nonzero_seeds(length), 1, img=fz_reads(100))


@cocotb.test(skip=GL)
@cocotb.parametrize(clear=["first", "again"], mode=["fixed", "wire"])
async def test_fuzz_read_before_next(dut, clear, mode):
    """src = FZ before the first fz.next after FZ_CTRL.clear reads 0, as the model's fresh unit
    does (bus-fuzzer §2.1: garbage SRAM never reaches the wire). After a clear, staging is column
    2's spare buffer, which no clear writes: here it holds nonzero bytes, and every slot is a seed,
    so the key word the unit read last (the scan after SLOT_META) is nonzero too.
    - "first": the first clear after reset (until one, the unit is off);
    - "again": a clear after an iteration that sent 2 of its 8 bytes."""
    cfg = FuzzConfig(seed=0x1D, length=8, length_mode=mode, bitmap_bits=BM_BITS)
    seeds = nonzero_seeds(8)
    spare = [int.from_bytes(bytes(0x80 | 4 * i + j for j in range(4)), "little") for i in range(8)]
    if clear == "first":
        await reset(dut)
        host = Host(dut)
        await host.write_words(COL2 + 4 * 8 * NSLOTS, spare)
        await fz_setup(host, cfg, seeds)
    else:
        await campaign(dut, cfg, seeds, 1, img=fz_reads(2))
        host = Host(dut)
        await host.write(RUN, [0])
        await fz_setup(host, cfg, seeds)
        await host.write_words(COL2 + 4 * 8 * NSLOTS, spare)
    img = fz_reads(40, staged=False)
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    rep = replay([EngineSpec(img, Role.P0, fuzz=FuzzUnit(cfg)), EngineSpec(img, Role.P1)], 0)
    assert await run_iteration(dut, host, rep), "the module's first RUN: misaligned"


@cocotb.test(skip=GL)
@cocotb.parametrize(mode=["fixed", "wire"])
async def test_fuzz_reads_0_when_off(dut, mode):
    """src = FZ reads 0 while the unit is not enabled (isa §4.6), with a message still staged: an
    iteration sends 2 of its 8 bytes, MEM2_MODE 1 then gives column 2 to capture, and 40 src = FZ
    XFERs must send 0, as engine 0 without a unit does on the model. Found by mutation testing: a
    unit that sent its staged byte while off passed every other test."""
    cfg = FuzzConfig(seed=0x1D, length=8, length_mode=mode, bitmap_bits=BM_BITS)
    await campaign(dut, cfg, nonzero_seeds(8), 1, img=fz_reads(2))
    host = Host(dut)
    await host.write(RUN, [0])
    await host.write(MEM2_MODE, [1])
    u = dut.user_project.g_fz.u_fz
    assert not int(u.on.value) and int(u.pf_f.value), "the unit should be off with a nonzero byte staged"
    img = fz_reads(40, staged=False)
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    rep = replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)], 0)
    assert await run_iteration(dut, host, rep), "misaligned after the campaign"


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
    cfg = FuzzConfig(seed=0x51D, length=32, bitmap_bits=BM_BITS)
    # 3 first-byte pairs (the 2 bytes sent), so fingerprints repeat and S_DR runs
    seeds = {k: (bytes([0x12 + 0x11 * (k % 3), 0x40 + k % 3]) + bytes((37 * k + 11 * i + 5) & 0xFF for i in range(2, 32)),
                 1 + (7 * k) % 15, False) for k in range(NSLOTS)}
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

    cfg = FuzzConfig(seed=0x70C, length=4, bitmap_bits=BM_BITS)
    inj = cocotb.start_soon(step_tokens())
    st = {}
    await campaign(dut, cfg, {0: (b"\x01\x02\x03\x04", 15, False)}, 6, check_every=3, stats=st,
                   img=fz_tok_only(), unit_cls=StepThenTok)
    inj.cancel()
    assert forced == list(range(1, 7)), forced
    assert all(len(it["tokens"]) == 3 for it in st["iters"]), [it["tokens"] for it in st["iters"]]


# ---------------------------------------------------------------- duplex lanes and bus exits
BUS_BIT = 1 << 9   # the BUS event kind's bit in the event mask (isa §7)


def fz_spi(fuzzer, exit_end=True):
    """SPI under SELECT, m the controller (P0, CS, SCK, MOSI) and t the target (P1, a gated
    MISO), on a duplex lane: `fuzzer` runs the FZ ops on engine 0, the other party is the device.
    Frame 1, 8 bits from src = FZ: the fuzzer sends staged byte 0 and the other party 0 (it has
    no unit). The other party turns that byte b into (b + 7) | 0x10 and sends it in frame 2, 5
    bits: the fuzzer's token there is that party's data line, 5 bits (n != 8, so the duplex
    shift and mask). With t fuzzing, when b & 3 == 0, m stops after 3 of frame 2's bits (a lead
    block), so t's XFER with ABORT bus-exits to abort_pc. There t follows a START and a STOP
    (two COND tokens) and runs fz.end (`exit_end`), or halts still armed."""
    d = Description("fz_spi", parties=("m", "t"))
    cs = d.line("cs", owner="m", idle=1)
    sck = d.line("sck", owner="m", idle=0)
    mosi = d.line("mosi", owner="m", idle=1)
    miso = d.line("miso", owner="t", idle=1, gated=True)
    d.bus("select", cs)
    ln = d.lane("ln", mosi, clk=sck, cpol=0, cpha=1, data2=miso)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    wait = d.profile("W", nom=12, min=0, max=0xFFFF)
    setup = d.profile("SU", nom=20, min=10, max=0xFFFF)
    other = "t" if fuzzer == "m" else "m"
    d.abort_to("exit")
    with d.only(fuzzer):
        d.fz_next("r6")
        d.li("r2", 0x15)   # the fuzzer's own bits in frame 2
    if fuzzer == "t":
        with d.only("m"):
            d.raw_delay(120)   # past t's fz.next
    d.cond("start", owner="m", prof=cnd)
    d.hold(cs, 0, owner="m", prof=setup)
    d.xfer(8, ln, owner="m", prof=bit, src="fz", dst="r1", abort=True)
    with d.only(other):
        d.alu("shr" if fuzzer == "t" else "and", "r2", "r1", 8 if fuzzer == "t" else 0xFF)
        d.alu("and", "r4", "r2", 3)
        d.alu("add", "r2", "r2", 7)
        d.alu("or", "r2", "r2", 0x10)
    if fuzzer == "t":
        with d.lead("m"):
            d.br("full", "nz", "r4")
            d.xfer(3, ln, owner="m", prof=bit, src="r2", dst="r5")
            d.cond("stop", owner="m", prof=cnd)
            d.br("exit")
    d.label("full")
    d.xfer(5, ln, owner="m", prof=bit, src="r2", dst="r3", abort=True)
    d.cond("stop", owner="m", prof=cnd)
    with d.only(fuzzer):
        d.fz_end("r7")
    d.halt()
    d.label("exit")
    if exit_end:
        d.cond("start", owner="m", prof=wait)
        d.hold(cs, 0, owner="m", prof=setup)
        d.cond("stop", owner="m", prof=cnd)
        with d.only(fuzzer):
            d.fz_end("r7")
    d.halt()
    return compile_desc(d, check_timing=False)


def frame2_token(staged):
    return ((staged[0] + 7) | 0x10) & 0x1F


@cocotb.test(skip=GL)
@cocotb.parametrize(fuzzer=["m", "t"])
async def test_fuzz_duplex(dut, fuzzer):
    """Auto-tokens from duplex XFERs (isa §4.6), against the model draw for draw: the controller
    (P0) gets the target's MISO bits, the target (P1) the controller's MOSI bits, 5 at a time in
    frame 2. With t fuzzing, also bus exits (isa §4.7): not hangs (no 12 cycles, nothing
    pinned), capture stays armed, and fz.end at abort_pc folds the BUS bit and the tokens of the
    START and STOP followed there. The model side must show each path."""
    cfg = FuzzConfig(seed=0x3C5A, length=4, bitmap_bits=BM_BITS)
    st = {}
    role = Role.P0 if fuzzer == "m" else Role.P1
    await campaign(dut, cfg, {0: (bytes(4), 15, False)}, 12, check_every=4, stats=st, img=fz_spi(fuzzer), role=role)
    assert st["s"].hangs == 0, st["s"]
    full = [it for it in st["iters"] if not it["events"] & BUS_BIT]
    exits = [it for it in st["iters"] if it["events"] & BUS_BIT]
    toks = [it["tokens"] for it in st["iters"]]
    dut._log.info(f"{len(full)} full frames, {len(exits)} bus exits; tokens {toks}")
    if fuzzer == "m":   # MISO bits only: frame 1's 0, then frame 2's
        assert not exits and all(it["tokens"][0] == 0 and 0x10 <= it["tokens"][1] <= 0x1F for it in full), toks
    else:               # START, MOSI (0, then frame 2's or, on an exit, none), STOP or abort_pc's START and STOP
        assert len(full) >= 3 and len(exits) >= 3, (len(full), len(exits))
        assert all(len(it["tokens"]) == 4 and 0x10 <= it["tokens"][2] <= 0x1F for it in full), toks
        assert all(len(it["tokens"]) == 4 and 0x40 <= min(it["tokens"][2:]) for it in exits), toks
    assert len({it["tokens"][-2 if fuzzer == "t" else -1] for it in full}) >= 3, "frame 2's token never varies"


@cocotb.test(skip=GL)
async def test_fuzz_bus_exit_armed(dut):
    """A bus exit into an abort_pc that halts: the unit stays armed (FZ_STATUS bit 3) with its
    fingerprint so far and no finding, until the next RUN's fz.next re-arms it."""
    cfg = FuzzConfig(seed=0x3C5A, length=4, bitmap_bits=BM_BITS)
    st = {}
    await campaign(dut, cfg, {0: (bytes(4), 15, False)}, 10, check_every=5, stats=st, img=fz_spi("t", exit_end=False),
                   role=Role.P1)
    exits = [it for it in st["iters"] if it["events"] & BUS_BIT]
    assert len(exits) >= 3 and st["s"].hangs == 0 and len(exits) < 10, (len(exits), st["s"])


def fz_spi_exit():
    """SELECT, duplex, t fuzzing: two bytes with src = FZ (t's MISO from the unit, m's MOSI 0),
    an untimed gap between them; abort_pc: t sends one more src = FZ byte on MISO alone."""
    d = Description("fz_exit", parties=("m", "t"))
    cs = d.line("cs", owner="m", idle=1)
    sck = d.line("sck", owner="m", idle=0)
    mosi = d.line("mosi", owner="m", idle=1)
    miso = d.line("miso", owner="t", idle=1)
    d.bus("select", cs)
    ln = d.lane("ln", mosi, clk=sck, cpol=0, cpha=1, data2=miso)
    bit = d.profile("H", nom=12, min=12, max=0xFFFF)
    cnd = d.profile("C", nom=12, min=4, max=0xFFFF)
    setup = d.profile("SU", nom=20, min=10, max=0xFFFF)
    d.abort_to("exit")
    with d.only("t"):
        d.fz_next("r6")
    with d.only("m"):
        d.raw_delay(120)   # past t's fz.next
    d.cond("start", owner="m", prof=cnd)
    d.hold(cs, 0, owner="m", prof=setup)
    d.xfer(8, ln, owner="m", prof=bit, src="fz", dst="r1", abort=True)
    d.raw_delay(60)
    d.xfer(8, ln, owner="m", prof=bit, src="fz", dst="r2", abort=True)
    d.cond("stop", owner="m", prof=cnd)
    with d.only("t"):
        d.fz_end("r7")
    d.halt()
    d.label("exit")
    d.xfer(8, miso, owner="t", prof=bit, src="fz", dst="r3")
    with d.only("t"):
        d.fz_end("r7")
    d.halt()
    return compile_desc(d, check_timing=False)


FZ_EXIT_BYTE2 = 8   # ROLE_IF, fz.next, ROLE_IF, DELAY, COND START, HOLD, byte 1, DELAY, byte 2


@cocotb.test(skip=GL)
async def test_fuzz_bus_exit_no_pop(dut):
    """CS glitched high in the gap: t's byte 2 exits in its start cycle (isa §4.7) and takes no
    byte from the unit, so abort_pc's XFER sends staged byte 1 into r3, on the wire and in r3,
    as the model does. Staged bytes 1 and 2 differ, so a byte taken by the exit shows."""
    img = fz_spi_exit()
    cfg = FuzzConfig(seed=0x3C5A, length=4, bitmap_bits=BM_BITS)
    seeds = {0: (bytes(4), 15, False)}
    for _ in range(2):   # the first run calibrates the monitor's phase (run_iteration)
        unit = FuzzUnit(cfg)
        for slot, (data, energy, pinned) in seeds.items():
            unit.load(slot, bytes(data), energy, pinned)
        rep = replay([EngineSpec(img, Role.P1, fuzz=unit), EngineSpec(img, Role.P0)], 0,
                     glitches=[Glitch(0, 380, 8, 1)])
        e = rep.trace.engines[0]
        assert [ev.cycle for ev in e.events if ev.kind == "BUS"] == [n for p, n in e.starts if p == FZ_EXIT_BYTE2]
        staged = unit.staged()
        assert staged[1] != staged[2] and e.regs[3] == staged[1], (staged.hex(), e.regs)
        await reset(dut)
        host = Host(dut)
        await fz_setup(host, cfg, seeds)
        for addr, data in img.host_writes():
            await host.write(addr, data)
        await host.write(ENG0 + E_ROLE, [int(Role.P1)])
        if await run_iteration(dut, host, rep):
            return
    raise AssertionError("the monitor stayed misaligned")

# ---------------------------------------------------------------- token_lost
def queue_kept(arrivals, depth=4):
    """The token queue of bus-fuzzer §2-§3, cycle by cycle: arrivals[c] reach it in cycle c, in
    order. Each cycle it first hands its oldest token to the fingerprint, then takes that cycle's
    arrivals while it has room (the reading fuzz.v takes: a pop frees its entry the same cycle);
    a token that finds it full is dropped. Returns (the tokens fingerprinted, in order; the lost)."""
    q, out, lost = [], [], []
    for arr in arrivals:
        if q:
            out.append(q.pop(0))
        for t in arr:
            (q if len(q) < depth else lost).append(t)
    return out + q, lost


def fz_tok_wait():
    """ctl: fz.next, fz.tok of 0x5A, 20 idle cycles, fz.end: no step, so fz.tok's is the
    iteration's only token unless more are forced in."""
    d = Description("fz_tok_wait", parties=("ctl", "dev"))
    d.line("tx", owner="ctl", idle=1)
    with d.only("ctl"):
        d.fz_next("r0")
        d.li("r3", 0x5A)
        d.fz_tok("r3")
        d.raw_delay(20)
        d.fz_end("r1")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_fuzz_token_lost(dut):
    """FZ_STATUS.token_lost (bus-fuzzer §3). No program overflows the 4-entry queue (isa §4.6:
    one instruction starts every 2 cycles at most, a step queues at most 2 tokens, and the queue
    drains one a cycle; every campaign here checks it never holds more than 3). So in iteration
    2 a step's 2 auto-tokens are forced in for 4 cycles in a row from the cycle fz.tok's token
    arrives: 9 tokens with one popped a cycle, so 2 are dropped. The fingerprint covers the kept
    ones in order, token_lost reads 1 from then on (through later fz.next and fz.end), and
    FZ_CTRL bit 1 after iteration 4 clears it with the rest of the reset (§7.2 #15)."""
    u = dut.user_project.g_fz.u_fz
    at = 2

    def arrivals(n):
        """What reaches the queue in fz.tok's cycle and the 3 after it, in iteration n."""
        steps = [((0x11 * n + 0x24 * c) & 0xFF, (0x93 ^ c << 4 ^ n) & 0xFF) for c in range(4)]
        return [[*steps[0], 0x5A]] + [list(p) for p in steps[1:]]

    class Lossy(FuzzUnit):
        def __init__(self, cfg):
            super().__init__(cfg)
            self.nexts, self.token_lost, self.lost = 0, False, []

        def next(self):
            self.nexts += 1
            return super().next()

        def tok(self, b):   # called only by fz.tok here
            if self.armed and self.nexts == at:
                assert b == 0x5A
                kept, self.lost = queue_kept(arrivals(at))
                for t in kept:
                    super().tok(t)
                self.token_lost |= bool(self.lost)
            else:
                super().tok(b)

    forced = []

    async def force():
        n = 0
        while True:
            await FallingEdge(dut.clk)
            if int(u.cmd_v.value) and int(u.cmd.value) == 0:
                n += 1
            if int(u.cmd_v.value) and int(u.cmd.value) == 1 and n == at:
                for a, b in (arr[:2] for arr in arrivals(n)):
                    u.tk_n.value, u.tk0.value, u.tk1.value = Force(2), Force(a), Force(b)
                    await FallingEdge(dut.clk)
                u.tk_n.value, u.tk0.value, u.tk1.value = Release(), Release(), Release()
                forced.append(n)

    async def reset_after_4(it, host, unit):
        if it == 4:
            assert unit.token_lost
            await host.write(FZ + FZ_CTRL, [2])
            unit.token_lost, unit.armed, unit.findings_count, unit.log = False, False, 0, []
            unit.stats.iterations = 0
            st = (await fz_read(host, FZ_STATUS))[0]
            assert st == ST_READY, f"FZ_STATUS after FZ_CTRL bit 1: {st:#x}"

    cfg = FuzzConfig(seed=0x70C, length=4, bitmap_bits=BM_BITS)
    inj = cocotb.start_soon(force())
    st = {}
    unit = await campaign(dut, cfg, {0: (b"\x01\x02\x03\x04", 15, False)}, 6, check_every=3, stats=st,
                          img=fz_tok_wait(), unit_cls=Lossy, between=reset_after_4, max_queue=4)
    inj.cancel()
    assert forced == [at], forced
    assert len(unit.lost) == 2 and len(st["iters"][at - 1]["tokens"]) == 7, (unit.lost, st["iters"][at - 1])
    assert st["worst"]["queue"] == 4, st["worst"]


# ---------------------------------------------------------------- fz.next right after a hang
def fz_abort_next(path, late):
    """ctl: fz.next, one src = FZ byte (so the src = FZ element the unit shows next is a data
    byte, not the next message's length), then follows dev's COND on rx with ABORT, which dev
    drives far too late: a timeout, a hang (the abort comes in cycle 89 + late of the RUN). At
    abort_pc, ctl runs fz.next and 4 8-bit src = FZ XFERs back to back from the cycle fz.next's
    48 end, then fz.end. Both paths are ones T5-abort forbids (the legal one is
    fz_hang_next's); `path` sets what comes first at abort_pc:
    - "role_if": fz.next's role block;
    - "direct": fz.next itself (abort_pc set past the ROLE_IF), as a hand-written image could.
    The unit is idle 18 cycles after the abort (§7.2 #10); "direct" sends fz.next at the abort
    + 15 or 16, so it waits inside the unit."""
    d = Description("fz_abort_next", parties=("ctl", "dev"))
    cs = d.line("cs", owner="ctl", idle=1)
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    d.bus("select", cs)
    b = d.profile("B", nom=2, min=1, max=3)
    lat = d.profile("LAT", nom=4, min=0, max=60 + late)
    d.abort_to("out")
    with d.only("ctl"):
        d.fz_next("r0")
    d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst="r6")
    with d.only("dev"):
        d.raw_delay(120)
    d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    d.halt()
    d.label("out")
    with d.only("ctl"):
        d.fz_next("r0")
    for r in ("r2", "r3", "r4", "r5"):
        d.xfer(8, tx, owner="ctl", prof=b, src="fz", dst=r)
    with d.only("ctl"):
        d.fz_end("r1")
    d.halt()
    img = compile_desc(d, check_timing=False)
    if path == "direct":
        img = dataclasses.replace(img, abort_pc=img.abort_pc + 1)
    return img


@cocotb.test(skip=GL)
@cocotb.parametrize(path=["role_if", "direct"], late=[0, 1], mode=["fixed", "wire"])
async def test_fuzz_next_after_hang(dut, path, late, mode):
    """An fz.next that comes right after a hang (§7.2 #17) on a path T5-abort forbids, against the
    model: its length, the bytes of the 4 src = FZ XFERs that follow at once, the LFSR, the
    corpus. SLOWEST_SEED makes the RUN's second fz.next the slowest path (slowest_next). Both
    abort parities. With a ROLE_IF first the op also keeps its budget (idle by s + 48);
    "direct" waits up to 2 cycles inside the unit, so only the bytes and results must match."""
    cfg, seeds = slowest_next(mode)
    st = {}
    await campaign(dut, cfg, seeds, 1, stats=st, img=fz_abort_next(path, late), budget=path != "direct")
    check_slowest(dut, st, f"{path} late {late} {mode}")


# ---------------------------------------------------------------- the tightest legal path after a hang
SLOWEST_SEED = {(32, "fixed"): 616, (32, "wire"): 31, (16, "fixed"): 310, (16, "wire"): 14}


def slowest_next(mode):
    """32-byte messages and every slot a seed at energy 1, with SLOWEST_SEED: the RUN's second
    fz.next, the first after the hang, is the slowest path (4 pick rounds, a SPLICE that splits a
    word, 4 point ops that act), whose rd and src = FZ bytes are the latest: in fixed mode its last
    point op writes byte 0, the first one sent; in wire mode the first element (the length) is set
    as the sequencer finishes."""
    cfg = FuzzConfig(seed=SLOWEST_SEED[NSLOTS, mode], length=32, length_mode=mode, bitmap_bits=BM_BITS)
    seeds = {k: (bytes((37 * k + 11 * i + 5) & 0xFF for i in range(32)), 1, False) for k in range(NSLOTS)}
    return cfg, seeds


def check_slowest(dut, st, name):
    first = st["iters"][0]
    dut._log.info(f"{name}: worst {st['worst']}; the RUN's ops {first['trace']}")
    assert st["s"].hangs == 1, st["s"]
    ops = [t for t in first["trace"][1:] if not t.startswith(("splice", "masked"))]
    assert first["trace"][1].startswith("splice") and len(ops) == 4, first["trace"]


def fz_hang_next(late):
    """The tightest legal path after a hang (§7.2 #17), compiled with every timing rule. ctl is an
    SPI controller (CS a SELECT bus, SCK, MOSI) that, after a frame of one src = FZ byte, follows
    the device's RDY fall, bounded, with ABORT. The device is absent, so RDY never falls: ctl times
    out while armed, a hang. At abort_pc comes T5-abort's shortest first timed step: a COND START
    ctl does, which acts in its start cycle and takes 2 cycles, as any instruction. abort_pc can't
    be inside a block (R3-escape) and FZ must be in one (R3-fz), so fz.next's ROLE_IF follows:
    fz.next starts 4 cycles after abort_pc, the earliest any legal image can (every fatal abort
    kind reaches abort_pc by the same path, so a timeout is as tight as any). Then 4 src = FZ
    XFERs, the first at fz.next's s + 48 (a clocked XFER ctl clocks, so it never waits), and
    fz.end. `late` delays the abort by a cycle (the other parity)."""
    d = Description("fz_hang_next", parties=("ctl", "dev"), tolerance_ppm=20000)
    cs = d.line("cs", owner="ctl", idle=1)
    sck = d.line("sck", owner="ctl", idle=0)
    mosi = d.line("mosi", owner="ctl", idle=1)
    rdy = d.line("rdy", owner="dev", idle=1)
    d.bus("select", cs)
    lane = d.lane("L", mosi, clk=sck, cpol=0, cpha=0)
    half = d.profile("HALF", nom=10, min=0, max=INF)
    wait = d.profile("WAIT", nom=10, min=0, max=INF)
    d.abort_to("out")
    with d.only("ctl"):
        d.fz_next("r0")
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="fz", dst="r1")
    d.cond("stop", owner="ctl", prof=wait)
    d.cond("fall", rdy, owner="dev", prof=d.profile("RDY", nom=12, min=0, max=40 + late), abort=True)
    with d.only("ctl"):
        d.fz_end("r2")
    d.halt()
    d.label("out")
    d.cond("start", owner="ctl", prof=d.profile("NOW", nom=1, min=0, max=INF))
    with d.only("ctl"):
        d.fz_next("r0")
    for r in ("r3", "r4", "r5", "r6"):
        d.xfer(8, lane, owner="ctl", prof=half, src="fz", dst=r)
    d.cond("stop", owner="ctl", prof=wait)
    with d.only("ctl"):
        d.fz_end("r2")
    d.halt()
    return compile_desc(d)


async def hang_margin(dut, out):
    """For each hang, the cycles from the unit's idle after the hang's save to the next fz.next's
    command (bus-fuzzer §7.2 #17's spare), or None if that command came while the unit was still
    busy, and so waited inside it."""
    u = dut.user_project.g_fz.u_fz
    clk, hung, idle = 0, False, None
    while True:
        await RisingEdge(dut.clk)
        clk += 1
        if not u.hang.value.is_resolvable:   # before the reset
            continue
        if int(u.hang.value):
            hung, idle = True, None
            continue
        if hung and idle is None and not int(u.busy.value):
            idle = clk
        if hung and int(u.cmd_v.value) and int(u.cmd.value) == 0:
            out.append(None if idle is None else clk - idle)
            hung = False


@cocotb.test(skip=GL)
@cocotb.parametrize(late=[0, 1], mode=["fixed", "wire"])
async def test_fuzz_next_after_hang_legal(dut, late, mode):
    """The tightest legal path after a hang (fz_hang_next), the device absent, against the model:
    fz.next's rd, the 4 src = FZ bytes on the wire, the trace (fz.next's 48 cycles among it),
    r0-r7, the LFSR and the corpus. The fz.next is the slowest path (slowest_next), and the unit
    finishes it in its budget (rd by s + 47, idle by s + 48). It also finds the unit idle: the
    hang's save is done before its command comes (§7.2 #17), with the spare cycles logged."""
    cfg, seeds = slowest_next(mode)
    st, spare = {}, []
    watch = cocotb.start_soon(hang_margin(dut, spare))
    try:
        await campaign(dut, cfg, seeds, 1, stats=st, img=fz_hang_next(late), device=False)
    finally:
        watch.cancel()
    check_slowest(dut, st, f"legal late {late} {mode}")
    dut._log.info(f"late {late} {mode}: the hang's save was done {spare} cycles before fz.next's command")
    assert spare and None not in spare, f"fz.next came while the hang's save still ran: {spare}"


# ---------------------------------------------------------------- FZ_CTRL bit 1's column 2 writes
S_RST = 3
JUNK_FL = 0x02A5A5A5   # FL junk the host writes before the second reset


async def reset_window(dut, host, force=None):
    """Write FZ_CTRL bit 1 and record, per cycle from the write until the unit is idle: busy,
    STATUS.mem2_busy, the sequencer's state, column 2's access (we, word, data, byte enables) or
    None, and cmd_pend. `force`: "pop", a src = FZ pop, or "next", an fz.next's command, forced
    into the reset's first write cycle."""
    u = dut.user_project.g_fz.u_fz
    rec, seen = [], False

    async def watch():
        nonlocal seen
        forced = False
        while True:
            await FallingEdge(dut.clk)
            if forced:
                u.pop.value, u.cmd_v.value, u.cmd.value = Release(), Release(), Release()
                forced = False
            if seen and force and int(u.st.value) == S_RST and not any(r[2] == S_RST for r in rec):
                if force == "pop":
                    u.pop.value = Force(1)
                else:
                    u.cmd_v.value, u.cmd.value = Force(1), Force(0)
                forced = True
            await ReadOnly()
            if int(u.hwr.value) and int(u.off.value) == FZ_CTRL and int(u.hwdata.value) & 2:
                seen = True
                continue
            if not seen:
                continue
            busy = int(u.busy.value)
            acc = ((int(u.m_we.value), int(u.m_addr.value), int(u.m_wd.value), int(u.m_be.value))
                   if int(u.m_en.value) else None)
            rec.append((busy, int(dut.user_project.mem2_busy.value), int(u.st.value), acc, int(u.cmd_pend.value)))
            if not busy:
                return

    w = cocotb.start_soon(watch())
    await host.write(FZ + FZ_CTRL, [2])
    await w
    await FallingEdge(dut.clk)   # out of the ReadOnly phase the watch may have ended in
    return rec[:-1]


@cocotb.test(skip=GL)
async def test_fuzz_reset_cost(dut):
    """FZ_CTRL bit 1 clears the findings ring in column 2 (§7.2 #15). It costs 3 cycles from the
    write: one to start, once no op is in flight, then FL's two words written 0. The unit is busy
    throughout, so STATUS.mem2_busy refuses the host's column 2 access, and column 2's only
    accesses are those two writes. A src = FZ pop in a write cycle takes the port first (the
    refill's read), and the write follows a cycle later. An fz.next whose command comes in the
    first write cycle waits for both writes (cmd_pend), and its pick starts the cycle after."""
    cfg = FuzzConfig(seed=0x51D, length=32, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([0x12 + 0x11 * (k % 3), 0x40 + k % 3]) + bytes((37 * k + 11 * i + 5) & 0xFF for i in range(2, 32)),
                 1 + (7 * k) % 15, False) for k in range(NSLOTS)}
    unit = await campaign(dut, cfg, seeds, 4)
    assert unit.findings_count >= 2, unit.log
    host = Host(dut)
    assert any(await fz_read(host, FINDING, 8)), "no finding to clear"
    fl = K_BASE + NSLOTS // 4
    writes = [(1, fl, 0, 0xF), (1, fl + 1, 0, 0xF)]
    rec = await reset_window(dut, host)
    dut._log.info(f"the reset, per cycle (busy, mem2_busy, state, column 2 access): {rec}")
    assert len(rec) == 3 and all(b and m for b, m, *_ in rec), rec
    assert [r[3] for r in rec if r[3]] == writes, rec
    assert await fz_read(host, FINDING, 8) == [0] * 8 and await u16(host, FINDINGS_COUNT) == 0

    await host.write_words(COL2 + 4 * fl, [JUNK_FL, JUNK_FL])
    qf = int(dut.user_project.g_fz.u_fz.qf.value)
    rec = await reset_window(dut, host, force="pop")
    dut._log.info(f"the reset with a pop: {rec}")
    acc = [r[3] for r in rec if r[3]]
    assert len(rec) == 4 and all(b and m for b, m, *_ in rec), rec
    assert acc[0][0] == 0 and acc[0][1] < fl and acc[1:] == writes, rec   # the refill's read, then the writes
    assert int(dut.user_project.g_fz.u_fz.qf.value) == qf + 1, "the pop was not served"
    assert await fz_read(host, FINDING, 8) == [0] * 8

    await host.write_words(COL2 + 4 * fl, [JUNK_FL, JUNK_FL])
    rec = await reset_window(dut, host, force="next")
    dut._log.info(f"the reset with an fz.next, its first 6 cycles: {rec[:6]}")
    # the command comes with the first write; it waits (cmd_pend) 2 cycles, then the pick starts:
    # round 1's key read in S_IDLE, then S_PK
    assert [r[3] for r in rec[1:3]] == writes and [r[4] for r in rec[1:4]] == [0, 1, 1], rec[:6]
    assert rec[3][2] == 0 and rec[4][2] == S_PK, rec[:6]
    assert rec[3][3][0] == 0 and K_BASE <= rec[3][3][1] < fl, rec[:6]
    assert await fz_read(host, FINDING, 8) == [0] * 8



# ---------------------------------------------------------------- the ring (round 4 of the pick, bus-fuzzer §3.2)
# Each ring test first shows, on the model alone, that its rule done wrong (a plant) changes the
# run: a staged message, the LFSR, the finding count or the corpus. An RTL with that rule would then
# fail the test's draw-for-draw comparison.
def model_run(cfg, seeds, iters, img, unit_cls=None, at=None, act=None):
    """The model alone, as campaign() runs it: each iteration's staged message, LFSR and finding
    count, then the corpus. `act(unit)` runs after iteration `at`."""
    unit = (unit_cls or FuzzUnit)(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, bytes(data), energy, pinned)
    out = []
    for it in range(1, iters + 1):
        replay([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1)], 0)
        out.append((unit.staged(), unit.lfsr, unit.findings_count))
        if it == at:
            act(unit)
    return out, model_corpus(unit)


RING_EVICT_SEED = 215   # at 32 and 16 slots: the plants show from iteration 4


@cocotb.test(skip=GL)
async def test_fuzz_ring_evict_hang(dut):
    """The ring through saves (bus-fuzzer §3.2). Every slot is a pinned seed at energy 1 but the
    last, which is empty, so every save lands there: a new save, then a second that evicts it, so
    the ring names that slot twice; then a hang saved over it, which empties both entries. With
    every seed at energy 1, round 4 decides most picks, so on the model alone a ring that drops
    the duplicate, or keeps the hang's slot, sends a different message within the 8 iterations."""
    class SaveDedupes(FuzzUnit):   # plant: a new save empties the older entries naming its slot
        def end(self):
            ring = list(self.ring)
            new = super().end()
            if self.ring != ring:
                self.ring = self.ring[:1] + [None if e == self.ring[0] else e for e in self.ring[1:]]
            return new

    class HangKeepsRing(FuzzUnit):   # plant: a hang saved into a ring slot leaves the ring alone
        def abort(self):
            ring = list(self.ring)
            super().abort()
            self.ring = ring

    cfg = FuzzConfig(seed=RING_EVICT_SEED, length=3, bitmap_bits=BM_BITS)
    seeds = {k: (bytes([k, 0x10 + k, 0x20 + k]), 1, True) for k in range(NSLOTS - 1)}
    img = fz_device(3)
    want = model_run(cfg, seeds, 8, img)
    for plant in (SaveDedupes, HangKeepsRing):
        assert model_run(cfg, seeds, 8, img, plant) != want, f"the {plant.__name__} plant changes nothing"
    await campaign(dut, cfg, seeds, 8, check_every=1, img=img)


RING_META = (2, 2)    # LFSR seed, the iteration after which the host writes (at 32 and 16 slots)


@cocotb.test(skip=GL)
async def test_fuzz_ring_slot_meta(dut):
    """A SLOT_META key write empties the ring (bus-fuzzer §3.2). test_fuzz_campaign's setup; after
    a few iterations, with new saves in the ring, the host rewrites slot 0's seed (engine 0
    stopped) as it is, so only the ring changes. Slot 0 holds the host's seed, which the ring never
    names: a ring that ignores the write, or empties only the entries naming its slot, sends a
    different message later (shown on the model alone)."""
    class MetaKeepsRing(FuzzUnit):   # plant: a SLOT_META write leaves the ring alone
        def load(self, *a, **k):
            ring = list(self.ring)
            super().load(*a, **k)
            self.ring = ring

    def same_seed(unit):   # SLOT_META over slot 0 with what it holds
        unit.load(0, bytes(unit.data[0][:unit.length[0]]), unit.energy[0], unit.pinned[0])

    seed, at = RING_META
    cfg = FuzzConfig(seed=seed, length=3, mask=0xFFFFFFFE, bitmap_bits=BM_BITS)
    seeds = {0: (b"\x00\x00\x00", 15, False)}
    img = fz_device(3)
    iters = at + 8
    assert model_run(cfg, seeds, iters, img, MetaKeepsRing, at, same_seed) != model_run(cfg, seeds, iters, img, None, at, same_seed)

    async def rewrite(it, host, unit):
        if it == at:
            assert 0 not in unit.ring and any(e is not None for e in unit.ring), unit.ring
            await host.write(FZ + SLOT_SEL, [0])
            await host.write(FZ + SLOT_META, [unit.length[0], unit.energy[0] | unit.pinned[0] << 4])
            await wait_idle(host)
            same_seed(unit)

    await campaign(dut, cfg, seeds, iters, check_every=2, img=img, between=rewrite)


RING_CLEAR = (2, 4)   # LFSR seed, the iteration after which the host clears (at 32 and 16 slots)


@cocotb.test(skip=GL)
async def test_fuzz_ring_clear(dut):
    """FZ_CTRL.clear empties the ring (bus-fuzzer §3.2). test_fuzz_campaign's setup; after a few
    iterations, with new saves in the ring, the host writes FZ_CTRL.clear, then bit 1 (the
    findings and iteration count) and the config, and no seed, so no SLOT_META write empties the
    ring instead. The unit saves into slots 0, 1, ... again, which the old ring named: a ring the
    clear kept sends a different message (shown on the model alone)."""
    def fresh(unit):   # the model's FZ_CTRL.clear and bit 1, then the config: a new unit
        unit.__init__(unit.cfg)

    def fresh_keeps_ring(unit):   # plant: the clear leaves the ring alone
        ring = unit.ring
        fresh(unit)
        unit.ring = ring

    seed, at = RING_CLEAR
    cfg = FuzzConfig(seed=seed, length=3, mask=0xFFFFFFFE, bitmap_bits=BM_BITS)
    seeds = {0: (b"\x00\x00\x00", 15, False)}
    img = fz_device(3)
    iters = at + 8
    assert model_run(cfg, seeds, iters, img, None, at, fresh_keeps_ring) != model_run(cfg, seeds, iters, img, None, at, fresh)

    async def clear(it, host, unit):
        if it == at:
            assert any(e is not None for e in unit.ring), unit.ring
            await host.write(RUN, [0])
            await fz_setup(host, cfg, {})
            await host.write(FZ + FZ_CTRL, [2])
            await wait_idle(host)
            fresh(unit)

    await campaign(dut, cfg, seeds, iters, check_every=2, img=img, between=clear)
