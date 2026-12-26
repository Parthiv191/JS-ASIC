"""The Plus debug commands (architecture §4, §5): BREAK_PC (0x2010 + 0x100·e), DBG_STEP (0x0009)
and DBG_EXEC (0x2020 + 0x100·e, 4 bytes).

`make DBG=<bits>` builds the chip with some of them, a bit each: 1 BREAK_PC, 2 DBG_STEP, 4 DBG_EXEC
(project.v's DEBUG by default). A command that isn't built must do nothing at all, which
test_unbuilt_is_inert checks in every build.

The model has no debug commands, so the expected values here come from the spec: isa §4.0's costs, and
architecture §5's rule that a resume costs one fetch slot (2 cycles of the engine's time). Every check
goes through the host port and the pins."""

import os

import cocotb
from cocotb.triggers import ClockCycles

from chip import (COL1, DBG, E_EVT, E_FIFO_COUNTS, E_FV_KIND, E_FV_PC, E_HALTED, E_IRQ_ID, E_NOW, E_PC, E_ROLE,
                  E_RUNNING, E_RXDATA, E_STATUS, E_TB, E_TXDATA, E_VIOL, ENG0, ERR_CLR, HALT, LINE, RUN, SOFT_RESET,
                  Host, eng_read, get_reg, host_err, line_byte, lines_with, reset, set_reg, wait_halted, words,
                  write_tables)

from emu.isa import (F_ABORT, F_CHK, F_IRQ, F_REG, U, AluOp, BrCond, CondKind, Dst, FzOp, Instr, Op, Owner, RawOp, Src,
                     cond_operand, li, role_if_operand, xfer_operand)

from test_capture import T_TIME_EXT, cap_read, cap_start
from test_crc import CATALOGUE, CRC_CFG, Cfg, Ref, feed, get
from test_crc import CUT as NO_CRC, RESET as CRC_RESET

BREAK, STEP, EXEC = bool(DBG & 1), bool(DBG & 2), bool(DBG & 4)
DBG_HALT, DBG_STEP = 0x0008, 0x0009
PROF_BUILT = os.environ.get("PROF", "0") != "0"
E_BREAK, E_EXEC = 0x10, 0x20
ENABLE = 1 << 15
RESUME = 2             # a resume's refetch, in the engine's time (architecture §5)
K_OVERRUN, K_OVERFLOW, K_ILLEGAL = 0, 7, 10   # isa §7
EVT_OVERFLOW = 1 << 4
IRQ_PIN = 1 << 1
FZ_CTRL, FZ_STATUS, FZ_ARMED = 0x4000, 0x4001, 1 << 3
ENGINES = [0, 1]
NOP = Instr(Op.NOP)


def add(rd, k):
    return Instr(Op.ALU, rd=rd, ra=rd, sub=int(AluOp.ADD), operand=k)


def br(cond, target, ra=0):
    return Instr(Op.BR, ra=ra, sub=int(cond), operand=target)


def pop(rd):
    return Instr(Op.POP, rd=rd)


def raw(op, line=0, rd=0, operand=0):
    return Instr(Op.RAW, rd=rd, ra=line, sub=int(op), operand=operand)


def ladder(n):
    """n instructions, instruction k adding 1 << k to r1, then HALT: r1 says which ones ran, and one
    that ran twice carries into its neighbour."""
    return [add(1, 1 << k) for k in range(n)] + [HALT]


def base(eng):
    return ENG0 + 0x100 * eng


async def boot(dut, prog, roles=(0, 0), lines=None, **tables):
    """Reset, load `prog`, the roles and the tables. Starts nothing."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL1, words(prog))
    await write_tables(host, **tables)
    if lines is not None:
        await host.write(LINE, lines)
    for e in ENGINES:
        await host.write(base(e) + E_ROLE, [roles[e]])
    return host


async def set_break(host, pc, eng=0, enable=True):
    v = pc | (ENABLE if enable else 0)
    await host.write(base(eng) + E_BREAK, [v & 0xFF, v >> 8])


async def dbg_bits(host):
    return (await host.read(DBG_HALT, 1))[0]


async def resume(host, others=0):
    """Clear DBG_HALT, except the bits in `others`."""
    await host.write(DBG_HALT, [others])


async def is_running(host, eng=0):
    st = await eng_read(host, E_STATUS, 1, eng) & (E_RUNNING | E_HALTED)
    assert st in (E_RUNNING, E_HALTED), f"engine {eng} reads neither or both of running and halted: {st:#x}"
    return st == E_RUNNING


async def stopped_at(host, bit, eng=0):
    """Engine `eng` has stopped for the debugger (its DBG_HALT bit is up) and nothing moves: returns its
    NOW and r1."""
    await wait_halted(host, eng)
    assert await dbg_bits(host) >> eng & 1 == bit, f"engine {eng} halted with DBG_HALT[{eng}] = {1 - bit}"
    first = await eng_read(host, E_NOW, 3, eng), await get_reg(host, 1, eng)
    await ClockCycles(host.dut.clk, 100)
    again = await eng_read(host, E_NOW, 3, eng), await get_reg(host, 1, eng)
    assert first == again, f"engine {eng} moved while halted: NOW, r1 {first}, then {again}"
    return first


# ---------------------------------------------------------------- not built

@cocotb.test()
async def test_unbuilt_is_inert(dut):
    """The addresses of the commands this build leaves out act as they always have: a write changes
    nothing and sets no host_err, on a running engine and on a halted one, and a read gives 0."""
    regs = [] if BREAK else [(base(e) + E_BREAK, [1, 0x80]) for e in ENGINES]
    regs += [] if STEP else [(DBG_STEP, [3])]
    regs += [] if EXEC else [(base(e) + E_EXEC, words([add(1, 1)])[0].to_bytes(4, "little")) for e in ENGINES]
    host = await boot(dut, [add(2, 1), add(3, 1), br(BrCond.ALWAYS, 0)])
    await host.write(RUN, [3])

    async def poke():
        for addr, data in regs:
            await host.write(addr, data)
            assert await host.read(addr, len(data)) == [0] * len(data), f"{addr:#06x} reads back"
        assert not await host_err(host), "an unbuilt command set host_err"

    await poke()
    for e in ENGINES:
        assert await is_running(host, e), f"engine {e} stopped"
    await host.write(DBG_HALT, [3])
    before = [await stopped_at(host, 1, e) + (await get_reg(host, 2, e),) for e in ENGINES]
    await poke()
    after = [await stopped_at(host, 1, e) + (await get_reg(host, 2, e),) for e in ENGINES]
    assert before == after, "an unbuilt command moved a halted engine"
    await resume(host)
    for e in ENGINES:
        assert await is_running(host, e), f"engine {e} didn't resume"
        assert await get_reg(host, 1, e) == 0, f"engine {e} ran the DBG_EXEC word"


# ---------------------------------------------------------------- BREAK_PC

@cocotb.test(skip=not BREAK)
@cocotb.parametrize(eng=ENGINES)
async def test_break_stops_before(dut, eng):
    """A breakpoint at the first, a middle or the last instruction (the HALT) stops the engine before
    that instruction runs, and raises its DBG_HALT bit. Clearing the bit runs the rest, each instruction
    exactly once, 2 cycles of the engine's time later than with no breakpoint."""
    n = 10
    host = await boot(dut, ladder(n))
    for pc in (0, 1, 5, n - 1, n):
        await set_break(host, pc, eng)
        await set_reg(host, 1, 0, eng)
        await host.write(RUN, [1 << eng])
        _, r1 = await stopped_at(host, 1, eng)
        assert r1 == (1 << pc) - 1, f"breakpoint at {pc}: r1 {r1:#x} says what ran before it"
        await resume(host)
        now, r1 = await stopped_at(host, 0, eng)
        assert r1 == (1 << n) - 1, f"after the breakpoint at {pc}: r1 {r1:#x}"
        assert now == 2 + n * U + RESUME, f"after the breakpoint at {pc}: HALT at NOW {now}"
        assert await eng_read(host, E_PC, 2, eng) == n
        assert await eng_read(host, E_VIOL, 2, eng) == 0
        await host.write(RUN, [0])
    assert not await host_err(host)


@cocotb.test(skip=not BREAK)
@cocotb.parametrize(eng=ENGINES)
async def test_break_in_loop(dut, eng):
    """A breakpoint on a loop's first instruction stops the engine once a turn: a resume runs the
    instruction it stopped at, and the next turn stops again."""
    dec = Instr(Op.ALU, rd=2, ra=2, sub=int(AluOp.SUB), operand=1)
    host = await boot(dut, [li(2, 4), add(1, 1), dec, br(BrCond.NZ, 1, ra=2), HALT])
    await set_break(host, 1, eng)
    await host.write(RUN, [1 << eng])
    for turn in range(4):
        _, r1 = await stopped_at(host, 1, eng)
        assert r1 == turn, f"turn {turn}: r1 {r1}"
        assert await get_reg(host, 2, eng) == 4 - turn
        await resume(host)
    now, r1 = await stopped_at(host, 0, eng)
    assert r1 == 4
    assert now == 2 + (1 + 4 * 3) * U + 4 * RESUME, f"HALT at NOW {now}"


@cocotb.test(skip=not BREAK)
async def test_break_one_word_loop(dut):
    """An instruction that branches to itself: every resume runs it once, U cycles, and stops again."""
    host = await boot(dut, [br(BrCond.ALWAYS, 0)])
    await set_break(host, 0)
    await host.write(RUN, [1])
    nows = []
    for _ in range(4):
        nows.append((await stopped_at(host, 1))[0])
        await resume(host)
    assert [b - a for a, b in zip(nows, nows[1:])] == [RESUME + U] * 3, nows


@cocotb.test(skip=not BREAK)
async def test_break_both_engines(dut):
    """Each engine has its own breakpoint and its own DBG_HALT bit. Both run one image: engine 0 stops
    at 3 and engine 1 at 7, and each resumes on its own. A breakpoint on one leaves the other alone."""
    n = 10
    host = await boot(dut, ladder(n))
    await set_break(host, 3, 0)
    await set_break(host, 7, 1)
    await host.write(RUN, [3])
    assert (await stopped_at(host, 1, 0))[1] == (1 << 3) - 1
    assert (await stopped_at(host, 1, 1))[1] == (1 << 7) - 1
    await resume(host, others=0b10)
    assert (await stopped_at(host, 0, 0))[1] == (1 << n) - 1
    assert (await stopped_at(host, 1, 1))[1] == (1 << 7) - 1, "resuming engine 0 moved engine 1"
    await resume(host)
    assert (await stopped_at(host, 0, 1))[1] == (1 << n) - 1
    for only in ENGINES:
        await host.write(RUN, [0])
        for e in ENGINES:
            await set_reg(host, 1, 0, e)
            await set_break(host, 5, e, enable=e == only)
        await host.write(RUN, [3])
        for e in ENGINES:
            hit = int(e == only)
            assert (await stopped_at(host, hit, e))[1] == ((1 << 5) - 1 if hit else (1 << n) - 1)
        await resume(host)
        await wait_halted(host, only)


@cocotb.test(skip=not BREAK)
async def test_break_disabled(dut):
    """Bit 15 is the enable: with it 0 the engine runs through BREAK_PC. The high byte alone turns a
    breakpoint on and off, and the low byte alone turns it off."""
    n = 8
    host = await boot(dut, ladder(n))

    async def run(why, stop):
        await set_reg(host, 1, 0)
        await host.write(RUN, [1])
        _, r1 = await stopped_at(host, int(stop is not None))
        assert r1 == (1 << (n if stop is None else stop)) - 1, f"{why}: r1 {r1:#x}"
        await resume(host)
        await wait_halted(host)
        await host.write(RUN, [0])

    await run("after reset", None)
    await set_break(host, 4, enable=False)
    await run("disabled", None)
    await host.write(ENG0 + E_BREAK + 1, [0x80])
    await run("high byte 0x80", 4)
    await host.write(ENG0 + E_BREAK + 1, [0x00])
    await run("high byte 0x00", None)
    await set_break(host, 4)
    await host.write(ENG0 + E_BREAK, [6])
    await run("a low byte alone", None)
    await host.write(ENG0 + E_BREAK + 1, [0x80])
    await run("then its high byte", 6)


@cocotb.test(skip=not BREAK)
async def test_break_moved_while_running(dut):
    """Moving a breakpoint under a running engine never stops it at a mix of the two addresses. The
    engine loops at 0x103; the breakpoint goes from 0x1FF to 0x003, two addresses it never reaches,
    and the low byte lands first."""
    prog = [br(BrCond.ALWAYS, 0x102)] + [HALT] * 0x101 + [add(1, 1), add(2, 1), br(BrCond.ALWAYS, 0x102)]
    host = await boot(dut, prog)
    await set_break(host, 0x1FF)
    await host.write(RUN, [1])
    for pc in (0x003, 0x1FF, 0x003):
        await set_break(host, pc)
        assert await is_running(host) and await dbg_bits(host) == 0, f"stopped as the breakpoint moved to {pc:#x}"
    await set_break(host, 0x103)
    await stopped_at(host, 1)
    assert await get_reg(host, 1) == await get_reg(host, 2) + 1, "not stopped between the loop's two adds"


@cocotb.test(skip=not BREAK)
async def test_break_follows_the_program(dut):
    """The breakpoint follows the instructions that start, however their address came about: a taken
    branch's target, the word after a skipped role block, and abort_pc all stop the engine. An address
    the program only passes over does not: a word a branch or a role block skips, and the successor an
    abort drops."""
    prog = [br(BrCond.ALWAYS, 2), HALT,                                       # 1 is skipped
            Instr(Op.ROLE_IF, operand=role_if_operand(0b010, 2)), NOP, NOP,   # role 0 skips 3 and 4
            Instr(Op.COND, owner=Owner.P1, line=0, prof=1, operand=cond_operand(CondKind.FALL), flags=F_ABORT),
            HALT,                                                             # 6 is fetched, then dropped
            add(1, 1), HALT]                                                  # abort_pc = 7
    host = await boot(dut, prog, lines=lines_with(L0=line_byte(0, owner=1)), profs={1: (0, 20, 40)}, abort_pc=7)
    dut.uio_in.value = 0xFF
    for pc, stops in ((2, True), (5, True), (7, True), (1, False), (3, False), (4, False), (6, False)):
        await set_reg(host, 1, 0)
        await set_break(host, pc)
        await host.write(RUN, [1])
        _, r1 = await stopped_at(host, int(stops))
        assert r1 == int(not stops), f"breakpoint at {pc}: r1 {r1}"
        await resume(host)
        assert (await stopped_at(host, 0))[1] == 1, f"after the breakpoint at {pc}"
        assert await eng_read(host, E_PC, 2) == 8
        await host.write(RUN, [0])


@cocotb.test(skip=not BREAK)
async def test_break_set_behind_a_stall(dut):
    """A breakpoint set while the engine is in an instruction catches the very next one, which the
    engine has already fetched: here it waits in a POP."""
    host = await boot(dut, [pop(1), add(1, 1), HALT])
    await host.write(RUN, [1])
    assert await is_running(host)
    await set_break(host, 1)
    assert await is_running(host), "the breakpoint stopped a stalled POP"
    await host.write(ENG0 + E_TXDATA, [0x40, 0], pair=True)
    assert (await stopped_at(host, 1))[1] == 0x40
    await resume(host)
    assert (await stopped_at(host, 0))[1] == 0x41


@cocotb.test(skip=not BREAK)
async def test_break_on_illegal(dut):
    """A breakpoint on a word that isn't an instruction stops before it: nothing is logged until the
    resume runs it."""
    host = await boot(dut, [NOP, 20 << 27, HALT])
    await set_break(host, 1)
    await host.write(RUN, [1])
    await stopped_at(host, 1)
    assert await eng_read(host, E_VIOL, 2) == 0
    await resume(host)
    await stopped_at(host, 0)
    assert await eng_read(host, E_VIOL, 2) == 1 << K_ILLEGAL
    assert (await eng_read(host, E_FV_PC, 2), await eng_read(host, E_FV_KIND)) == (1, K_ILLEGAL)


@cocotb.test(skip=not BREAK)
async def test_break_keeps_drives_and_schedule(dut):
    """A breakpoint between two owned HOLDs keeps the first one's level on the pin, and the second still
    acts on the timeline (tb + nom, in the engine's time): NOW at the HALT is the unbroken run's, since
    the resume's 2 cycles fall inside the first HOLD's 40."""
    def hold(level):
        return Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=level)
    host = await boot(dut, [hold(0), hold(1), hold(0), HALT], lines=lines_with(L0=line_byte(0, owner=0)),
                      profs={1: (30, 40, 50)})
    nows = []
    for pc in (None, 1, 2):
        if pc is not None:
            await set_break(host, pc)
        await host.write(RUN, [1])
        if pc is not None:
            await stopped_at(host, 1)
            pin = int(dut.uio_oe.value) & 1, int(dut.uio_out.value) & 1
            assert pin == (1, pc - 1), f"breakpoint at {pc}: pin 0 (oe, out) {pin}"
            await resume(host)
        nows.append((await stopped_at(host, 0))[0])
        assert await eng_read(host, E_VIOL, 2) == 0
        await host.write(RUN, [0])
    assert nows == [nows[0]] * 3, f"NOW at the HALT: {nows}"


@cocotb.test(skip=not BREAK)
async def test_break_keeps_the_window(dut):
    """A stop keeps the edge window's anchor (isa §4.1): between a followed HOLD and the CHK'd XFER after
    it, it logs nothing for an edge that comes on time in the engine's time."""
    prog = [Instr(Op.COND, owner=Owner.P1, line=2, prof=0, operand=int(CondKind.FALL)),
            Instr(Op.HOLD, owner=Owner.P1, line=2, prof=1, operand=0),
            Instr(Op.XFER, owner=Owner.P1, line=0, prof=1, operand=xfer_operand(1, Src.ZERO, Dst.R1), flags=F_CHK),
            HALT]
    host = await boot(dut, prog, lines=lines_with(L2=line_byte(2, owner=1)), profs={1: (30, 40, 50)}, lanes={0: 2})
    dut.uio_in.value = 0xFF
    await set_break(host, 2)
    await host.write(RUN, [1])
    await ClockCycles(dut.clk, 50)
    dut.uio_in.value = 0xFB
    await stopped_at(host, 1)   # half a slot into the HOLD's 40 cycles
    await resume(host)
    await ClockCycles(dut.clk, 8)
    dut.uio_in.value = 0xFF
    await wait_halted(host)
    assert await get_reg(host, 1) == 1
    assert await eng_read(host, E_VIOL, 2) == 0


@cocotb.test(skip=not BREAK)
async def test_break_leaves_dbg_halt_alone(dut):
    """Only a breakpoint raises a DBG_HALT bit. With none set, the host writes the bit 1 and then 0, the 0
    landing in each cycle around the one the engine stops in: the engine goes on, and the bit stays 0."""
    for d in range(24):
        host = await boot(dut, [raw(RawOp.DELAY, operand=548), add(1, 1), HALT])
        await host.write(RUN, [1])
        await host.write(DBG_HALT, [1])
        await ClockCycles(dut.clk, d)
        await resume(host)
        await ClockCycles(dut.clk, 300)
        got = await get_reg(host, 1), await dbg_bits(host), await is_running(host)
        assert got == (1, 0, False), f"{d} cycles later: r1, DBG_HALT, running {got}"


@cocotb.test(skip=not BREAK)
async def test_break_register(dut):
    """BREAK_PC reads back, bits 9-14 as 0, each engine its own. SOFT_RESET and a RUN stop keep it, as
    they keep ROLE, and they keep the DBG_HALT bit a breakpoint raised: the next RUN halts before its
    first instruction until the host clears it. A reset clears it."""
    n = 4
    host = await boot(dut, ladder(n))
    for e, v in ((0, 0xFFFF), (1, 0x7F55), (0, 0x8102)):
        await host.write(base(e) + E_BREAK, [v & 0xFF, v >> 8])
        assert await eng_read(host, E_BREAK, 2, e) == v & 0x81FF
    assert await eng_read(host, E_BREAK, 2, 1) == 0x0155, "engine 0's write changed engine 1's"
    for stop, reg in ((SOFT_RESET, "SOFT_RESET"), (RUN, "a RUN stop")):
        await host.write(DBG_HALT, [0])
        await set_break(host, 2)
        await set_reg(host, 1, 0)
        await host.write(RUN, [1])
        assert (await stopped_at(host, 1))[1] == 3
        await host.write(stop, [1 if stop == SOFT_RESET else 0])
        assert await eng_read(host, E_BREAK, 2) == ENABLE | 2, f"{reg} changed BREAK_PC"
        assert await dbg_bits(host) == 1, f"{reg} cleared DBG_HALT"
        await set_reg(host, 1, 0)
        await host.write(RUN, [1])
        assert (await stopped_at(host, 1))[1] == 0, f"after {reg} the next RUN went past DBG_HALT"
        await resume(host)
        assert (await stopped_at(host, 1))[1] == 3, f"after {reg} the breakpoint is gone"
        await host.write(RUN, [0])
    host = await boot(dut, ladder(n))
    for e in ENGINES:
        assert await eng_read(host, E_BREAK, 2, e) == 0, "reset kept BREAK_PC"


# ---------------------------------------------------------------- DBG_STEP

async def step(host, engines=0b01):
    await host.write(DBG_STEP, [engines])


async def start_halted(host, engines=0b01):
    """RUN with DBG_HALT already set: each engine halts before its first instruction."""
    await host.write(DBG_HALT, [engines])
    await host.write(RUN, [engines])


@cocotb.test(skip=not STEP)
@cocotb.parametrize(eng=ENGINES)
async def test_step_runs_one(dut, eng):
    """Each DBG_STEP runs the next instruction and no more: PC names it and its effect is there. It costs
    the engine its own U plus a resume's 2 cycles, and DBG_HALT stays set. The last step runs the HALT,
    and a step after that finds nothing to run: nothing changes, and it is no error."""
    n = 6
    host = await boot(dut, ladder(n))
    await start_halted(host, 1 << eng)
    now, r1 = await stopped_at(host, 1, eng)
    assert r1 == 0
    for k in range(n):
        await step(host, 1 << eng)
        got = await stopped_at(host, 1, eng)
        assert got == (now + (k + 1) * (U + RESUME), (1 << (k + 1)) - 1), f"step {k}: NOW, r1 {got}"
        assert await eng_read(host, E_PC, 2, eng) == k
    await step(host, 1 << eng)
    end = await stopped_at(host, 1, eng)
    assert await eng_read(host, E_PC, 2, eng) == n
    await step(host, 1 << eng)
    assert await stopped_at(host, 1, eng) == end, "a step moved an engine that ran its HALT"
    await resume(host)
    assert await stopped_at(host, 0, eng) == end, "the HALT didn't run"
    assert await eng_read(host, E_VIOL, 2, eng) == 0
    assert not await host_err(host)


@cocotb.test(skip=not STEP)
async def test_step_both_engines(dut):
    """One write steps the engines it names: both, or either alone."""
    host = await boot(dut, ladder(6))
    await start_halted(host, 0b11)
    done = [0, 0]
    for engines in (0b11, 0b01, 0b10, 0b10, 0b11):
        await step(host, engines)
        for e in ENGINES:
            done[e] += engines >> e & 1
            assert (await stopped_at(host, 1, e))[1] == (1 << done[e]) - 1, f"DBG_STEP {engines:#04b}: engine {e}"
    assert not await host_err(host)


def everything():
    """A program with every kind of instruction but FZ (which needs the fuzz unit) and PROF (a prototype, off).
    Role 0; L0 is its push-pull line, L1 a shared open-drain line, L2 the other party's.
    Returns the program and the pcs it runs, in order."""
    p0, p1 = Owner.P0, Owner.P1
    prog = [li(1, 0x12A5), li(2, 3),
            Instr(Op.ALU, rd=3, ra=3, sub=int(AluOp.ADD), operand=1, flags=F_REG),    # 2: r3 += r1
            Instr(Op.PUSH, ra=3),
            Instr(Op.ALU, rd=2, ra=2, sub=int(AluOp.SUB), operand=1),
            br(BrCond.NZ, 2, ra=2),
            Instr(Op.ROLE_IF, operand=role_if_operand(0b010, 2)), li(3, 0xDEAD), HALT,   # role 0 skips 7, 8
            pop(4), raw(RawOp.SET, 1, operand=0), raw(RawOp.DELAY, operand=5), raw(RawOp.REL, 1),
            raw(RawOp.GET, 2, rd=5), raw(RawOp.EVT, rd=6), Instr(Op.MARK, operand=0x5A, flags=F_IRQ),
            raw(RawOp.JPIN, 2, operand=1 << 11 | 18), HALT,                           # 16: L2 reads 1, skips 17
            Instr(Op.COND, owner=p0, line=0, prof=0, operand=int(CondKind.FALL)),
            Instr(Op.COND, owner=p0, line=0, prof=1, operand=int(CondKind.RISE)),
            Instr(Op.HOLD, owner=p0, line=0, prof=1, operand=0),
            Instr(Op.XFER, owner=p0, line=0, prof=1, operand=xfer_operand(8, Src.R1, Dst.DISCARD)),
            Instr(Op.HOLD, owner=p1, line=2, prof=1, operand=1),
            Instr(Op.XFER, owner=p1, line=1, prof=1, operand=xfer_operand(4, Src.ZERO, Dst.R7)),
            Instr(Op.PUSH, ra=7), *([] if NO_CRC else [CRC_RESET, feed(1, 16), get(3)]), HALT]
    ran = [0, 1] + [2, 3, 4, 5] * 3 + [6, 9, 10, 11, 12, 13, 14, 15, 16] + list(range(18, len(prog)))
    return prog, ran


@cocotb.test(skip=not STEP)
async def test_step_matches_run(dut):
    """Stepped or run, this program ends with the same registers, pushes, EVT and IRQ id, by the same
    instructions in the same order, with the same levels on the pins in the same order.

    The time differs. Between steps the engine's time stands still while the board's goes on, so the
    levels last longer. In the engine's own time each step costs a resume's 2 cycles, so NOW and TB
    differ, and a timed step planned for the moment its predecessor ends starts 2 cycles past the issue
    slot (isa §4.1) and logs OVERRUN, which running it doesn't.

    Such a late step can also change a result, in programs unlike this one. An owned XFER on an open-drain
    line that starts past its sample point reads the line before its own drive lands. A pending let-go
    (isa §4.3) can release a line between two XFERs that a run would have held through."""
    prog, ran = everything()
    host = await boot(dut, prog, profs={1: (30, 40, 50)}, lanes={0: 0, 1: 2},
                      lines=lines_with(L0=line_byte(0, owner=0), L1=line_byte(1, od=True), L2=line_byte(2, owner=1)))
    await host.write(CRC_CFG, CATALOGUE["MODBUS"][0].bytes())
    dut.uio_in.value = 0xFF
    pins = []

    async def watch():
        while True:
            now = int(dut.uio_oe.value), int(dut.uio_oe.value) & int(dut.uio_out.value)
            if not pins or pins[-1] != now:
                pins.append(now)
            await ClockCycles(dut.clk, 1)
    cocotb.start_soon(watch())

    async def outcome():
        got = {f"r{i}": await get_reg(host, i) for i in range(8)}
        got["RX"] = [await eng_read(host, E_RXDATA, 2) for _ in range(5)]
        got["EVT"], got["IRQ_ID"] = await eng_read(host, E_EVT), await eng_read(host, E_IRQ_ID, 2)
        got["IRQ"] = int(dut.uo_out.value) & IRQ_PIN
        got["pins"] = list(pins)
        return got, await eng_read(host, E_VIOL, 2)

    async def begin(halted):
        await host.write(DBG_HALT, [0])
        await host.write(SOFT_RESET, [1])
        await host.write(ENG0 + E_TXDATA, [0xAD, 0x0B], pair=True)
        pins.clear()
        if halted:
            await start_halted(host)
        else:
            await host.write(RUN, [1])

    await begin(halted=False)
    await stopped_at(host, 0)
    run, viol = await outcome()
    assert viol == 0, f"the unstepped run logs VIOL {viol:#x}"
    assert run["RX"] == [0x12A5, 0x254A, 0x37EF, 0xF, 0] and run["r4"] == 0x0BAD and len(run["pins"]) > 8, run

    await begin(halted=True)
    await stopped_at(host, 1)
    pcs = []
    for _ in ran:
        await step(host)
        await wait_halted(host)
        pcs.append(await eng_read(host, E_PC, 2))
    assert pcs == ran, f"stepped through {pcs}"
    await resume(host)
    await stopped_at(host, 0)
    stepped, viol = await outcome()
    assert stepped == run, "\n".join(f"{k}: run {run[k]}, stepped {stepped[k]}" for k in run if run[k] != stepped[k])
    assert viol == 1 << K_OVERRUN, f"stepped: VIOL {viol:#x}"
    assert not await host_err(host)


@cocotb.test(skip=not STEP)
async def test_step_keeps_the_timeline(dut):
    """Steps with room before their planned time stay on the program's timeline, in the engine's time: a
    chain of HOLDs 40 cycles apart reaches its HALT with the run's TB, and no OVERRUN but the first
    HOLD's (planned for now = 0, it starts at 4)."""
    chain = [Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=k & 1) for k in range(5)] + [HALT]
    host = await boot(dut, chain, lines=lines_with(L0=line_byte(0, owner=0)), profs={1: (30, 40, 50)})
    await host.write(RUN, [1])
    now, _ = await stopped_at(host, 0)
    tb = await eng_read(host, E_TB, 3)
    assert await eng_read(host, E_VIOL, 2) == 0
    await host.write(RUN, [0])
    await start_halted(host)
    await stopped_at(host, 1)
    for k in range(len(chain)):
        await step(host)
        await wait_halted(host)
        if k == 0:
            assert await eng_read(host, E_VIOL, 2) == 1 << K_OVERRUN
            await host.write(ENG0 + E_VIOL, [0xFF, 0xFF])
    assert await eng_read(host, E_NOW, 3) == now + RESUME
    assert await eng_read(host, E_TB, 3) == tb == 5 * 40
    assert await eng_read(host, E_VIOL, 2) == 0


@cocotb.test(skip=not STEP)
async def test_step_keeps_stall_and_timeout(dut):
    """What one instruction leaves for the next survives the stop between them: a POP's stall re-bases the
    owned HOLD after it, which then logs no OVERRUN, and BR TO sees the timeout of the COND before it."""
    prog = [pop(1), Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=0),
            Instr(Op.COND, owner=Owner.P1, line=2, prof=1, operand=int(CondKind.FALL)),
            br(BrCond.TO, 5), HALT, add(2, 1), HALT]
    host = await boot(dut, prog, lines=lines_with(L0=line_byte(0, owner=0), L2=line_byte(2, owner=1)),
                      profs={1: (5, 10, 15)})
    dut.uio_in.value = 0xFF
    await start_halted(host)
    await stopped_at(host, 1)
    await step(host)
    await ClockCycles(dut.clk, 500)
    await host.write(ENG0 + E_TXDATA, [7, 0], pair=True)
    await stopped_at(host, 1)
    await step(host)
    await stopped_at(host, 1)
    assert await eng_read(host, E_VIOL, 2) == 0, "the HOLD forgot the POP's stall"
    for _ in range(4):
        await step(host)
        await wait_halted(host)
    assert await get_reg(host, 2) == 1, "BR TO forgot the COND's timeout"


@cocotb.test(skip=not STEP)
@cocotb.parametrize(eng=ENGINES)
async def test_step_blocking(dut, eng):
    """A step of a blocking instruction doesn't return until the instruction ends: the engine reads
    running, and another DBG_STEP is refused with host_err. It ends when its edge comes (COND) or its
    word (POP), and the engine halts again. If it never does, SOFT_RESET or a RUN stop gets out, and the
    DBG_HALT bit then holds the next RUN before its first instruction."""
    prog = [Instr(Op.COND, owner=Owner.P1, line=0, prof=0, operand=int(CondKind.FALL)), pop(1), add(1, 1), HALT]
    host = await boot(dut, prog, lines=lines_with(L0=line_byte(0, owner=1)))
    me = 1 << eng

    async def blocked():
        await step(host, me)
        assert await is_running(host, eng), "the step came back"
        await step(host, me)
        assert await host_err(host), "a DBG_STEP during a step set no host_err"
        await host.write(ERR_CLR, [1])
        await ClockCycles(dut.clk, 2000)
        assert await is_running(host, eng), "the step came back"

    dut.uio_in.value = 0xFF
    for out in (SOFT_RESET, RUN, None):
        await start_halted(host, me)
        await stopped_at(host, 1, eng)
        await blocked()
        if out is None:
            break
        await host.write(out, [me if out == SOFT_RESET else 0])
        assert not await eng_read(host, E_STATUS, 1, eng) & (E_RUNNING | E_HALTED), "still running, or halted"
        assert await dbg_bits(host) == me
    dut.uio_in.value = 0xFE
    await stopped_at(host, 1, eng)
    assert await eng_read(host, E_PC, 2, eng) == 0
    await blocked()
    await host.write(base(eng) + E_TXDATA, [0x40, 0], pair=True)
    assert (await stopped_at(host, 1, eng))[1] == 0x40, "the step ran on past the POP"
    await step(host, me)
    assert (await stopped_at(host, 1, eng))[1] == 0x41
    assert not await host_err(host)


@cocotb.test(skip=not STEP)
async def test_step_host_err(dut):
    """A DBG_STEP of an engine that isn't halted sets host_err and does nothing to it: one that runs, one
    never started, one stopped by RUN (even if it had halted first). On a write that names both engines
    the halted one steps all the same. A step of a halted engine sets nothing, whatever halted it."""
    spin = [Instr(Op.ROLE_IF, operand=role_if_operand(0b010, 1)), br(BrCond.ALWAYS, 1)] + ladder(4)
    host = await boot(dut, spin, roles=(0, 1))   # engine 1 spins at 1

    async def errs(engines):
        await step(host, engines)
        err = await host_err(host)
        await host.write(ERR_CLR, [1])
        return err

    assert await errs(0b01) and await errs(0b10), "a DBG_STEP of an engine never started"
    await host.write(DBG_HALT, [0b01])
    await host.write(RUN, [0b11])
    await wait_halted(host, 0)
    assert not await errs(0b00)
    assert await errs(0b10), "a DBG_STEP of a running engine"
    assert await is_running(host, 1)
    assert not await errs(0b01)
    assert await errs(0b11), "a DBG_STEP of both, engine 1 running"
    assert (await stopped_at(host, 1, 0))[1] == 0b1, "engine 0 should have run its ROLE_IF and one add"
    await resume(host)
    end = await stopped_at(host, 0, 0)
    assert not await errs(0b01), "a DBG_STEP of an engine halted by HALT"
    assert await stopped_at(host, 0, 0) == end
    await host.write(RUN, [0b10])
    assert await errs(0b01), "a DBG_STEP of an engine that HALTed and was then stopped"


@cocotb.test(skip=not (STEP and BREAK))
async def test_step_over_a_breakpoint(dut):
    """A step runs the instruction it is stopped at, breakpoint or not, and a resume from there goes on
    to the next breakpoint. A step onto a breakpoint stops there, as any step does."""
    n = 8
    host = await boot(dut, ladder(n))
    await set_break(host, 2)
    await host.write(RUN, [1])
    assert (await stopped_at(host, 1))[1] == 0b11
    await step(host)
    assert (await stopped_at(host, 1))[1] == 0b111, "the breakpoint stopped a step of its own instruction"
    await set_break(host, 4)
    await step(host)
    assert (await stopped_at(host, 1))[1] == 0b1111
    await step(host)
    assert (await stopped_at(host, 1))[1] == 0b11111
    await set_break(host, 6)
    await resume(host)
    assert (await stopped_at(host, 1))[1] == 0b111111, "the resume missed the breakpoint"
    await resume(host)
    assert (await stopped_at(host, 0))[1] == (1 << n) - 1


# ---------------------------------------------------------------- DBG_EXEC

async def execute(host, instr, eng=0):
    """DBG_EXEC: the word, little-endian; its 4th byte runs it."""
    await host.write_words(base(eng) + E_EXEC, words([instr]))


async def frozen(host, eng=0):
    """What no DBG_EXEC may change: PC, NOW, TB and the engine's status bits."""
    return (await eng_read(host, E_PC, 2, eng), await eng_read(host, E_NOW, 3, eng), await eng_read(host, E_TB, 3, eng),
            await eng_read(host, E_STATUS, 1, eng) & (E_RUNNING | E_HALTED))


@cocotb.test(skip=not EXEC)
@cocotb.parametrize(eng=ENGINES)
async def test_exec_runs_one(dut, eng):
    """On an engine stopped mid-program, DBG_EXEC runs each kind of instruction it takes, once, with the
    effect it has in a program: register writes, both FIFOs, drives, live line reads, EVT and its clear,
    MARK (its capture record too). PC, NOW and TB don't move, and the resume runs the word the engine had
    stopped at: the program ends as if nothing had come between, each of its instructions run once."""
    n = 8
    lines = lines_with(L0=line_byte(0, owner=0), L1=line_byte(1, od=True), L2=line_byte(2, owner=1))
    host = await boot(dut, [li(7, 0)] * 200 + ladder(n), lines=lines)
    dut.uio_in.value = 0xFF
    await host.write(RUN, [1 << eng])
    await host.write(DBG_HALT, [1 << eng])
    _, r1 = await stopped_at(host, 1, eng)
    assert r1 == 0, "the halt came too late to leave the ladder to run"
    still = await frozen(host, eng)

    def pin(p):
        return int(dut.uio_oe.value) >> p & 1, int(dut.uio_out.value) >> p & 1

    await execute(host, li(2, 0x8421), eng)
    assert await get_reg(host, 2, eng) == 0x8421
    for want in (0x8422, 0x8423):
        await execute(host, add(2, 1), eng)
        assert await get_reg(host, 2, eng) == want, "an ADD ran twice, or not at all"
    await execute(host, Instr(Op.ALU, rd=3, ra=2, sub=int(AluOp.SUB), operand=2, flags=F_REG), eng)
    assert await get_reg(host, 3, eng) == 0

    await execute(host, Instr(Op.PUSH, ra=2), eng)
    assert await eng_read(host, E_FIFO_COUNTS, 1, eng) == 1 << 4
    assert await eng_read(host, E_RXDATA, 2, eng) == 0x8423
    await host.write(base(eng) + E_TXDATA, [0x0D, 0xF0, 0x55, 0xAA], pair=True)
    await execute(host, pop(4), eng)
    assert await get_reg(host, 4, eng) == 0xF00D
    assert await eng_read(host, E_FIFO_COUNTS, 1, eng) == 1, "the POP took both words"

    # the idle drives of RUN: L0 high, L1 released
    assert pin(0) == (1, 1) and pin(1)[0] == 0
    await execute(host, raw(RawOp.SET, 0, operand=0), eng)
    assert pin(0) == (1, 0)
    await execute(host, raw(RawOp.SET, 1, operand=0), eng)
    assert pin(1) == (1, 0)
    await execute(host, raw(RawOp.REL, 1), eng)
    assert pin(1)[0] == 0
    await execute(host, raw(RawOp.SET, 0, operand=1), eng)
    assert pin(0) == (1, 1)
    for level in (0, 1, 0):
        dut.uio_in.value = 0xFB | level << 2
        await ClockCycles(dut.clk, 4)
        await execute(host, raw(RawOp.GET, 2, rd=5), eng)
        assert await get_reg(host, 5, eng) == level, "RAW GET of a line that changed while halted"

    for _ in range(9):   # RX holds 8
        await execute(host, Instr(Op.PUSH, ra=2), eng)
    assert await eng_read(host, E_VIOL, 2, eng) == 1 << K_OVERFLOW
    await execute(host, raw(RawOp.EVT, rd=6), eng)
    await execute(host, raw(RawOp.EVT, rd=3, operand=EVT_OVERFLOW), eng)
    assert (await get_reg(host, 6, eng), await get_reg(host, 3, eng)) == (EVT_OVERFLOW, EVT_OVERFLOW)
    assert await eng_read(host, E_EVT, 1, eng) == 0, "RAW EVT didn't clear"
    await cap_start(host, eng)
    await execute(host, Instr(Op.MARK, operand=0x2A5), eng)
    assert not int(dut.uo_out.value) & IRQ_PIN
    await execute(host, Instr(Op.MARK, operand=0x15A, flags=F_IRQ), eng)
    assert int(dut.uo_out.value) & IRQ_PIN and await eng_read(host, E_IRQ_ID, 2, eng) == 0x15A
    await execute(host, NOP, eng)
    recs, _ = await cap_read(host)
    assert [v for t, _, v in recs if t != T_TIME_EXT] == [0x2A5, 0x15A], f"the capture log of two MARKs: {recs}"

    assert await frozen(host, eng) == still, "DBG_EXEC moved PC, NOW, TB or the status"
    assert await dbg_bits(host) == 1 << eng
    await resume(host)
    now, r1 = await stopped_at(host, 0, eng)
    assert r1 == (1 << n) - 1, f"after the resume r1 {r1:#x}"
    assert now == 2 + (200 + n) * U + RESUME
    assert await get_reg(host, 2, eng) == 0x8423 and await get_reg(host, 7, eng) == 0
    assert await eng_read(host, E_VIOL, 2, eng) == 1 << K_OVERFLOW
    assert not await host_err(host)


@cocotb.test(skip=not EXEC)
@cocotb.parametrize(eng=ENGINES)
async def test_exec_ignores_the_rest(dut, eng):
    """A word DBG_EXEC doesn't take sets host_err and changes nothing else, now or after the resume: a
    timed step, a branch, HALT, a reserved code, a RAW DELAY and a POP of an empty TX FIFO. With a word
    in the FIFO the POP runs, and sets nothing."""
    n = 8
    lines = lines_with(L0=line_byte(0, owner=0), L2=line_byte(2, owner=1))
    host = await boot(dut, ladder(n), lines=lines, profs={1: (5, 10, 15)}, lanes={0: 0}, abort_pc=n)
    dut.uio_in.value = 0xFF
    timed = [Instr(Op.COND, owner=Owner.P0, line=0, prof=0, operand=cond_operand(CondKind.FALL, 1)),
             Instr(Op.COND, owner=Owner.P1, line=2, prof=1, operand=cond_operand(CondKind.FALL, 1), flags=F_ABORT),
             Instr(Op.HOLD, owner=Owner.P0, line=0, prof=0, operand=0),
             Instr(Op.XFER, owner=Owner.P1, line=0, prof=1, operand=xfer_operand(4, Src.ZERO, Dst.R1)),
             Instr(Op.XFER, owner=Owner.P0, line=0, prof=0, operand=xfer_operand(1, Src.ZERO, Dst.FIFO))]
    branches = [br(BrCond.ALWAYS, n), br(BrCond.Z, n, ra=7), br(BrCond.ROLE, n, ra=1),
                Instr(Op.ROLE_IF, operand=role_if_operand(0b010, 3)), raw(RawOp.JPIN, 2, operand=1 << 11 | n)]
    illegal = [20 << 27 | 1 << 24, Instr(Op.ALU, rd=1, ra=1, sub=12, operand=1), raw(9, rd=1), Instr(Op.PROF, sub=6)] + \
        ([] if PROF_BUILT else [Instr(Op.PROF, sub=7)])
    await host.write(DBG_HALT, [1 << eng])
    await host.write(RUN, [1 << eng])
    await stopped_at(host, 1, eng)

    async def state():
        return (await frozen(host, eng), await get_reg(host, 1, eng), await eng_read(host, E_VIOL, 2, eng),
                await eng_read(host, E_EVT, 1, eng), await eng_read(host, E_FIFO_COUNTS, 1, eng),
                int(dut.uio_oe.value), int(dut.uio_out.value), int(dut.uo_out.value) & ~1)   # but MISO

    before = await state()
    for w in timed + branches + illegal + [HALT, raw(RawOp.DELAY, operand=4095), pop(1)]:
        await execute(host, w, eng)
        assert await host_err(host), f"{w} set no host_err"
        await host.write(ERR_CLR, [1])
        assert await state() == before, f"{w} did something"
    await host.write(base(eng) + E_TXDATA, [0x54, 0, 0x55, 0], pair=True)   # the POP must not be waiting for them
    assert await eng_read(host, E_FIFO_COUNTS, 1, eng) == 2, "a POP was left waiting"
    await execute(host, pop(2), eng)
    assert await get_reg(host, 2, eng) == 0x54 and not await host_err(host)
    await resume(host)
    now, r1 = await stopped_at(host, 0, eng)
    assert r1 == (1 << n) - 1 and now == 2 + n * U + RESUME, f"after the resume: r1 {r1:#x}, HALT at NOW {now}"
    assert await eng_read(host, E_VIOL, 2, eng) == 0
    assert await eng_read(host, E_FIFO_COUNTS, 1, eng) == 1, "the program took a word"
    assert not await host_err(host)


@cocotb.test(skip=not EXEC)
@cocotb.parametrize(eng=ENGINES)
async def test_exec_every_code(dut, eng):
    """Every opcode, with every sub where the opcode has them: DBG_EXEC sets host_err for all but the
    untimed instructions that aren't a branch, HALT, a RAW DELAY or a POP of an empty TX FIFO."""
    subs = {Op.ALU: range(10), Op.RAW: (RawOp.SET, RawOp.REL, RawOp.GET, RawOp.EVT), Op.BR: (),
            Op.CRC: () if NO_CRC else range(3), Op.FZ: () if eng else range(3)}
    host = await boot(dut, ladder(2))
    await start_halted(host, 1 << eng)
    await wait_halted(host, eng)
    for op in range(32):
        for sub in range(16) if op in subs else (0,):
            await execute(host, op << 27 | sub << 17, eng)
            runs = sub in subs[op] if op in subs else op in (Op.NOP, Op.LI, Op.PUSH, Op.MARK)
            assert await host_err(host) != runs, f"op {op} sub {sub}: host_err {runs}"
            await host.write(ERR_CLR, [1])


@cocotb.test(skip=not EXEC)
async def test_exec_fz(dut):
    """An FZ op through DBG_EXEC acts as with no fuzz unit (isa §4.6): fz.next writes rd := 0 and doesn't
    arm the unit, though it is ready. On engine 1 it is a reserved code, so it is refused."""
    host = await boot(dut, ladder(2))
    await host.write(FZ_CTRL, [1])
    await ClockCycles(dut.clk, 200)
    await start_halted(host, 0b11)
    for e in ENGINES:
        await stopped_at(host, 1, e)
        await set_reg(host, 5, 0x55, e)
        await execute(host, Instr(Op.FZ, rd=5, sub=int(FzOp.NEXT)), e)
        assert await get_reg(host, 5, e) == (0 if e == 0 else 0x55)
        assert await host_err(host) == (e == 1)
    assert not (await host.read(FZ_STATUS, 1))[0] & FZ_ARMED
    await resume(host)
    for e in ENGINES:
        assert await stopped_at(host, 0, e) == (2 + 2 * U + RESUME, 0b11)


@cocotb.test(skip=not EXEC or NO_CRC)
@cocotb.parametrize(name=["CRC-5/USB", "CRC-8/SMBUS"])   # LSB first, MSB first
async def test_exec_crc(dut, name):
    """CRC ops through DBG_EXEC, after the host narrowed the CRC's width under DBG_HALT: they read the
    state as its low `width` bits (isa §4.4), whether a GET or a FEED comes first. A message fed a byte
    at a time then gives its check value."""
    cfg, check = CATALOGUE[name]
    host = await boot(dut, [CRC_RESET, br(BrCond.ALWAYS, 1)])
    message = [CRC_RESET] + [i for b in b"123456789" for i in (li(3, b), feed(3, 8))] + [get(4)]
    for ops in ([get(1), li(3, 0xA5C3), feed(3, 16), get(2)], [li(3, 1), feed(3, 1), get(2)], message):
        await host.write(DBG_HALT, [0])
        await host.write(RUN, [0])
        await host.write(CRC_CFG, Cfg(16, 0x8005, 0xFFFF, 0, cfg.lsb_first).bytes())
        await host.write(RUN, [3])
        await host.write(DBG_HALT, [3])
        for e in ENGINES:
            await wait_halted(host, e)
        await host.write(CRC_CFG, cfg.bytes())
        ref = Ref()
        ref.held = 0xFFFF   # the program's RESET, 16 bits wide
        ref.run(ops, cfg)
        for e in ENGINES:
            for r in range(1, 5):
                await set_reg(host, r, 0, e)
            for i in ops:
                await execute(host, i, e)
            assert [await get_reg(host, r, e) for r in range(1, 5)] == ref.r[1:5], f"engine {e}: {ops[:3]}"
    assert ref.r[4] == check
    assert not await host_err(host)


@cocotb.test(skip=not EXEC)
async def test_exec_gated(dut):
    """A gated line (isa §2): with its gate shut, a RAW SET through DBG_EXEC drives nothing. A refused HALT
    or reserved code doesn't shut an open gate."""
    host = await boot(dut, [Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=1), br(BrCond.ALWAYS, 1)],
                      lines=lines_with(L0=line_byte(0, owner=0, gated=True)), profs={1: (5, 10, 15)})

    def pin():
        return int(dut.uio_oe.value) & 1, int(dut.uio_out.value) & 1

    await start_halted(host)
    await stopped_at(host, 1)
    await execute(host, raw(RawOp.SET, 0, operand=0))
    assert pin()[0] == 0, "a RAW SET got past the shut gate"
    await resume(host)
    await host.write(DBG_HALT, [1])
    await stopped_at(host, 1)
    assert pin() == (1, 1)
    for w in (HALT, 20 << 27):
        await execute(host, w)
        assert pin() == (1, 1), f"{w} shut the gate"
    await execute(host, raw(RawOp.SET, 0, operand=0))
    assert pin() == (1, 0)


@cocotb.test(skip=not EXEC)
async def test_exec_after_halt(dut):
    """An engine halted by HALT or ILLEGAL takes DBG_EXEC too, and stays halted: its PC, NOW and VIOL
    keep saying where it ended."""
    for last, viol in ((HALT, 0), (20 << 27, 1 << K_ILLEGAL)):
        host = await boot(dut, [add(1, 1), last], lines=lines_with(L0=line_byte(0, od=True)))
        await host.write(RUN, [1])
        end = await stopped_at(host, 0)
        still = await frozen(host)
        await execute(host, li(2, 0x77))
        await execute(host, raw(RawOp.SET, 0, operand=0))
        assert await get_reg(host, 2) == 0x77 and int(dut.uio_oe.value) == 1
        assert await stopped_at(host, 0) == end and await frozen(host) == still
        assert await eng_read(host, E_VIOL, 2) == viol
        assert not await host_err(host)


@cocotb.test(skip=not EXEC)
async def test_exec_host_err(dut):
    """A DBG_EXEC write to an engine that isn't halted sets host_err, whichever of its bytes it is, and
    those bytes are lost: an engine that halts later doesn't run them. The other engine doesn't matter."""
    host = await boot(dut, [br(BrCond.ALWAYS, 0)])

    async def errs():
        err = await host_err(host)
        await host.write(ERR_CLR, [1])
        return err

    word = list(words([add(1, 1)])[0].to_bytes(4, "little"))
    await execute(host, add(1, 1))
    assert await errs(), "a stopped engine"
    await host.write(RUN, [3])
    for k in range(4):
        await host.write(ENG0 + E_EXEC + k, [word[k]])
        assert await errs(), f"byte {k}, a running engine"
    await execute(host, add(1, 1))
    assert await errs(), "a running engine"
    assert await is_running(host)
    await host.write(DBG_HALT, [0b01])
    await wait_halted(host)
    await host.write(ENG0 + E_EXEC + 3, word[3:])
    assert await get_reg(host, 1) == 0, "bytes written while the engine ran were kept"
    await execute(host, add(1, 1))
    assert await get_reg(host, 1) == 1 and not await errs(), "engine 0 halted, engine 1 running"
    await execute(host, add(1, 1), 1)
    assert await errs() and await is_running(host, 1)
    assert await get_reg(host, 1) == 1, "engine 1's word ran on engine 0"
    await host.write(RUN, [0])
    assert await get_reg(host, 1, 1) == 0


@cocotb.test(skip=not EXEC)
async def test_exec_stopped_after_halt(dut):
    """An engine that ran its HALT and was then stopped by RUN isn't halted: DBG_EXEC sets host_err and
    does nothing."""
    host = await boot(dut, [HALT])
    await host.write(RUN, [1])
    await wait_halted(host)
    await host.write(RUN, [0])
    await execute(host, li(1, 5))
    assert await host_err(host) and await get_reg(host, 1) == 0


@cocotb.test(skip=not EXEC)
async def test_exec_is_four_bytes(dut):
    """DBG_EXEC is 0x20 to 0x23: a second word in the same frame lands past it, and runs nothing."""
    host = await boot(dut, [HALT])
    await start_halted(host)
    await wait_halted(host)
    await host.write_words(ENG0 + E_EXEC, words([add(1, 1), add(1, 2)]))
    assert await get_reg(host, 1) == 1 and not await host_err(host)


@cocotb.test(skip=not EXEC)
async def test_exec_refused_in_one_frame(dut):
    """One write frame can run on from engine 0's DBG_EXEC to engine 1's. Engine 0 is halted and runs its
    word. Engine 1 runs, here waiting in a POP with its next instruction fetched, so it refuses the same
    word and goes on with its program."""
    host = await boot(dut, [pop(2), add(3, 1), HALT])
    await host.write(DBG_HALT, [0b01])
    await host.write(RUN, [0b11])
    await wait_halted(host, 0)
    word = list(words([li(1, 0x55)])[0].to_bytes(4, "little"))
    await host.write(ENG0 + E_EXEC, word + [0] * 0xFC + word)
    assert await get_reg(host, 1, 0) == 0x55
    assert await host_err(host) and await is_running(host, 1)
    await host.write(base(1) + E_TXDATA, [7, 0], pair=True)
    await wait_halted(host, 1)
    assert [await get_reg(host, r, 1) for r in (1, 2, 3)] == [0, 7, 1], "engine 1 ran a word it refused"


@cocotb.test(skip=not EXEC)
@cocotb.parametrize((("first", "eng", "refused"), [(ENG0 + E_EXEC, 1, 1), (ENG0 + E_EXEC, 1, 2),
                                                   (ENG0 + E_EXEC, 1, 3), (COL1 + 0x7FC, 0, 1)]))
async def test_exec_half_refused(dut, first, eng, refused):
    """An engine that halts in the middle of its DBG_EXEC word has refused the bytes before, so the word
    doesn't run, not even filled up from an earlier word of the same frame: one engine 0 ran, or one that
    column 1 refused."""
    host = await boot(dut, [Instr(Op.COND, owner=Owner.P1, line=0, prof=0, operand=int(CondKind.FALL)), HALT],
                      lines=lines_with(L0=line_byte(0, owner=1)))
    dut.uio_in.value = 0xFF
    await host.write(DBG_HALT, [0b11 & ~(1 << eng)])
    await host.write(RUN, [0b11])
    assert await is_running(host, eng)
    old, new = (list(w.to_bytes(4, "little")) for w in words([li(1, 0x1111), li(2, 0x2222)]))
    gap = base(eng) + E_EXEC - first

    async def halt_it():
        await ClockCycles(dut.clk, 16 * host.half * (3 + gap + refused) + 12)   # 3 header bytes
        dut.uio_in.value = 0xFE
    cocotb.start_soon(halt_it())
    await host.write(first, old + [0] * (gap - 4) + new)
    await wait_halted(host, eng)
    assert await host_err(host)
    assert (await get_reg(host, 1, eng), await get_reg(host, 2, eng)) == (0, 0), "half a word ran"
    await host.write(ERR_CLR, [1])
    await execute(host, li(2, 0x2222), eng)
    assert await get_reg(host, 2, eng) == 0x2222 and not await host_err(host)


@cocotb.test(skip=not EXEC)
async def test_exec_needs_a_whole_word(dut):
    """The 4 bytes come in one frame, as a program word's do (architecture §4): a frame cut short leaves
    nothing behind for the next one to complete, from DBG_EXEC or from column 1's writes, which share
    the buffer."""
    host = await boot(dut, ladder(2))
    await start_halted(host)
    await wait_halted(host)
    word = list(words([add(1, 0x55)])[0].to_bytes(4, "little"))
    for first in (ENG0 + E_EXEC, COL1 + 4):
        await host.write(first, word[:3])
        await host.write(ENG0 + E_EXEC + 3, word[3:])
        assert await get_reg(host, 1) == 0, f"a word begun at {first:#06x} in another frame ran"
    await host.write(ENG0 + E_EXEC, word[:3])
    await host.write(COL1 + 7, word[3:])
    assert await host.read_words(COL1, 3) == words(ladder(2)), "DBG_EXEC bytes reached column 1"
    await execute(host, add(1, 0x55))
    assert await get_reg(host, 1) == 0x55
    assert not await host_err(host)


@cocotb.test(skip=not (EXEC and BREAK and STEP))
async def test_the_three_together(dut):
    """A debugging session: stop at a breakpoint, change a register with DBG_EXEC, step over a branch it
    decides, and go on to the next breakpoint."""
    prog = [li(2, 1), br(BrCond.NZ, 5, ra=2), add(1, 1), add(1, 2), HALT, add(1, 4), HALT]
    host = await boot(dut, prog)
    await set_break(host, 1)
    await host.write(RUN, [1])
    await stopped_at(host, 1)
    await execute(host, li(2, 0))
    await step(host)
    await stopped_at(host, 1)
    assert await eng_read(host, E_PC, 2) == 1
    await set_break(host, 3)
    await resume(host)
    assert (await stopped_at(host, 1))[1] == 1, "the branch didn't see the register DBG_EXEC wrote"
    await execute(host, add(1, 0x10))
    await resume(host)
    assert (await stopped_at(host, 0))[1] == 0x13
