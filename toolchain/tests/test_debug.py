"""The debugger's commands on the model (architecture §5): DBG_HALT, BREAK_PC, DBG_STEP, DBG_EXEC.
The expected cycles are the spec's: an untimed instruction costs U, a resume or a step 2 cycles."""
import pytest

from emu.compiler import compile_desc
from emu.cosim import replay
from emu.desc import Description
from emu.isa import INF, AluOp, CrcOp, Instr, Op, RawOp, Role, U, encode
from emu.model.system import Debug, DebugOp, EngineSpec

HALT, STEP, BREAK, EXEC, LOAD, CHECK = DebugOp.HALT, DebugOp.STEP, DebugOp.BREAK, DebugOp.EXEC, DebugOp.LOAD, DebugOp.CHECK


def ladder(n=8, **crc):
    """Instruction k adds 1 << k to r1, then HALT: r1 says which ones ran."""
    d = Description("ladder", parties=("a", "b"))
    d.line("l", "od", owner="a", idle=1)
    d.line("p", owner="a", idle=1)
    if crc:
        d.crc(**crc)
    for k in range(n):
        d.alu("add", "r1", "r1", 1 << k)
    d.halt()
    return compile_desc(d)


def run(img, *debug, tx=()):
    rep = replay([EngineSpec(img, Role.P0)], 0, debug=list(debug), tx={0: list(tx)})
    return rep.trace.engines[0], rep


def word(op, **kw):
    return encode(Instr(op, **kw))


@pytest.mark.parametrize("pc", [0, 3, 8])
def test_break_stops_before_and_a_resume_costs_two(pc):
    et, _ = run(ladder(), Debug(0, BREAK, pc), Debug(100, HALT, 0))
    at = 2 + U * pc                                   # when the instruction would have started
    assert et.stops == [(at + 1, max(pc - 1, 0))]     # time runs to the end of the boundary's cycle
    assert et.frozen == [(at + 1, 103)]               # cleared in 100: seen in 101, refetched in 102
    assert dict(et.starts)[pc] == at + 2 and et.halt_cycle == 2 + U * 8 + 2 and et.regs[1] == 0xFF


@pytest.mark.parametrize("tick", [5, 6, 7, 8])
def test_halt_stops_at_the_next_boundary(tick):
    """Written in tick t, seen from t + 1: the instruction of an even t + 1 doesn't start."""
    et, _ = run(ladder(), Debug(tick, HALT, 1))
    assert et.stopped and et.dbg_halt and not et.halted
    boundary = tick + 1 + (tick + 1) % 2
    assert et.frozen[0][0] == boundary + 1 and et.starts[-1][1] == boundary - U


def test_a_cleared_halt_before_the_boundary_does_nothing():
    d = Description("delay", parties=("a", "b"))
    d.raw_delay(50)
    d.halt()
    et, _ = run(compile_desc(d), Debug(5, HALT, 1), Debug(20, HALT, 0))
    assert not et.stops and et.halt_cycle == 52


def test_step_runs_one_at_two_cycles_more():
    et, rep = run(ladder(), Debug(0, HALT, 1), *(Debug(100 * k, STEP, 1) for k in range(1, 5)))
    assert [pc for _, pc in et.stops] == [0, 0, 1, 2, 3] and et.regs[1] == 0xF and et.stopped
    assert [now for _, now in et.starts] == [2 + 2 + k * (U + 2) for k in range(4)] and not rep.trace.host_err


def test_a_step_onto_a_breakpoint_and_off_it():
    et, _ = run(ladder(), Debug(0, HALT, 1), Debug(0, BREAK, 1), Debug(100, STEP, 1), Debug(200, STEP, 1),
                Debug(300, HALT, 0))
    assert [pc for _, pc in et.stops] == [0, 0, 1] and et.halted and et.regs[1] == 0xFF


def test_step_and_exec_of_a_running_engine_are_refused():
    d = Description("delay", parties=("a", "b"))
    d.raw_delay(500)
    d.halt()
    for op, value in ((STEP, 1), (EXEC, word(Op.ALU, rd=1, sub=int(AluOp.ADD), operand=1))):
        et, rep = run(compile_desc(d), Debug(100, op, value))
        assert rep.trace.host_err and et.halt_cycle == 502 and et.regs[1] == 0
    et, rep = run(ladder(), Debug(100, STEP, 1))      # one its HALT stopped has nothing to run
    assert not rep.trace.host_err and et.halted


def test_exec_changes_what_the_instruction_does_and_nothing_else():
    et, rep = run(ladder(), Debug(0, BREAK, 4),
                  Debug(500, EXEC, word(Op.ALU, rd=1, ra=1, sub=int(AluOp.ADD), operand=0x100)),
                  Debug(1000, EXEC, word(Op.POP, rd=2)), Debug(1500, EXEC, word(Op.PUSH, ra=1)),
                  Debug(2000, EXEC, word(Op.RAW, ra=1, sub=int(RawOp.SET), operand=0)), Debug(2500, HALT, 0), tx=[7])
    assert et.regs[1] == 0x1FF and et.regs[2] == 7 and et.rx == [0x10F] and not rep.trace.host_err
    assert et.drives[2000][1] == 1 and et.drives[2001][1] == 0
    assert et.halt_cycle == 2 + U * 8 + 2 and len(et.starts) == 9


@pytest.mark.parametrize("w", [word(Op.HALT), word(Op.BR, operand=0), word(Op.ROLE_IF), word(Op.POP, rd=1),
                               word(Op.RAW, sub=int(RawOp.DELAY), operand=9), word(Op.RAW, sub=int(RawOp.JPIN)),
                               word(Op.COND), word(Op.HOLD), word(Op.XFER), 25 << 27, 2 << 27 | 12 << 17])
def test_exec_refuses(w):
    free, _ = run(ladder())
    et, rep = run(ladder(), Debug(0, BREAK, 4), Debug(500, EXEC, w), Debug(700, HALT, 0))
    assert rep.trace.host_err and et.regs == free.regs and et.halt_cycle == free.halt_cycle + 2 and not et.events


def test_the_let_go_waits_out_a_stop():
    """isa §4.3's release, ldelay after the last edge, comes the stop's length later."""
    def go(*debug):
        d = Description("lg", parties=("a", "b"))
        sck = d.line("sck", owner="a", idle=0)
        dat = d.line("d", "od", owner="b", idle=1)
        d.nop()
        d.xfer(2, d.lane("L", dat, clk=sck, cpol=0, cpha=0, ldelay=15), owner="b",
               prof=d.profile("H", nom=40, min=0, max=INF), src="zero")
        d.nop()
        d.raw_delay(40)
        d.halt()
        img = compile_desc(d, check_timing=False)
        et = replay([EngineSpec(img, Role.P1), EngineSpec(img, Role.P0)], 0, debug=list(debug)).trace.engines[0]
        return et, [t for t in range(1, len(et.drives)) if et.drives[t - 1][1] == 0 and et.drives[t][1] is None]
    (_, (free,)), (et, (held,)) = go(), go(Debug(0, BREAK, 2), Debug(400, HALT, 0))
    (a, b), = et.frozen
    assert a < free < b and held == free + (b - a)


def test_a_resume_cuts_the_crc_to_the_width_the_host_wrote():
    wide, narrow = (ladder(width=w, poly=p, init=i) for w, p, i in ((16, 0x8005, 0xFFFF), (5, 5, 0)))
    s = [Debug(0, BREAK, 2), Debug(500, EXEC, word(Op.CRC, sub=int(CrcOp.RESET)))]
    whole = run(wide, *s)[0].crc
    assert whole > 0x1F
    assert run(wide, *s, Debug(600, LOAD, narrow))[0].crc == whole                 # not before the resume
    assert run(wide, *s, Debug(600, LOAD, narrow), Debug(700, HALT, 0))[0].crc == whole & 0x1F
    back = Debug(600, LOAD, narrow), Debug(650, EXEC, word(Op.NOP)), Debug(680, LOAD, wide), Debug(700, HALT, 0)
    assert run(wide, *s, *back)[0].crc == whole                                    # nor by a DBG_EXEC of no CRC op


def test_host_err_is_sticky_until_the_host_clears_it():
    _, rep = run(ladder(), Debug(0, BREAK, 4), Debug(500, EXEC, word(Op.HALT)), Debug(510, EXEC, word(Op.NOP)),
                 Debug(520, CHECK, None), Debug(530, CHECK, None), Debug(700, HALT, 0))
    assert rep.trace.errs_read == [True, False] and not rep.trace.host_err


def test_tables_are_written_only_while_no_engine_runs():
    with pytest.raises(ValueError, match="while an engine runs"):
        run(ladder(), Debug(3, LOAD, ladder()))


def test_a_clear_that_meets_a_break_is_refused():
    """The spec doesn't say whether a DBG_HALT write or a break landing with it wins."""
    at = 2 + U * 4
    for tick in (at, at + 1):
        with pytest.raises(ValueError, match="which wins"):
            run(ladder(), Debug(0, BREAK, 4), Debug(tick, HALT, 0))
    assert run(ladder(), Debug(0, BREAK, 4), Debug(at + 2, HALT, 0))[0].frozen == [(at + 1, at + 5)]
