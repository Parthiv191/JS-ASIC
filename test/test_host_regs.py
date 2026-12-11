"""Host-visible rules of the register map and of reset (architecture §2, §4, §5; isa §3) that no
other RTL test checks. Every check reads the host port or the pins, never the RTL's internals."""

import os
import random
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge, Timer
from cocotb.utils import get_sim_time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import (F_IRQ, NUM_ENGINES, NUM_LANES, NUM_PROFILES, PROG_DEPTH, U, AluOp, BrCond, Instr, Op, RawOp,
                     Role, decode, encode, li, reserved, role_if_operand)

from chip import (COL1, E_FIFO_COUNTS, E_FV_KIND, E_FV_PC, E_HALTED, E_NOW, E_PC, E_REG_DATA, E_REG_SEL, E_ROLE,
                  E_RUNNING, E_STATUS, E_TXDATA, E_VIOL, ENG0, ERR_CLR, FIFOS_EMPTY, ID, LINE, OVERRIDE, PIN_CTRL,
                  RUN, SOFT_RESET, STATUS_BOOT_DONE, STATUS_HOST_ERR, UO_RESET, VERSION, Host, eng_read, get_reg,
                  line_byte, reset, set_reg, wait_halted)

GL = os.environ.get("GATES") == "yes"
STATUS, SIZES = 0x0003, 0x001A
K_ILLEGAL = 10   # isa §7
IRQ_PIN, ERR_PIN, ACT_PIN = 1 << 1, 1 << 2, 1 << 7
NOP, HALT = Instr(Op.NOP), Instr(Op.HALT)
UNUSED = [line_byte(i, od=True, owner=2, idle=1) for i in range(8)]


def words(prog):
    return [i if isinstance(i, int) else encode(i) for i in prog]


def eng_base(eng):
    return ENG0 + 0x100 * eng


async def host_err(host):
    return bool((await host.read(STATUS, 1))[0] & STATUS_HOST_ERR)


async def load_run(host, prog, run, roles=(0, 0), lines=None):
    """Stop both engines, load `prog` at word 0, set the roles (and LINE), then write RUN = run."""
    await host.write(RUN, [0])
    await host.write_words(COL1, words(prog))
    for e, r in enumerate(roles):
        await host.write(eng_base(e) + E_ROLE, [r])
    if lines is not None:
        await host.write(LINE, list(lines))
    await host.write(RUN, [run])


# ---------------------------------------------------------------- isa §3: reserved opcodes

def opcode_sweep():
    """(why, word) for each opcode 0-31 with its other bits 0, then with seeded random bits
    (isa §3: unused bits are ignored), kept where the model's oracle calls the word ILLEGAL:
    decode() refuses a free opcode (20-31) and reserved() names the rest. CRC and PROF 7 are
    defined ops the model calls legal, so the sweep leaves them out."""
    rng = random.Random(7)
    out = []
    for op in range(32):
        for low in (0, rng.getrandbits(27)):
            w = op << 27 | low
            try:
                why = reserved(decode(w))
            except ValueError as e:
                why = str(e)
            if why:
                out.append((why, w))
    return out


# legal neighbours of reserved codes: each runs and the engine goes on to the HALT
CONTROLS = {
    "ALU sub 9 (LT)": Instr(Op.ALU, rd=2, ra=1, sub=int(AluOp.LT), operand=5),
    "BR sub 4 (ROLE)": Instr(Op.BR, ra=1 << int(Role.P0), sub=int(BrCond.ROLE)),   # target patched per pc
    "RAW sub 5 (EVT)": Instr(Op.RAW, rd=3, sub=int(RawOp.EVT)),
}


@cocotb.test(skip=GL)
@cocotb.parametrize(eng=[0, 1])
async def test_reserved_opcodes_illegal(dut, eng):
    """isa §3 "Every reserved code is ILLEGAL", with emu.isa as the oracle, on each engine run
    alone: the engine halts in the word's start cycle (now = 2 + pc·U, isa §4.0), PC stays on it,
    VIOL is the ILLEGAL bit alone and FIRST_VIOL holds its pc and kind. The word moves between pc
    1, 2 and 3 and VIOL is cleared between runs, so a FIRST_VIOL that never re-arms fails. A few
    legal neighbours must run on to the HALT instead."""
    cases = opcode_sweep()
    assert set(range(16, 32)) <= {w >> 27 for _, w in cases}, "the oracle lost a reserved or free opcode"
    for name, ins in CONTROLS.items():
        assert not reserved(ins), f"control {name} is reserved"
    await reset(dut)
    host = Host(dut)
    bad = []
    for i, (why, w) in enumerate(cases):
        pc = 1 + i % 3
        await load_run(host, [NOP] * pc + [w, li(1, 1), HALT], 1 << eng)
        try:
            await wait_halted(host, eng)
        except AssertionError:
            bad.append(f"{w:#010x} ({why}) at pc {pc}: never halted")
            await host.write(SOFT_RESET, [1 << eng])
            continue
        got = {"STATUS": await eng_read(host, E_STATUS, 1, eng) & (E_RUNNING | E_HALTED),
               "VIOL": await eng_read(host, E_VIOL, 2, eng),
               "FIRST_VIOL": (await eng_read(host, E_FV_PC, 2, eng), await eng_read(host, E_FV_KIND, 1, eng)),
               "PC": await eng_read(host, E_PC, 2, eng), "NOW": await eng_read(host, E_NOW, 3, eng)}
        want = {"STATUS": E_HALTED, "VIOL": 1 << K_ILLEGAL, "FIRST_VIOL": (pc, K_ILLEGAL), "PC": pc,
                "NOW": 2 + pc * U}
        if got != want:
            bad.append(f"{w:#010x} ({why}) at pc {pc}: {got}, want {want}")
        await host.write(eng_base(eng) + E_VIOL, [0xFF, 0xFF])
    for i, (name, ins) in enumerate(CONTROLS.items()):
        pc = 1 + i % 3
        if ins.op == Op.BR:
            ins = Instr(Op.BR, ra=ins.ra, sub=ins.sub, operand=pc + 1)
        await load_run(host, [NOP] * pc + [ins, li(1, 1), HALT], 1 << eng)
        await wait_halted(host, eng)
        got = (await eng_read(host, E_VIOL, 2, eng), await eng_read(host, E_PC, 2, eng),
               await eng_read(host, E_NOW, 3, eng))
        if got != (0, pc + 2, 2 + (pc + 2) * U):
            bad.append(f"control {name} at pc {pc}: VIOL, PC, NOW {got}, want {(0, pc + 2, 2 + (pc + 2) * U)}")
    assert not bad, f"{len(bad)} of {len(cases) + len(CONTROLS)} words:\n" + "\n".join(bad)


# ---------------------------------------------------------------- architecture §4: one snapshot

@cocotb.test(skip=GL)
async def test_now_read_is_one_snapshot(dut):
    """architecture §4: "Reading the low byte of a multi-byte register snapshots it", so a 3-byte
    NOW read is the engine's time at one instant even when a carry lands during the frame. While
    an engine runs its NOW grows by 1 per clk, so NOW read minus the clk the frame starts on is one
    constant for every read; a byte read live after a carry moves it by 256 (byte 1) or 65536
    (byte 2). Reads start at every 4th clk mod 256 on both engines, so some snapshots fall within
    one byte time (64 clk) of a carry into byte 1; one more lands 96 clk before a carry into byte 2,
    between the fetches of bytes 1 and 2."""
    await reset(dut)
    host = Host(dut)
    await load_run(host, [Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=0)], 3)

    def clk():
        return int(get_sim_time("ns")) // 20

    async def read_at(eng, t):
        await ClockCycles(dut.clk, t - clk())
        start = clk()
        return start, await eng_read(host, E_NOW, 3, eng)

    reads = {0: [], 1: []}
    for i in range(64):
        for eng in (0, 1):
            t = clk() + 1
            reads[eng].append(await read_at(eng, t + (4 * i - t) % 256))
    d0 = {now - t for t, now in reads[0]}
    if len(d0) == 1:
        (d,) = d0
        last = reads[0][-1][1]
        snap = (((last >> 16) + 1) << 16) - 96   # NOW at the low byte's fetch: 96 clk before the carry
        while snap - d <= clk():
            snap += 1 << 16
        reads[0].append(await read_at(0, snap - d))
    bad = [f"engine {e}: NOW read minus frame start {sorted({now - t for t, now in reads[e]})}" for e in (0, 1)
           if len({now - t for t, now in reads[e]}) != 1]
    assert not bad, "a torn NOW read: " + "; ".join(bad) + f"\nreads (frame start clk, NOW) {reads}"
    for e in (0, 1):
        near = [now for _, now in reads[e] if now & 0xFF >= 0xC0]
        assert len(near) >= 8, f"engine {e}: only {len(near)} reads near a carry into byte 1: the sweep misses it"
    assert 0xFF80 <= reads[0][-1][1] & 0xFFFF, f"NOW {reads[0][-1][1]:#x}: the read misses the carry into byte 2"


# ---------------------------------------------------------------- architecture §4: REG_DATA

@cocotb.test()
@cocotb.parametrize(eng=[0, 1])
async def test_reg_data_commits_on_high_byte(dut, eng):
    """architecture §4: REG_DATA "a write commits on the high byte". On a stopped engine a frame
    with both bytes commits them; a frame with the low byte alone leaves the register as it was
    and is no illegal access (no host_err)."""
    await reset(dut)
    host = Host(dut)
    for i, (v, lo) in enumerate(((0x1234, 0xAB), (0xFEDC, 0x00), (0x00FF, 0x5A), (0x8001, 0xFF))):
        await set_reg(host, i, v, eng)
        assert await get_reg(host, i, eng) == v, f"r{i}: a two-byte write of {v:#06x} didn't commit"
        await host.write(eng_base(eng) + E_REG_SEL, [i])
        await host.write(eng_base(eng) + E_REG_DATA, [lo])
        got = await get_reg(host, i, eng)
        assert got == v, f"r{i}: {v:#06x}, then a low byte {lo:#04x} alone: reads {got:#06x}"
    assert not await host_err(host), "a REG_DATA low byte on a stopped engine set host_err"


# ---------------------------------------------------------------- architecture §4: read-only registers

# the registers the map defines only by what they report: constants, status bits and pin reads
RO_GLOBAL = {0x00: "ID", 0x01: "VERSION", 0x03: "STATUS", 0x0C: "PINS", 0x0D: "PIN_OE",
             0x1A: "sizes", 0x1B: "sizes", 0x1C: "sizes", 0x1D: "sizes"}
RO_ENGINE = {0x02: "STATUS", 0x03: "FIFO counts"}


async def readable(host):
    """Every global register and both engine pages up to NOW (RXDATA, whose read pops, excluded)."""
    return [await host.read(0x0000, 0x1E)] + [await host.read(eng_base(e), 0x1D) for e in (0, 1)]


@cocotb.test()
async def test_read_only_writes_ignored(dut):
    """architecture §4: writes to read-only registers "are ignored and don't set host_err". With
    both engines halted (one by ILLEGAL), TX words queued, SCRATCH set and GPIO override driving
    pins, writing 0x00 then 0xFF to each read-only register, one byte per frame, changes no
    readable register and leaves host_err 0. A TXDATA write to a full TX FIFO afterwards must set
    host_err, so the check can see it."""
    await reset(dut)
    host = Host(dut)
    dut.uio_in.value = 0x5A
    p1 = role_if_operand(1 << int(Role.P1), 1)
    await load_run(host, [Instr(Op.ROLE_IF, operand=p1), 31 << 27, li(2, 0x2222), HALT], 3, roles=(0, 1))
    await wait_halted(host, 0)
    await wait_halted(host, 1)
    await host.write(0x0002, [0xA5])
    await host.write(PIN_CTRL, [OVERRIDE, 0, 0, 0x3C, 0x0F])
    for e, n in ((0, 2), (1, 1)):
        for k in range(n):
            await host.write(eng_base(e) + E_TXDATA, [k, 0x40 + e])
    before = await readable(host)
    if before[0][STATUS] & STATUS_HOST_ERR:
        raise RuntimeError("the setup set host_err")
    for off in RO_GLOBAL:
        for v in (0x00, 0xFF):
            await host.write(off, [v])
    for e in (0, 1):
        for off in RO_ENGINE:
            for v in (0x00, 0xFF):
                await host.write(eng_base(e) + off, [v])
    after = await readable(host)
    names = ["global"] + [f"engine {e}" for e in (0, 1)]
    diff = [f"{names[p]} +{i:#04x}: {b:#04x} -> {a:#04x}" for p in range(3)
            for i, (b, a) in enumerate(zip(before[p], after[p])) if a != b]
    assert not diff, "writes to read-only registers changed: " + ", ".join(diff)
    assert not await host_err(host), "a write to a read-only register set host_err"
    for k in range(4):   # engine 1's TX: 1 word queued, 3 more fill it, the 5th is dropped
        await host.write(eng_base(1) + E_TXDATA, [k, 0x50])
    if not await host_err(host):
        raise RuntimeError("a TXDATA write to a full TX FIFO set no host_err: the check can't see host_err")


# ---------------------------------------------------------------- architecture §4: SIZES

@cocotb.test()
async def test_sizes(dut):
    """architecture §4: 0x1A sizes = program / 64, profiles, lanes, engines, one byte each; isa §1
    gives the built sizes."""
    await reset(dut)
    host = Host(dut)
    want = [PROG_DEPTH // 64, NUM_PROFILES, NUM_LANES, NUM_ENGINES]
    assert await host.read(SIZES, 4) == want


# ---------------------------------------------------------------- architecture §5: SOFT_RESET

@cocotb.test()
@cocotb.parametrize(e=[0, 1])
async def test_soft_reset_leaves_other_engine(dut, e):
    """architecture §5: SOFT_RESET "resets only that engine's state and FIFOs" (§4: and clears its
    RUN bit). Both engines run one counted loop, each driving its own push-pull pin; SOFT_RESET of
    engine e lands mid-loop at 4 alignments. Engine e stops at once: its pin is released, its RUN
    bit reads 0 and its register page reads as after a chip reset. The other engine runs on
    undisturbed: it halts at the NOW isa §4.0 gives, with its registers, TX word, pin and RUN bit."""
    o = 1 - e
    n = 500
    prog = [li(0, n), Instr(Op.ALU, rd=0, ra=0, sub=int(AluOp.SUB), operand=1),
            Instr(Op.BR, ra=0, sub=int(BrCond.NZ), operand=1), HALT]
    halt_now = 2 + (1 + 2 * n) * U
    lines = list(UNUSED)
    lines[0] = line_byte(0, od=False, owner=0, idle=1)   # pin 0: P0's (engine 0)
    lines[1] = line_byte(1, od=False, owner=1, idle=1)   # pin 1: P1's (engine 1)
    for pre in range(4):
        await reset(dut)
        host = Host(dut)
        fresh = await host.read(eng_base(e), 0x1D)
        await host.write(LINE, lines)
        await host.write_words(COL1, words(prog))
        for x in (0, 1):
            await host.write(eng_base(x) + E_ROLE, [x])
            await set_reg(host, 5, 0x5A00 | x, x)
            await host.write(eng_base(x) + E_TXDATA, [0x11, 0x20 | x])
        await host.write(RUN, [3])
        await ClockCycles(dut.clk, 50 + pre)
        if not await eng_read(host, E_STATUS, 1, o) & E_RUNNING:
            raise RuntimeError(f"alignment {pre}: engine {o} wasn't running before the SOFT_RESET: no case")
        await host.write(SOFT_RESET, [1 << e])
        st = await eng_read(host, E_STATUS, 1, o)
        oe = int(dut.uio_oe.value)
        assert st & E_RUNNING, f"alignment {pre}: engine {o} stopped at engine {e}'s SOFT_RESET (STATUS {st:#x})"
        assert oe & 3 == 1 << o, f"alignment {pre}: uio_oe {oe:#04x} after SOFT_RESET of engine {e}"
        assert await host.read(RUN, 1) == [1 << o], f"alignment {pre}: RUN"
        page = await host.read(eng_base(e), 0x1D)
        assert page == fresh, f"alignment {pre}: engine {e}'s page {page}, after a chip reset {fresh}"
        assert await get_reg(host, 5, e) == 0, f"alignment {pre}: engine {e} kept r5"
        await wait_halted(host, o)
        got = {"NOW": await eng_read(host, E_NOW, 3, o), "PC": await eng_read(host, E_PC, 2, o),
               "r0": await get_reg(host, 0, o), "r5": await get_reg(host, 5, o),
               "FIFO counts": await eng_read(host, E_FIFO_COUNTS, 1, o),
               "RUN": (await host.read(RUN, 1))[0], "uio_oe": int(dut.uio_oe.value) & 3}
        want = {"NOW": halt_now, "PC": 3, "r0": 0, "r5": 0x5A00 | o, "FIFO counts": 1, "RUN": 1 << o,
                "uio_oe": 1 << o}
        assert got == want, f"alignment {pre}: engine {o} {got}, want {want}"


# ---------------------------------------------------------------- architecture §2: reset mid-run

@cocotb.test()
async def test_reset_mid_run(dut):
    """architecture §2: reset asserts asynchronously and every flop is reset. rst_n falls between
    clk edges while engine 0 runs (ACT), drives a push-pull and an open-drain pin and has raised
    IRQ, and engine 1 has halted on ILLEGAL (ERR): before the next edge every uio is an input and
    uo_out is at its reset levels. After release the chip reads as after power-on reset and runs a
    program from scratch. Both halves of the clk cycle."""
    p1 = role_if_operand(1 << int(Role.P1), 1)
    prog = [Instr(Op.ROLE_IF, operand=p1), 20 << 27,           # engine 1 (P1): ILLEGAL
            Instr(Op.MARK, operand=0x55, flags=F_IRQ),         # engine 0 (P0): IRQ
            Instr(Op.RAW, ra=1, sub=int(RawOp.SET), operand=0), li(2, 0x2222),
            Instr(Op.RAW, sub=int(RawOp.DELAY), operand=4000), Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=5)]
    lines = list(UNUSED)
    lines[0] = line_byte(0, od=False, owner=0, idle=1)   # pin 0, push-pull, P0: driven high
    lines[1] = line_byte(1, od=True, owner=0, idle=1)    # pin 1, open drain, P0: SET 0 pulls it low
    await reset(dut)
    host = Host(dut)
    power_on = await host.read(0x0000, 0x1E), [await host.read(eng_base(x), 0x1D) for x in (0, 1)]
    for ns in (3, 13):
        await host.write(0x0002, [0x5C])
        await load_run(host, prog, 3, roles=(0, 1), lines=lines)
        await wait_halted(host, 1)
        await ClockCycles(dut.clk, 100)
        uo, oe = int(dut.uo_out.value), int(dut.uio_oe.value)
        if uo & (IRQ_PIN | ERR_PIN | ACT_PIN) != IRQ_PIN | ERR_PIN | ACT_PIN or oe & 3 != 3:
            raise RuntimeError(f"uo_out {uo:#04x}, uio_oe {oe:#04x} before the reset: the case isn't set up")
        await RisingEdge(dut.clk)
        await Timer(ns, "ns")
        dut.rst_n.value = 0
        await Timer(5, "ns")   # still before the next rising edge (period 20 ns)
        uo, oe = int(dut.uo_out.value), int(dut.uio_oe.value)
        assert (uo, oe) == (UO_RESET, 0), f"{ns} ns into the cycle: uo_out {uo:#04x}, uio_oe {oe:#04x} 5 ns later"
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 10)
        assert (int(dut.uo_out.value), int(dut.uio_oe.value)) == (UO_RESET, 0)
        again = await host.read(0x0000, 0x1E), [await host.read(eng_base(x), 0x1D) for x in (0, 1)]
        assert again == power_on, f"after the reset {again}, after power-on {power_on}"
        assert [await get_reg(host, 2, x) for x in (0, 1)] == [0, 0], "r2 kept through the reset"
        await load_run(host, [li(1, 0x1234), HALT], 1)
        await wait_halted(host, 0)
        assert await get_reg(host, 1) == 0x1234 and await eng_read(host, E_NOW, 3) == 4
        assert await eng_read(host, E_VIOL, 2) == 0
