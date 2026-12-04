"""Bring-up layer 6 (architecture §5): engine 1, and LOOPBACK between the two engines.

Both engines run one image (isa §2); ROLE_IF splits it by role. Engine 1's own cycles are ph = 1,
so one RUN write starts it 1 clk after engine 0 (isa §4.0). Times below are engine 0's `now`
unless stated; engine 1's `now` is engine 0's minus 1."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import (BrCond, CondKind, Dst, F_ABORT, Instr, Op, Owner, RawOp, Role, Src, cond_operand, encode,
                     li, role_if_operand, xfer_operand)

from chip import (COL1, E_EVT, E_HALTED, E_NOW, E_PC, E_ROLE, E_STATUS, E_VIOL, ENG0, FIFOS_EMPTY, LOOPBACK,
                  PIN_CTRL, RUN, Host, eng_read, get_reg, line_byte, reset, set_reg, wait_halted, write_tables)

GL = os.environ.get("GATES") == "yes"
if not GL:
    from emu.compiler import compile_desc
    from emu.desc import Description
    from emu.model.system import EngineSpec, System
HALT = Instr(Op.HALT)
UNUSED = [line_byte(i, od=True, owner=2, idle=1) for i in range(8)]
PP0 = line_byte(0, od=False, owner=0, idle=1)   # pin 0, push-pull, owned by P0
K_TIMEOUT = 2


def words(prog):
    return [i if isinstance(i, int) else encode(i) for i in prog]


def lines_with(**cfg):
    t = list(UNUSED)
    for k, v in cfg.items():
        t[int(k[1:])] = v
    return t


def role_if(roles, count):
    return Instr(Op.ROLE_IF, operand=role_if_operand(sum(1 << int(r) for r in roles), count))


async def run_both(host, prog, roles=(0, 1), lines=None, profs=None, lanes=None, abort_pc=None, ctrl=0):
    """Stop both engines, load one image, set each engine's role, then start both with one RUN."""
    await host.write(RUN, [0])
    await write_tables(host, profs, lanes, abort_pc)
    if lines is not None:
        await host.write(0x0430, list(lines))
    await host.write_words(COL1, words(prog))
    for e, r in enumerate(roles):
        await host.write(ENG0 + 0x100 * e + E_ROLE, [r])
    await host.write(PIN_CTRL, [ctrl])
    await host.write(RUN, [3])


async def wait_both(host):
    await wait_halted(host, 0)
    await wait_halted(host, 1)


@cocotb.test()
async def test_engine1_alone(dut):
    """Engine 1 has its own registers and RUN bit: RUN = 2 starts only it."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL1, words([li(5, 0x5151), HALT]))
    await host.write(RUN, [2])
    await wait_halted(host, 1)
    assert await get_reg(host, 5, eng=1) == 0x5151
    assert await eng_read(host, E_NOW, 3, eng=1) == 4
    assert await eng_read(host, E_STATUS, 1, eng=0) == FIFOS_EMPTY   # engine 0 never ran
    assert await get_reg(host, 5, eng=0) == 0
    await set_reg(host, 6, 0x6666, eng=1)
    assert await get_reg(host, 6, eng=1) == 0x6666 and await get_reg(host, 6, eng=0) == 0


@cocotb.test()
async def test_loopback_uart(dut):
    """LOOPBACK: engine 0 (P0) sends a UART frame on L0 and engine 1 (P1) receives it on-chip
    (no pad is driven). P0: DELAY, start bit, 8 data bits, stop bit; P1: COND FALL, HOLD,
    XFER into r2, HOLD. P = 20; both use the same image, split by ROLE_IF."""
    p1 = [Instr(Op.COND, owner=Owner.P0, line=0, prof=0, operand=cond_operand(CondKind.FALL)),
          Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=0),
          Instr(Op.XFER, owner=Owner.P0, line=0, prof=1, operand=xfer_operand(8, Src.ZERO, Dst.R2)),
          Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=1), HALT]
    # P0 anchors its timeline on the start edge: COND FALL (IDLE: no OVERRUN) sets tb to the edge,
    # then a HOLD finishes the start bit (inside its issue slot) and moves tb by P
    p0 = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=40),
          Instr(Op.COND, owner=Owner.P0, line=0, prof=0, operand=cond_operand(CondKind.FALL)),
          Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=0), li(1, 0),
          Instr(Op.XFER, owner=Owner.P0, line=0, prof=1, operand=xfer_operand(8, Src.R1, Dst.R2)),
          Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=1), HALT]
    await reset(dut)
    host = Host(dut)
    # both directions: engine 0 sends to engine 1, then engine 1 (as P0) sends to engine 0
    for byte, roles in ((0xA5, (0, 1)), (0x3C, (0, 1)), (0xFF, (0, 1)), (0x00, (0, 1)), (0x96, (1, 0)), (0x5A, (1, 0))):
        tx_e, rx_e = (0, 1) if roles == (0, 1) else (1, 0)
        p0[3] = li(1, byte)
        prog = [role_if([Role.P0], len(p0))] + p0 + p1
        oe_seen = []

        async def watch_oe():
            while True:
                await RisingEdge(dut.clk)
                oe_seen.append(int(dut.uio_oe.value))

        mon = cocotb.start_soon(watch_oe())
        await run_both(host, prog, roles=roles, lines=lines_with(L0=PP0), profs={1: (18, 20, 22)},
                       lanes={0: 0}, ctrl=LOOPBACK)
        await wait_both(host)
        mon.kill()
        got = await get_reg(host, 2, eng=rx_e)
        assert got == byte, f"{byte:#04x}: engine {rx_e} got {got:#04x}"
        assert await get_reg(host, 2, eng=tx_e) == byte
        for e in (0, 1):
            assert await eng_read(host, E_VIOL, 2, eng=e) == 0, f"{byte:#04x}: engine {e} VIOL"
        assert not any(oe_seen), "LOOPBACK must drive no pad"


@cocotb.test()
async def test_abort_fetch_own_phase(dut):
    """Engine 0 aborts (a followed bounded COND times out at now = max + 5 = 126, even) while
    engine 1 is fetching on every one of its own (odd) cycles. abort_pc must be fetched on engine
    0's own cycle (128, isa §4.0), so abort_pc's LI starts at 130 and its HALT at 132. On engine
    1's cycle (127) it would collide with engine 1's fetch."""
    e1_block = [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=110)] + [li(4, k) for k in range(1, 21)] + [HALT]
    prog = [role_if([Role.P0], 1),
            Instr(Op.COND, owner=Owner.P1, line=0, prof=1, operand=cond_operand(CondKind.FALL), flags=F_ABORT)]
    prog += e1_block
    abort_pc = len(prog)
    prog += [li(3, 0xAB), HALT]
    await reset(dut)
    dut.uio_in.value = 0x01
    host = Host(dut)
    await run_both(host, prog, lines=lines_with(L0=line_byte(0, od=False, owner=1, idle=1)),
                   profs={1: (80, 100, 121)}, abort_pc=abort_pc)
    await wait_both(host)
    assert await get_reg(host, 3, eng=0) == 0xAB, "engine 0's abort_pc word was corrupted"
    assert await eng_read(host, E_NOW, 3, eng=0) == 132
    assert await get_reg(host, 4, eng=1) == 20, "engine 1's straight-line code was disturbed"


@cocotb.test(skip=GL)
async def test_engines_one_clk_apart(dut):
    """RTL trace: one RUN write starts engine 1 exactly 1 clk after engine 0; each engine's first
    instruction starts at its own now = 2."""
    e0, e1 = dut.user_project.u_eng0, dut.user_project.u_eng1
    await reset(dut)
    host = Host(dut)
    starts = {}

    async def watch():
        k = 0
        while len(starts) < 2:
            await RisingEdge(dut.clk)
            for name, e in (("e0", e0), ("e1", e1)):
                if name not in starts and int(e.tr_issue.value):
                    starts[name] = (k, int(e.tr_now.value))
            k += 1

    mon = cocotb.start_soon(watch())
    await run_both(host, [li(1, 1), HALT])
    await mon
    assert starts["e1"][0] - starts["e0"][0] == 1, starts
    assert starts["e0"][1] == 2 and starts["e1"][1] == 2, starts


# ---------------------------------------------------------------- RUN 1 -> 0 (architecture §4)
# RUN falls on a ph = 0 cycle (isa §4.0), so an engine's last running cycle is always ph = 1:
# engine 1's own cycle, and one where a timed step of either engine may complete. A stop must
# lose nothing that cycle did: "its state stays readable" (architecture §4), r0-r7 keep their
# values and the host may write them while stopped (isa §1), evt is sticky (isa §4.1).
BR0 = Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=0)


async def stop_at(dut, host, k):
    """Let the engines started by the last RUN write run k more clk, then stop them."""
    await ClockCycles(dut.clk, k)
    await host.write(RUN, [0])


@cocotb.test(skip=GL)
async def test_stop_keeps_last_write(dut):
    """Both engines loop LI r1, 1..8 and BR. Stopped after any pc, r1 holds what that pc's LI wrote
    (the BR leaves the 8), and a value the host writes to r1 while stopped is still there after
    the next RUN (of a lone HALT). The 20 offsets put the stop after every pc on both engines."""
    loop = [li(1, k + 1) for k in range(8)] + [BR0]
    await reset(dut)
    host = Host(dut)
    seen, bad = set(), []
    for k in range(20):
        await run_both(host, loop)
        await stop_at(dut, host, k)
        for e in (0, 1):
            pc = await eng_read(host, E_PC, 2, eng=e)
            got = await get_reg(host, 1, eng=e)
            seen.add((e, pc))
            if got != min(pc + 1, 8):
                bad.append(f"offset {k}, engine {e}: stopped at pc {pc}, r1 {got:#x}")
            await set_reg(host, 1, 0x5A5A, eng=e)
        await host.write_words(COL1, words([HALT]))
        await host.write(RUN, [3])
        await wait_both(host)
        for e in (0, 1):
            got = await get_reg(host, 1, eng=e)
            if got != 0x5A5A:
                bad.append(f"offset {k}, engine {e}: the host's r1 0x5a5a read {got:#x} after the next RUN")
    assert seen == {(e, pc) for e in (0, 1) for pc in range(9)}, sorted(seen)
    assert not bad, "\n".join(bad)


@cocotb.test(skip=GL)
async def test_stop_keeps_evt(dut):
    """Both engines (P1) loop: a followed COND FALL with max 0 and nom 0 (its TIMEOUT leaves tb
    where it was), so from the second round on it times out in its start cycle; RAW EVT r2 reads
    evt and clears TIMEOUT; BR. Stopped with pc at the COND, EVT bit 2 (TIMEOUT) is set, as
    VIOL's TIMEOUT bit is; at the RAW EVT or the BR it is clear."""
    loop = [Instr(Op.COND, owner=Owner.P0, line=0, prof=1, operand=cond_operand(CondKind.FALL)),
            Instr(Op.RAW, sub=int(RawOp.EVT), rd=2, operand=0x04), BR0]
    await reset(dut)
    dut.uio_in.value = 0xFF   # line 0 stays at its idle 1: no edge ends the COND
    host = Host(dut)
    seen, bad = set(), []
    for k in range(12):
        await run_both(host, loop, roles=(1, 1), lines=UNUSED, profs={1: (0, 0, 0)})
        await stop_at(dut, host, k)
        for e in (0, 1):
            pc = await eng_read(host, E_PC, 2, eng=e)
            evt = await eng_read(host, E_EVT, 1, eng=e)
            viol = await eng_read(host, E_VIOL, 2, eng=e)
            seen.add((e, pc))
            if (evt >> 2 & 1) != (pc == 0) or not viol >> K_TIMEOUT & 1:
                bad.append(f"offset {k}, engine {e}: stopped at pc {pc}, EVT {evt:#x}, VIOL {viol:#x}")
    assert seen == {(e, pc) for e in (0, 1) for pc in range(3)}, sorted(seen)
    assert not bad, "\n".join(bad)


def xfer_loop():
    """a sends 4 bits of r2 (0x5), then 3 of r3 (0xA: 0x2), into r1, forever. With P = 3 the
    steps complete on both cycle parities, so on either engine some complete in a ph = 1 cycle,
    the last one before RUN can fall."""
    d = Description("xl", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    p = d.profile("B", nom=3)
    d.li("r2", 0x5)
    d.li("r3", 0xA)
    d.label("top")
    d.xfer(4, ln, owner="a", prof=p, src="r2", dst="r1")
    d.xfer(3, ln, owner="a", prof=p, src="r3", dst="r1")
    d.br("top")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=GL)
@cocotb.parametrize(eng=[0, 1])
async def test_stop_keeps_step_write(dut, eng):
    """One engine (P0) runs xfer_loop alone. NOW after the stop is the last running cycle's now
    + 1, so r1 must hold the value of the model's last XFER completing at or before NOW - 1.
    Offsets where one completed in that very cycle are the case this checks (asserted to occur).
    The host's r1 then survives the next RUN, as above."""
    img = xfer_loop()
    trace = System([EngineSpec(img, Role.P0)], host_reads_rx=False).run(3000, stop_when_quiescent=False)
    done = [(r.cycle, r.value) for r in trace.engines[0].records if r.op == "XFER"]
    period = done[-1][0] - done[-3][0]
    tables, program = img.host_writes()
    await reset(dut)
    host = Host(dut)
    await host.write(*tables)
    await host.write(ENG0 + 0x100 * eng + E_ROLE, [int(Role.P0)])
    seen_last, bad = 0, []
    for k in range(period + 6):   # the stop moves 2 clk per 2 offsets on average
        await host.write(RUN, [0])
        await host.write(*program)   # over the last offset's HALT
        await host.write(RUN, [1 << eng])
        await stop_at(dut, host, k)
        now = await eng_read(host, E_NOW, 3, eng=eng)
        assert now < done[-1][0], f"the model run is too short for a stop at now {now}"
        want = [v for c, v in done if c <= now - 1][-1]
        seen_last += any(c == now - 1 for c, _ in done)
        got = await get_reg(host, 1, eng=eng)
        if got != want:
            bad.append(f"offset {k}: NOW {now}, r1 {got:#x}, the model's last XFER wrote {want:#x}")
        await set_reg(host, 1, 0x5A5A, eng=eng)
        await host.write_words(COL1, words([HALT]))
        await host.write(RUN, [1 << eng])
        await wait_halted(host, eng)
        got = await get_reg(host, 1, eng=eng)
        if got != 0x5A5A:
            bad.append(f"offset {k}: NOW {now}, the host's r1 0x5a5a read {got:#x} after the next RUN")
    assert seen_last, "no stop came right after a completion: the sweep misses the case"
    assert not bad, "\n".join(bad)
