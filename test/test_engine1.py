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
CUT = os.environ.get("CUT", "")   # make CUT=fuzz,capture: a build without those units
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


# ---------------------------------------------------------------- the first stopped cycle
# RUN falls on a ph = 0 cycle, so NOW after a stop is even on engine 0 and odd on engine 1. A step
# still running then must not act in that cycle: the engine did not run it, so nothing of what the
# step would do at cycle NOW may reach RX, VIOL, FIRST_VIOL, the capture log or the fuzz unit.
# Each test calibrates NOW for a stop at offset 0 (the SPI timing alone sets it), then places
# one-shot steps of both parities a few cycles later, so the sweep's stop passes over them.
MEM2_MODE, CAP_CTRL, CAP_COUNT, DBG_HALT, PIN_OE, SOFT_RESET = 0x0A, 0x10, 0x12, 0x08, 0x0D, 0x05
E_FIFO_COUNTS, E_FV_PC, E_FV_KIND = 0x03, 0x0C, 0x0E
KIND_BIT = {"OVERRUN": 0, "EARLY": 1, "TIMEOUT": 2, "LEVEL": 3, "EDGE": 4, "CLK_PHASE": 5, "ABORT": 6,
            "OVERFLOW": 7, "UNDERRUN": 8, "BUS": 9, "ILLEGAL": 10}
DELAY_LONG = Instr(Op.RAW, sub=int(RawOp.DELAY), operand=4000)


async def stop_now0(dut, host, eng):
    """NOW after a stop at offset 0."""
    await host.write(RUN, [0])
    await host.write_words(COL1, words([DELAY_LONG, HALT]))
    await host.write(RUN, [1 << eng])
    await stop_at(dut, host, 0)
    return await eng_read(host, E_NOW, 3, eng=eng)


def one_shot_xfers(nw):
    """P1 follows: a HOLD that sets tb = nw, then two 1-bit XFERs into RX completing at nw + 5 and
    nw + 10 (both parities), each a DATA record and an auto-token."""
    d = Description("os", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    w = d.profile("W", nom=nw)
    p = d.profile("B", nom=5)
    d.hold(ln, 1, owner="a", prof=w)
    d.xfer(1, ln, owner="a", prof=p, dst="fifo")
    d.xfer(1, ln, owner="a", prof=p, dst="fifo")
    d.raw_delay(2000)
    d.halt()
    return compile_desc(d, check_timing=False)


def one_shot_events(nw, tn=4):
    """P1 follows: a HOLD that sets tb = nw, a HOLD that reads 0 on the idle-1 line (LEVEL at
    nw + 8), then a COND RISE with MEAS that times out (TIMEOUT and a MEAS record at nw + 15 + tn)."""
    d = Description("oe", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    w = d.profile("W", nom=nw)
    p = d.profile("H", nom=10)
    q = d.profile("T", nom=tn)
    d.hold(ln, 1, owner="a", prof=w)
    d.hold(ln, 0, owner="a", prof=p)
    d.cond("rise", ln, owner="a", prof=q, meas="r1")
    d.raw_delay(2000)
    d.halt()
    return compile_desc(d, check_timing=False)


class Tokens:
    """Counts the cycles engine 0 hands the fuzz unit auto-tokens (RTL probe of fz_tk_n)."""

    def __init__(self, dut):
        self.n, self.sig, self.clk = 0, dut.user_project.u_eng0.fz_tk_n, dut.clk
        cocotb.start_soon(self._run())

    async def _run(self):
        while True:
            await RisingEdge(self.clk)
            if int(self.sig.value):
                self.n += 1


async def sweep_stops(dut, host, eng, img, k_hi, check):
    """For k in 0..k_hi: SOFT_RESET, load img, restart capture of eng, RUN, stop after k clk; then
    check(k, now, rx, cap, tokens) with NOW, the RX count, CAP_COUNT and engine 0's token count
    (None for a unit the build cuts)."""
    tables, program = img.host_writes()
    await host.write(*tables)
    await host.write(ENG0 + 0x100 * eng + E_ROLE, [int(Role.P1)])
    await host.write(MEM2_MODE, [1])
    tokens = Tokens(dut) if eng == 0 and "fuzz" not in CUT else None
    for k in range(k_hi + 1):
        await host.write(SOFT_RESET, [1 << eng])
        await host.write(*program)
        await host.write(CAP_CTRL, [1 | eng << 1])
        if tokens:
            tokens.n = 0
        await host.write(RUN, [1 << eng])
        await stop_at(dut, host, k)
        await host.write(CAP_CTRL, [0])
        now = await eng_read(host, E_NOW, 3, eng=eng)
        rx = (await eng_read(host, E_FIFO_COUNTS, 1, eng=eng)) >> 4
        cap = None if "capture" in CUT else int.from_bytes(bytes(await host.read(CAP_COUNT, 2)), "little")
        await check(k, now, rx, cap, tokens.n if tokens else None)


@cocotb.test(skip=GL)
@cocotb.parametrize(eng=[0, 1])
async def test_stop_adds_no_step_result(dut, eng):
    """A followed XFER into RX that would complete at NOW (the first stopped cycle) pushes no word,
    logs no DATA record and hands the fuzz unit no token: RX count, CAP_COUNT and the tokens equal
    the model's completions at or before NOW - 1."""
    await reset(dut)
    dut.uio_in.value = 0xFF   # the followed line stays at its idle 1: no edges
    host = Host(dut)
    n0 = await stop_now0(dut, host, eng)
    img = one_shot_xfers(n0 + 1)
    tr = System([EngineSpec(img, Role.P1)], host_reads_rx=False).run(n0 + 200, stop_when_quiescent=False)
    done = [r.cycle for r in tr.engines[0].records if r.op == "XFER"]
    assert not tr.engines[0].events, tr.engines[0].events
    hit, bad = [], []

    async def check(k, now, rx, cap, tok):
        want = sum(c <= now - 1 for c in done)
        if now in done:
            hit.append(now)
        if rx != want or (cap is not None and cap != want) or (tok is not None and tok != want):
            bad.append(f"offset {k}: NOW {now}, RX {rx}, CAP_COUNT {cap}, tokens {tok}; "
                       f"the model completed {want} by NOW - 1 (at {done})")

    await sweep_stops(dut, host, eng, img, 22, check)
    assert hit, f"no stop came at a completion {done}: the sweep misses the case"
    assert not bad, "\n".join(bad)


@cocotb.test(skip=GL)
@cocotb.parametrize(eng=[0, 1])
async def test_stop_adds_no_event(dut, eng):
    """A followed HOLD's LEVEL and a COND's TIMEOUT (with MEAS) due at NOW set no VIOL bit, no
    FIRST_VIOL, log no EVENT or MEAS record and hand the fuzz unit no token: VIOL, FIRST_VIOL,
    CAP_COUNT and the tokens equal the model's at NOW - 1."""
    await reset(dut)
    dut.uio_in.value = 0xFF
    host = Host(dut)
    n0 = await stop_now0(dut, host, eng)
    img = one_shot_events(n0 - 2, tn=3)   # LEVEL and TIMEOUT on one parity: both can be at NOW
    e = System([EngineSpec(img, Role.P1)], host_reads_rx=False).run(n0 + 200, stop_when_quiescent=False).engines[0]
    evs = [(v.cycle, v.kind, v.pc) for v in e.events]
    meas = [r.cycle for r in e.records if r.op == "COND"]
    hit, bad = [], []

    async def check(k, now, rx, cap, tok):
        upto = [v for v in evs if v[0] <= now - 1]
        want_viol = 0
        for _, kind, _ in upto:
            want_viol |= 1 << KIND_BIT[kind]
        want_cap = len(upto) + sum(c <= now - 1 for c in meas)
        viol = await eng_read(host, E_VIOL, 2, eng=eng)
        fv = (await eng_read(host, E_FV_PC, 2, eng=eng), await eng_read(host, E_FV_KIND, 1, eng=eng))
        if any(v[0] == now for v in evs):
            hit.append(now)
        msg = []
        if viol != want_viol:
            msg.append(f"VIOL {viol:#x}, want {want_viol:#x}")
        if upto and fv != (upto[0][2], KIND_BIT[upto[0][1]]):
            msg.append(f"FIRST_VIOL {fv}, want {(upto[0][2], KIND_BIT[upto[0][1]])}")
        if cap is not None and cap != want_cap:
            msg.append(f"CAP_COUNT {cap}, want {want_cap}")
        want_tok = sum(c <= now - 1 for c in meas)   # a followed COND's token
        if tok is not None and tok != want_tok:
            msg.append(f"tokens {tok}, want {want_tok}")
        if msg:
            bad.append(f"offset {k}: NOW {now}: " + ", ".join(msg) + f" (model events {evs})")

    await sweep_stops(dut, host, eng, img, 24, check)
    assert hit, f"no stop came at an event {evs}: the sweep misses the case"
    assert not bad, "\n".join(bad)


@cocotb.test(skip=GL)
async def test_first_viol_rearm_race(dut):
    """FIRST_VIOL re-arms when the host clears VIOL to 0 (architecture §4). Engine 0 (P1) logs
    LEVEL, then, much later, TIMEOUT; the host's W1C of VIOL is swept across the cycle TIMEOUT
    lands, at both parities of that cycle (tn; the clear lands on every other cycle). Whenever VIOL
    ends non-zero, FIRST_VIOL_KIND must be one of its bits. An RTL probe finds the offsets where the
    clear and TIMEOUT's VIOL update fall in one cycle: the race this sweeps for must be among them."""
    eng = dut.user_project.u_eng0
    race, bad = [], []

    async def probe():
        while True:
            await RisingEdge(dut.clk)
            if int(eng.viol_clr.value) and int(eng.ev_q.value) >> KIND_BIT["TIMEOUT"] & 1:
                race.append((tn, k))

    for tn in (95, 96):
        await reset(dut)
        dut.uio_in.value = 0xFF
        host = Host(dut)
        n0 = await stop_now0(dut, host, 0)
        # LEVEL ~90 cycles before a VIOL write at offset 0 lands, TIMEOUT ~10 after it
        img = one_shot_events(n0 - 100, tn=tn)
        e = System([EngineSpec(img, Role.P1)], host_reads_rx=False).run(n0 + 300, stop_when_quiescent=False).engines[0]
        evs = [(v.cycle, v.kind, v.pc) for v in e.events]
        t2 = [c for c, kind, _ in evs if kind == "TIMEOUT"][0]
        tables, program = img.host_writes()
        await host.write(*tables)
        await host.write(ENG0 + E_ROLE, [int(Role.P1)])
        watch = cocotb.start_soon(probe())
        outcomes = set()
        for k in range(max(0, t2 - n0 - 12), t2 - n0 + 12):
            await host.write(SOFT_RESET, [1])
            await host.write(*program)
            await host.write(RUN, [1])
            await ClockCycles(dut.clk, k)
            await host.write(ENG0 + E_VIOL, [0xFF])
            await ClockCycles(dut.clk, 200)
            viol = await eng_read(host, E_VIOL, 2)
            fv_pc, fv_kind = await eng_read(host, E_FV_PC, 2), await eng_read(host, E_FV_KIND, 1)
            outcomes.add(viol)
            if viol and not viol >> fv_kind & 1:
                bad.append(f"tn {tn} offset {k}: VIOL {viol:#x}, FIRST_VIOL pc {fv_pc} kind {fv_kind} (events {evs})")
        watch.cancel()
        assert {0, 1 << KIND_BIT["TIMEOUT"]} <= outcomes, f"tn {tn}: the sweep missed TIMEOUT's cycle: VIOL {outcomes}"
    dut._log.info(f"the clear met TIMEOUT's VIOL update at (tn, offset) {race}")
    assert race, "the clear never met TIMEOUT's VIOL update in one cycle: the sweep misses the race"
    assert not bad, "\n".join(bad)


# decisions 12-10: DBG_HALT freezes the let-go tracker with the engine's time.
@cocotb.test(skip=GL)
async def test_dbg_halt_keeps_letgo(dut):
    """DBG_HALT keeps an engine's drives, OD lines included (decisions 12-02: a debug stop
    shouldn't change the bus). Engine 0 owns a clocked lane (cpha 0, ldelay 12) and sends 2 zero
    bits on its OD data line; DBG_HALT lands during the XFER, so the engine stops right after it,
    with the line still held by the OD let-go. It must stay held while the engine is halted."""
    d = Description("lg", parties=("a", "b"))
    sda = d.line("sda", "od", owner="a", idle=1)
    scl = d.line("scl", "pp", owner="a", idle=0)
    p = d.profile("S", nom=150)
    lane = d.lane("ln", sda, clk=scl, cpol=0, cpha=0, ldelay=12)
    d.xfer(2, lane, owner="a", prof=p, src="zero")
    d.halt()
    img = compile_desc(d, check_timing=False)
    await reset(dut)
    dut.uio_in.value = 0xFF
    host = Host(dut)
    tables, program = img.host_writes()
    await host.write(*tables)
    await host.write(*program)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    await host.write(RUN, [1])
    await ClockCycles(dut.clk, 20)
    await host.write(DBG_HALT, [1])
    held_mid = (await host.read(PIN_OE, 1))[0] & 1
    await wait_halted(host, 0)
    await ClockCycles(dut.clk, 100)
    oe = (await host.read(PIN_OE, 1))[0]
    pc = await eng_read(host, E_PC, 2)
    await host.write(DBG_HALT, [0])
    assert held_mid, "the data line wasn't driven during the XFER: the test doesn't set the case up"
    assert pc == 0, f"stopped at pc {pc}, not right after the XFER"
    assert oe & 1, f"PIN_OE {oe:#x}: the OD data line was released while DBG_HALT held the engine"


@cocotb.test(skip=GL)
@cocotb.parametrize(ld=[1, 2, 3, 5])
async def test_dbg_halt_letgo_releases_in_the_engines_time(dut, ld):
    """decisions 12-10: a let-go pending across a DBG_HALT carries on from where it stopped, so it
    releases at the unhalted run's cycle plus the cycles the engine was halted before it (the
    resume's 2-cycle refetch is engine time, NOW counts it, and so does the let-go; a halt before
    the XFER starts moves the XFER itself, and the release, 2 later). Engine 0 owns a cpha-0 lane
    (count mode, c0 = ldelay) and, after a countdown loop and before 4 NOPs (step boundaries every
    2 cycles where the halt can land), sends 2 zero bits on its OD data line. The host's DBG_HALT
    write takes a while to land, so a first run measures that; then the write is swept so it lands
    in the loop (before the XFER) and across the XFER's completion, so the halt comes during the
    let-go's count (ldelay >= 3) or after its release. It never comes in the let-go's entry cycle
    (devOps's review of #125 asked about that case): formal/letgo_halt proves it can't."""
    d = Description("lg", parties=("a", "b"))
    sda = d.line("sda", "od", owner="a", idle=1)
    scl = d.line("scl", "pp", owner="a", idle=0)
    p = d.profile("S", nom=150)
    lane = d.lane("ln", sda, clk=scl, cpol=0, cpha=0, ldelay=ld)
    d.li("r1", 150)
    d.label("spin")
    d.alu("sub", "r1", "r1", 1)
    d.br("spin", cond="nz", reg="r1")
    d.xfer(2, lane, owner="a", prof=p, src="zero")
    for _ in range(4):
        d.nop()
    d.halt()
    img = compile_desc(d, check_timing=False)
    await reset(dut)
    dut.uio_in.value = 0xFF
    host = Host(dut)
    tables, program = img.host_writes()
    await host.write(*tables)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    eng = dut.user_project.u_eng0
    clk = [0]
    run = {}

    async def probe():
        prev = 0
        while True:
            await RisingEdge(dut.clk)
            clk[0] += 1
            if not run:
                continue
            low = int(eng.drv_low.value) & 1
            h = int(eng.dbg_h.value)
            if run.get("w") is None and int(eng.dbg_halt.value):
                run["w"] = clk[0]
            if run.get("start") is None and int(eng.now_r.value) == 1:
                run["start"] = clk[0]
            if prev and not low and run.get("drv") is not None and run.get("rel") is None:
                run["rel"] = clk[0] - run["start"]   # released: halted cycles from here on don't count
            if run.get("start") is not None and run.get("rel") is None:
                run["nh"] += h
                if h and run.get("drv") is None:
                    run["kind"].add("before")
                if int(eng.lg_rq.value) and run.get("c1") is None:
                    run["c1"] = clk[0]
                if h and int(eng.lg_rq.value):
                    run["kind"].add("entry")
                elif h and int(eng.lg_v1.value) and run.get("drv") is not None:
                    run["kind"].add("pending")
                if low and run.get("drv") is None:
                    run["drv"] = clk[0]
            prev = low

    cocotb.start_soon(probe())

    async def one(k):
        run.clear()
        run.update(nh=0, kind=set())
        await host.write(SOFT_RESET, [1])
        await host.write(*program)
        await host.write(RUN, [1])
        run["t_run"] = clk[0]
        if k is not None:
            await ClockCycles(dut.clk, k)
            await host.write(DBG_HALT, [1])
            await ClockCycles(dut.clk, 60)
            await host.write(DBG_HALT, [0])
        for _ in range(100):
            if run.get("rel") is not None:
                break
            await ClockCycles(dut.clk, 50)
        await ClockCycles(dut.clk, 20)
        assert int(eng.halt_r.value), f"offset {k}: the program didn't reach its HALT"
        await host.write(RUN, [0])
        assert run.get("rel") is not None, f"offset {k}: the data line was never released"
        return run["rel"], run["nh"], set(run["kind"])

    rel0, _, _ = await one(None)
    c1 = run["c1"] - run["t_run"]   # the entry cycle, counted from RUN's write
    await one(0)
    lat = run["w"] - run["t_run"]   # a DBG_HALT write lands lat cycles after it starts
    assert c1 - lat > 200, f"the XFER ends {c1} cycles in, the halt lands {lat} in: no room"
    kinds, bad = set(), []
    for k in list(range(0, 40, 4)) + list(range(c1 - lat - 40, c1 - lat + 2 * ld + 12)):
        rel, nh, kind = await one(k)
        kinds |= kind
        want = rel0 + nh + (2 if "before" in kind else 0)
        if rel != want:
            bad.append(f"offset {k} ({'/'.join(sorted(kind)) or 'after'}): released at {rel}, "
                       f"want {want} (unhalted {rel0}, halted {nh})")
    dut._log.info(f"ldelay {ld}: unhalted release at {rel0}, the sweep's cases {sorted(kinds)}")
    assert "entry" not in kinds, "a halt landed in a let-go's entry cycle: formal/letgo_halt says it can't"
    assert "before" in kinds, f"the sweep missed a halt before the XFER: {kinds}"
    assert ld < 3 or "pending" in kinds, f"the sweep missed a halt during the count: {kinds}"
    assert not bad, "\n".join(bad)
