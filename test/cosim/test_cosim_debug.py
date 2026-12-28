"""Co-sim of the debug commands (architecture §5): DBG_HALT and its resume, BREAK_PC, DBG_STEP, DBG_EXEC.

The host writes them during the run at ticks a `Script` lays out, the model takes them in the same ticks,
and everything is compared as in every co-sim: a stop and a resume must land in the same tick, and what
the engine does after it must match. As in test_cosim.py, each test first checks on the model that its
scenario does what it names."""
import os
import random
from dataclasses import replace

import cocotb

from harness import CODEC, DEBUG, GATES, CosimMismatch, E_HALTED, E_RUNNING, Script, check_debug, cosim, frames
import test_cosim   # as a module: a test imported by name would run here too
from test_cosim import low_runs, random_both_case, random_case, SEED_BASE

from emu.compiler import compile_desc
from emu.cosim import Replay, replay
from emu.desc import Description
from emu.image import BusCfg, Image
from emu.isa import (F_IRQ, INF, AluOp, BrCond, BusKind, CondKind, CrcOp, FzOp, Instr, Op, Owner, RawOp, Role, cond_operand,
                     encode, xfer_operand)
from emu.model.system import DebugOp, EngineSpec

HALT, STEP, BREAK, EXEC, LOAD, CHECK = DebugOp.HALT, DebugOp.STEP, DebugOp.BREAK, DebugOp.EXEC, DebugOp.LOAD, DebugOp.CHECK
ENGINES = [0, 1]
SKIP = not DEBUG or GATES   # RTL only for now: at gate level only the pins, ACT and the readback would show a stop
A, B = Role.P0, Role.P1


def play(img, eng, script, role=A, tx=(), max_ticks=50_000) -> Replay:
    """Engine `eng` of the chip plays `role`, the one the debugger works on. On engine 0 the model plays
    the other party outside the chip; on engine 1 the other party is on engine 0."""
    other = EngineSpec(img, B if role == A else A)
    if eng == 0:
        return replay([EngineSpec(img, role), other], 0, tx={0: list(tx)}, debug=script.out, max_ticks=max_ticks)
    return replay([other, EngineSpec(img, role, phase=1, engine=1)], 0, engine1=1, tx={1: list(tx)},
                  debug=script.out, max_ticks=max_ticks)


def mine(rep, eng):
    """The model engine the debugger works on."""
    return rep.trace.engines[rep.chip[eng]]


def kinds(et):
    return {ev.kind for ev in et.events}


def desc(name):
    return Description(name, parties=("a", "b"))


def word(op, **kw):
    return encode(Instr(op, **kw))


def add(rd, k):
    return word(Op.ALU, rd=rd, ra=rd, sub=int(AluOp.ADD), operand=k)


def raw(op, line=0, rd=0, operand=0):
    return word(Op.RAW, rd=rd, ra=line, sub=int(op), operand=operand)


def loop(d, turns, reg="r0"):
    """`turns` turns of instructions of 2 to 6 cycles, each leaving its mark in a register."""
    d.li(reg, turns)
    d.label("top")
    d.alu("add", "r1", "r1", 1)
    d.raw_delay(5)
    d.alu("xor", "r2", "r2", "r1")
    d.mark(1)
    d.alu("sub", reg, reg, 1)
    d.br("top", cond="nz", reg=reg)
    d.halt()


def loop_img(turns=300):
    d = desc("loop")
    d.line("l", owner="a", idle=1)
    loop(d, turns)
    return compile_desc(d)


# ---------------------------------------------------------------- DBG_HALT
@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_halt_resume(dut, eng):
    """DBG_HALT and its clear, four times at different phases of the loop and of the fetch slot: each stop
    is at a boundary, and each resume costs 2 cycles of the engine's time. The other engine runs on."""
    img = loop_img()
    s = Script(img)
    for j in range(4):
        s.add(HALT, 1 << eng, gap=j)
        s.add(HALT, 0)
    rep = play(img, eng, s)
    et, free = mine(rep, eng), mine(play(img, eng, Script(img)), eng)
    assert len(et.stops) == 4 and {a % 2 for a, _ in et.frozen} == {1 - eng}, et.frozen
    assert len({b - s.out[2 * j + 1].tick for j, (_, b) in enumerate(et.frozen)}) == 2, "one phase of the resume only"
    assert et.halt_cycle == free.halt_cycle + 4 * 2 and et.regs == free.regs
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
async def test_halt_both(dut):
    """One write stops both engines and one starts both, a clk apart as at RUN; then each on its own."""
    img = loop_img()
    s = Script(img)
    for v in (3, 0, 1, 3, 2, 0):
        s.add(HALT, v, gap=7)
    rep = play(img, 1, s)
    assert [len(et.stops) for et in rep.trace.engines] == [2, 2], [et.frozen for et in rep.trace.engines]
    await cosim(dut, rep, B)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_halt_before_run(dut, eng):
    """DBG_HALT set before RUN stops the engine before its first instruction; the run ends stopped at
    the second stop, where the host reads PC, NOW, TB and DBG_HALT."""
    img = loop_img()
    s = Script(img, (HALT, 1 << eng))
    s.add(HALT, 0)
    s.add(HALT, 1 << eng)
    rep = play(img, eng, s)
    et = mine(rep, eng)
    assert et.stops[0] == (3, 0) and et.stopped and len(et.stops) == 2, et.stops
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(out=["run", "soft_reset"])
async def test_rerun_after_a_debug_stop(dut, out):
    """A run that ends stopped by DBG_HALT, then a RUN stop (and SOFT_RESET) and DBG_HALT cleared: the engine
    reads neither running nor halted, and the next RUN, with no chip reset, starts at pc 0 as a fresh run
    does, tick for tick, from the registers the RUN stop kept (SOFT_RESET clears them). A stop that left the
    engine's debug halt set would read as halted, or start the next run as a resume, 2 cycles late. Engine 0
    only: a run without a reset is one engine (harness). RTL mutation testing (12-27) found no test that ran
    again after a debug stop."""
    from chip import E_STATUS, SOFT_RESET, eng_read
    img = loop_img()
    s = Script(img, (HALT, 1))
    s.add(HALT, 0)
    s.add(HALT, 1)
    rep_a = play(img, 0, s)
    ea = mine(rep_a, 0)
    assert ea.stopped and len(ea.stops) == 2 and ea.regs[1] and ea.regs[2], (ea.stops, ea.regs)
    kept = (EngineSpec(img, A) if out == "soft_reset" else
            EngineSpec(img, A, regs=tuple(ea.regs), evt=ea.evt))
    rep_b = replay([kept, EngineSpec(img, B)], 0, tx={0: []})
    assert mine(rep_b, 0).halted and not mine(rep_b, 0).stops, mine(rep_b, 0).stops

    async def clear(host):
        if out == "soft_reset":
            await host.write(SOFT_RESET, [1])
        st = await eng_read(host, E_STATUS, 1, 0) & (E_RUNNING | E_HALTED)
        if st:
            raise CosimMismatch(f"after a {out} stop of a debug-halted engine, STATUS reads {st:#x}: "
                                "neither running nor halted expected")
        for addr, data in frames(HALT, 0, 0, img)[0]:
            await host.write(addr, data)

    await cosim(dut, rep_a, A)
    await cosim(dut, rep_b, A, fresh=False, before_run=clear)


def inside_img(kind):
    """A long instruction of each kind for DBG_HALT to land in, then a HOLD on the engine's own line.
    b is the engine stopped; a makes the edge b's COND follows, and clocks b's XFER."""
    d = desc("inside")
    x = d.line("x", owner="a", idle=1)
    y = d.line("y", owner="b", idle=1)
    ck = d.line("ck", owner="a", idle=0)
    p = d.profile("P", nom=700, min=0, max=INF)
    if kind == "delay":
        with d.only("b"):
            d.raw_delay(700)
    elif kind == "pop":
        with d.only("b"):
            d.pop("r1")
    elif kind in ("hold", "xfer"):   # b owns the step
        d.nop()
        d.cond("fall", y, owner="b", prof=d.profile("0", nom=0, min=0, max=INF))
        if kind == "hold":
            d.hold(y, 0, owner="b", prof=p)
            d.hold(y, 1, owner="b", prof=p)
        else:
            d.li("r3", 0b01)
            d.xfer(2, d.lane("Y", y), owner="b", prof=d.profile("B", nom=300), src="r3", dst="r4")
    elif kind == "cond":
        d.nop()
        d.cond("fall", x, owner="a", prof=p, meas="r1")
    else:   # follows a's clock and data
        d.nop()
        with d.only("a"):
            d.li("r3", 0b10)
        d.xfer(2, d.lane("L", x, clk=ck, cpol=0, cpha=1), owner="a", prof=d.profile("H", nom=150, min=0, max=INF),
               src="r3", dst="r4")
    d.hold(y, 0, owner="b", prof=d.profile("T", nom=40, min=0, max=INF))
    d.cond("rise", y, owner="b", prof=d.profile("U", nom=600, min=0, max=INF))
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(kind=["delay", "hold", "xfer", "cond", "clocked"], eng=ENGINES)
async def test_halt_inside(dut, kind, eng):
    """DBG_HALT lands inside a long instruction, timed or not, done or followed: the engine finishes it
    and stops at its end. After the resume the timeline goes on in the engine's time."""
    img = inside_img(kind)
    s = Script(img)
    t = s.add(HALT, 1 << eng)
    s.add(HALT, 0, gap=600)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    last = max(now for _, now in et.starts if et.cycle_tick[now] < t)
    assert len(et.stops) == 1 and et.frozen[0][0] > t + 20 and et.stops[0][0] > last + 20, (t, et.frozen, et.starts)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
async def test_halt_in_a_stall(dut):
    """DBG_HALT while a POP waits for the host: the engine runs until the word comes, then stops; the
    owned HOLD after the resume still re-bases (isa §4.1: the stall lasts to the next timed step)."""
    img = inside_img("pop")
    s = Script(img)
    t = s.add(HALT, 1)
    word_at = s.free + 340
    s.free += 400
    s.add(HALT, 0)
    rep = replay([EngineSpec(img, B), EngineSpec(img, A)], 0, late={0: [(word_at, 0x1234)]}, debug=s.out)
    et = rep.trace.engines[0]
    assert t < word_at <= et.frozen[0][0] and et.regs[1] == 0x1234 and "OVERRUN" not in kinds(et), et.frozen
    await cosim(dut, rep, B)


# ---------------------------------------------------------------- BREAK_PC
def break_img(turns):
    """`turns` turns in which role a takes a branch over a NOP, skips a role block, loops three times and waits;
    then a times out and aborts to `out`. Returns the image and the pcs a never runs."""
    d = desc("brk")
    x = d.line("x", owner="b", idle=1)
    d.line("y", owner="a", idle=1)
    d.abort_to("out")
    d.li("r6", turns)
    d.label("turn")
    d.li("r0", 3)
    d.br("go")
    d.nop()                                  # 3
    d.label("go")
    with d.only("b"):                        # 5 and 6
        d.nop()
        d.li("r5", 3)
    d.label("top")
    d.alu("add", "r1", "r1", 1)              # 7
    d.alu("sub", "r0", "r0", 1)
    d.br("top", cond="nz", reg="r0")
    d.raw_delay(900)                         # 10: the host moves the breakpoint
    d.alu("sub", "r6", "r6", 1)
    d.br("turn", cond="nz", reg="r6")
    with d.only("b"):
        d.raw_delay(400)                     # 14
    d.cond("fall", x, owner="b", prof=d.profile("T", nom=100, min=0, max=150), abort=True)
    d.mark(9)                                # 16: a fetches it, then drops it
    d.label("out")
    d.mark(3)
    d.halt()
    return compile_desc(d, check_timing=False), [3, 5, 6, 14, 16]


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_break_each(dut, eng):
    """The breakpoint moves through the program an instruction ahead of the engine: every one that starts, a
    loop's first and an abort's target too, first stops the engine. Each resume runs one."""
    img, _ = break_img(1)
    free = mine(play(img, eng, Script(img)), eng).starts
    s = Script(img, (BREAK, free[0][0], eng))
    for (_, now), (pc, after) in zip(free, free[1:]):
        s.add(BREAK, pc, eng)
        s.add(HALT, 0)
        s.free += after - now     # it gets there before the next write lands
    s.add(HALT, 0)
    rep = play(img, eng, s)
    et = mine(rep, eng)
    assert [pc for pc, _ in et.starts] == [pc for pc, _ in free] and len(et.stops) == len(free) and et.halted, et.stops
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_break_passed(dut, eng):
    """A breakpoint on an instruction that a branch, a role block or an abort leaves out stops nothing; one
    that stays on a loop's first instruction stops the engine at every turn."""
    turns = 5
    img, never = break_img(turns)
    delays = [now + eng for pc, now in mine(play(img, eng, Script(img)), eng).starts if pc == 10]
    s = Script(img, (BREAK, never[0], eng))
    for pc, at in zip([*never[1:4], 7], delays):   # one a turn, written in the turn before's delay
        s.free = max(s.free, at + 10)
        s.add(BREAK, pc, eng)
    s.free = delays[-1]
    for _ in range(3):
        s.add(HALT, 0)
    s.add(BREAK, never[4], eng)
    rep = play(img, eng, s)
    et = mine(rep, eng)
    assert [pc for pc, _ in et.starts].count(7) == 3 * turns and not {pc for pc, _ in et.starts} & set(never), et.starts
    assert [pc for _, pc in et.stops] == [4, 9, 9] and et.halted, et.stops
    moved = [next(d.tick for d in s.out if d.op == BREAK and d.value == pc) for pc in never[1:]]
    ats = [[et.cycle_tick[now] for pc, now in et.starts if pc == k] for k in (10, 17)]
    assert all(m < a for m, a in zip(moved, ats[0][1:4] + ats[1])), (moved, ats)   # on in time
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_break_moved(dut, eng):
    """Breakpoints set, moved and turned off while the engine runs and while it is stopped, one of them moved
    onto an instruction that runs between the write's two bytes; the other engine has one of its own, on the
    same instruction."""
    img = loop_img()
    s = Script(img, (BREAK, 5, 1 - eng)) if eng else Script(img)
    s.add(BREAK, 3, eng)
    s.add(BREAK, 1, eng)          # it is stopped at 3
    s.add(HALT, 0)
    s.add(BREAK, None, eng)
    s.add(HALT, 0)
    s.add(BREAK, 6, eng, gap=11)
    s.add(HALT, 0)
    s.add(BREAK, 7, eng)          # on the HALT, far off, then to 3 while the loop runs over it
    s.add(HALT, 0)
    on = s.add(BREAK, 3, eng)
    s.add(HALT, 0)
    s.add(BREAK, None, eng)
    s.add(HALT, 0)
    rep = play(img, eng, s)
    et = mine(rep, eng)
    assert [pc for _, pc in et.stops][:2] == [2, 6] and len(et.stops) >= 4 and et.halted, et.stops
    # it passed 3 while the write had turned the breakpoint off, between its two bytes
    assert any(pc == 3 and on - 60 < et.cycle_tick[now] < on for pc, now in et.starts)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_break_high(dut, eng):
    """A breakpoint past pc 255 stops the engine there, not at the pc with the same low byte."""
    d = desc("high")
    d.line("l", owner="a", idle=1)
    for _ in range(300):
        d.alu("add", "r1", "r1", 1)
    d.halt()
    img = compile_desc(d)
    s = Script(img, (BREAK, 260, eng))
    s.free += 500
    s.add(HALT, 0)
    rep = play(img, eng, s)
    et = mine(rep, eng)
    assert [pc for _, pc in et.stops] == [259] and et.halted, et.stops
    await cosim(dut, rep, rep.trace.engines[0].role)


# ---------------------------------------------------------------- DBG_STEP
def every_img():
    """One of each instruction, but FZ, for the engine that plays b."""
    d = desc("every")
    x = d.line("x", "od", owner="b", idle=1)
    y = d.line("y", owner="b", idle=1)
    p = d.profile("P", nom=30, min=0, max=INF)
    d.li("r1", 0x1234)
    d.crc_reset()
    d.crc_feed("r1", 16)
    d.crc_get("r2")
    d.push("r2")
    d.pop("r3")
    d.mark(7, irq=True)
    with d.only("b"):
        d.raw_set(x, 0)
        d.raw_get("r4", x)
        d.raw_rel(x)
    d.raw_delay(9)
    d.raw_evt("r5", 0)
    d.cond("fall", y, owner="b", prof=p)
    with d.only("b"):
        d.br("t", cond="to")
        d.nop()
        d.label("t")
    d.hold(y, 1, owner="b", prof=p)
    d.xfer(4, d.lane("L", x), owner="b", prof=p, src="r1", dst="r6")
    with d.only("a"):
        d.nop()
    with d.only("b"):
        d.raw_jpin(y, 1, "u")
        d.nop()
        d.label("u")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_step(dut, eng):
    """A program stepped from its first instruction to its HALT, then one step more, which runs nothing
    and is no error. The gaps vary, so steps start on both phases."""
    img = every_img()
    s = Script(img, (HALT, 1 << eng))
    n = 0
    while n < 200:   # every_img's path is far shorter
        s.add(STEP, 1 << eng, gap=n % 3)
        n += 1
        rep = play(img, eng, s, role=B, tx=[0xBEEF])
        if mine(rep, eng).halted:
            break
    else:
        raise AssertionError("no HALT in 200 steps")
    s.add(STEP, 1 << eng)
    rep = play(img, eng, s, role=B, tx=[0xBEEF])
    et = mine(rep, eng)
    assert len(et.starts) == n == len(et.stops) and et.regs[3] == 0xBEEF and not rep.trace.host_err, (n, et.stops)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_step_session(dut, eng):
    """Steps, breakpoints and resumes together: a step onto a breakpoint, and a step off
    one into a long timed step, where DBG_HALT is cleared: the engine goes on without a stop."""
    img = inside_img("hold")
    s = Script(img, (BREAK, 2, eng))
    s.add(STEP, 1 << eng)            # runs 2, stops at 3
    s.add(BREAK, 4, eng)
    s.add(STEP, 1 << eng)            # runs 3, stops at 4, on the breakpoint
    s.add(STEP, 1 << eng)            # off it
    s.add(HALT, 0, gap=500)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    assert [pc for _, pc in et.stops] == [1, 2, 3] and et.halted, et.stops
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
async def test_step_both(dut):
    """One DBG_STEP write steps both engines, or the one it names; one that runs is refused without the other."""
    img = loop_img()
    s = Script(img, (HALT, 3))
    for v in (3, 3, 1, 2, 3, 2):
        s.add(STEP, v)
    s.add(HALT, 2)
    s.add(CHECK, None)
    s.add(STEP, 3)       # engine 0 runs: host_err, and engine 1 steps all the same
    s.add(CHECK, None)
    rep = play(img, 1, s)
    assert len(rep.trace.engines[1].starts) == 6 and rep.trace.engines[0].halted and rep.trace.errs_read == [False, True]
    await cosim(dut, rep, B)


# ---------------------------------------------------------------- DBG_EXEC
def exec_words(eng):
    """Every kind of instruction DBG_EXEC runs, on the lines of `every_img`."""
    return [word(Op.LI, rd=1, ra=0, sub=0, operand=0x55), add(1, 3), word(Op.NOP), *[word(Op.PUSH, ra=1)] * 8,   # the last finds RX full
            word(Op.POP, rd=2), word(Op.MARK, operand=5), word(Op.MARK, operand=6, flags=F_IRQ),
            raw(RawOp.SET, 0, operand=0), raw(RawOp.GET, 0, rd=3), raw(RawOp.REL, 0), raw(RawOp.GET, 0, rd=4),
            raw(RawOp.SET, 1, operand=0), raw(RawOp.EVT, rd=5, operand=0x3F),
            word(Op.CRC, sub=int(CrcOp.RESET)), word(Op.CRC, sub=int(CrcOp.FEED), ra=1, operand=11),
            word(Op.CRC, sub=int(CrcOp.GET), rd=6)] + (
                [] if eng else [word(Op.FZ, sub=int(FzOp.NEXT), rd=1), word(Op.FZ, sub=int(FzOp.TOK), ra=1)])


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES, where=["break", "halt"])
async def test_exec(dut, eng, where):
    """Each kind of instruction DBG_EXEC runs, on an engine stopped in mid-program (the program then goes
    on as if they were part of it), and on one its HALT stopped. PC and NOW stay."""
    img = every_img()
    s = Script(img, (BREAK, 6, eng)) if where == "break" else Script(img)
    s.free += 0 if where == "break" else 300
    words = exec_words(eng)
    for w in words:
        s.add(EXEC, w, eng)
    s.add(HALT, 0)
    if where == "halt":
        s.add(STEP, 1 << eng)     # it is halted with its DBG_HALT bit 0: nothing to run, and no error
    rep = play(img, eng, s, role=B, tx=[0xBEEF, 0xCAFE])
    et = mine(rep, eng)
    assert et.halted and not rep.trace.host_err and et.regs[2] == 0xCAFE and et.tx_left == 0, (et.regs, et.events)
    assert [ev.measured for ev in et.events if ev.irq] == [6]
    await cosim(dut, rep, rep.trace.engines[0].role)


def refused_words(eng):
    timed = dict(owner=Owner.P1, prof=0)
    return {"cond": word(Op.COND, line=1, operand=cond_operand(CondKind.FALL), **timed),
            "hold": word(Op.HOLD, line=1, operand=0, **timed),
            "xfer": word(Op.XFER, line=0, operand=xfer_operand(1, 0, 0), **timed),
            "br": word(Op.BR, sub=int(BrCond.ALWAYS), operand=0), "role_if": word(Op.ROLE_IF, operand=0),
            "halt": word(Op.HALT), "delay": raw(RawOp.DELAY, operand=4), "jpin": raw(RawOp.JPIN, 1, operand=0),
            "pop": word(Op.POP, rd=2), "free": 25 << 27, "alu12": 2 << 27 | 12 << 17,
            "prof": word(Op.PROF, sub=7, ra=1)} | ({"fz": word(Op.FZ, sub=int(FzOp.NEXT), rd=1)} if eng else {})


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_exec_refused(dut, eng):
    """Each kind of instruction DBG_EXEC doesn't run does nothing and sets host_err, which the host reads and
    clears after each; one it does run leaves it 0. A DBG_EXEC and a DBG_STEP of a running engine are refused too."""
    d = desc("refused")
    x = d.line("x", "od", owner="b", idle=1)
    d.line("y", owner="b", idle=1)
    d.lane("L", x)
    loop(d, 300)
    img = compile_desc(d)
    bad = refused_words(eng)
    s = Script(img, (BREAK, 4, eng))
    for w in [add(1, 1), *bad.values(), add(1, 2)]:
        s.add(EXEC, w, eng)
        s.add(CHECK, None)
    s.add(BREAK, None, eng)
    s.add(HALT, 0)
    for op, value in ((EXEC, add(1, 0x100)), (STEP, 1 << eng)):
        s.add(op, value, eng)
        s.add(CHECK, None)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    assert rep.trace.errs_read == [False, *(True for _ in bad), False, True, True], rep.trace.errs_read
    assert et.halted and len(et.stops) == 1 and et.regs[1] == 303 and s.out[-1].tick < et.cycle_tick[et.halt_cycle]
    await cosim(dut, rep, rep.trace.engines[0].role)


# ---------------------------------------------------------------- open-drain let-go
def letgo_img(cpha, ldelay, own):
    """`own`: a drives OD data on its own clock; else b drives it on a's clock, whose half period is 200.
    Then the driver has a NOP to stop at, and a clocks two bits more, which b's side follows."""
    d = desc("lg")
    sck = d.line("sck", owner="a", idle=0)
    dat = d.line("d", "od", owner="a" if own else "b", idle=1)
    x = d.line("x", owner="a", idle=1)
    h = d.profile("H", nom=200, min=0, max=INF)
    lane = d.lane("L", dat, clk=sck, cpol=0, cpha=cpha, ldelay=ldelay)
    d.nop()
    d.xfer(2, lane, owner="a" if own else "b", prof=h, src="zero", dst="r1")
    d.nop()                                       # the stop
    d.nop()
    if own:
        d.raw_delay(60)
    else:
        with d.only("a"):
            for _ in range(3):
                d.raw_delay(150)
                d.raw_set(sck, 1)
                d.raw_delay(150)
                d.raw_set(sck, 0)
    d.cond("fall", x, owner="a", prof=d.profile("P", nom=600, min=0, max=INF))
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(case=["count", "edge", "drive", "rel", "own_edge"], eng=ENGINES)
async def test_letgo(dut, case, eng):
    """A stop while an open-drain data line is held (isa §4.3, architecture §5). `count`: the release's
    ldelay count is frozen and goes on after the resume. `edge`: the clock's launching edge comes during the stop and is
    missed: the line stays held to the next one. `drive`: a RAW SET 0 through DBG_EXEC cancels the
    release. `rel`: a RAW REL releases the line. `own_edge`: a clock edge made with DBG_EXEC releases
    nothing, nor does it after the resume; RAW REL does."""
    own = case == "own_edge"
    img = letgo_img(cpha=0 if case in ("count", "drive") else 1, ldelay=15 if case in ("count", "drive") else 3, own=own)
    s = Script(img, (BREAK, 2, eng))
    if case == "drive":
        s.free += 700
        s.add(EXEC, raw(RawOp.SET, 1, operand=0), eng)
    elif case == "rel":
        s.free += 700
        s.add(EXEC, raw(RawOp.REL, 1), eng)
    elif own:
        s.free += 700
        s.add(EXEC, raw(RawOp.SET, 0, operand=1), eng)
        s.add(EXEC, raw(RawOp.SET, 0, operand=0), eng)
    s.add(HALT, 0, gap=0 if own or case in ("drive", "rel") else 1000)
    if own:
        s.add(HALT, 1 << eng)
        s.free += 700
        s.add(EXEC, raw(RawOp.REL, 1), eng)
        s.add(HALT, 0)
    rep = play(img, eng, s, role=A if own else B)
    et = mine(rep, eng)
    (a, b), = et.frozen[:1]
    held = [r for r in low_runs(et.drives, 1) if r[0] < a]
    end = held[-1][1]
    rises = [t for t in rep.trace.wire_edges[0][1::2]]
    if case == "count":
        assert b + 5 < end < b + 20, (et.frozen, held)
    elif case == "edge":
        assert any(a < t < b for t in rises) and any(t > b and t < end < t + 10 for t in rises), (et.frozen, held, rises)
    elif case == "drive":
        assert end == len(et.drives) or end > b + 200, (et.frozen, held)
    elif case == "rel":
        assert a < end < b, (et.frozen, held)
    else:
        assert any(a < t < b for t in rises) and end > b + 200 and end < len(et.drives), (et.frozen, held)
    await cosim(dut, rep, rep.trace.engines[0].role)


# ---------------------------------------------------------------- the bus detector
def bus_img(confirm, kind=BusKind.I2C):
    """a makes a START 360 ticks in (SDA falls, or CS on SELECT); b loops, then reads the event register. The bus goes in after
    the compiler, which wants a START to be a step."""
    d = desc("bus")
    scl = d.line("scl", "od", owner="a", idle=1)
    sda = d.line("sda", "od", owner="a", idle=1)
    with d.only("a"):
        d.raw_delay(360)
        d.raw_set(sda, 0)
        d.raw_delay(2000)
    with d.only("b"):
        d.li("r0", 190)
        d.label("w")
        d.alu("sub", "r0", "r0", 1)
        d.br("w", cond="nz", reg="r0")
        d.raw_evt("r1", 0)
        d.raw_delay(100)
        d.raw_evt("r2", 0)
    d.halt()
    return replace(compile_desc(d, check_timing=False), bus=BusCfg(kind, sda.index, scl.index, confirm))


@cocotb.test(skip=SKIP)
@cocotb.parametrize(case=["pending", "select", "missed"], eng=ENGINES)
async def test_detector(dut, case, eng):
    """The START/STOP detector freezes with the engine (isa §4.0). `pending`: the stop comes in a START's
    confirm window, whose count goes on after the resume; `select`: on that bus. `missed`: the START's edge comes during the
    stop, and is never seen."""
    img = bus_img(120, BusKind.SELECT if case == "select" else BusKind.I2C)
    s = Script(img)
    s.add(HALT, 1 << eng, gap=40 if case == "missed" else 130)
    s.add(HALT, 0)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    fall, (a, b) = rep.trace.wire_edges[1][0], et.frozen[0]
    if case != "missed":
        assert fall + 3 < a < fall + 120 and [k for _, k in et.bus_events] == ["START"], (fall, et.frozen)
        assert et.cycle_tick[et.bus_events[0][0]] > b
    else:
        assert a < fall < b and not et.bus_events, (fall, et.frozen, et.bus_events)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_anchor(dut, eng):
    """A stop between a START's confirmation and the COND START that takes it: the anchor is where it was in
    the engine's time (isa §4.0, §4.7), so `tb` and MEAS are too."""
    d = desc("anchor")
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=8)
    p = d.profile("P", nom=40, min=0, max=INF)
    with d.only("b"):
        d.raw_delay(1200)
    d.cond("start", owner="a", prof=p, meas="r1")
    d.hold(cs, 0, owner="a", prof=p)
    d.halt()
    img = compile_desc(d, check_timing=False)
    s = Script(img)
    s.add(HALT, 1 << eng)
    s.add(HALT, 0, gap=900)
    rep, free = play(img, eng, s, role=B), mine(play(img, eng, Script(img), role=B), eng)
    et = mine(rep, eng)
    assert et.stops and et.cycle_tick[et.bus_events[0][0]] < et.frozen[0][0] and et.regs == free.regs and et.regs[1], (et.frozen, et.bus_events)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_timeout_kept(dut, eng):
    """A stop between a COND that timed out and its BR TO: the timeout flag stays, and the branch is taken."""
    d = desc("to")
    x = d.line("x", owner="a", idle=1)
    with d.only("a"):
        d.raw_delay(900)
    d.cond("fall", x, owner="a", prof=d.profile("P", nom=20, min=0, max=20))
    with d.only("b"):
        d.br("t", cond="to")
        d.li("r1", 1)
        d.label("t")
    d.li("r2", 1)
    d.halt()
    img = compile_desc(d, check_timing=False)
    at = next(pc for pc, ins in enumerate(img.instrs()) if ins.op == Op.BR)
    s = Script(img, (BREAK, at, eng))
    s.add(HALT, 0)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    assert "TIMEOUT" in kinds(et) and len(et.stops) == 1 and et.halted and et.regs[1:3] == [0, 1], (et.stops, et.regs)
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(eng=ENGINES)
async def test_window_kept(dut, eng):
    """A stop between a followed HOLD and the CHK'd XFER after it: the window added up since the anchor stays
    (isa §4.1), so an edge inside it, early in the engine's time by the stop's length, is no violation."""
    d = desc("window")
    x = d.line("x", owner="a", idle=1)
    d.cond("fall", x, owner="a", prof=d.profile("F", nom=200, min=0, max=INF))
    p = d.profile("H", nom=900, min=300, max=1500)
    d.hold(x, 0, owner="a", prof=p)
    d.xfer(1, d.lane("X", x), owner="a", prof=p, src="ones", dst="r1", check=True)
    d.halt()
    img = compile_desc(d, check_timing=False)
    s = Script(img, (BREAK, 2, eng))
    s.free += 700
    s.add(HALT, 0)
    rep = play(img, eng, s, role=B)
    et = mine(rep, eng)
    (a, b), = et.frozen
    fall, rise = rep.trace.wire_edges[0][:2]
    assert b < rise and 300 < rise - fall - (b - a) < 900 - 100 and et.regs[1] == 1 and not et.events, (et.frozen, et.events)
    await cosim(dut, rep, rep.trace.engines[0].role)


# ---------------------------------------------------------------- CRC and CODEC state
def crc_img(width, poly, lsb_first=False):
    d = desc("crc")
    d.line("l", owner="a", idle=1)
    d.crc(width, poly, 0, 0, lsb_first)
    d.li("r1", 0xD3C5)
    d.crc_reset()
    d.crc_feed("r1", 16)
    d.nop()                       # 3: the stop
    d.crc_get("r2")
    d.crc_feed("r1", 9)
    d.crc_get("r3")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=SKIP)
@cocotb.parametrize(case=["kept", "restored", "narrower", "exec", "lsb_first"], eng=ENGINES)
async def test_crc_state(dut, case, eng):
    """The CRC state across a stop (isa §4.4). `kept`: as it was. `restored`: the host narrows the width and widens
    it again before the resume, stopped at a CRC op, with a DBG_EXEC of no CRC op between: still as it was. `narrower`: the host narrows the width
    while no engine runs, and the resume cuts the state to it. `exec`: a GET and a FEED through DBG_EXEC read the
    state under the new width before any resume. `lsb_first`: `narrower`, in the other bit order."""
    lsb = case == "lsb_first"
    wide, narrow = crc_img(16, 0x8005, lsb), crc_img(5, 0x05, lsb)
    s = Script(wide, (HALT, 3), (BREAK, 4 if case == "restored" else 3, eng))
    s.add(HALT, 2 >> eng)            # this engine runs to the breakpoint; the other never starts
    if case != "kept":
        s.add(LOAD, narrow, gap=40)
    if case == "restored":
        s.add(EXEC, add(5, 1), eng)
        s.add(LOAD, wide)
    if case == "exec":
        s.add(EXEC, word(Op.CRC, sub=int(CrcOp.GET), rd=4), eng)
        s.add(EXEC, word(Op.CRC, sub=int(CrcOp.FEED), ra=1, operand=5), eng)
    s.add(HALT, 0)
    rep = replay([EngineSpec(wide, A), EngineSpec(wide, B, phase=1, engine=1)], 0, engine1=1, debug=s.out)
    et = mine(rep, eng)
    assert et.halted and len(et.stops) == 2, et.stops
    ref = mine(replay([EngineSpec(wide, A), EngineSpec(wide, B, phase=1, engine=1)], 0, engine1=1), eng).regs[2]
    if case in ("narrower", "lsb_first"):
        assert ref > 0x1F and et.regs[2] == ref & 0x1F, (hex(ref), et.regs)
    elif case in ("kept", "restored"):
        assert et.regs[2] == ref
    else:
        assert et.regs[4] == ref & 0x1F
    await cosim(dut, rep, A)


def codec_img(stuff_n, P=300, reset="cond"):
    """An XFER that leaves the lane's run at 4, one that goes on with it, then a HOLD, or a HOLD and a
    COND, and one XFER more."""
    d = desc("codec")
    ln = d.line("c", owner="a", idle=1)
    lane = d.lane("C", ln, nrzi=True, stuff_n=stuff_n)
    bit = d.profile("B", nom=P, min=0, max=INF)
    d.li("r1", 0b1110)
    d.cond("fall", ln, owner="a", prof=bit)
    d.hold(ln, 0, owner="a", prof=bit)
    d.xfer(4, lane, owner="a", prof=bit, src="r1", dst="r2")
    d.nop()                       # 4
    d.xfer(4, lane, owner="a", prof=bit, src="ones", dst="r3")
    d.nop()                       # 6
    d.hold(ln, 0, owner="a", prof=bit)
    if reset == "cond":
        d.cond("rise", ln, owner="a", prof=bit)
    d.xfer(4, lane, owner="a", prof=bit, src="ones", dst="r4")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=SKIP or not CODEC)
@cocotb.parametrize(role=[A, B], eng=ENGINES)
async def test_codec_state(dut, role, eng):
    """A stop between two XFERs of a CODEC lane (isa §4.10), as its owner and as a follower: the lane's
    level and run stay, so the next XFER's stuffing goes on from them."""
    img = codec_img(6, P=700)
    s = Script(img, (BREAK, 4, eng))
    s.free += 3700
    s.add(HALT, 0)
    rep = play(img, eng, s, role=role)
    et = mine(rep, eng)
    assert len(et.stops) == 1 and et.halted, (et.stops, et.starts)
    n = [r for r in et.records if r.op == "XFER"]
    assert n[1].tb - n[0].tb == 5 * 700 and n[1].value == 0xF, n   # a stuffed slot: the run went on
    await cosim(dut, rep, rep.trace.engines[0].role)


@cocotb.test(skip=SKIP or not CODEC)
@cocotb.parametrize(reset=["cond", "hold"], stuff_n=[3, 7])
async def test_codec_fields_changed(dut, reset, stuff_n):
    """The host changes a CODEC lane's `stuff_n` under DBG_HALT, and the program runs a COND or a HOLD on
    its data line before the lane's next XFER, as architecture §5 asks (verification.md's plan row)."""
    img, new = codec_img(6, reset=reset), codec_img(stuff_n, reset=reset)
    s = Script(img, (BREAK, 6, 0))
    s.free += 3600
    s.add(LOAD, new)
    s.add(HALT, 0)
    rep = replay([EngineSpec(img, A)], 0, debug=s.out)
    et = rep.trace.engines[0]
    last = [r for r in et.records if r.op == "XFER"][-1]
    assert len(et.stops) == 1 and et.halted and last.value == 0xF, et.stops
    await cosim(dut, rep, A)


# ---------------------------------------------------------------- random programs, random commands
RUNS = int(os.environ.get("COSIM_RANDOM_DEBUG", "24"))
DRAWS = 100   # a random draw that finds nothing in this many tries fails, rather than hang
FAMILIES = ["lines", "i2c", "spi", "crc"]


def draw_exec(rng, img: Image, eng: int) -> int:
    """A random instruction word: one in eight any bits at all, the rest mostly ones DBG_EXEC runs."""
    if rng.random() < 0.125:
        return rng.getrandbits(32)
    line, rd, ra = rng.randrange(len(img.lines)), rng.randrange(8), rng.randrange(8)
    return rng.choice([
        word(Op.ALU, rd=rd, ra=ra, sub=rng.randrange(10), operand=rng.randrange(0x1000)),
        word(Op.PUSH, ra=ra), word(Op.POP, rd=rd), word(Op.MARK, operand=rng.randrange(0x1000), flags=rng.choice([0, F_IRQ])),
        raw(RawOp.SET, line, operand=rng.randrange(2)), raw(RawOp.REL, line), raw(RawOp.GET, line, rd=rd),
        raw(RawOp.EVT, rd=rd, operand=rng.randrange(0x40)),
        word(Op.CRC, sub=rng.randrange(3), rd=rd, ra=ra, operand=rng.randrange(16)),
        raw(RawOp.DELAY, operand=3), word(Op.BR, sub=rng.randrange(5), operand=0)])


def random_debug(rng, rep: Replay, n: int = 9) -> Replay:
    """`rep`'s program again, with up to `n` debugger writes drawn one by one: what each may be depends on whether
    the model's engine is stopped when it lands. Draws the model refuses (its docstrings say
    which: two writers of a push-pull line, a race the spec leaves open) are drawn again."""
    chip = rep.chip
    pcs = [sorted({pc for pc, _ in rep.trace.engines[i].starts}) for i in chip]
    ends = [rep.trace.engines[i].cycle_tick[now] for i in chip for _, now in rep.trace.engines[i].starts]

    def run(script):
        return replay(rep.specs, rep.engine, glitches=rep.glitches, tx=rep.host_tx, engine1=rep.engine1,
                      debug=script.out, max_ticks=400_000)
    for _ in range(DRAWS):
        before = [(BREAK, rng.choice(pcs[c]), c) for c in range(len(chip)) if rng.random() < 0.6]
        if rng.random() < 0.3 or not before:
            before.append((HALT, rng.randrange(1, 1 << len(chip))))
        s = Script(rep.image, *before)
        try:
            best = run(s)
            break
        except ValueError:
            continue
    else:
        raise AssertionError(f"the model refused {DRAWS} opening scripts in a row")
    tries = 0
    while len(s.out) - len(before) < n and tries < 60:
        tries += 1
        c = rng.randrange(len(chip))
        et = best.trace.engines[chip[c]]
        soon = et.stopped or any(b > s.free for _, b in et.frozen)
        gap = rng.choice([0, 1, 2, 3, rng.randrange(40), rng.randrange(max(1, max(ends) // 2))])
        x = rng.random()
        other = sum(best.trace.engines[i].dbg_halt << k for k, i in enumerate(chip) if k != c)
        if soon:
            op, value = ((HALT, other) if x < 0.3 else (STEP, 1 << c) if x < 0.6
                         else (EXEC, draw_exec(rng, rep.image, c)) if x < 0.85 else (BREAK, rng.choice(pcs[c] + [None])))
        else:
            op, value = ((HALT, other | 1 << c) if x < 0.5 else (BREAK, rng.choice(pcs[c])) if x < 0.95
                         else (STEP, 1 << c))
        new = Script(rep.image)
        new.out, new.free = list(s.out), s.free
        new.add(op, value, c, gap)
        try:
            got = run(new)
            check_debug(got)
        except ValueError:
            continue
        s, best = new, got
        if all(best.trace.engines[i].halted for i in chip):
            break
    return best


@cocotb.test(skip=SKIP)
@cocotb.parametrize(k=list(range(RUNS)))
async def test_random_debug(dut, k):
    """A random program of the compiler (emu/gen: the lines, i2c, spi and crc families; on k mod 3 = 2 both
    parties on the chip) under a random debugging session (`random_debug`). COSIM_RANDOM_DEBUG sets the count."""
    rng = random.Random(f"debug {SEED_BASE} {k}")
    both, j = k % 3 == 2, k
    for _ in range(DRAWS):
        family = FAMILIES[j // 3 % 4]
        if both:
            r, rep, _ = random_both_case(j, family, base=120_000)
        else:
            r, rep, _ = random_case(j, family, base=120_000)
        rep = random_debug(rng, rep)
        stops = sum(len(rep.trace.engines[i].stops) for i in rep.chip)
        if stops and any(d.tick > 0 for d in rep.debug):
            break
        j += 1000
    else:
        raise AssertionError(f"no session with a stop in {DRAWS} draws")
    dut._log.info(f"recipe {r.seed} ({family}{', both engines' if both else ''}): {stops} stops, "
                  + ", ".join(f"{d.tick} {d.op.value} {d.value} e{d.engine}" for d in rep.debug))
    await cosim(dut, rep, rep.trace.engines[rep.engine].role, sample2=family == "spi")


@cocotb.test(skip=SKIP)
async def test_no_invariant_fired_debug(dut):
    """Last in the module: test_cosim.py's check of tb.v's always-on invariants, over these tests."""
    await test_cosim.test_no_invariant_fired.func(dut)
