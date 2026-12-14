"""The host read path and column 2's clients (architecture §3, §4; bus-fuzzer §7.2 #7, #19): the
defects the 12-04 review reported there, reproduced from the host's side (bytes read and
STATUS.host_err), so the tests survive a restructure of project.v."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.compiler import compile_desc
from emu.desc import Description
from emu.fuzz.unit import FuzzConfig
from emu.isa import BrCond, FzOp, Instr, Op, RawOp, Role, encode

from chip import (ACT, COL1, COL2, E_ROLE, ENG0, ERR_CLR, RUN, STATUS_HOST_ERR, Host, reset, set_reg,
                  wait_halted)
from test_fuzz import (FINDING, FINDINGS_COUNT, FZ, K_BASE, LFSR_SEED, LP_BASE, SLOT_META, SLOT_SEL, fz_read,
                       fz_setup, wait_idle)

GL = os.environ.get("GATES") == "yes"
STATUS, MEM2_MODE, CAP_CTRL, CAP_COUNT = 0x0003, 0x000A, 0x0010, 0x0012
FL_BASE = K_BASE + 8                 # the findings ring's two words (fuzz.v, 32 slots)
PRIME = 0x130                        # unused column 2 words (fuzz.v's regions)
SENTINEL = 0xEEEEEEEE


def br_self(at):
    return Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=at)


async def host_err(host):
    return bool((await host.read(STATUS, 1))[0] & STATUS_HOST_ERR)


async def wait_act(dut):
    while not int(dut.uo_out.value) & ACT:
        await RisingEdge(dut.clk)


# ---------------------------------------------------------------- (a) a high byte read alone
@cocotb.test()
async def test_high_byte_alone(dut):
    """Reading the low byte of a multi-byte register snapshots it (architecture §4). A frame that
    starts at a high byte has no low byte before it: RXDATA reads 0 then (12-02); every other
    multi-byte register reads the shared snapshot, whichever register took it. Here REG_DATA's
    0xBEEF, read in an earlier frame, comes back as CAP_COUNT's and engine 1's PC's high byte,
    both 0."""
    await reset(dut)
    host = Host(dut)
    await set_reg(host, 0, 0xBEEF)
    got = {}
    for name, addr in (("CAP_COUNT hi", CAP_COUNT + 1), ("engine 1 PC hi", ENG0 + 0x100 + 0x05)):
        assert await host.read(ENG0 + 0x14, 2, pair=True) == [0xEF, 0xBE]   # pair: the read-ahead stays on REG_DATA
        got[name] = (await host.read(addr, 1))[0]
    assert got == {"CAP_COUNT hi": 0, "engine 1 PC hi": 0}, f"lone high bytes: {got}"


# ---------------------------------------------------------------- (c) column 1 refusal on read-ahead
@cocotb.test()
async def test_col1_readahead_no_err(dut):
    """Read-ahead never has side effects (architecture §4). With an engine running, a read of the
    unmapped bytes just below column 1 fetches 0x1000 ahead, and a column 1 read cut right after
    its address fetches 0x1000 for a byte the host never clocks out: neither sends a column 1
    byte, so neither may set host_err. A read the host does receive still does."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL1, [encode(br_self(0))])
    await host.write(RUN, [1])
    got = {}
    for name, frame in (("0x0FFD 1 byte (control: no column 1 fetch)", lambda: host.read(0x0FFD, 1)),
                        ("0x0FFE 1 byte", lambda: host.read(0x0FFE, 1)),
                        ("0x1000 cut after the address", lambda: host.frame([0x80, 0x10, 0x00])),
                        ("0x1000 1 byte (sent: refused)", lambda: host.read(COL1, 1))):
        await host.write(ERR_CLR, [1])
        await frame()
        got[name] = await host_err(host)
    want = {k: k.endswith("(sent: refused)") for k in got}
    assert got == want, f"host_err by frame: {got}"


# ---------------------------------------------------------------- (e) FINDING in capture mode
async def mode1_setup(dut, word):
    """Column 2: FL[0] = word, PRIME = SENTINEL; then MEM2_MODE 1 and a raw read of PRIME, so the
    host path's last column 2 word is SENTINEL."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL2 + 4 * FL_BASE, [word])
    await host.write_words(COL2 + 4 * PRIME, [SENTINEL, SENTINEL])
    await host.write(MEM2_MODE, [1])
    assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL]
    return host


@cocotb.test()
async def test_finding_mode1_busy(dut):
    """While capture runs (MEM2_MODE 1, CAP_CTRL.enable) column 2 is busy and a raw read returns 0
    (architecture §3). A FINDING read goes to the same column 2 word with no mode or busy check:
    it returns what the column holds there (in capture mode, record 280 once written)."""
    word = 0x01234567
    host = await mode1_setup(dut, word)
    await host.write(CAP_CTRL, [1])
    raw = await host.read_words(COL2 + 4 * FL_BASE, 1)
    finding = int.from_bytes(bytes(await fz_read(host, FINDING, 4)), "little")
    assert raw == [0], raw
    assert finding == 0, f"FINDING[0] in capture mode, column 2 busy: {finding:#010x}"


@cocotb.test()
async def test_finding_mode1_collision(dut):
    """FINDING[0]'s low byte read while engine 0's MARKs are captured, swept over 8 start cycles: a
    read in the cycle the capture writer writes column 2 loses the port, and returns the host
    path's previous column 2 word (SENTINEL's byte) with no host_err (#19 refuses only a read
    lost to the fuzz unit)."""
    word = 0x01234567
    prog = [Instr(Op.MARK, operand=1), br_self(0)]
    seen = []
    for x in range(8):
        host = await mode1_setup(dut, word)
        await host.write_words(COL1, [encode(i) for i in prog])
        await host.write(RUN, [1])
        await host.write(CAP_CTRL, [1])
        await ClockCycles(dut.clk, x)
        got = (await fz_read(host, FINDING, 1))[0]
        await host.write(RUN, [0])
        seen.append((x, got, await host_err(host)))
    stale = [s for s in seen if s[1] == SENTINEL & 0xFF and not s[2]]
    dut._log.info(f"(start, FINDING[0] byte 0, host_err): {seen}")
    assert not stale, f"silent stale reads (start, byte, host_err): {stale}"


# ---------------------------------------------------------------- (b) the fuzz registers' bytes
FZ_PROG = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=440), Instr(Op.FZ, rd=0, sub=int(FzOp.NEXT)),
           Instr(Op.FZ, rd=1, sub=int(FzOp.END)), Instr(Op.HALT)]
FZ_CFG = FuzzConfig(seed=0x0DD5, length=8, bitmap_bits=1024)
SEED0 = {0: (bytes(range(3, 11)), 15, False)}


async def fz_start(dut, img=None, words=None, force_count=None, seeds=SEED0):
    """Reset, FZ_CTRL.clear and the seeds, then load the program (an image, or raw words) on
    engine 0 as P0. Returns the host."""
    await reset(dut)
    host = Host(dut)
    await fz_setup(host, FZ_CFG, seeds)
    if img is not None:
        for addr, data in img.host_writes():
            await host.write(addr, data)
    else:
        await host.write_words(COL1, [encode(i) for i in words])
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    if force_count is not None:
        dut.user_project.g_fz.u_fz.fcount.value = force_count   # forced state: RTL only
    return host


async def fz_probe(dut, x, off, n, force_count=None, sample=None, prime=False):
    """fz_start with FZ_PROG; RUN and read n bytes at FZ + off in a frame started x cycles after
    ACT first reads 1. `sample()`, if given, runs every cycle until the halt. `prime` first reads
    SENTINEL raw from column 2, so the host path's last column 2 word is SENTINEL. Returns the
    bytes, host_err after the frame (the unit idle again), and the host."""
    host = await fz_start(dut, words=FZ_PROG, force_count=force_count)
    if prime:
        await host.write_words(COL2 + 4 * PRIME, [SENTINEL, SENTINEL])   # the read-ahead's word too
        assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL]
    done = [False]

    async def sampler():
        while not done[0]:
            await RisingEdge(dut.clk)
            sample()
    if sample:
        cocotb.start_soon(sampler())
    await host.write(RUN, [1])
    await wait_act(dut)
    await ClockCycles(dut.clk, x)
    got = await fz_read(host, off, n)
    await wait_halted(host)
    await wait_idle(host)
    done[0] = True
    return got, await host_err(host), host


def le(b):
    return int.from_bytes(bytes(b), "little")


@cocotb.test(skip=GL)
async def test_fz_lfsr_seed_torn(dut):
    """LFSR_SEED (2 bytes) read across fz.next's draws, swept over start cycles. Reading the low
    byte of a multi-byte register snapshots it (architecture §4; decisions 11-05: no torn
    reads), so the value read must be the LFSR's top half at some one cycle."""
    torn = []
    lf = dut.user_project.g_fz.u_fz.lfsr
    for x in range(150, 300, 10):
        tops = set()
        got, _, _ = await fz_probe(dut, x, LFSR_SEED, 2, sample=lambda: tops.add(int(lf.value) >> 16))
        if le(got) not in tops:
            torn.append((x, hex(le(got))))
    dut._log.info(f"torn LFSR_SEED reads (start, value): {torn}")
    assert not torn, f"LFSR_SEED read torn across draws (start, value): {torn}"


@cocotb.test(skip=GL)
async def test_fz_findings_count_torn(dut):
    """FINDINGS_COUNT (2 bytes) read across fz.end's first finding, with the count forced to
    0x00FF before the RUN (forced state: 255 findings take too long to simulate). The value read
    must be 0x00FF or 0x0100."""
    seen = []
    for x in range(200, 360, 16):
        got, _, _ = await fz_probe(dut, x, FINDINGS_COUNT, 2, force_count=0xFF)
        seen.append((x, hex(le(got))))
    torn = [s for s in seen if s[1] not in ("0xff", "0x100")]
    dut._log.info(f"FINDINGS_COUNT reads (start, value): {seen}")
    assert not torn, f"FINDINGS_COUNT torn (start, value): {torn}"


@cocotb.test(skip=GL)
async def test_fz_finding_torn(dut):
    """FINDING[0] (4 bytes, one column 2 word) read across fz.end's first finding, swept over
    start cycles. A read that set no host_err must return the entry before it (0, after the
    clear) or after it, whole."""
    seen = []
    after = None
    for x in range(100, 330, 16):
        got, err, host = await fz_probe(dut, x, FINDING, 4)
        after = le(await fz_read(host, FINDING, 4))
        seen.append((x, hex(le(got)), err))
    torn = [s for s in seen if not s[2] and int(s[1], 16) not in (0, after)]
    dut._log.info(f"FINDING[0] reads (start, value, host_err), entry after {after:#x}: {seen}")
    assert not torn, f"FINDING[0] torn with no host_err (start, value, host_err): {torn}"


@cocotb.test(skip=GL)
async def test_fz_finding_lost_reads_0(dut):
    """Rule 8 (architecture §4): a FINDING read that loses column 2 to the fuzz unit returns 0 and
    sets host_err, never the host path's previous column 2 word. The port is primed with SENTINEL,
    then FINDING[0] is read across fz.end, swept over the start cycles where it loses the port."""
    seen = []
    for x in range(236, 254, 2):
        got, err, _ = await fz_probe(dut, x, FINDING, 4, prime=True)
        seen.append((x, bytes(got).hex(), err))
    dut._log.info(f"FINDING[0] reads (start, bytes, host_err): {seen}")
    stale = [s for s in seen if "ee" in (s[1][i:i + 2] for i in range(0, 8, 2))]
    nonzero = [s for s in seen if s[2] and s[1] != "00000000"]
    assert any(s[2] for s in seen), f"no read lost the port: the sweep misses the window {seen}"
    assert not stale, f"a FINDING read returned SENTINEL's stale byte (start, bytes, host_err): {stale}"
    assert not nonzero, f"a lost FINDING read must return 0 (start, bytes, host_err): {nonzero}"


# ---------------------------------------------------------------- an RTL instrument: (f)'s window
TAIL_DELAY = 400


def fz_tail(kind, delay=TAIL_DELAY):
    """Programs that stop engine 0 right after the unit takes column 2: `xfer` a src = FZ 1-bit
    XFER then HALT; `hang` a COND that times out with ABORT, abort_pc HALT. A RAW DELAY first
    leaves the host time for a frame's address before the window."""
    d = Description(f"fz_{kind}", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="dev", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    lat = d.profile("LAT", nom=4, min=0, max=8)
    d.abort_to("out")
    with d.only("ctl"):
        if delay:
            d.raw_delay(delay)
        d.fz_next("r0")
    if kind == "xfer":
        d.xfer(1, tx, owner="ctl", prof=b, src="fz", dst="r2")
    else:
        d.cond("fall", rx, owner="dev", prof=lat, abort=True)
    d.halt()
    d.label("out")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_instrument_col2_window(dut):
    """Logs, per program, the cycles (from ACT) where the fuzz unit takes column 2 and mem2_busy
    is low 3 cycles later: a host column 2 read issued the cycle before loses the port and is
    then sampled as not busy."""
    top = dut.user_project
    for kind in ("xfer", "hang"):
        host = await fz_start(dut, img=fz_tail(kind))
        trace = []
        done = [False]

        async def sampler():
            while not done[0]:
                await RisingEdge(dut.clk)
                trace.append((int(top.fz_en.value), int(top.mem2_busy.value), int(top.e0_running.value),
                              int(dut.uo_out.value) >> 7 & 1))
        cocotb.start_soon(sampler())
        await host.write(RUN, [1])
        await wait_halted(host)
        await wait_idle(host)
        done[0] = True
        k_act = next(i for i, t in enumerate(trace) if t[3])
        win = [i - k_act for i in range(len(trace) - 3) if trace[i][0] and not trace[i + 3][1]]
        last_en = max(i for i, t in enumerate(trace) if t[0]) - k_act
        stop = next(i for i in range(k_act, len(trace)) if not trace[i][2]) - k_act
        dut._log.info(f"{kind}: windows {win}; last unit access {last_en}; engine 0 stops {stop}")


# ---------------------------------------------------------------- (f) a column 2 read lost, then sampled idle
@cocotb.test(skip=GL)
async def test_col2_read_lost_then_idle(dut):
    """A raw column 2 read while engine 0 fuzzes returns 0 (column 2 is busy, architecture §3) or,
    once idle, the word. fz_tail("xfer") ends with a src = FZ XFER whose refill takes column 2 two
    cycles before engine 0 stops. A read issued the cycle before that refill loses the port and is
    sampled 4 cycles later, when column 2 is no longer busy. On the base it returned the host path's
    previous column 2 word (SENTINEL's byte) with no host_err. Rule 5 (decisions 12-11): a refused
    read returns 0 and sets host_err; a read that gets the word sets none. Swept over 6 start cycles."""
    img = fz_tail("xfer")
    word = 0x5A5A5A5A
    seen = []
    for x in range(246, 252):   # the window is one cycle (249 here); a 24-cycle sweep found no other
        host = await fz_start(dut, img=img)
        await host.write_words(COL2 + 4 * PRIME, [SENTINEL, SENTINEL, word])
        assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL]
        await host.write(RUN, [1])
        await wait_act(dut)
        await ClockCycles(dut.clk, x)
        got = (await host.read(COL2 + 4 * (PRIME + 2), 1))[0]
        await wait_halted(host)
        seen.append((x, got, await host_err(host)))
    stale = [s for s in seen if s[1] not in (0, word & 0xFF)]
    unflagged = [s for s in seen if (s[1] == 0) != bool(s[2])]
    dut._log.info(f"(start, byte, host_err): {seen}")
    assert not stale, f"stale column 2 reads (start, byte, host_err): {stale}"
    assert any(s[1] == 0 for s in seen), f"no read was refused: the sweep misses the window {seen}"
    assert not unflagged, f"a refused read must set host_err, a served one none: {unflagged}"


# ---------------------------------------------------------------- (h) SLOT_META against a refill
def fz_stream(n):
    """fz.next, then n 1-bit src = FZ XFERs back to back: a refill every 2 cycles."""
    d = Description("fz_stream", parties=("ctl", "dev"))
    tx = d.line("tx", owner="ctl", idle=1)
    b = d.profile("B", nom=2, min=1, max=3)
    with d.only("ctl"):
        d.raw_delay(TAIL_DELAY)
        d.fz_next("r0")
    for _ in range(n):
        d.xfer(1, tx, owner="ctl", prof=b, src="fz", dst="r2")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
async def test_slot_meta_vs_refill(dut):
    """SLOT_META's length byte written while engine 0 streams src = FZ bytes, swept over 8 start
    cycles (both refill parities). architecture §4 drops a SLOT_META write only while the unit
    is busy (FZ_STATUS.busy) or in MEM2_MODE 1, silently; a raw column 2 write here sets
    host_err. A write in the cycle of a refill is dropped with neither. RTL: the sampled
    (pf_req, FZ_STATUS.busy, mem2_busy) at the write's cycle."""
    global FZ_CFG
    img = fz_stream(24)
    slot, length = 5, 0x17
    top = dut.user_project
    fz = top.g_fz.u_fz
    seen = []
    saved, FZ_CFG = FZ_CFG, FuzzConfig(seed=0x0DD5, length=32, bitmap_bits=1024)
    try:
        for x in range(214, 218):
            host = await fz_start(dut, img=img)
            await host.write(FZ + SLOT_SEL, [slot])
            at = []

            async def watch():
                while not at:
                    await RisingEdge(dut.clk)
                    if int(top.hwr.value) and int(top.haddr.value) == FZ + SLOT_META:
                        at.append((int(fz.pf_req.value), int(fz.busy.value), int(top.mem2_busy.value)))
            cocotb.start_soon(watch())
            await host.write(RUN, [1])
            await wait_act(dut)
            await ClockCycles(dut.clk, x)
            await host.write(FZ + SLOT_META, [length])
            await wait_halted(host)
            await wait_idle(host)
            lp = await host.read_words(COL2 + 4 * (LP_BASE + slot // 2), 1)
            got = lp[0] >> (16 * (slot & 1)) & 0x3F
            seen.append((x, got == length, await host_err(host), at[0] if at else None))
    finally:
        FZ_CFG = saved
    dut._log.info(f"(start, landed, host_err, (pf_req, FZ busy, mem2_busy) at the write): {seen}")
    silent = [s for s in seen if not s[1] and not s[2]]
    assert not silent, f"SLOT_META dropped silently (start, landed, host_err, at): {silent}"


# ---------------------------------------------------------------- (g) column 2 busy because of the fuzz unit
@cocotb.test()
async def test_col2_busy_while_fuzzing(dut):
    """With the unit on (after FZ_CTRL.clear, MEM2_MODE 0) and engine 0 running, column 2 is busy
    though the unit's sequencer is idle (bus-fuzzer §7.2 #13): STATUS.mem2_busy is set, a raw
    write and a MEM2_MODE change set host_err and change nothing, a raw read returns 0 and sets
    host_err (rule 5). Stopped, the column is the host's again."""
    host = await fz_start(dut, words=[br_self(0)])
    await host.write_words(COL2 + 4 * PRIME, [SENTINEL])
    await host.write(RUN, [1])
    assert (await host.read(STATUS, 1))[0] & 0x08, "mem2_busy while engine 0 fuzzes"
    assert not (await fz_read(host, 0x01))[0] & 1, "FZ_STATUS.busy"
    await host.write_words(COL2 + 4 * PRIME, [0x12345678])
    assert await host_err(host), "a column 2 write while busy"
    await host.write(ERR_CLR, [1])
    await host.write(MEM2_MODE, [1])
    assert await host_err(host) and (await host.read(MEM2_MODE, 1))[0] == 0, "MEM2_MODE changed while busy"
    await host.write(ERR_CLR, [1])
    assert await host.read_words(COL2 + 4 * PRIME, 1) == [0], "a column 2 read while busy"
    assert await host_err(host), "a column 2 read while busy must set host_err"
    await host.write(ERR_CLR, [1])
    await host.write(RUN, [0])
    assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL], "the refused write landed"
    assert not await host_err(host), "a served column 2 read sets no host_err"
