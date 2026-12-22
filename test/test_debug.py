"""The Plus debug commands (architecture §4, §5): BREAK_PC (0x2010 + 0x100·e).

They are off by default (project.v's DEBUG). `make DBG=<bits>` builds the chip with them, a bit each:
1 BREAK_PC. A command that isn't built must do nothing at all, which
test_unbuilt_is_inert checks in every build, the default one too.

The model has no debug commands, so the expected values here come from the spec: isa §4.0's costs, and
architecture §5's rule that a resume costs one fetch slot (2 cycles of the engine's time). Every check
goes through the host port and the pins."""

import os

import cocotb
from cocotb.triggers import ClockCycles

from chip import (COL1, E_FV_KIND, E_FV_PC, E_HALTED, E_NOW, E_PC, E_ROLE, E_RUNNING, E_STATUS, E_TXDATA, E_VIOL,
                  ENG0, HALT, LINE, RUN, SOFT_RESET, UNUSED, Host, eng_read, get_reg, host_err, line_byte, lines_with,
                  reset, set_reg, wait_halted, words, write_tables)

from emu.isa import (F_ABORT, U, AluOp, BrCond, CondKind, Instr, Op, Owner, cond_operand, li, role_if_operand)

DBG = int(os.environ.get("DBG") or "0")
BREAK = bool(DBG & 1)
DBG_HALT, DBG_STEP = 0x0008, 0x0009
E_BREAK, E_EXEC = 0x10, 0x20
ENABLE = 1 << 15
RESUME = 2             # a resume's refetch, in the engine's time (architecture §5)
K_ILLEGAL = 10         # isa §7
ENGINES = [0, 1]
NOP = Instr(Op.NOP)


def add(rd, k):
    return Instr(Op.ALU, rd=rd, ra=rd, sub=int(AluOp.ADD), operand=k)


def br(cond, target, ra=0):
    return Instr(Op.BR, ra=ra, sub=int(cond), operand=target)


def pop(rd):
    return Instr(Op.POP, rd=rd)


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
    regs += [(DBG_STEP, [3])]
    regs += [(base(e) + E_EXEC, words([add(1, 1)])[0].to_bytes(4, "little")) for e in ENGINES]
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
