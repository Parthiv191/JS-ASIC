"""Co-sim tests: each runs one image on the model and the RTL (README.md §4).

Each test checks, on the model and before it simulates, that its scenario does what the test
names (an event happens, a value changes, a flag changes what is compared), so no case can pass
without testing it."""
import os
import random
import sys
from dataclasses import replace
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles

from harness import CODEC, GATES, RUN_S0, STOP_MIN, TX_WRITE_CLK, CosimMismatch, cosim

import fz   # after harness, which puts test/ (chip.py) on the path

from emu.compiler import compile_desc
from emu.cosim import Kind, cut, pulse, replay, status
from emu.desc import Description
from emu.isa import EDGE_LAT, F_ABORT, F_IRQ, INF, QUANT, U, FzOp, Instr, Op, RawOp, Role, decode, encode, role_if_operand
from emu.model.system import EngineSpec, Glitch
from emu.protocols import get, slack
from emu.protocols.hd44780 import NIBBLE as HD_NIBBLE, RS as HD_RS
from emu.protocols.jtag import DEFAULT_IDCODE
from emu.protocols.mdio import read_header, write_header
from emu.protocols.onewire import NOPRES, READ_ROM, default_rom
from emu.protocols.ps2 import ERR
from emu.protocols.rc5 import word as rc5_word
from emu.protocols.swd import DEFAULT_IDCODE as SWD_IDCODE, request as swd_request
from emu.protocols.microwire import DEFAULT_VALUES as MW_VALUES, host_words as mw_words
from emu.protocols.lin import expect as lin_expect
from emu.protocols.spiflash import JEDEC_ID as SF_ID, command as sf_command, served as sf_served
from emu.protocols.uart import wire_word
from emu.protocols.wiegand import frame_words as wiegand_frame_words

ALU_OPS = ("add", "sub", "and", "or", "xor", "shl", "shr", "eq", "ne", "lt")
P = 20        # bit cycles: UART at 2% needs P >= 19 (isa §6)
DATA = 0xA4   # reads 0x25 reversed, so the bit order shows on the wire (0xA5 and 0x5A read the same)


def gl_one(roles):
    """At gate level one role is enough for a protocol case: RTL co-sim runs every role, and gate
    level looks for synthesis mismatches and X, which any role's run shows (cosim_gl's time)."""
    return roles[:1] if GATES else roles


def model(img, role, peer_clock=(1, 1), peer_phase=0, peers=True, glitches=(), host=None, max_ticks=50_000,
          fuzz=None, regs=None, evt=0, late=None, crc=0, settle=True):
    """The RTL plays `role`; the model also runs every other role (unless `peers` is False).
    `host` maps a party role to its host's TX words (the RTL's are written before RUN). `late`
    maps a party role to more, written during the run: (tick, word) each, the tick it enters the
    TX FIFO (the harness writes the RTL's then). `fuzz`: the RTL's engine's fuzz unit, set up (a
    `FuzzUnit`), as the RTL's will be before RUN. `regs`, `evt` and `crc`: what an earlier run left
    in the RTL's engine (isa §1, §4.1, §4.4); the peers start clean. `settle=False`: the run need
    not go quiescent, for a test the host stops (`stop_at`). The RTL's engine has the CODEC
    (isa §4.10) only on a build with it (the default; `make CODEC=0` builds without); the peers always have it."""
    specs = [EngineSpec(img, role, fuzz=fuzz, regs=regs, evt=evt, crc=crc, codec_unit=CODEC)]
    if peers:
        specs += [EngineSpec(img, r, clock=peer_clock, phase=peer_phase) for r in Role if r != role]
    tx = {i: (host or {}).get(s.role, []) for i, s in enumerate(specs) if s.role != Role.MON}
    late = {i: (late or {}).get(s.role, []) for i, s in enumerate(specs) if s.role != Role.MON}
    return replay(specs, 0, glitches=glitches, tx=tx, max_ticks=max_ticks, late=late, settle=settle)


def kinds(rep):
    return {ev.kind for ev in rep.trace.engines[0].events}


# ---- reset: every flop reset, and the host's reset values ----------------------------------------
# The SRAM macros aren't reset (architecture §2): their contents, and the nets that carry a word
# read from them, are X until the first read.
SRAM_X = ("user_project.col1_dout", "user_project.col2_dout", "user_project.g_fz.u_fz.m_dout",
          "user_project.u_col1.dout", "user_project.u_col1.u_pm.rdata", "user_project.u_col2.dout",
          "user_project.u_col2.u_pm.rdata", "user_project.u_eng0.sram_dout", "user_project.u_eng1.sram_dout")


def x_signals(h, path: str, out: list[str]) -> list[str]:
    """Every signal or memory word under `h` with an X or Z bit, but the SRAMs' (SRAM_X, u_sram)."""
    from cocotb.handle import ArrayObject, HierarchyArrayObject, HierarchyObject, LogicArrayObject, LogicObject
    for c in h:
        name = f"{path}.{c._name}"
        if name in SRAM_X or c._name == "u_sram":
            continue
        if isinstance(c, (LogicObject, LogicArrayObject)):
            if not c.value.is_resolvable:
                out.append(f"{name} = {c.value}")
        elif isinstance(c, ArrayObject):
            bad = [k for k, e in enumerate(c) if not e.value.is_resolvable]
            if bad:
                out.append(f"{name}[{bad[0]}] (and {len(bad) - 1} more)")
        elif isinstance(c, (HierarchyObject, HierarchyArrayObject)):
            x_signals(c, name, out)
    return out


SHIPPED = {"CAPTURE": 1, "FUZZ": 1, "CODEC": 1, "CRC": 1, "DEBUG": 7}   # the build we submit (decisions 12-26)


@cocotb.test(skip=GATES or os.environ.get("COSIM_SHIPPED") != "1")
async def test_the_shipped_build(dut):
    """`make` with no CODEC builds project.v's defaults, and they must be the build we submit: a default
    flipped to 0 would only make the cases that need its block skip (devOps's mutant CODEC = 0 in
    project.v survived every stage before this). A deliberate change updates SHIPPED with its row."""
    got = {k: int(getattr(dut.user_project, k).value) for k in SHIPPED}
    assert got == SHIPPED, f"project.v builds {got}, not the shipped {SHIPPED}"


@cocotb.test(skip=GATES)
async def test_reset_state(dut):
    """architecture §2's reset (reset_state_check), on the build make chose (the shipped one by default)."""
    await reset_state_check(dut)


async def reset_state_check(dut):
    """architecture §2: reset asserts asynchronously and every flop is reset. At power-on (so this
    is the module's first test: after any other, every flop holds what that test left), with reset
    asserted before the first clock edge: three cycles into the reset, and ten after it, no signal
    in the chip has an X bit (an X is a flop the reset branch left out, which RTL sees as X and
    silicon as a random value), but the SRAM macros' read data. Then the host's reset values
    (architecture §4, isa §1): each engine's page reads 0 but STATUS, TX_EMPTY | RX_EMPTY, and
    r0-r7 read 0. Every other test compares the page with one read after a reset, so a wrong
    reset value would be the expected one there."""
    from chip import CS_N, E_RX_EMPTY, E_STATUS, E_TX_EMPTY, ENG0, Host, get_reg
    from cocotb.clock import Clock
    from cocotb.triggers import Timer

    if dut.rst_n.value.is_resolvable:
        raise RuntimeError("a reset-state test must run first, at power-on: a test before it drove rst_n")
    dut.ena.value = 1
    dut.ui_in.value = CS_N   # as chip.reset: the straps 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await Timer(5, unit="ns")   # reset asserted before the clock's first edge
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    errs = []
    await ClockCycles(dut.clk, 3)
    await Timer(1, unit="ns")
    errs += [f"in reset: {x}" for x in x_signals(dut.user_project, "user_project", [])]
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    await Timer(1, unit="ns")
    errs += [f"after reset: {x}" for x in x_signals(dut.user_project, "user_project", [])]
    host = Host(dut)
    want = [0] * 0x1D
    want[E_STATUS] = E_TX_EMPTY | E_RX_EMPTY
    for e in (0, 1):
        page = await host.read(ENG0 + 0x100 * e, 0x1D)
        if page != want:
            errs.append(f"engine {e}'s page after reset: " + ", ".join(
                f"{k:#04x}: {g:#04x}" for k, (g, w) in enumerate(zip(page, want)) if g != w) + " (want 0"
                f" but STATUS {want[E_STATUS]:#04x})")
        regs = [await get_reg(host, i, e) for i in range(8)]
        if any(regs):
            errs.append(f"engine {e}'s r0-r7 after reset: {[hex(r) for r in regs]}")
    assert not errs, "\n  ".join(["after a reset:"] + errs[:20]) + (f"\n  ({len(errs)} in all)" if len(errs) > 20 else "")


@cocotb.test()
async def test_untimed(dut):
    """LI, every ALU op (each result folded into r2 as r2 := 3·r2 ^ result, so all of them reach
    the register readback), a BR NZ loop of 3, MARK, RAW DELAY 1, 2, 3 and 5 (rounded up to
    U = 2: 2, 2, 4, 6 cycles), GET, NOP, HALT on P0 alone."""
    d = Description("untimed", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.li("r5", 0xBEEF)
    d.li("r0", 3)
    d.label("loop")
    for op in ALU_OPS:
        d.alu(op, "r1", "r0", 5)
        d.alu("shl", "r3", "r2", 1)
        d.alu("add", "r2", "r2", "r3")
        d.alu("xor", "r2", "r2", "r1")
    d.alu("sub", "r0", "r0", 1)
    d.br("loop", cond="nz", reg="r0")
    d.mark(5)
    for n in (1, 2, 3, 5):
        d.raw_delay(n)
    d.raw_get("r4", ln)
    d.nop()
    d.halt()
    img = compile_desc(d)
    rep = model(img, Role.P0, peers=False)
    starts = rep.trace.engines[0].starts
    gaps = [b[1] - a[1] for a, b in zip(starts, starts[1:]) if decode(img.words[a[0]]).op == Op.RAW]
    assert gaps == [2, 2, 4, 6, 2]  # the four DELAYs, then GET
    await cosim(dut, rep, Role.P0)


@cocotb.test()
async def test_input_at_now_1(dut):
    """uio_in during now = 1 is stimulus[1] (README §1). A one-cycle low at tick 1 is a fall for
    the COND at pc 0; a driver one cycle late would miss it, and the RTL would never halt."""
    d = Description("now1", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a")
    d.mark(3)
    d.halt()
    rep = model(compile_desc(d), Role.P1, peers=False, glitches=[Glitch(0, 1, 1, 0)])
    assert rep.stimulus[:3] == [0xFF, 0xFE, 0xFF] and rep.trace.engines[0].halt_cycle is not None
    await cosim(dut, rep, Role.P1)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1])
async def test_idle_0_start(dut, role):
    """isa §2: the owner's idle drive is made in s0 and lands at now = 1, so the owner and the
    follower both read the pull-up's 1 at now = 2 and the idle 0 from now = 3."""
    d = Description("idle0", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=0)
    d.raw_get("r0", ln)  # now 2
    d.raw_get("r1", ln)  # now 4
    d.halt()
    rep = model(compile_desc(d), role)
    assert rep.trace.engines[0].regs[:2] == [1, 0]
    await cosim(dut, rep, role)


# ---------------------------------------------------------------- timed steps
def window():
    """COND fall · HOLD 0 · COND rise in a window, with ABORT · MARK · HALT (abort_pc)."""
    d = Description("window", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    bit = d.profile("BIT", nom=16, min=14, max=18)
    win = d.profile("W", nom=20, min=16, max=24)
    d.abort_to("end")
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=bit)
    d.cond("rise", ln, owner="a", prof=win, abort=True)
    d.mark(7)
    d.label("end")
    d.halt()
    return compile_desc(d)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1])
async def test_hold_cond(dut, role):
    """HOLD and COND, done by P0 and followed by P1."""
    await cosim(dut, model(window(), role), role)


@cocotb.test()
async def test_hold_follower_at_sample(dut):
    """isa §4.2: a followed HOLD that starts exactly at its sample point, tb + nom/2 + E, is on
    time; one cycle later is OVERRUN. b's RAW DELAY makes the second HOLD start at 32 with tb 10,
    and nom 38 puts the point at 32. No co-sim test started a follower there: RTL mutation round 6
    (#1194, OVERRUN from the point itself) survived."""
    def img(nom):
        d = Description("hfs", parties=("a", "b"))
        ln = d.line("l", owner="a", idle=1)
        d.hold(ln, 0, owner="a", prof=d.profile("A", nom=10))
        with d.only("b"):
            d.raw_delay(20)
        d.hold(ln, 0, owner="a", prof=d.profile("B", nom=nom))
        d.hold(ln, 1, owner="a", prof=d.profile("C", nom=10))
        d.halt()
        return compile_desc(d, check_timing=False)
    rep = model(img(38), Role.P1)
    et = rep.trace.engines[0]
    start = [now for pc, now in et.starts if pc == et.records[1].pc][0]
    # the model first: the start is the point (tb 10 + 19 + E); with nom 36 it is one past: OVERRUN
    assert not kinds(rep) and start == et.records[0].tb + 38 // 2 + EDGE_LAT, (start, et.records)
    assert kinds(model(img(36), Role.P1)) == {"OVERRUN"}
    await cosim(dut, rep, Role.P1)



@cocotb.test()
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_chk_slot0_window_with_max_inf(dut, role):
    """isa §4.3: a CHK XFER's window at boundary 0 is the accumulated one, with max INF too (0·INF
    = 0). A pulse 10 cycles after the HOLD's nominal end, outside its window (96-104) and before slot
    0's sample, is an edge at boundary 0: EDGE. Until 12-22 the model took that window as unbounded
    and logged nothing where the RTL logged EDGE (devOps's blind tests found it, no co-sim case had
    one)."""
    d = Description("w0", parties=("a", "b"))
    x = d.line("x", owner="a", idle=0)
    lane = d.lane("L", x)
    d.hold(x, 0, owner="a", prof=d.profile("J", nom=100, min=96, max=104))
    d.xfer(4, lane, owner="a", prof=d.profile("B", nom=40, min=38, max=INF), src="zero", dst="r3", check=True)
    d.halt()
    img = compile_desc(d)
    clean = model(img, role)
    assert not kinds(clean)
    boundary0 = clean.trace.engines[0].records[0].tb   # the HOLD's record: tb at its end
    rep = model(img, role, glitches=[Glitch(0, boundary0 + 10, 2, 1)])
    assert kinds(rep) == {"EDGE"}, rep.trace.engines[0].events
    await cosim(dut, rep, role)

@cocotb.test()
async def test_cond_timeout_aborts(dut):
    """No owner: a stuck-low line gives the fall, then the windowed rise never comes, so the
    COND times out and aborts into abort_pc (isa §4.1)."""
    rep = model(window(), Role.P1, peers=False, glitches=[Glitch(0, 30, 400, 0)])
    assert {"TIMEOUT", "ABORT"} <= kinds(rep)
    await cosim(dut, rep, Role.P1)


@cocotb.test()
async def test_cond_early(dut):
    """A glitch raises the line 13 cycles before the window opens: EARLY (isa §4.2)."""
    rep = model(window(), Role.P1, glitches=[Glitch(0, 25, 2, 1)])
    assert "EARLY" in kinds(rep)
    await cosim(dut, rep, Role.P1)


def meas(timeout_only=False):
    """HOLD 1 · COND fall (unbounded), MEAS r2 · HOLD 0 · COND rise (bounded), MEAS r3 · HALT:
    tb moves before each COND. `timeout_only`: COND fall (bounded), MEAS r2 · HALT."""
    d = Description("meas", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    bit = d.profile("BIT", nom=16, min=14, max=18)
    win = d.profile("W", nom=20, min=0, max=40)
    if timeout_only:
        d.cond("fall", ln, owner="a", prof=win, meas="r2")
    else:
        d.hold(ln, 1, owner="a", prof=bit)
        d.cond("fall", ln, owner="a", prof=d.profile("U", nom=20, min=0, max=INF), meas="r2")
        d.hold(ln, 0, owner="a", prof=bit)
        d.cond("rise", ln, owner="a", prof=win, meas="r3")
    d.halt()
    return compile_desc(d)


def cond_values(rep):
    return [r.value for r in rep.trace.engines[0].records if r.op == "COND"]


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)])
async def test_cond_meas(dut, role, peer_clock):
    """A COND's trace value is what MEAS writes (architecture §5), and the registers match: the
    model had none for every COND, and no co-sim test had MEAS, so that gap passed (#50)."""
    rep = model(meas(), role, peer_clock=peer_clock)
    e = rep.trace.engines[0]
    conds = [r for r in e.records if r.op == "COND"]
    assert cond_values(rep) == [e.regs[2], e.regs[3]] and all(r.value != r.tb for r in conds)
    await cosim(dut, rep, role)


@cocotb.test()
async def test_cond_meas_timeout(dut):
    """No owner: the COND times out (no ABORT), so its value and register are 0xFFFF."""
    rep = model(meas(timeout_only=True), Role.P1, peers=False)
    assert "TIMEOUT" in kinds(rep) and cond_values(rep) == [0xFFFF] == [rep.trace.engines[0].regs[2]]
    await cosim(dut, rep, Role.P1)


@cocotb.test()
async def test_cond_meas_clamp(dut):
    """MEAS clamps at 0xFFFF (isa §4.2: min(max(m, 0), 0xFFFF)): an unbounded COND whose edge comes
    70000 ticks after the window opens. No other test's latency reaches 16 bits, so a clamp to 0
    survived RTL mutation testing."""
    d = Description("measclamp", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a", prof=d.profile("U", nom=20, min=0, max=INF), meas="r2")
    d.halt()
    rep = model(compile_desc(d), Role.P1, peers=False, glitches=[Glitch(0, 70_000, 400, 0)], max_ticks=80_000)
    assert "TIMEOUT" not in kinds(rep) and cond_values(rep) == [0xFFFF] == [rep.trace.engines[0].regs[2]]
    await cosim(dut, rep, Role.P1)


def frame(msb=False, check=True, resync=False, kind="pp"):
    """A UART frame with register src/dst: LI r0 · COND fall · HOLD 0 · XFER 8 · HOLD 1 · MARK · HALT."""
    d = Description("frame", parties=("a", "b"))
    ln = d.line("l", kind=kind, owner="a", idle=1)
    s = slack(P, 20000)  # the window the compiler's T2 needs at 2% (as emu.protocols.uart)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    d.li("r0", DATA)
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=bit)
    d.xfer(8, ln, owner="a", prof=bit, src="r0", dst="r1", msb_first=msb, check=check, resync=resync)
    d.hold(ln, 1, owner="a", prof=bit)
    d.mark(9)
    d.halt()
    return compile_desc(d)


FLAGS = ("msb", "check", "resync")


def follower(**flags):
    """The receiver against a 2% slow sender, with a 3-cycle low in data bit 2: the scenario found
    where each of MSB, CHK and RESYNC changes what the RTL sees or must produce."""
    return model(frame(**flags), Role.P1, peer_clock=(49, 50), glitches=[Glitch(0, 72, 3, 0)])


@cocotb.test()
@cocotb.parametrize(nom=gl_one([0, 1]))
async def test_cond_do_slack(dut, nom):
    """isa §4.1-4.2: a bounded COND done with nom 0 may start ISSUE cycles after its tb, as it
    follows a step, with no OVERRUN; with nom 1 the same start is late, so OVERRUN. Two such CONDs
    after a COND FALL. No co-sim test did a bounded COND with nom 0 or 1: a mutant that gave nom 1
    the slack survived RTL mutation testing."""
    d = Description("slack", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a", prof=d.profile("A", nom=10, min=10, max=10))
    z = d.profile("Z", nom=nom, min=0, max=nom + 4)
    d.cond("rise", ln, owner="a", prof=z)
    d.cond("fall", ln, owner="a", prof=z)
    d.halt()
    # (lows of nom cycles: R2-pulse, a level check, would reject them; nobody follows here)
    rep = model(compile_desc(d, check_timing=False, check_levels=False), Role.P0, peers=False)
    assert kinds(rep) == ({"OVERRUN"} if nom else set()), kinds(rep)   # the model first
    await cosim(dut, rep, Role.P0)

def reanchor_img(case: str):
    """Bits accumulated since the anchor (a followed HOLD), a COND that times out, then a 4-bit
    frame with CHK on x, its edges from a glitch. `follow`: a bounded COND FALL that nobody makes,
    followed. `abort`: the same COND with ABORT, and the frame at abort_pc. `late_rise`: SCL held
    low, then a COND RISE on the stretch clock that starts past its bound (after a RAW DELAY), done."""
    d = Description("reanchor", parties=("a", "b"))
    bit = d.profile("BIT", nom=12, min=11, max=13)
    if case == "abort":
        x = d.line("x", owner="a", idle=1)
        d.abort_to("frame")
        d.hold(x, 1, owner="a", prof=bit)
        d.cond("fall", x, owner="a", prof=d.profile("W", nom=10, min=0, max=14), abort=True)
        d.halt()
        d.label("frame")
        d.xfer(4, x, owner="a", prof=bit, src="zero", dst="r3", check=True)
    elif case == "follow":
        x = d.line("x", owner="a", idle=1)
        d.hold(x, 1, owner="a", prof=bit)
        d.cond("fall", x, owner="a", prof=d.profile("W", nom=10, min=0, max=14))
        d.xfer(4, x, owner="a", prof=bit, src="zero", dst="r3", check=True)
    else:
        scl = d.line("scl", "od", owner="a", idle=1)
        sda = d.line("sda", "od", owner="shared", idle=1)
        x = d.line("x", owner="b", idle=1)
        d.lane("L", sda, clk=scl, cpol=1, cpha=1, stretch=True)
        d.hold(x, 1, owner="b", prof=bit)
        d.hold(scl, 0, owner="a", prof=bit)
        d.raw_delay(40)
        d.cond("rise", scl, owner="a", prof=d.profile("H", nom=8, min=7, max=12))
        d.xfer(4, x, owner="b", prof=bit, src="zero", dst="r3", check=True)
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test()
@cocotb.parametrize(case=gl_one(["follow", "abort", "late_rise"]))
async def test_cond_timeout_reanchors(dut, case):
    """isa §4.1-4.3: a COND that times out without ABORT re-anchors at its new tb (tb + nom when
    followed, now for a stretch wait) and drops the bits accumulated since the last anchor, so the
    next frame's CHK windows count from there; with ABORT, the abort re-anchors at now, and the
    frame at abort_pc counts from there. The frame's edges come on time (a glitch, bits 1 and 2
    low): no EDGE. A timeout that kept those bits, or the old anchor, logs EDGE twice (planted in
    the model) and survived RTL mutation testing. `abort` is a frame no compiled program has:
    T5-abort puts a re-anchoring COND first at abort_pc. The RTL: P1 following, P0 the clock owner."""
    img = reanchor_img(case)
    role, x = (Role.P0, 2) if case == "late_rise" else (Role.P1, 0)
    first = model(img, role, peers=False).trace.engines[0]
    if case == "abort":   # the frame's base is the abort's cycle
        tb = next(ev.cycle for ev in first.events if ev.kind == "ABORT")
    else:
        tb = next(r.tb for r in first.records if r.op == "COND")
    rep = model(img, role, peers=False, glitches=[Glitch(x, tb + 12, 24, 0)])
    # the model first: the frame read as sent (`follow`, `late_rise`: the OVERRUN is its late start)
    want = {"TIMEOUT", "ABORT"} if case == "abort" else {"TIMEOUT", "OVERRUN"}
    assert kinds(rep) == want and rep.trace.engines[0].regs[3] == 0b1001, kinds(rep)
    await cosim(dut, rep, role)


@cocotb.test()
async def test_to_cleared_by_next_step(dut):
    """isa §4.1: `to` holds from a timeout until the next timed step starts. b follows a bounded
    FALL on u, which nobody drives: TIMEOUT, and BR TO is taken (r5 stays 0). b's own HOLD of v
    then starts, which clears it: the BR TO after it falls through (r6 := 1). Every co-sim test
    branched on `to` right after the step that set it: a `to` never cleared survived RTL mutation
    round 6 (#2838). The HOLD starts late after the branch (OVERRUN)."""
    d = Description("toc", parties=("a", "b"))
    u = d.line("u", owner="a", idle=1)
    v = d.line("v", owner="b", idle=1)
    d.cond("fall", u, owner="a", prof=d.profile("T", nom=10, min=0, max=30))
    with d.only("b"):
        d.br("t1", cond="to")
        d.li("r5", 1)
        d.label("t1")
        d.nop()
    d.hold(v, 0, owner="b", prof=d.profile("H", nom=10))
    with d.only("b"):
        d.br("t2", cond="to")
        d.li("r6", 1)
        d.label("t2")
        d.nop()
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P1, peers=False)
    regs = rep.trace.engines[0].regs   # the model first
    assert kinds(rep) == {"TIMEOUT", "OVERRUN"} and regs[5] == 0 and regs[6] == 1, (kinds(rep), regs)
    await cosim(dut, rep, Role.P1)

@cocotb.test()
@cocotb.parametrize(case=gl_one(["unclocked", "clocked"]))
async def test_fifo_src_empty(dut, case):
    """isa §4.3: a data owner whose src = FIFO is empty. An unclocked XFER's owner (the RTL as P0)
    waits for the word: none comes here, so it never starts. A clocked XFER's data owner that
    doesn't own the clock (P1) can't wait: UNDERRUN, and it sends ONES. Every other co-sim test
    writes its host words before RUN, so a mutant that swapped who waits survived RTL mutation
    testing."""
    d = Description("und", parties=("a", "b"))
    if case == "clocked":
        sck = d.line("sck", owner="a", idle=0)
        dat = d.line("d", owner="b", idle=1)
        lane = d.lane("L", dat, clk=sck, cpol=0, cpha=0)
        d.xfer(8, lane, owner="b", prof=d.profile("H", nom=4, min=3, max=INF), src="fifo", dst="r1")
    else:
        x = d.line("x", owner="a", idle=1)
        d.xfer(8, x, owner="a", prof=d.profile("BIT", nom=12, min=11, max=13), src="fifo", dst="r1")
    d.halt()
    role = Role.P1 if case == "clocked" else Role.P0
    rep = model(compile_desc(d, check_timing=False), role, max_ticks=3000)
    et = rep.trace.engines[0]
    if case == "clocked":   # the model first
        assert kinds(rep) == {"UNDERRUN"} and et.regs[1] == 0xFF and et.halted
    else:
        assert not et.events and not et.halted and [pc for pc, _ in et.starts] == [0]
    await cosim(dut, rep, role)


@cocotb.test(skip=GATES)
async def test_pop_stall_rebases_once(dut):
    """isa §4.1's stall re-base, the RTL as P0: POP r1 stalls on an empty TX FIFO until the host
    writes a word mid-run (tick 400), so the owned HOLD after it starts on its own time, tb :=
    max(tb, start). A RAW DELAY then makes the next HOLD late: no stall since the last timed step,
    so no re-base, and it logs OVERRUN with tb from the first. A stall flag never cleared (so every
    later owned step re-based) survived RTL mutation phase 3 (#2836)."""
    d = Description("stall", parties=("a", "b"))
    v = d.line("v", owner="a", idle=1)
    h = d.profile("H", nom=20)
    d.pop("r1")
    d.hold(v, 0, owner="a", prof=h)
    d.raw_delay(40)
    d.hold(v, 1, owner="a", prof=h)
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P0, peers=False, late={Role.P0: [(400, 0xBEEF)]})
    et = rep.trace.engines[0]
    starts = dict(et.starts)
    # the model first: the first HOLD starts after the word, its tb from there; the second is late
    assert et.regs[1] == 0xBEEF and starts[1] > 400 and et.records[0].tb == starts[1] + 20, (et.starts, et.records)
    assert kinds(rep) == {"OVERRUN"} and et.records[1].tb == et.records[0].tb + 20 < starts[3] + 20
    await cosim(dut, rep, Role.P0)


@cocotb.test()
@cocotb.parametrize(case=gl_one(["unclocked", "clocked", "underrun"]))
async def test_fifo_src_late(dut, case):
    """isa §4.3 with the host writing TXDATA during the run. An XFER owner whose src = FIFO (the RTL
    as P0) waits for its word, checked every cycle, not only on own cycles. Each of two words
    lands at a tick of either parity, and each XFER then runs the same way after its word
    (`unclocked`; `clocked`, where P0 owns the clock too). A clocked data owner without the clock
    (P1) can't wait (`underrun`): its XFER starts on an empty FIFO and sends ONES. The word that
    lands during it is kept for the next XFER, which sends it. The compiler rejects such waits
    (T5-stall, T5-startup), so the timing checks are off."""
    d = Description("fl", parties=("a", "b"))
    if case == "unclocked":
        x = d.line("x", owner="a", idle=1)
        prof = d.profile("BIT", nom=12, min=11, max=13)
    else:
        sck = d.line("sck", owner="a", idle=0)
        dat = d.line("d", owner="b" if case == "underrun" else "a", idle=1)
        x = d.lane("L", dat, clk=sck, cpol=0, cpha=0)
        prof = d.profile("H", nom=4, min=3, max=INF)
    if case == "underrun":
        d.raw_delay(400)
        d.xfer(8, x, owner="b", prof=prof, src="fifo", dst="r1")
        d.raw_delay(200)
        d.xfer(8, x, owner="b", prof=prof, src="fifo", dst="r2")
        role, late = Role.P1, [(430, 0xA5)]
    else:
        for _ in range(2):
            d.xfer(8, x, owner="a", prof=prof, src="fifo", dst="r1")
        role, late = Role.P0, [(400, 0xA5), (801, 0x3C)]
    d.halt()
    rep = model(compile_desc(d, check_timing=False), role, late={role: late}, max_ticks=3000)
    ets = rep.trace.engines
    # the model first
    assert ets[0].halted and ets[0].tx_in == [t for t, _ in late]
    if case == "underrun":
        assert [e.kind for e in ets[0].events] == ["UNDERRUN"] and ets[1].regs[1:3] == [0xFF, 0xA5]
    else:
        ends = [r.cycle for r in ets[0].records]
        assert not ets[0].events and len(ends) == 2 and ends[0] - late[0][0] == ends[1] - late[1][0] > 0
    await cosim(dut, rep, role)


@cocotb.test()
async def test_master_runs_no_detector(dut):
    """isa §4.7: the bus's master line's owner runs no detector. b owns CS (SELECT) and makes a
    START and a STOP: P0 and MON detect both, and the RTL as P1 logs neither in EVT. Every other
    co-sim program has P0 as the master, so a detector that ran in P1 survived RTL mutation testing."""
    d = Description("mst", parties=("a", "b"))
    d.bus("select", d.line("cs", owner="b", idle=1))
    p = d.profile("W", nom=20, min=0, max=INF)
    d.cond("start", owner="b", prof=p)
    d.cond("stop", owner="b", prof=p)
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P1)
    ets = rep.trace.engines   # the model first: P1 detects nothing, the others both
    assert ets[0].bus_events == [] and all([k for _, k in et.bus_events] == ["START", "STOP"] for et in ets[1:])
    await cosim(dut, rep, Role.P1)


@cocotb.test()
@cocotb.parametrize(case=gl_one(["to", "edge"]))
async def test_bus_cond_bound(dut, case):
    """isa §4.2: a followed COND START times out when now - E - tb > max + QUANT + bus_confirm.
    SELECT with confirm 8, max 30, tb 0. `to`: CS never falls, so TIMEOUT at 43 (MEAS 0xFFFF).
    `edge`: CS falls at 32, confirmed at 43, the last cycle inside the bound: it completes (MEAS
    31). No co-sim test had a bounded START or STOP: every mutant of the confirm term (dropped,
    subtracted, or 2^16 or -256 added) survived RTL mutation round 6 (#758, #760-#762)."""
    d = Description("bcb", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=8)
    d.cond("start", owner="a", prof=d.profile("W", nom=20, min=0, max=30), meas="r1")
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P1, peers=False,
                glitches=[Glitch(0, 32, 100, 0)] if case == "edge" else [])
    et = rep.trace.engines[0]
    (rec,) = et.records   # the model first
    assert rec.cycle == 30 + QUANT + 8 + EDGE_LAT + 1
    if case == "to":
        assert kinds(rep) == {"TIMEOUT"} and et.regs[1] == 0xFFFF
    else:
        assert not kinds(rep) and et.regs[1] == 31
    await cosim(dut, rep, Role.P1)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P1, Role.MON]))
async def test_bus_confirm_0(dut, role):
    """isa §4.7: with bus_confirm 0 a candidate is confirmed in its own cycle, a fall of CS as a
    START and a rise as a STOP, whatever the candidate before it was. START, STOP, START, STOP on
    SELECT, followed. No co-sim test had a confirm of 0: the RTL taking that cycle's kind from the
    last candidate's survived (a mutation sample, 12-24, #1079), which makes every STOP after a
    START a START."""
    d = Description("bc0", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=0)
    w = d.profile("W", nom=40, min=0, max=INF)
    for k, kind in enumerate(["start", "stop", "start", "stop"]):
        d.cond(kind, owner="a", prof=w, meas=f"r{k + 1}")
    d.halt()
    rep = model(compile_desc(d), role)
    et = rep.trace.engines[0]
    assert [k for _, k in et.bus_events] == ["START", "STOP"] * 2, et.bus_events
    assert et.regs[1:5] == [40] * 4 and et.halted and not et.events, (et.regs, et.events)
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P1, Role.MON]))
async def test_bus_confirm_255(dut, role):
    """isa §4.7: bus_confirm 255, the field's largest: a candidate is confirmed once its count reaches 255,
    which is also where the RTL's count saturates. START, STOP, START, STOP on SELECT, 400 cycles apart,
    followed. No co-sim test had a confirm above 8: a count saturating one short, at 254, which never
    confirms, survived RTL mutation testing (12-27, #3378)."""
    d = Description("bc255", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=255)
    w = d.profile("W", nom=400, min=0, max=INF)
    for k, kind in enumerate(["start", "stop", "start", "stop"]):
        d.cond(kind, owner="a", prof=w, meas=f"r{k + 1}")
    d.halt()
    rep = model(compile_desc(d), role)
    et = rep.trace.engines[0]
    assert [k for _, k in et.bus_events] == ["START", "STOP"] * 2, et.bus_events
    assert et.halted and not et.events, (et.regs, et.events)
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(case=gl_one(["gated", "open"]))
async def test_select_stop_mid_xfer(dut, case):
    """isa §2, §4.7: a SELECT STOP shuts the gate, and drives to gated lines do nothing until the next
    timed step starts. The RTL is b, which clocks SCK and drives MISO (data2, gated) in a's duplex
    XFER; a owns CS. A glitch raises CS mid-XFER with no ABORT: b's detector confirms STOP and the
    step runs on. MISO is released and stays so; SCK, gated in `gated`, is released too, while in
    `open` b keeps clocking it. No co-sim test shut the gate mid-step or gated a clock: the gate
    checks on data2 and the clock pin (#1944, #1947-#1949) survived RTL mutation round 6."""
    d = Description("gstop", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    sck = d.line("sck", owner="b", idle=1, gated=case == "gated")
    mosi = d.line("mosi", owner="a", idle=1)
    miso = d.line("miso", owner="b", idle=1, gated=True)
    d.bus("select", cs, confirm=2)
    lane = d.lane("L", mosi, clk=sck, cpol=1, cpha=1, data2=miso)
    wait = d.profile("W", nom=20, min=0, max=INF)
    with d.only("b"):
        d.li("r0", 0x55)
    d.cond("start", owner="a", prof=wait)
    d.xfer(8, lane, owner="a", prof=d.profile("H", nom=10, min=0, max=INF), src="r0", dst="r1")
    d.cond("stop", owner="a", prof=wait)
    d.halt()
    img = compile_desc(d, check_timing=False)
    rep = model(img, Role.P1, glitches=[Glitch(0, 80, 400, 1)])
    et = rep.trace.engines[0]
    xfer = next(r for r in et.records if r.op == "XFER")
    shut = next(t for t in range(80, xfer.cycle) if et.drives[t][3] is None)
    # the model first: b drove MISO and SCK until the STOP, then MISO never again; SCK only if open
    assert not kinds(rep) and xfer.cycle > shut + 40, (kinds(rep), xfer, shut)
    assert all(et.drives[t][3] is None for t in range(shut, xfer.cycle))
    assert any(et.drives[t][1] == 0 for t in range(50, shut))
    after = {et.drives[t][1] for t in range(shut, xfer.cycle)}
    assert after == ({None} if case == "gated" else {0, 1}), after
    await cosim(dut, rep, Role.P1)

@cocotb.test()
async def test_xfer_owner_late(dut):
    """isa §4.3: an unclocked XFER's owner that starts late (a RAW DELAY 30 after the COND that set
    its tb) drives its overdue bits one a cycle, logging OVERRUN for each: bits 0-2 here, bit 3 on
    time. r1 = 0b0101 makes every bit an edge, so the pins show when each went out. No co-sim test
    started an owner's XFER late: a mutant that dropped that OVERRUN survived RTL mutation testing."""
    d = Description("olate", parties=("a", "b"))
    x = d.line("x", owner="a", idle=1)
    d.li("r1", 0b0101)
    d.cond("fall", x, owner="a", prof=d.profile("W", nom=10, min=10, max=10))
    d.raw_delay(30)
    d.xfer(4, x, owner="a", prof=d.profile("BIT", nom=12, min=11, max=13), src="r1", dst="discard")
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P0)
    ov = [ev for ev in rep.trace.engines[0].events if ev.kind == "OVERRUN"]
    late = [ev.measured for ev in ov]
    # the model first: 3 late bits, less late each; each on the wire the cycle after its OVERRUN,
    # then bit 3 later, on time (x's edges: the COND's fall, 4 bits)
    assert kinds(rep) == {"OVERRUN"} and len(late) == 3 and late == sorted(late, reverse=True), late
    edges = rep.trace.wire_edges[0]
    assert len(edges) == 5 and edges[1:4] == [ev.cycle + 1 for ev in ov] and edges[4] > edges[3] + 1, edges
    await cosim(dut, rep, Role.P0)

@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_shared_step(dut, role):
    """isa §2-3: a SHARED step is done by both parties and followed by MON: HOLD 0 then HOLD 1 on an
    OD line, so P0 and P1 each pull it low (the other's pull alone would hold the wire, but the RTL's
    own drive is compared) and MON drives nothing. No co-sim program had the RTL in a SHARED step: a
    mutant that took SHARED for the reserved owner code survived RTL mutation testing."""
    d = Description("shared", parties=("a", "b"))
    ln = d.line("l", "od", owner="shared", idle=1)
    p = d.profile("P", nom=20, min=20, max=20)
    d.hold(ln, 0, owner="shared", prof=p)
    d.hold(ln, 1, owner="shared", prof=p)
    d.halt()
    rep = model(compile_desc(d, check_timing=False), role)
    assert not kinds(rep) and [r.mode for r in rep.trace.engines[0].records] == ["follow" if role == Role.MON else "do"] * 2
    await cosim(dut, rep, role)

def stretched(case: str):
    """a clocks an OD SCL on a stretch lane (I2C-like, isa §4.3): COND FALL, COND RISE, then in
    `stretch` b's 4-bit frame on x with CHK (0b1001: its first edge is bit 1's, on time), which a
    follows on windows anchored at the RISE's real rise; else a BR TO in a's block (r5 := 1 if not
    taken) and a COND FALL. `stretch`: MEAS r4, max INF; `timeout` and `abort`: MEAS r4, max H + 4,
    and `abort` sets ABORT in the RISE's word (S-flags allows an unclocked ABORT only on a bus);
    `late`: no MEAS, max H + 4, a RAW DELAY before the RISE, which then starts past its bound
    (`late_abrt`: with ABORT; `late_meas`: with MEAS r4)."""
    d = Description("strise", parties=("a", "b"))
    scl = d.line("scl", "od", owner="a", idle=1)
    sda = d.line("sda", "od", owner="shared", idle=1)
    x = d.line("x", owner="b", idle=1)
    d.lane("L", sda, clk=scl, cpol=1, cpha=1, stretch=True)
    prof = d.profile("H", nom=8, min=7, max=INF if case == "stretch" else 12)
    d.abort_to("end")
    with d.only("b"):
        d.li("r6", 0b1001)
    d.cond("fall", scl, owner="a", prof=prof)
    late = case.startswith("late")
    if late:
        d.raw_delay(40)
    d.cond("rise", scl, owner="a", prof=prof, **({} if case in ("late", "late_abrt") else {"meas": "r4"}))
    if case == "stretch":
        d.xfer(4, x, owner="b", prof=d.profile("BIT", nom=12, min=11, max=13), src="r6", dst="r3", check=True)
    else:
        with d.only("a"):   # `to` is the role's own (R2-branch); the next timed step clears it
            d.br("ok", cond="to")
            d.li("r5", 1)
            d.label("ok")
            d.nop()
        d.cond("fall", scl, owner="a", prof=prof)
    d.label("end")
    d.halt()
    img = compile_desc(d, check_timing=False, check_levels=False)   # (the FALL, then HALT's release: R2-pulse)
    if case in ("abort", "late_abrt"):
        ws = list(img.words)
        k = [i for i, w in enumerate(ws) if decode(w).op == Op.COND][1]
        ws[k] = encode(replace(decode(ws[k]), flags=decode(ws[k]).flags | F_ABORT))
        img = replace(img, words=ws)
    return img


@cocotb.test()
@cocotb.parametrize(case=gl_one(["stretch", "timeout", "abort", "late", "late_abrt", "late_meas"]))
async def test_cond_rise_stretch(dut, case):
    """isa §4.3: a COND RISE done on a stretch lane's clock waits until it reads the clock 1 (a
    target holding SCL low: a glitch here); its tb, MEAS and window anchor are the real rise, so a
    frame that follows it is read on time. Held past max: TIMEOUT, 0xFFFF and `to` set, or with
    ABORT a jump to abort_pc. A RISE that starts past its bound times out at once, with MEAS
    0xFFFF (`late_meas`, for round 6's #1089, which took that timeout for a clocked XFER's). The RTL
    is the clock owner, the only role that waits. No co-sim test stretched a clock: RTL mutation
    testing left this path's mutants alive."""
    img = stretched(case)
    plain = model(img, Role.P0)
    rise = plain.trace.wire_edges[0][1]
    late = case.startswith("late")
    rep = model(img, Role.P0, glitches=[] if late else [Glitch(0, rise, 9 if case == "stretch" else 60, 0)])
    et = rep.trace.engines[0]
    want = {"stretch": set(), "timeout": {"TIMEOUT"}, "abort": {"TIMEOUT", "ABORT"}, "late": {"OVERRUN", "TIMEOUT"},
            "late_abrt": {"OVERRUN", "TIMEOUT", "ABORT"}, "late_meas": {"OVERRUN", "TIMEOUT"}}
    assert kinds(rep) == want[case], kinds(rep)
    # the model first: the rise 9 late, its tb 9 later than unstretched, MEAS counted to it (isa
    # §4.3: e - tb), the frame read; or `to` set (BR TO taken)
    if case == "stretch":
        assert rep.trace.wire_edges[0][1] == rise + 9 and et.records[1].tb == plain.trace.engines[0].records[1].tb + 9
        assert et.regs[4] == et.records[1].tb - et.records[0].tb > 8
        assert et.regs[3] == 0b1001
    elif case in ("timeout", "late", "late_meas"):
        assert et.regs[5] == 0 and et.records[1].value == (None if case == "late" else 0xFFFF)
        assert case == "late" or et.regs[4] == 0xFFFF
    await cosim(dut, rep, Role.P0)


H_CLK = 4


def clocked_xfer(check=False, abort=False, lo=H_CLK - 1, hi=INF):
    """P0 (a) owns SCK and the data line, cpol 0 / cpha 0: LI r0 0x4B, LI r1 0x5A5A, an 8-bit XFER
    r0 -> r1 (test_engine_clocked's `spi`), then b's BR TO over LI r5 1."""
    d = Description("clk", parties=("a", "b"))
    sck = d.line("sck", owner="a", idle=0)
    dat = d.line("d", owner="a", idle=1)
    lane = d.lane("L", dat, clk=sck, cpol=0, cpha=0)
    half = d.profile("H", nom=H_CLK, min=lo, max=hi)
    d.abort_to("end")
    d.li("r0", 0x4B)
    d.li("r1", 0x5A5A)   # a timeout writes no dst
    d.xfer(8, lane, owner="a", prof=half, src="r0", dst="r1", check=check, abort=abort)
    with d.only("b"):   # `to`, the role's own (R2-branch): r5 := 1 unless it is set
        d.br("ok", cond="to")
        d.li("r5", 1)
        d.label("ok")
        d.nop()
    d.label("end")
    d.halt()
    return compile_desc(d, check_timing=False)


# case names of 10 characters at most: cocotb names a case by its value only then
@cocotb.test()
@cocotb.parametrize(case=gl_one(["phase", "phase_abrt", "to_start", "to_edge", "to_abort", "edge_wins"]))
async def test_clocked_follower_checks(dut, case):
    """isa §4.3, the RTL a clocked XFER's follower (P1). With CHK, a 1-tick pulse on SCK mid-byte
    makes phases below min - QUANT: CLK_PHASE (with ABORT, abort_pc). Bounded by max, no clock at
    all, or SCK held from its first trailing edge on, is a TIMEOUT counted from the start or from
    that edge: no dst (with ABORT, abort_pc). An edge in the cycle max runs out wins. The model's
    cases (test_engine_clocked), which no co-sim test ran: RTL mutation testing left their paths'
    mutants alive."""
    phase = case.startswith("phase")
    img = clocked_xfer(check=phase, abort=case in ("phase_abrt", "to_abort"), lo=H_CLK if phase else H_CLK - 1,
                       hi=5 if case == "edge_wins" else H_CLK + 2)
    sck = model(img, Role.P1).trace.wire_edges[0]   # [0] the start-up drive, then rise, fall, ...
    glitches = ([Glitch(0, sck[4] + 1, 1, 1)] if phase else
                [Glitch(0, sck[1] + H_CLK, 400, 1)] if case == "to_edge" else [])
    rep = model(img, Role.P1, peers=case not in ("to_start", "to_abort"), glitches=glitches)
    want = {"phase": {"CLK_PHASE"}, "phase_abrt": {"CLK_PHASE", "ABORT"}, "to_start": {"TIMEOUT"},
            "to_edge": {"TIMEOUT"}, "to_abort": {"TIMEOUT", "ABORT"}, "edge_wins": set()}
    assert kinds(rep) == want[case], kinds(rep)
    timeout = next((ev.cycle for ev in rep.trace.engines[0].events if ev.kind == "TIMEOUT"), None)
    # the model first: max + QUANT + 1 (8) after the start (6, after two LIs), or after the first
    # rise, driven at 6 + H, is seen
    assert timeout == {"to_start": 6 + 8, "to_abort": 6 + 8, "to_edge": 6 + H_CLK + EDGE_LAT + 8}.get(case)
    regs = rep.trace.engines[0].regs   # no dst on a timeout, and `to` set; else the byte and r5 = 1
    if case in ("to_start", "to_edge"):
        assert regs[1] == 0x5A5A and regs[5] == 0
    elif case == "edge_wins":
        assert regs[1] == 0x4B and regs[5] == 1
    await cosim(dut, rep, Role.P1)


def stretch_xfer(hi=INF, abort=False, pp=False, nom=8):
    """a clocks 8 bits on an OD SCL with stretch (I2C-like: cpol 1, cpha 1): ONES on a shared OD
    SDA, or with `pp` r0 = 0xA54B on a push-pull line of a's (which a doesn't sample); into r4
    (0x5A5A before), then a BR TO over LI r5 1 in a's block."""
    d = Description("stx", parties=("a", "b"))
    scl = d.line("scl", "od", owner="a", idle=1)
    sda = d.line("sd", owner="a", idle=1) if pp else d.line("sda", "od", owner="shared", idle=1)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, stretch=True)
    prof = d.profile("H", nom=nom, min=nom - 1, max=hi)
    d.abort_to("end")
    d.li("r0", 0xA54B)
    d.li("r4", 0x5A5A)   # a timeout writes no dst
    d.xfer(8, lane, owner="a", prof=prof, src="r0" if pp else "ones", dst="r4", abort=abort)
    with d.only("a"):    # `to`, the role's own (R2-branch): r5 := 1 unless it is set
        d.br("ok", cond="to")
        d.li("r5", 1)
        d.label("ok")
        d.nop()
    d.label("end")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test()
@cocotb.parametrize(case=gl_one(["shift", "shift_pp", "sample", "last", "last_pp", "timeout", "abort", "stop"]))
async def test_xfer_stretch(dut, case):
    """isa §4.3, the RTL the clock owner of a stretch lane: a target holding SCL low after a release
    mid-byte (a glitch) shifts the rest of the step and its tb, and after the last release the step
    ends at the real rise (`last`; `last_pp` on a push-pull data line, where a samples nothing, so
    only the wait holds it, and the value is r0's low 8 bits); held past max, counted from the
    previous edge, a TIMEOUT: no dst and `to` set (with ABORT, abort_pc). `shift_pp`: each launch
    after the stretch moves with its edge (on the wire). `sample`: the target pulls SDA low before
    the release and lets it go while it holds SCL, as an I2C target does, and the owner samples
    that bit when it sees the real rise, so it reads 1: a mutant that sampled at the planned time
    survived every other co-sim test (found by #143's review). `stop`: `shift` at H = 60 with a RUN
    stop mid-step, after the stretched release: TB still reads the step's base, as tb moves only at
    the last edge (round 6's #1279 moved it at every release)."""
    pp = case in ("shift_pp", "last_pp")
    img = stretch_xfer(hi=12 if case in ("timeout", "abort") else INF, abort=case == "abort", pp=pp,
                       nom=60 if case == "stop" else 8)
    plain = model(img, Role.P0)
    k = 15 if case.startswith("last") else 5   # SCL's edges: the first fall, then rise, fall, ...: 15 the last release
    rel = plain.trace.wire_edges[0][k]
    sda_dip = [Glitch(1, rel - 4, 10, 0)] if case == "sample" else []
    rep = model(img, Role.P0, glitches=[Glitch(0, rel, 40 if case in ("timeout", "abort") else 10, 0)] + sda_dip)
    want = {"timeout": {"TIMEOUT"}, "abort": {"TIMEOUT", "ABORT"}}
    assert kinds(rep) == want.get(case, set()), kinds(rep)
    et = rep.trace.engines[0]
    # the model first: the release and all after it 10 late; the step's tb the real last rise; no dst
    if case not in ("timeout", "abort"):
        assert rep.trace.wire_edges[0][k] == rel + 10 and et.regs[4] == (0x4B if pp else 0xFF)
        assert et.regs[5] == 1
        tbs = [next(r.tb for r in t.trace.engines[0].records if r.op == "XFER") for t in (plain, rep)]
        assert tbs[1] == tbs[0] + 10 and (case != "stop" or tbs[1] > rel + 400), tbs
    if case == "shift_pp":   # a's launches on its own line: those after the release 10 later, the rest not
        sd0, sd1 = plain.trace.wire_edges[1], rep.trace.wire_edges[1]
        assert len(sd0) == len(sd1) and any(e > rel for e in sd0)
        assert sd1 == [e + 10 if e > rel else e for e in sd0], (sd0, sd1)
    elif case == "sample":   # the dip alone, unstretched, is in the sample's window: bit 2 reads 0
        assert model(img, Role.P0, glitches=sda_dip).trace.engines[0].regs[4] == 0xFB
    elif case == "timeout":
        assert et.regs[4] == 0x5A5A and et.regs[5] == 0
    if case == "stop":   # the stop lands about RUN_S0 after stop_at
        end = await cosim(dut, rep, Role.P0, stop_at=rel + 100 - RUN_S0)
        c = cut(rep, end)   # mid-step, after the release: tb is still the step's start, 0
        assert end > rel + 20 and c.pc == 2 and c.tb == 0, (end, rel, c.pc, c.tb)
        return
    await cosim(dut, rep, Role.P0)

@cocotb.test()
@cocotb.parametrize(msb=[False, True], check=[False, True], resync=[False, True])
async def test_xfer_follower(dut, msb, check, resync):
    """Unclocked XFER follower with each combination of MSB, CHK and RESYNC (isa §4.3). As the
    owner, the RTL's bit order shows only on its pins: `uart frame` in role tx checks it, LSB
    first only."""
    flags = dict(msb=msb, check=check, resync=resync)
    rep = follower(**flags)
    for f in FLAGS:
        flip = follower(**{**flags, f: not flags[f]})
        assert (flip.expected, flip.stimulus) != (rep.expected, rep.stimulus), f"{f} changes nothing here"
    await cosim(dut, rep, Role.P1)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)], peer_phase=[0, 3])
async def test_uart_frame(dut, role, peer_clock, peer_phase):
    """A UART frame as tx (P0), rx (P1) and mon, against peers up to 2% slow and out of phase."""
    await cosim(dut, model(frame(), role, peer_clock, peer_phase), role)


UART_WORDS = [0xA4, 0x3C, 0x00, 0xFF]  # 4: the TX FIFO's depth, all written before RUN


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)])
async def test_uart_protocol(dut, role, peer_clock):
    """The library UART (emu/protocols/uart.py) from the FIFOs, as tx, rx and mon, against peers up
    to 2% slow: tx takes its host's words by POP (the RTL from TXDATA), rx and mon push what they
    receive into RX (the RTL's read back over RXDATA). Plan step 4's M1 target."""
    rep = model(compile_desc(get("uart").build(bit_cycles=P)), role, peer_clock, host={Role.P0: UART_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else UART_WORDS) and et.tx_left == 0 and not et.events
    assert rep.tx == (UART_WORDS if role == Role.P0 else [])
    await cosim(dut, rep, role)


# The host's words written during the run: the first before RUN, then one at a time, each after
# the last frame has ended (a frame is 10 P = 200 cycles), in ticks of both parities
UART_LATE = [(400, 0x3C), (801, 0x00), (1202, 0xFF)]


@cocotb.test()
async def test_uart_late_host(dut):
    """The library UART's tx (P0) with its host writing TXDATA during the run (isa §4.4 POP, T5-stall):
    the first word before RUN, the others one at a time, each after the last frame has ended. The
    POP stalls for each, then takes it in the tick it lands, on an own cycle or the next one. Every
    other co-sim test writes its host words before RUN, so only a program's last POP stalls, and it
    never ends."""
    rep = model(compile_desc(get("uart").build(bit_cycles=P)), Role.P0, (49, 50),
                host={Role.P0: UART_WORDS[:1]}, late={Role.P0: UART_LATE})
    ets = rep.trace.engines
    edges = rep.trace.wire_edges[0]
    # the model first: every word sent and received, each frame's start bit a few cycles after its
    # word lands (the POP waited for it), none before
    assert ets[1].rx == UART_WORDS and ets[0].tx_left == 0 and not ets[0].events
    assert ets[0].tx_in == [0] + [t for t, _ in UART_LATE]
    for t, _ in UART_LATE:
        assert not [e for e in edges if t - 120 < e < t] and 0 < next(e for e in edges if e >= t) - t <= 8
    await cosim(dut, rep, Role.P0)


@cocotb.test()
@cocotb.parametrize(stop=[420, 600])
async def test_uart_late_host_stop(dut, stop):
    """`test_uart_late_host` stopped by the host (RUN 0) while the POP waits for the next word: what
    a RUN stop leaves of a stall, checked against the model cut there (PC, TB, r0-r7, the FIFOs,
    every tick up to the stop). The host has one port, so it finishes a TXDATA write it has started
    and writes no more: asked at 420, before the second word's write starts, the stop lands in
    the wait after the first frame; asked at 600, during that write, in the wait after the second."""
    rep = model(compile_desc(get("uart").build(bit_cycles=P)), Role.P0, (49, 50),
                host={Role.P0: UART_WORDS[:1]}, late={Role.P0: UART_LATE})
    end = await cosim(dut, rep, Role.P0, stop_at=stop)
    ticks = [t for t, _ in UART_LATE]
    # each frame takes 10 P after its word lands; the next word lands at the next tick in the list
    assert any(t + 10 * P < end < nxt for t, nxt in zip(ticks, ticks[1:])), (end, ticks)


POLL_PUSHES = [0x1111 * (i + 1) for i in range(8)]  # 8: the RX FIFO's depth, so none overflows
POLL_EVERY = 1500                                     # clk between pushes: DELAY 1495 (1496), LI, PUSH


@cocotb.test()
async def test_rxdata_polled(dut):
    """PUSH 8 words, 1500 clk apart, while the host reads RXDATA throughout the run, as a host
    streaming RX would. Each read takes about 400 clk and the gaps between them vary, so the
    pushes land all through a read: each word must arrive once and whole, and a read that finds RX
    empty returns 0 and pops nothing, even when the engine pushes during it (architecture §4)."""
    d = Description("rx_polled", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    for v in POLL_PUSHES:
        d.raw_delay(1495)
        d.li("r1", v)
        d.push("r1")
    d.halt()
    img = compile_desc(d)
    rep = model(img, Role.P0, peers=False)
    et = rep.trace.engines[0]
    assert et.rx == POLL_PUSHES and not et.events
    at = [now for pc, now in et.starts if decode(img.words[pc]).op == Op.PUSH]
    assert {b - a for a, b in zip(at, at[1:])} == {POLL_EVERY}
    await cosim(dut, rep, Role.P0, poll_rx=True)


SPI_CTL = [0, 0xA4, 0x3C]  # the frame token, then the frame's two bytes
SPI_PER = [0x5A, 0xC3]


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON], mode=[(0, 0), (0, 1), (1, 0), (1, 1)])
async def test_spi_protocol(dut, role, mode):
    """The library SPI (emu/protocols/spi.py), one 2-byte frame in each mode, as ctl, per and mon
    against peers 2% slow: the SELECT bus, the gated MISO and duplex XFERs from and to the FIFOs.
    Every role pushes (MISO << 8) | MOSI. MON samples both data lines, the second on tr_sample2.
    MISO is on pin 7, the last pin a deselect's gate must release."""
    img = compile_desc(get("spi").build(cpol=mode[0], cpha=mode[1], words=2))
    assert len(img.lines) < 8 and all(ln.pin is None for ln in img.lines)   # line i on pin i
    img = replace(img, lines=[replace(ln, pin=7) if ln.name == "miso" else ln for ln in img.lines])
    rep = model(img, role, (49, 50), host={Role.P0: SPI_CTL, Role.P1: SPI_PER})
    et = rep.trace.engines[0]
    assert et.rx == [0x5AA4, 0xC33C] and et.tx_left == 0 and not et.events
    names = [ln.name for ln in img.lines]
    mosi, miso = names.index("mosi"), names.index("miso")
    sampled = {p.fields[0] for p in rep.expected if p.kind == Kind.SAMPLE}
    assert sampled == {Role.P0: {miso}, Role.P1: {mosi}, Role.MON: {mosi, miso}}[role]
    await cosim(dut, rep, role, sample2=True)


I2C_HOST = {  # the controller's host words: the address byte, then the transaction's two data bytes
    "ack": [0x5A << 1, 0xA4, 0x3C],
    "nack": [0x50 << 1, 0xA4, 0x3C],   # not the target's address
}
I2C_RX = {  # what each role pushes into RX, and the events it logs
    "ack": {Role.P0: ([], set()), Role.P1: ([0xA4, 0x3C], set()), Role.MON: ([0xA4, 0x3C], set())},
    "nack": {Role.P0: ([1], set()), Role.P1: ([], set()), Role.MON: ([], {"BUS"})},
}


def i2c(role, case="ack", peer_clock=(49, 50), ldelay=12):
    img = compile_desc(get("i2c").build(data_bytes=2, ldelay=ldelay))
    return model(img, role, peer_clock, host={Role.P0: I2C_HOST[case]})


@cocotb.test()
@cocotb.parametrize(case=list(I2C_HOST), role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)])
async def test_i2c_protocol(dut, case, role, peer_clock):
    """The library I2C write (emu/protocols/i2c.py) with two data bytes, as ctl, tgt and mon,
    against peers up to 2% slow: COND START and STOP, OD lanes and their lets-go, the lead blocks.
    ack: the target ACKs its address and the data, and it and MON push the bytes. nack: the
    controller ends the transaction and pushes 1; MON follows the data byte speculatively, and the
    STOP makes that a bus exit."""
    rep = i2c(role, case, peer_clock)
    et = rep.trace.engines[0]
    rx, events = I2C_RX[case][role]
    assert et.rx == rx and et.tx_left == 0 and {ev.kind for ev in et.events} == events
    await cosim(dut, rep, role)


I2C_REG_HOST = {  # the controller's host words: address W, the register, address R
    "ack": [0x5A << 1, 0x44, 0x5A << 1 | 1],
    "nack_r": [0x5A << 1, 0x44, 0x50 << 1 | 1],   # a read address that isn't the target's
    "nack_w": [0x50 << 1, 0x44, 0x50 << 1 | 1],   # another device's transaction
}
I2C_REG_RX = {  # what each role pushes into RX, and the events it logs
    "ack": {Role.P0: ([0x68, 0xA5], set()), Role.P1: ([0x44], set()), Role.MON: ([0x44, 0x68, 0xA5], set())},
    "nack_r": {Role.P0: ([0x100], set()), Role.P1: ([0x44], set()), Role.MON: ([0x44], {"BUS"})},
    "nack_w": {Role.P0: ([0x100], set()), Role.P1: ([], set()), Role.MON: ([], {"BUS"})},
}


@cocotb.test()
@cocotb.parametrize(case=list(I2C_REG_HOST), role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)])
async def test_i2c_reg_protocol(dut, case, role, peer_clock):
    """The library I2C register read (emu/protocols/i2c_reg.py) with two data bytes, as ctl, tgt
    and mon, against peers up to 2% slow: a repeated START in the middle of the transaction, the
    target sending from registers on the controller's clock, the controller's ACK then NACK. ack:
    the target serves 0x68, 0xA5 and pushes the register number. nack_r: the target NACKs the
    read address after the repeated START; the controller pushes NACK (0x100), and MON's
    speculative data byte becomes a bus exit at the STOP. nack_w: the same at the write address."""
    img = compile_desc(get("i2c_reg").build(data_bytes=2))
    rep = model(img, role, peer_clock, host={Role.P0: I2C_REG_HOST[case]})
    et = rep.trace.engines[0]
    rx, events = I2C_REG_RX[case][role]
    assert et.rx == rx and et.tx_left == 0 and {ev.kind for ev in et.events} == events
    await cosim(dut, rep, role)


# plan B1's device stand-in: the target serves a register map, looked up by a binary search in its
# role block while the controller makes the repeated START
I2C_REG_MAP = {0x75: 0x68, 0x3B: 0x01, 0x3C: 0xF4, 0x41: 0x0D, 0xFF: 0x5C, 0x00: 0x99}
I2C_REG_MAP_READS = [0x3A, 0xFF]   # below a key (0xFF, then 0x3B's 0x01); 0xFF, then 0x00 (wraps)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON], peer_clock=[(1, 1), (49, 50)])
async def test_i2c_reg_map_protocol(dut, role, peer_clock):
    """The register read with a register map (`regs`, plan B1's stand-in) at 400 kHz, two bytes a
    read, as ctl, tgt and mon: byte i is the map's register reg + i, a register not in it reads
    0xFF; the lookup runs while SCL is low in the repeated START. The second read's words reach the controller's TX FIFO during the run."""
    from emu.protocols.i2c_reg import serves
    img = compile_desc(get("i2c_reg").build(half_cycles=50, data_bytes=2, regs=I2C_REG_MAP))
    first, second = ([0x5A << 1, r, 0x5A << 1 | 1] for r in I2C_REG_MAP_READS)
    rep = model(img, role, peer_clock, host={Role.P0: first}, late={Role.P0: [(4000 + 400 * k, w) for k, w in enumerate(second)]})
    et = rep.trace.engines[0]
    served = {r: serves(r, 2, I2C_REG_MAP) for r in I2C_REG_MAP_READS}
    assert served == {0x3A: [0xFF, 0x01], 0xFF: [0x5C, 0x99]}
    rx = {Role.P0: [b for r in I2C_REG_MAP_READS for b in served[r]], Role.P1: I2C_REG_MAP_READS,
          Role.MON: [w for r in I2C_REG_MAP_READS for w in [r, *served[r]]]}[role]
    assert et.rx == rx and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)

PS2_DEV = [0x00, 0xFF, 0x1C, 0xF0]  # 4: the TX FIFO's depth. No ones, all ones, 'A' pressed and released


def ps2(role, glitches=(), **kw):
    img = compile_desc(get("ps2").build(half_cycles=49, **kw))
    return model(img, role, (49, 50), glitches=glitches, host={Role.P0: PS2_DEV})


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_ps2_protocol(dut, role):
    """The library PS/2 (emu/protocols/ps2.py) at a half period of 49 cycles (the compiler takes
    18 at 2%), as dev, host and mon, against peers 2% slow: the start bit's CLK fall, which the
    receivers wait for unbounded and read DATA at with RAW GET, then a 10-bit OD lane (cpol 1,
    cpha 0) the device clocks from a register, bounded with ABORT; the device's parity and the
    receivers' start, stop and parity checks in role blocks."""
    rep = ps2(role)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else PS2_DEV) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P1, Role.MON]))
async def test_ps2_parity_error(dut, role):
    """DATA pulled low around frame 1's parity bit (0xFF's is 1): the receiver pushes that byte
    with ERR (0x100), and the frames after it arrive clean."""
    falls = ps2(role).trace.wire_edges[1][0::2]   # CLK's falling edges, where the host samples
    rep = ps2(role, glitches=[Glitch(0, falls[11 * 1 + 9] - 24, 49, 0)])
    assert rep.trace.engines[0].rx == [0x00, ERR | 0xFF, 0x1C, 0xF0]
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P1, Role.MON]))
async def test_ps2_clock_stall_aborts(dut, role):
    """CLK held high inside frame 1 for 6 half periods, past the receivers' 4-half-period timeout:
    the receiver logs TIMEOUT and ABORT, goes back to wait for a start bit, aborts again in the
    gap after the rest of frame 1, and gets frames 2 and 3. The RTL's timeout, abort and RAW GET
    against the model's."""
    gap = 6 * 49
    falls = ps2(role, gap_cycles=gap).trace.wire_edges[1][0::2]
    rep = ps2(role, glitches=[Glitch(1, falls[11 + 3] - 24, 6 * 49, 1)], gap_cycles=gap)
    et = rep.trace.engines[0]
    assert [e.kind for e in et.events].count("ABORT") == 2 and et.rx[0] == 0x00 and et.rx[-2:] == [0x1C, 0xF0]
    await cosim(dut, rep, role)


OW_US = 4   # cycles per µs: a slow clock keeps the run short (the compiler accepts 2 at 2%)
# 7 of the ROM's 8 bytes: MON pushes the command too, and RX holds 8 words until the host reads it
# after the run. The 7th byte still comes from r7, so the device's byte rotation is all used.
OW_ROM = list(default_rom())[:7]
OW_RX = {Role.P0: OW_ROM, Role.P1: [READ_ROM], Role.MON: [READ_ROM] + OW_ROM}


WIEGAND_QUICK = dict(pulse_cycles=40, interval_cycles=600, timeout_cycles=2000)
WIEGAND_WORDS = [w for fc in (17 << 16 | 4242, 200 << 16 | 65535) for w in wiegand_frame_words(fc)]
NEC_WORDS = [0x04, 0x08, 0, 0x200]     # a code (address, command), then a repeat code
DALI_CTL = [0xFF05, 0x01A0, 0xA3C4]     # three queries (address << 8 | data)
DALI_LEVEL = 0x5A                      # the gear's compiled-in answer
DALI_RX = {Role.P0: [DALI_LEVEL] * 3, Role.P1: DALI_CTL,
           Role.MON: [w for c in DALI_CTL for w in (c, DALI_LEVEL)]}
I2S_WORDS = [0x8001, 0x7FFE, 0x1234, 0xA5C3]   # two stereo frames (left, right), 16 bits
CEC_WORDS = [0x04, 0x44, 0x03, 0x100]  # 0 to 4 (acked), then 0 to 3 (nobody acks) with a bad EOM
CEC_RX = [0x04, 0x44, 0x203, 0x300]    # NAK 0x200, ERR 0x100
J1850_WORDS = [0x6C, 0x33, 0xF1, 0x59]  # two 1-byte frames (byte, CRC byte)
J1850_RX = [0x6C, 0x33, 0x10, 0xF1, 0x59, 0x10]    # each frame, then the ECU's IFR (address 0x10)
SPDIF_WORDS = [0x1234, 0xABCD, 0x8001, 0x7FFE]   # two frames (left, right)
SPDIF_RX = [0x1234, 0xABCD, 0x188, 0x8001, 0x7FFE, 0x0000]   # each frame, then its status (BLOCK, C bits, parity)
SENT_WORDS = [8, 0x748, 0x748]   # one message: status, signal 1, signal 2 (data 7 4 8 7 4 8, CRC 3)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_wiegand_protocol(dut, role):
    """The library Wiegand (emu/protocols/wiegand.py) at short timings (40-cycle pulses every 600),
    as reader, panel and mon, against peers 2% slow: two H10301 frames, d0 or d1 pulled low per
    bit from the reader's role block, the panel and monitor polling both lines with RAW JPIN.
    They poll forever, so the model never goes quiescent: the host stops the run (RUN 0) after
    both frames, and the RTL is compared with the model cut there, RX included."""
    img = compile_desc(get("wiegand").build(**WIEGAND_QUICK))
    rep = model(img, role, (49, 50), host={Role.P0: WIEGAND_WORDS}, max_ticks=40_000, settle=False)
    assert all(e.rx == WIEGAND_WORDS for e in rep.trace.engines if e.role != Role.P0) and not rep.trace.engines[0].events
    assert cut(rep, 38_000).trace.engines[0].rx == ([] if role == Role.P0 else WIEGAND_WORDS)
    await cosim(dut, rep, role, stop_at=38_000)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_nec_protocol(dut, role):
    """The library NEC IR (emu/protocols/nec.py) at a unit of 200 cycles (the compiler takes 55 at
    2%), as tx, rx and mon, against peers 2% slow: the leading burst as HOLD 0 steps and a bounded
    COND RISE, each bit and frame-or-repeat decided by a 1-bit XFER the remote drives from a
    register, and the receivers' inverse checks in role blocks; a code, then a repeat code."""
    img = compile_desc(get("nec").build(unit=200, gap_units=4))
    rep = model(img, role, (49, 50), host={Role.P0: NEC_WORDS}, max_ticks=200_000)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else NEC_WORDS) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


RC5_WORDS = [rc5_word(31, 63, 1), rc5_word(0, 0, 0), rc5_word(5, 0x6A, 1)]   # the last is extended RC-5 (S2 = 0)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_rc5_protocol(dut, role):
    """The library RC-5 IR (emu/protocols/rc5.py) at a half-bit of 200 cycles (RC-5's is 35556 at
    40 MHz), as tx, rx and mon, against peers 2% slow: each bit's first half a 1-bit XFER from the
    sender's register, sampled by every role, then a COND FALL or RISE for the mid-bit edge that
    re-anchors; three frames, all-ones, all-zeros and an extended command."""
    img = compile_desc(get("rc5").build(half=200, period=40))
    rep = model(img, role, (49, 50), host={Role.P0: RC5_WORDS}, max_ticks=200_000)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else RC5_WORDS) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


SWD_BAD = swd_request(1, 1, 0x4) ^ 0x20     # parity flipped: the target doesn't answer
SWD_HOST = {"read": [swd_request(0, 1, 0x0), SWD_BAD],   # 8 RX words: RX_DEPTH
            "write": [swd_request(0, 0, 0x8), 0xBEEF, 0x1234]}


@cocotb.test()
@cocotb.parametrize(op=["read", "write"], role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_swd_protocol(dut, op, role):
    """The library SWD (emu/protocols/swd.py) at a 1 MHz SWCLK, as host, target and mon, against
    peers 2% slow: the line reset and JTAG-to-SWD switch, then a read the target answers with
    its IDCODE and a request with a bad parity it doesn't answer, or one write; each party checks
    the request and data parity, the turnarounds release SWDIO (open drain), and every role
    pushes request, data halves and ACK per packet."""
    img = compile_desc(get("swd").build(op=op))
    rep = model(img, role, (49, 50), host={Role.P0: SWD_HOST[op]}, max_ticks=100_000)
    if op == "read":     # the bad request: ACK as read 7 (none), data all 1s, parity error (8)
        want = [SWD_HOST[op][0], SWD_IDCODE & 0xFFFF, SWD_IDCODE >> 16, 1, SWD_BAD, 0xFFFF, 0xFFFF, 7 | 8]
    else:
        want = SWD_HOST[op] + [1]
    et = rep.trace.engines[0]
    assert et.rx == want and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


MW_HOST = mw_words("read", 5) + mw_words("read", 3) + mw_words("write", 2, 0xBEEF)   # 4 words: TX_DEPTH
MW_RX = {Role.P0: [MW_VALUES[1], MW_VALUES[3]], Role.P1: [MW_HOST[0], MW_HOST[1], MW_HOST[2], 0xBEEF],
         Role.MON: [MW_HOST[0], MW_VALUES[1], MW_HOST[1], MW_VALUES[3], MW_HOST[2], 0xBEEF]}


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_microwire_protocol(dut, role):
    """The library Microwire 93C46 EEPROM (emu/protocols/microwire.py) at a 1 MHz SK, as controller,
    EEPROM and mon, against peers 2% slow: two READs (the dummy 0, then 16 bits the EEPROM serves
    from its contents) and a WRITE with its busy-then-ready status check on DO; every party
    branches on the opcode it clocked in."""
    img = compile_desc(get("microwire").build())
    rep = model(img, role, (49, 50), host={Role.P0: MW_HOST}, max_ticks=100_000)
    et = rep.trace.engines[0]
    assert et.rx == MW_RX[role] and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role, sample2=True)   # A0's duplex step: MON samples DO on tr_sample2


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_dali_protocol(dut, role):
    """The library DALI (emu/protocols/dali.py) at a half bit of 100 cycles (DALI's is 16667 at
    40 MHz), as ctl, gear and mon, against peers 2% slow, with query=True: three forward frames,
    each answered by a backward frame of the gear's compiled-in level. One open-drain line,
    Manchester halves sampled by XFERs with CHK and RESYNC re-anchoring on every edge, the stop
    bits and the backward frame's start checked by level, the pairs checked in role blocks; a
    monitor pushes (forward, backward) pairs."""
    img = compile_desc(get("dali").build(te=100, query=True, level=DALI_LEVEL))
    rep = model(img, role, (49, 50), host={Role.P0: DALI_CTL}, max_ticks=100_000)
    et = rep.trace.engines[0]
    assert et.rx == DALI_RX[role] and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_i2s_protocol(dut, role):
    """The library I2S (emu/protocols/i2s.py) at 16 bits and an SCK half period of 13 cycles (the
    compiler's shortest at 2%), as tx (the clock master), rx and mon, against peers 2% slow: two
    stereo frames, each sample a clocked XFER of 15 bits, a HOLD on WS (its change one bit before
    the next MSB, checked by level) and a 1-bit XFER for the LSB; receivers sync on a WS rise
    then fall."""
    img = compile_desc(get("i2s").build(bits=16, half_cycles=13))
    rep = model(img, role, (49, 50), host={Role.P0: I2S_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else I2S_WORDS) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_cec_protocol(dut, role):
    """The library HDMI-CEC (emu/protocols/cec.py) at a unit of 20 cycles (CEC's 50 µs is 2000 at
    40 MHz), as initiator, follower (address 4) and mon, against peers 2% slow: one shared
    open-drain line, every bit timed from the initiator's fall, the follower taking over the
    ACK slot's low and a SHARED XFER carrying the answer; an acked message, then one nobody acks
    with its EOM sent wrong. Every role, the initiator too, pushes each block as heard."""
    img = compile_desc(get("cec").build(unit=20, blocks=1, gap_bits=0))
    rep = model(img, role, (49, 50), host={Role.P0: CEC_WORDS}, max_ticks=100_000)
    et = rep.trace.engines[0]
    assert et.rx == CEC_RX and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_j1850_protocol(dut, role):
    """The library SAE J1850 VPW (emu/protocols/j1850.py) at 4 cycles a µs (J1850's is 40 at
    40 MHz), as tester, ECU and mon, against peers 2% slow: one shared open-drain line through an
    inverting transceiver, each symbol one COND with `meas` checked against J1850's receive
    windows, the sender's long symbols padded by RAW DELAYs in a role block, the ECU's in-frame
    response (EOD, NB, its address), and the CRC byte computed and checked with the CRC unit."""
    img = compile_desc(get("j1850").build(unit=4, nbytes=1))
    rep = model(img, role, (49, 50), host={Role.P0: J1850_WORDS}, max_ticks=100_000)
    et = rep.trace.engines[0]
    assert et.rx == J1850_RX and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_spdif_protocol(dut, role):
    """The library S/PDIF (emu/protocols/spdif.py) at a half-cell of 40 cycles (48 kHz's is 6.5 at
    40 MHz), as tx, rx and mon, against peers 2% slow: biphase-mark cells, each boundary a COND
    whose kind a branch on the last level picks, a HOLD on the first half and a 1-bit XFER on the
    second; B/M/W preambles checked by HOLDs, a COND and samples; two frames in a 2-frame block,
    channel status bit 0 set, so the first frame's status has BLOCK and both C bits."""
    img = compile_desc(get("spdif").build(half=40, block=2, channel_status=1))
    rep = model(img, role, (49, 50), host={Role.P0: SPDIF_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else SPDIF_RX) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


# A note on with a clock byte between its data bytes; a second note on by running status, cut short
# by a program change: the wire is 90 3C F8 40 3E C1 05. The last four words are written during the
# run, each once the sender has popped room for it (TX FIFO 4)
MIDI_WORDS = [0x90, 0x3C, 0xF8, 0x40]
MIDI_LATE = [(4500, 0x90), (6500, 0x3E), (8500, 0xC1), (10500, 0x05)]
MIDI_RX = [0xF8, 0x90, 0x3C, 0x40, 0x290, 0xC1, 0x05]   # 0x290: CUT | 0x90


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_midi_protocol(dut, role):
    """The library MIDI (emu/protocols/midi.py) at a bit of 200 cycles (31250 baud's is 1280 at
    40 MHz), as out, in and mon, against peers 2% slow: UART 8N1 bytes with ABORT on each step;
    the sender's pops, data-byte count and running-status compare in a role block, which drops
    the second 0x90 and sends the 0xC1 after a short note in full; the receivers' parse in
    another, branching on each byte: the clock byte pushed before the note it came in, the
    running-status note rebuilt and then cut short by a channel status (CUT), the program
    change's one data byte."""
    img = compile_desc(get("midi").build(bit_cycles=200))
    rep = model(img, role, (49, 50), host={Role.P0: MIDI_WORDS}, late={Role.P0: MIDI_LATE}, max_ticks=40_000)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else MIDI_RX) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


SF_HOST = {   # the controller's host words (4 at most: TX_DEPTH), the flash's, then each role's RX
    "read": (sf_command("rdid") + sf_command("read", 0x0ABCDE, n=1), sf_served([0x5A]),
             {Role.P0: [*SF_ID, 0x5A], Role.P1: [0x9F, 0x03, 0x0A, 0xBCDE],
              Role.MON: [0x9F, *SF_ID, 0x03, 0x0A, 0xBCDE, 0x5A]}),
    "erase": (sf_command("wren") + sf_command("se", 0x00F000), [],
              {Role.P0: [0x03, 0x00], Role.P1: [0x06, 0x20, 0x00, 0xF000, 0x05, 0x05],
               Role.MON: [0x06, 0x20, 0x00, 0xF000, 0x05, 0x03, 0x05, 0x00]}),
    "program": (sf_command("pp", 0x123456, [0xA5]), [],          # no WREN: ignored, one poll
                {Role.P0: [0x00], Role.P1: [0x02, 0x12, 0x3456, 0xA5, 0x05],
                 Role.MON: [0x02, 0x12, 0x3456, 0xA5, 0x05, 0x00]}),
}


@cocotb.test()
@cocotb.parametrize(op=["read", "erase", "program"], role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_spiflash_protocol(dut, op, role):
    """The library SPI NOR flash (emu/protocols/spiflash.py) at its shortest SCK half period (15
    cycles), mode 0, as controller, flash and mon, against peers 2% slow: RDID and a 1-byte READ
    the flash serves from its TX FIFO; WREN, an SE and the controller's status polls (busy once,
    then ready); a PP without WREN, ignored. CS is a SELECT bus, MISO gated; READ, PP and RDSR
    end in a bus exit for the flash and mon (the controller decides per byte in a lead block)."""
    ctl, flash, rx = SF_HOST[op]
    img = compile_desc(get("spiflash").build(half_cycles=15, erase_polls=1))
    rep = model(img, role, (49, 50), host={Role.P0: ctl, Role.P1: flash}, max_ticks=100_000)
    et = rep.trace.engines[0]
    exits = {"read": 1, "erase": 2, "program": 2}[op]
    assert et.rx == rx[role] and et.tx_left == 0
    assert [e.kind for e in et.events] == ([] if role == Role.P0 else ["BUS"] * exits)
    await cosim(dut, rep, role)


QUAD_MOVES = [3, -5, 2, 7]                       # signed step counts
QUAD_WORDS = [m & 0xFFFF for m in QUAD_MOVES]
QUAD_RX = [3, 0x7FFE, 0, 7]                      # the position after each move, 15 bits


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_quadrature_protocol(dut, role):
    """The library quadrature encoder (emu/protocols/quadrature.py) at its shortest step, 12 cycles
    (the default is 4000, 100 µs), pushed after 400 still, as enc, ctr and mon, against peers 2%
    slow: four moves (3, -5, 2 and 7 steps: three forward, one back), A and B stepped through the
    Gray sequence by RAW SETs from the encoder's role block, the counter and monitor polling both
    lines with RAW JPIN, one block of code per phase. They poll forever, so the model never goes quiescent: the host stops the run
    (RUN 0) after the last push, and the RTL is compared with the model cut there, RX included."""
    img = compile_desc(get("quadrature").build(step_cycles=12, idle_cycles=400))
    rep = model(img, role, (49, 50), host={Role.P0: QUAD_WORDS}, max_ticks=4_000, settle=False)
    assert all(e.rx == QUAD_RX and not e.events for e in rep.trace.engines if e.role != Role.P0)
    assert rep.trace.engines[0].tx_left == 0
    assert cut(rep, 3_600).trace.engines[0].rx == ([] if role == Role.P0 else QUAD_RX)
    await cosim(dut, rep, role, stop_at=3_600)


SERVO_WORDS = [1 << 12 | 150, 100, 200, 147]     # 150 µs in 2 frames, then 100, 200, 147 µs
SERVO_RX = [153, 102, 204, 150]                 # measured against a controller 2% slow (50/49)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_servo_protocol(dut, role):
    """The library RC servo PWM (emu/protocols/servo.py) at 4 cycles a µs (a servo's is 40 at
    40 MHz), widths 100-200 µs and a 600 µs gap, as ctl, servo and mon, against peers 2% slow:
    each pulse a COND RISE, a HOLD and a COND FALL the controller reaches after a counted loop of
    RAW DELAYs in its role block, measured by the receivers with `meas`; the gap an unclocked
    XFER of zeros and the next rise's COND, also measured; widths divided by the unit, rounded and
    flagged in the receivers' block, each new one pushed. A receiver here is nominal and the
    controller slow, so it reads each width 2% long."""
    img = compile_desc(get("servo").build(unit=4, lo=100, hi=200, gap=600))
    rep = model(img, role, (49, 50), host={Role.P0: SERVO_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else SERVO_RX) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


EM4100_WORDS = [0xF7, 0x0000, 0xAAAA]   # one ID: version 0xF7 (1s on past the header), serial 0x0000AAAA


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_em4100_protocol(dut, role):
    """The library EM4100 (emu/protocols/em4100.py) at a half-bit of 80 cycles (RF/64's is 10240 at
    40 MHz), as tag, reader and mon, against peers 2% slow: one ID sent twice, back to back, as
    64-bit Manchester frames; per bit a 1-bit XFER on the first half from a register, a COND whose
    kind a branch on the sample picks, and a HOLD; the header found by a shift register of the
    bits outside role blocks, rows, row and column parities and the stop bit counted and checked
    in the same loop, the tag's ID rotating through its own readback."""
    img = compile_desc(get("em4100").build(half=80, frames=2))
    rep = model(img, role, (49, 50), host={Role.P0: EM4100_WORDS}, max_ticks=100_000)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else EM4100_WORDS * 2) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


SIRC_WORDS = [0xFFF, 0xFF, 0x555, 0x00]     # two 20-bit frames: all ones; alternating, then zeros


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_sirc_protocol(dut, role):
    """The library Sony SIRC IR (emu/protocols/sirc.py), 20-bit frames at a unit of 100 cycles
    (SIRC's is 24000 at 40 MHz), as tx, rx and mon, against peers 2% slow: the start burst checked
    by HOLDs and its rise by a COND, each bit's burst width read by a 1-bit XFER at 1.5 units from
    its fall, then a COND for the burst's end or the next fall; the end checked by HOLDs, and two
    words pushed a frame. The remote keeps the 70-unit period with a delay loop a unit a 0 bit."""
    img = compile_desc(get("sirc").build(unit=100, bits=20, period=70))
    rep = model(img, role, (49, 50), host={Role.P0: SIRC_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else SIRC_WORDS) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


SBUS_WORDS = [0x7FF, 0x0F, 0x2AA, 0x0C]          # two frames: channel 1, then the flags
SBUS_RX = [0x7FF, 0x8000 | 0x0F, 0x2AA, 0x8000 | 0x0C]   # channel 1, then STATUS with the flags


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_sbus_protocol(dut, role):
    """The library Futaba S.BUS (emu/protocols/sbus.py) at a bit of 120 cycles (S.BUS's 100000 baud
    is 400 at 40 MHz), as tx, rx and mon, against peers 2% slow: two 25-byte frames on an inverted
    8E2 line, channel 1 from the host and 15 sent as the compiled-in 1024, each byte a COND RISE
    with `meas`, start and stop bits checked by HOLDs and a 9-bit XFER with CHK; the tx packs the
    11-bit channels into bytes and computes the parity with ALU steps between bytes, the receivers
    unpack, check parity, header and footer, and every role follows 12 bits of quiet between
    frames."""
    img = compile_desc(get("sbus").build(bit_cycles=120, channels=1, period=None))
    rep = model(img, role, (49, 50), host={Role.P0: SBUS_WORDS}, max_ticks=200_000)
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else SBUS_RX) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_sent_protocol(dut, role):
    """The library SAE J2716 SENT (emu/protocols/sent.py) at a tick of 44 cycles (3 µs is 120 at
    40 MHz), as sensor, ECU and mon, against peers 2% slow: one message, every edge a COND with
    `meas`; the sync checked by 13 HOLDs with ABORT and a bounded COND; each nibble decoded
    against the sync by successive approximation in ALU steps, the CRC by rotations and
    reductions (no CRC unit); the sensor's pulse lengths padded by RAW DELAYs that branches on
    the nibble's bits pick. The sensor ends with the next sync's fall, held low, waiting for its
    host."""
    img = compile_desc(get("sent").build(tick=44))
    rep = model(img, role, (49, 50), host={Role.P0: SENT_WORDS})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else SENT_WORDS) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


def onewire(role, peers=True):
    img = compile_desc(get("onewire").build(us=OW_US, rbytes=7, rom=tuple(OW_ROM)))
    return model(img, role, (49, 50), peers=peers, host={Role.P0: [READ_ROM]})


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_onewire_protocol(dut, role):
    """The library 1-Wire (emu/protocols/onewire.py), one Read ROM, as ctl, dev and mon, against
    peers 2% slow: reset and presence on a shared OD line, write slots sent from a register, read
    slots, unclocked XFERs of up to 5 sub-bits, the bit and byte loops, and the device's ROM
    moving down a byte at a time."""
    rep = onewire(role)
    et = rep.trace.engines[0]
    assert et.rx == OW_RX[role] and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
async def test_onewire_no_device(dut):
    """The controller alone: nobody answers the reset, so it pushes NOPRES, and its read slots
    read 0xFF, as on an empty bus."""
    rep = onewire(Role.P0, peers=False)
    assert rep.trace.engines[0].rx == [NOPRES] + [0xFF] * 7 and not rep.trace.engines[0].events
    await cosim(dut, rep, Role.P0)


WS2812_CTL = [0xA5, 0x00, 0xFF]   # one LED's green, red and blue: mixed, no ones, all ones


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_ws2812_protocol(dut, role):
    """The library WS2812 (emu/protocols/ws2812.py), one LED's three bytes at the shortest bit
    the compiler accepts at 2% (41 cycles), as ctl, led and mon, against peers 2% slow: a COND
    RISE starting every bit, one XFER from ONES sampled at its middle, the bit shaped by RAW
    DELAYs and RAW SETs in the controller's role block, a COND RISE with a maximum and ABORT
    inside a byte, and the reset as a RAW DELAY before the next frame."""
    img = compile_desc(get("ws2812").build(period=41, leds=1, reset=200))
    rep = model(img, role, (49, 50), host={Role.P0: WS2812_CTL})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else WS2812_CTL) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


# from power-on: function sets to 8 bits and to 4 as single nibbles, function set (2 lines), "H"
HD44780_CTL = [HD_NIBBLE | 0x30, HD_NIBBLE | 0x20, 0x28, HD_RS | 0x48]


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_hd44780_protocol(dut, role):
    """The library HD44780 (emu/protocols/hd44780.py), the 4-bit start-up, a command and a
    character at the shortest E pulse and low the compiler accepts at 2% (3 and 64 cycles), as
    ctl, lcd and mon, against peers 2% slow: six push-pull lines, RAW SETs behind branches in the
    controller's role block, one E pulse a frame as COND RISE and FALL, and RAW GETs after E falls
    into the LCD's 8-bit and 4-bit modes, with branches inside its role block."""
    img = compile_desc(get("hd44780").build(pulse=3, nibble=64, gap=200))
    rep = model(img, role, (49, 50), host={Role.P0: HD44780_CTL})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else HD44780_CTL) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


JTAG_TDI = [0xFFFF, 0xFFFF, 0x1234, 0xABCD]   # two reads: all 1s (as real tools send), then a pattern
JTAG_ID = [DEFAULT_IDCODE & 0xFFFF, DEFAULT_IDCODE >> 16]


def jtag(role, peers=True):
    img = compile_desc(get("jtag").build(half_cycles=23))
    return model(img, role, (49, 50), peers=peers, host={Role.P0: JTAG_TDI})


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_jtag_protocol(dut, role):
    """The library JTAG (emu/protocols/jtag.py), two IDCODE reads at the shortest half period the
    compiler accepts at 2% (23), as ctl, tgt and mon, against peers 2% slow: a TMS lane and a
    duplex TDI/TDO lane on one clock, a RAW SET of TMS between two XFERs, and 32-bit words built
    from 8, 8, 8, 7 and 1-bit XFERs. ctl and mon push the IDCODE, tgt the TDI bits."""
    rep = jtag(role)
    et = rep.trace.engines[0]
    assert et.rx == (JTAG_TDI if role == Role.P1 else JTAG_ID * 2) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role, sample2=True)   # MON samples TDO on tr_sample2


@cocotb.test()
async def test_jtag_no_target(dut):
    """The controller alone: TDO floats high, so it reads an IDCODE of all 1s, as real tools do on
    an empty chain."""
    rep = jtag(Role.P0, peers=False)
    assert rep.trace.engines[0].rx == [0xFFFF] * 4 and not rep.trace.engines[0].events
    await cosim(dut, rep, Role.P0)


MDIO_HOST = {  # the STA's host words: frames to the library PHY (1) and to one nobody answers
    "read": [read_header(1, 2), read_header(2, 3), read_header(1, 3)],
    "write": [write_header(1, 4), 0xBEEF, write_header(5, 4), 0x1234],
}
MDIO_RX = {  # what each role pushes into RX
    "read": {Role.P0: [0x1622, 0xFFFF, 0x1622], Role.P1: [read_header(1, 2), read_header(1, 3)],
             Role.MON: [read_header(1, 2), 0x1622, read_header(2, 3), 0xFFFF, read_header(1, 3), 0x1622]},
    "write": {Role.P0: [], Role.P1: [write_header(1, 4), 0xBEEF],
              Role.MON: [write_header(1, 4), 0xBEEF, write_header(5, 4), 0x1234]},
}


MDIO_H = {"read": 19, "write": 17}   # the shortest half periods the compiler accepts at 2%


def mdio(op, role, peers=True):
    img = compile_desc(get("mdio").build(op=op, half_cycles=MDIO_H[op]))
    return model(img, role, (49, 50), peers=peers, host={Role.P0: MDIO_HOST[op]})


@cocotb.test()
@cocotb.parametrize(op=["read", "write"], role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_mdio_protocol(dut, op, role):
    """The library MDIO (emu/protocols/mdio.py), Clause 22 frames at the shortest half period the
    compiler accepts at 2% (19 for a read, 17 for a write), as sta, phy and mon, against peers 2%
    slow: a cpol 0, cpha 0 lane on one shared OD line for both directions, the PHY's work done in
    the gaps before the register's and the turnaround's XFERs (a cpha 0 data owner's first bit
    goes out at its step's start) and every push at the frame's end, and frames to another PHY
    that nobody answers (read 0xFFFF)."""
    rep = mdio(op, role)
    et = rep.trace.engines[0]
    assert et.rx == MDIO_RX[op][role] and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
async def test_mdio_no_phy(dut):
    """The STA alone: MDIO stays released, so every read gets 0xFFFF."""
    rep = mdio("read", Role.P0, peers=False)
    assert rep.trace.engines[0].rx == [0xFFFF] * 3 and not rep.trace.engines[0].events
    await cosim(dut, rep, Role.P0)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]), fmt=[("even", 1), ("odd", 2)])
async def test_uart_parity_protocol(dut, role, fmt):
    """The library UART with parity (8E1, 8O2), as tx, rx and mon against peers 2% slow: the
    transmitter's parity fold in its role block, a 9-bit XFER, a two-bit stop HOLD. The receivers
    push each word with its parity bit above it."""
    parity, stop = fmt
    img = compile_desc(get("uart").build(bit_cycles=P, parity=parity, stop_bits=stop))
    rep = model(img, role, (49, 50), host={Role.P0: UART_WORDS})
    et = rep.trace.engines[0]
    want = [wire_word(w, parity=parity) for w in UART_WORDS]
    assert any(w >> 8 for w in want) and any(not w >> 8 for w in want), "both parity bits occur"
    assert et.rx == ([] if role == Role.P0 else want) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


DMX_WIN = dict(slots=4, first=2, count=2)
DMX_VALUES = [0x11, 0xA4, 0x3C, 0xFF]   # 4: the TX FIFO's depth, one packet


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_dmx512_protocol(dut, role):
    """The library DMX512 (emu/protocols/dmx512.py) at 40-cycle bits, one 4-slot packet, as
    console, fixture and mon against peers 2% slow: BREAK and MARK AFTER BREAK as CONDs, the
    start-code check and the channel window (2-3) in role blocks, the slot loop."""
    img = compile_desc(get("dmx512").build(bit_cycles=40, **DMX_WIN))
    rep = model(img, role, (49, 50), host={Role.P0: DMX_VALUES})
    et = rep.trace.engines[0]
    assert et.rx == ([] if role == Role.P0 else [0xA4, 0x3C]) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P1, Role.MON]))
async def test_dmx512_framing_error_resyncs(dut, role):
    """Two 2-slot packets; packet 0's slot 1 has its stop bit pulled low for 8 cycles. The receiver
    logs LEVEL and ABORT, measures the low after it (COND meas) as too short for a BREAK, pushes
    nothing more from packet 0, and takes packet 1 clean: the RTL's abort, measurement and
    resync against the model's."""
    img = compile_desc(get("dmx512").build(bit_cycles=40, slots=2, first=1, count=2))
    conds = [r.cycle for r in model(img, role, (49, 50), host={Role.P0: DMX_VALUES}).trace.engines[0].records
             if r.op == "COND"]
    stop1 = conds[3] + 1 + 10 * 40                   # slot 1's stop bit, its middle
    rep = model(img, role, (49, 50), host={Role.P0: DMX_VALUES}, glitches=[Glitch(0, stop1 - 4, 8, 0)])
    et = rep.trace.engines[0]
    assert et.rx == [0x3C, 0xFF] and [e.kind for e in et.events][:2] == ["LEVEL", "ABORT"]
    await cosim(dut, rep, role)


LIN_IDS, LIN_DATA = [0x3D, 0x01], [0xA4, 0x00, 0xFF, 0x3C]   # a classic, then an enhanced checksum; 4: TX's depth


@cocotb.test()
@cocotb.parametrize(role=gl_one([Role.P0, Role.P1, Role.MON]))
async def test_lin_protocol(dut, role):
    """The library LIN (emu/protocols/lin.py) at 64-cycle bits, two frames, as commander, responder
    and mon against peers 2% slow: one shared OD line both parties drive in turn, the BREAK as
    CONDs, the PID's parity bits and the enhanced checksum computed and checked in role blocks."""
    img = compile_desc(get("lin").build(bit_cycles=64))
    rep = model(img, role, (49, 50), host={Role.P0: LIN_IDS, Role.P1: LIN_DATA})
    et = rep.trace.engines[0]
    cmd, resp = lin_expect(LIN_IDS, LIN_DATA)
    assert et.rx == (resp if role == Role.P1 else cmd) and et.tx_left == 0 and not et.events
    await cosim(dut, rep, role)


# ---------------------------------------------------------------- both engines: LOOPBACK's twin
# The chip's two engines play a protocol's two parties against each other, as bring-up layer 6
# (LOOPBACK, architecture §5) will on the FPGA: engine 1 a clk behind (isa §4.0), both compared
# with the model step by step, the pins and ACT for the two together. Both ways round, as the
# engines' phases differ; with engine 1 the controller, LOOPBACK is set and uio_in held at 0.
TWO_CASES = ["uart", "uart_8o2", "spi_mode0", "spi_mode3", "i2c", "i2c_reg", "ps2", "onewire", "ws2812",
             "hd44780", "jtag", "mdio_read", "mdio_write", "dmx512", "lin"]
TWO_GL = [("i2c", Role.P0), ("spi_mode0", Role.P1)]   # gate level: one each way, one with LOOPBACK


def two_engine_case(case):
    """(image, host words per role): each library protocol as its own co-sim test above runs it."""
    if case.startswith("uart"):
        fmt = dict(parity="odd", stop_bits=2) if case == "uart_8o2" else {}
        return compile_desc(get("uart").build(bit_cycles=P, **fmt)), {Role.P0: UART_WORDS}
    if case.startswith("spi"):
        mode = int(case[-1])
        img = compile_desc(get("spi").build(cpol=mode >> 1, cpha=mode & 1, words=2))
        return img, {Role.P0: SPI_CTL, Role.P1: SPI_PER}
    if case == "i2c":
        return compile_desc(get("i2c").build(data_bytes=2, ldelay=12)), {Role.P0: I2C_HOST["ack"]}
    if case == "i2c_reg":
        return compile_desc(get("i2c_reg").build(data_bytes=2)), {Role.P0: I2C_REG_HOST["ack"]}
    if case == "ps2":
        return compile_desc(get("ps2").build(half_cycles=49)), {Role.P0: PS2_DEV}
    if case == "onewire":
        return compile_desc(get("onewire").build(us=OW_US, rbytes=7, rom=tuple(OW_ROM))), {Role.P0: [READ_ROM]}
    if case == "ws2812":
        return compile_desc(get("ws2812").build(period=41, leds=1, reset=200)), {Role.P0: WS2812_CTL}
    if case == "hd44780":
        return compile_desc(get("hd44780").build(pulse=3, nibble=64, gap=200)), {Role.P0: HD44780_CTL}
    if case == "jtag":
        return compile_desc(get("jtag").build(half_cycles=23)), {Role.P0: JTAG_TDI}
    if case.startswith("mdio"):
        op = case.split("_")[1]
        return compile_desc(get("mdio").build(op=op, half_cycles=MDIO_H[op])), {Role.P0: MDIO_HOST[op]}
    if case == "dmx512":
        return compile_desc(get("dmx512").build(bit_cycles=40, **DMX_WIN)), {Role.P0: DMX_VALUES}
    assert case == "lin"
    return compile_desc(get("lin").build(bit_cycles=64)), {Role.P0: LIN_IDS, Role.P1: LIN_DATA}


def two_engines(case, first):
    """Engine 0 plays `first` (P0 or P1), engine 1 the other party, a tick behind; nothing else
    on the wire."""
    img, host = two_engine_case(case)
    second = Role.P1 if first == Role.P0 else Role.P0
    specs = [EngineSpec(img, first), EngineSpec(img, second, phase=1, engine=1)]
    rep = replay(specs, 0, engine1=1, tx={0: host.get(first, []), 1: host.get(second, [])})
    for i, role in enumerate((first, second)):
        et = rep.trace.engines[i]
        want = model(img, role, host=host).trace.engines[0].rx   # the protocol's own test's run
        assert et.rx == want and et.tx_left == 0 and not et.events, (case, role, et.rx, want, et.events)
    assert rep.trace.engines[0].rx or rep.trace.engines[1].rx, f"{case}: nothing to compare"
    return rep


@cocotb.test()
@cocotb.parametrize(cf=TWO_GL if GATES else [(c, f) for c in TWO_CASES for f in (Role.P0, Role.P1)])
async def test_both_engines(dut, cf):
    """The library's protocols with both of their parties on the chip, one per engine, started by
    one RUN write (engine 1 a clk behind, isa §4.0): each engine's trace, r0-r7, FIFOs and status,
    and the pins and ACT of the two together, match the model's. With engine 1 the controller,
    LOOPBACK is set as the FPGA's first bring-up runs it (architecture §5): the pads are inputs
    and ignored, uio_in held at 0, and uio_out shows the pull-lows."""
    case, first = cf
    rep = two_engines(case, first)
    await cosim(dut, rep, first, sample2=case.startswith(("spi", "jtag")), loopback=first == Role.P1)


@cocotb.test()
async def test_both_engines_status(dut):
    """Engine 0 (P0) halts at once; engine 1 (P1) runs on, raises an IRQ with a MARK, then runs an
    FZ op, ILLEGAL on engine 1 (isa §4.6), and halts there. So ACT stays up for engine 1 alone,
    the IRQ and ERR pins come from engine 1 alone, each engine's VIOL and IRQ_ID are its own (0
    for engine 0), and engine 1's FIRST_VIOL is the ILLEGAL (the protocols above loop, so their
    engines never halt and log nothing). Raw words: a description can't ask for IRQ."""
    words = [Instr(Op.ROLE_IF, operand=role_if_operand(1 << int(Role.P0), 1)), Instr(Op.HALT),
             Instr(Op.RAW, sub=int(RawOp.DELAY), operand=30), Instr(Op.MARK, flags=F_IRQ, operand=0x5A),
             Instr(Op.FZ, ra=0, sub=int(FzOp.TOK)), Instr(Op.HALT)]
    img = replace(frame(), words=[encode(i) for i in words], debug={})
    rep = replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, phase=1, engine=1)], 0, engine1=1)
    e0, e1 = rep.trace.engines
    assert e1.halt_cycle > e0.halt_cycle + 20, (e0.halt_cycle, e1.halt_cycle)
    s0, s1 = status(rep.trace, 0, img), status(rep.trace, 1, img)
    assert (s0.viol, s0.irq) == (0, False), s0
    assert s1.irq and s1.irq_id == 0x5A and s1.first == (4, 10), s1   # ILLEGAL (code 10) at pc 4
    await cosim(dut, rep, Role.P0)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1], ldelay=[1, 4])
async def test_i2c_short_ldelay(dut, role, ldelay):
    """I2C with SDA moving 1 or 4 cycles after SCL falls (isa §4.3): the let-go's release counts
    ldelay from the owner's edge, or ldelay - EDGE_LAT from a detected one, down to 0."""
    rep = i2c(role, ldelay=ldelay)
    et = rep.trace.engines[0]
    assert et.rx == I2C_RX["ack"][role][0] and not et.events
    assert et.drives != i2c(role).trace.engines[0].drives, "ldelay changes this role's drives"
    await cosim(dut, rep, role)


GLITCHES = {  # on the receiver, perfect clocks; tick 72 is the middle of data bit 2 on the wire
    "edge": (Glitch(0, 71, 4, 0), lambda rep: "EDGE" in kinds(rep) and rep.trace.engines[0].regs[1] == DATA),
    "data": (Glitch(0, 74, 4, 0), lambda rep: rep.trace.engines[0].regs[1] == 0xA0),
    "start": (Glitch(0, 14, 3, 1), lambda rep: "LEVEL" in kinds(rep)),
}


@cocotb.test()
@cocotb.parametrize(case=list(GLITCHES))
async def test_glitch_on_the_receiver(dut, case):
    """An out-of-window edge (EDGE, data kept), a flipped sample (data 0xA0) and a glitch in the
    start bit (LEVEL): isa §4.2-4.3."""
    glitch, effect = GLITCHES[case]
    rep = model(frame(), Role.P1, glitches=[glitch])
    assert effect(rep), f"the {case} glitch doesn't do what this case names"
    await cosim(dut, rep, Role.P1)


# ---------------------------------------------------------------- evt, OD readback, the clamp
@cocotb.test()
async def test_raw_evt(dut):
    """isa §4.1: TIMEOUT sets evt bit 2 and LEVEL bit 3, and RAW EVT reads evt, then clears the
    masked bits. A follower with no owner: a stuck-low line gives the fall, the bounded rise times
    out (no ABORT), and the HOLD 1 reads 0."""
    d = Description("evt", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    bit = d.profile("BIT", nom=16, min=14, max=18)
    d.cond("fall", ln, owner="a")
    d.cond("rise", ln, owner="a", prof=bit)
    d.hold(ln, 1, owner="a", prof=bit)
    d.raw_evt("r0", 0b0100)
    d.raw_evt("r1", 0)
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P1, peers=False, glitches=[Glitch(0, 10, 400, 0)])
    assert {"TIMEOUT", "LEVEL"} <= kinds(rep) and rep.trace.engines[0].regs[:2] == [0b1100, 0b1000]
    await cosim(dut, rep, Role.P1)


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1])
async def test_od_readback(dut, role):
    """isa §4.3: on an OD line the owner reads its bits back where a follower samples them, so a
    glitch over data bit 2 (a released 1 of DATA) gives 0xA0 in every role, and the owner
    completes on its last readback."""
    rep = model(frame(kind="od"), role, glitches=[Glitch(0, 74, 4, 0)])
    assert [et.regs[1] for et in rep.trace.engines] == [0xA0] * 3
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(case=["halt", "abort"])
async def test_od_release(dut, case):
    """isa §4.1: HALT and an abort release the OD lines and keep the PP drives. P1 pulls OD line
    `o` low and drives PP line `q` 0, then follows P0's fall with ABORT: P0 makes it (HALT) or no
    one does (the COND times out and aborts). The lines sit on pins 5, 2 and 6, so the line-to-pin
    map shows too. Only the pins show any of this."""
    d = Description("release", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    o = d.line("o", "od", owner="b", idle=1)
    q = d.line("q", owner="b", idle=1)
    h = d.profile("H", nom=8)
    win = d.profile("W", nom=20, min=16, max=24)
    d.abort_to("end")
    d.hold(o, 0, owner="b", prof=h)
    d.hold(q, 0, owner="b", prof=h)
    d.cond("fall", ln, owner="a", prof=win, abort=True)
    d.mark(7)
    d.label("end")
    d.halt()
    img = compile_desc(d, check_timing=False)
    img = replace(img, lines=[replace(x, pin=p) for x, p in zip(img.lines, (5, 2, 6), strict=True)])
    rep = model(img, Role.P1, peers=case == "halt")
    et = rep.trace.engines[0]
    drv, h = et.drives, et.halt_cycle
    # the release lands the cycle after the HALT starts, or after the abort and before the HALT
    end = h if case == "halt" else next(ev.cycle for ev in et.events if ev.kind == "ABORT")
    assert ("ABORT" in kinds(rep)) == (case == "abort") == (end < h)
    assert drv[end] == (None, 0, 0) and drv[end + 1] == (None, None, 0) and drv[-1] == (None, None, 0)
    await cosim(dut, rep, Role.P1)



def letgo_img(case: str):
    """Programs for test_od_letgo: b (the RTL, P1) drives OD data on a's clock. `ld6`: cpha 0,
    ldelay 6, b's 4 zeros, then a's COND FALL on x that b waits for. `to_hi`: cpol 1, cpha 0, a starts
    100 late, so b's XFER times out holding its bit 0. `dx1`: a duplex lane, both lines OD (a's d1,
    b's d2), cpha 1, two XFERs where b's last bit and next first bit are both 0. `dx_to`: as dx1,
    but a starts the second XFER 100 late, so b's times out before launching a bit (which takes no
    new let-go), its first one still held. `dxnow`: duplex, cpha 0, ldelay 0, then b's HOLD of its own line y."""
    d = Description("lg", parties=("a", "b"))
    h = d.profile("H", nom=12, min=0, max=INF)
    wait = d.profile("P", nom=60, min=0, max=INF)
    sck = d.line("sck", owner="a", idle=1 if case == "to_hi" else 0)
    if case in ("ld6", "to_hi"):
        dat = d.line("d", "od", owner="b", idle=1)
        x = d.line("x", owner="a", idle=1)
        if case == "ld6":
            lane = d.lane("L", dat, clk=sck, cpol=0, cpha=0, ldelay=6)
            d.nop()               # T5-startup: instruction 0 doesn't watch sck, an idle-0 line
            d.xfer(4, lane, owner="b", prof=h, src="zero")
        else:
            lane = d.lane("L", dat, clk=sck, cpol=1, cpha=0)
            with d.only("a"):
                d.raw_delay(100)
            d.xfer(4, lane, owner="b", prof=d.profile("T", nom=8, min=7, max=12), src="zero")
    else:
        d1 = d.line("d1", "od", owner="a", idle=1)
        d2 = d.line("d2", "od", owner="b", idle=1)
        x = d.line("x", owner="a", idle=1)
        if case in ("dx1", "dx_to"):
            lane = d.lane("L", d1, clk=sck, cpol=0, cpha=1, data2=d2)
            with d.only("a"):
                d.li("r0", 0b0110)
            with d.only("b"):
                d.li("r0", 0b0100)
            d.xfer(4, lane, owner="a", prof=h, src="r0", dst="r1")
            if case == "dx_to":
                with d.only("a"):
                    d.raw_delay(100)
            d.xfer(4, lane, owner="a", prof=h if case == "dx1" else d.profile("T", nom=12, min=0, max=16),
                   src="r0", dst="r2")
        else:
            y = d.line("y", owner="b", idle=1)
            lane = d.lane("L", d1, clk=sck, cpol=0, cpha=0, data2=d2, ldelay=0)
            d.nop()               # T5-startup, as ld6
            d.xfer(4, lane, owner="a", prof=h, src="zero", dst="r1")
            d.hold(y, 0, owner="b", prof=d.profile("Y", nom=0))
    d.cond("fall", x, owner="a", prof=wait)
    d.halt()
    img = compile_desc(d, check_timing=False)
    if case == "dxnow":   # y on pin 0, where a let-go released at once must leave nothing pending
        pins = {ln.name: i if ln.pin is None else ln.pin for i, ln in enumerate(img.lines)}
        pins["y"], pins["sck"] = pins["sck"], pins["y"]
        img = replace(img, lines=[replace(ln, pin=pins[ln.name]) for ln in img.lines])
    return img


def low_runs(drives, line: int) -> list[tuple[int, int]]:
    """The [start, end) cycles in which an engine pulls `line` low."""
    out, start = [], None
    for c, t in enumerate(drives):
        if t[line] == 0 and start is None:
            start = c
        elif t[line] != 0 and start is not None:
            out.append((start, c))
            start = None
    return out + ([(start, len(drives))] if start is not None else [])


@cocotb.test()
@cocotb.parametrize(case=gl_one(["ld6", "to_hi", "dx1", "dx_to", "dxnow"]))
async def test_od_letgo(dut, case):
    """isa §4.3's OD let-go, the RTL (b, P1) the driver of an OD data line on a's clock: it holds its
    last bit until the lane's next launching edge (cpha 1, or after a timeout), or releases it
    ldelay after its last edge (cpha 0: max(now, e + ldelay)). `ld6`: ldelay 6, past EDGE_LAT, so the
    release counts ldelay - 3 from completion. `to_hi`: a timeout with the clock idle at its launch
    level (cpol 1, cpha 0), held until a real rise, not released at once. `dx1`: a duplex lane, both
    lines OD, its second line held from one XFER into the next; `dx_to`: held through the next
    XFER's timeout, which launched nothing and so takes no let-go, until a clocks. `dxnow`: a let-go
    released at completion (ldelay 0) in the cycle b drives another line, y, which it then holds low
    on pin 0: a let-go released at once leaves nothing pending, so no later release reaches pin 0
    (the reset value of the tracker's second pin). No co-sim test had an OD let-go on a cpha 0 lane,
    ldelay over 3, a follower's timeout or a duplex OD lane: RTL mutation testing left six of the
    tracker's mutants alive; this kills four, and the other two are equivalent
    (rtl_mutation_equivalents.json). Round 5 (12-14) moved y to pin 0 for a seventh."""
    img = letgo_img(case)
    rep = model(img, Role.P1)
    et = rep.trace.engines[0]
    want = {"to_hi": {"TIMEOUT"}, "dx_to": {"TIMEOUT"}, "dxnow": {"OVERRUN"}}   # dxnow: the HOLD of y comes late (nom 0)
    assert kinds(rep) == want.get(case, set()), kinds(rep)
    tbs = [r.tb for r in et.records if r.op == "XFER"]
    # the model first: the let-go each case is about holds the line, and ends where it should
    done = [r.cycle for r in et.records if r.op == "XFER"]
    if case == "ld6":   # released ldelay - EDGE_LAT after completion, + 1 (the let-go's cycle)
        (s, e), = low_runs(et.drives, 1)
        assert s < done[0] < e and e == done[0] + 6 - EDGE_LAT + 1, (done, s, e)
    elif case == "to_hi":   # held from the timeout past a's first fall, until its first rise
        (s, e), = low_runs(et.drives, 1)
        fall, rise = [c for c in rep.trace.wire_edges[0] if c > 100][:2]
        assert done[0] < 40 and fall < rise < e, (done, fall, rise, e)
    elif case == "dx1":
        assert any(s < tbs[0] < e and e > tbs[0] + 24 for s, e in low_runs(et.drives, 2)), low_runs(et.drives, 2)
    elif case == "dx_to":   # d2 held from the first XFER, through the second's timeout, until a clocks
        assert any(s < tbs[0] and e > tbs[1] + 40 for s, e in low_runs(et.drives, 2)), (tbs, low_runs(et.drives, 2))
    else:
        assert low_runs(et.drives, 4)[0][0] == low_runs(et.drives, 2)[-1][1]   # y's drive, d2's release
    await cosim(dut, rep, Role.P1)


@cocotb.test(skip=GATES)
async def test_od_letgo_stretched(dut):
    """isa §4.3: the clock owner's OD let-go on a cpha 0 lane releases at tb + ldelay, where tb is
    the last edge's real rise. a (the RTL, P0) clocks a stretch lane (cpol 1, so the last edge is a
    release) and drives OD SDA, last bit 0, ldelay 6; a glitch holds SCL low 10 cycles at the last
    release. Completion comes E after the real rise, so the release is ldelay - E after it. No
    co-sim test had a let-go after a stretched edge: counting ldelay from completion survived
    RTL mutation round 6 (#2887)."""
    d = Description("lgs", parties=("a", "b"))
    scl = d.line("scl", "od", owner="a", idle=1)
    sda = d.line("sda", "od", owner="a", idle=1)
    x = d.line("x", owner="b", idle=1)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=0, stretch=True, ldelay=6)
    d.li("r0", 0x01)
    d.xfer(4, lane, owner="a", prof=d.profile("H", nom=12, min=0, max=INF), src="r0", dst="r1")
    d.cond("fall", x, owner="b", prof=d.profile("P", nom=60, min=0, max=INF))
    d.halt()
    img = compile_desc(d, check_timing=False)
    last = model(img, Role.P0).trace.wire_edges[0][-1]
    rep = model(img, Role.P0, glitches=[Glitch(0, last, 10, 0)])
    et = rep.trace.engines[0]
    (xf,) = [r for r in et.records if r.op == "XFER"]
    (s, e), = low_runs(et.drives, 1)
    # the model first: the step ends E after the real rise (its tb), SDA goes at tb + 6 (+1: the wire)
    assert not kinds(rep) and xf.tb == last - 1 + 10 and xf.cycle == xf.tb + EDGE_LAT and e == xf.tb + 6 + 1, (xf, s, e)
    await cosim(dut, rep, Role.P0)

CLAMP = 1 << 22


@cocotb.test(skip=os.environ.get("COSIM_SLOW") != "1")
async def test_time_clamp(dut):
    """isa §4.1: tb never trails now by more than 2^22. After a gap of about 4.2 M cycles the owned
    HOLD is planned 2^22 back (OVERRUN), and its step's tb shows the clamp. Slow: COSIM_SLOW=1."""
    d = Description("clamp", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    bit = d.profile("BIT", nom=10, min=8, max=12)
    d.li("r0", 1050)  # x (RAW DELAY 4000 + SUB + BR) > 2^22
    d.label("loop")
    d.raw_delay(4000)
    d.alu("sub", "r0", "r0", 1)
    d.br("loop", cond="nz", reg="r0")
    d.hold(ln, 0, owner="a", prof=bit)
    d.halt()
    rep = replay([EngineSpec(compile_desc(d, check_timing=False), Role.P0)], 0, max_ticks=5_000_000)
    et = rep.trace.engines[0]
    (hold,) = et.records
    start = next(now for pc, now in et.starts if pc == hold.pc)
    assert start > CLAMP and hold.tb == start - CLAMP + 10
    await cosim(dut, rep, Role.P0)


@cocotb.test(skip=os.environ.get("COSIM_SLOW") != "1")
@cocotb.parametrize(den=[138_000, 133_000])
async def test_window_at_the_clamp(dut, den):
    """isa §4.1: a checked edge whose anchor has been clamped (it came just past 2^22 after it), with
    the accumulated window's max exactly at the clamp. The RTL follows (P1): 64 bits of nom = max =
    65534, then a 2-bit XFER of 124 whose second bit is 0; the peer runs (den - 1)/den slow, so
    the edge comes about 30 cycles past 4,194,300. Clamped, e - anchor is 2^22 - E = max + QUANT
    = 4,194,301: in the window (with max 123 the model logs EDGE). The RTL's anchor age must hold
    at 2^22: a clamp that let it reach 2^22 + 1 every other cycle (RTL mutant `anc_age >=` -> `>`,
    which needed an edge more than 2^22 after its anchor) logs EDGE on one of the two edge parities
    (the two peer clocks). Compiled without the timing checks (T1-unanchored). Slow: COSIM_SLOW=1."""
    d = Description("clamp_win", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    lane = d.lane("L", ln)
    edge = d.profile("E", nom=10, min=0, max=10)
    big = d.profile("BIG", nom=65534, min=0, max=65534)
    last = d.profile("LAST", nom=124, min=0, max=124)
    d.li("r1", 0b01)                               # bit 0 is 1, bit 1 is 0: the edge at boundary 1
    d.cond("fall", ln, owner="a", prof=edge)
    d.cond("rise", ln, owner="a", prof=edge)      # the followers' anchor
    for _ in range(4):                             # 64 bits of max 65534: 4,194,176
        d.xfer(16, lane, owner="a", prof=big, src="ones", dst="discard", check=True)
    d.xfer(2, lane, owner="a", prof=last, src="r1", dst="r2", check=True)
    d.halt()
    rep = model(compile_desc(d, check_timing=False), Role.P1, peer_clock=(den - 1, den), max_ticks=5_000_000)
    et = rep.trace.engines[0]
    assert not et.events and et.regs[2] == 0b01, (et.events, et.regs)   # the model first
    await cosim(dut, rep, Role.P1)


@cocotb.test()
async def test_illegal(dut):
    """isa §3: a reserved ALU sub-code halts as ILLEGAL (EVT pulse, then the engine stops) and writes
    nothing: its rd keeps the LI's value (RTL mutant #2164, which let ALU sub 10 write its 0, got
    past the old test, whose rd was r0 and already 0)."""
    from emu.isa import li
    img = replace(frame(), words=[encode(li(3, 0xBEEF)),
                                  encode(Instr(Op.ALU, rd=3, ra=3, sub=10)), encode(Instr(Op.HALT))], debug={})
    rep = model(img, Role.P0, peers=False)
    assert [(p.kind, p.pc, p.fields) for p in rep.expected if p.kind == Kind.EVT] == [(Kind.EVT, 1, (10,))]
    assert rep.trace.engines[0].regs[3] == 0xBEEF
    await cosim(dut, rep, Role.P0)


@cocotb.test()
@cocotb.parametrize(cfg=[(16, 0x1021, 0xFFFF, 0, False), (16, 0x8005, 0x1234, 0x00F0, True), (5, 0x05, 0x1F, 0x1F, True)])
async def test_crc(dut, cfg):
    """isa §4.4: RESET, FEED of 1 to 16 bits and GET, in both bit orders (the reflected 16-bit one
    with an init and xorout that a missing or extra bit reverse would change) and at width 5. A GET
    before RESET reads what reset left (0 ^ xorout), one mid-frame reads the state so far; both
    GETs are pushed to the host too."""
    d = Description("crc", parties=("a", "b"))
    d.line("l", owner="a")
    d.crc(*cfg)
    d.crc_get("r3")
    d.push("r3")
    d.crc_reset()
    for v, n in [(0x31, 8), (0x3233, 16), (0x5, 3), (0x1AB, 9), (0x1, 1)]:
        d.li("r1", v)
        d.crc_feed("r1", n)
        if n == 16:
            d.crc_get("r3")
            d.push("r3")
    d.crc_get("r2")
    d.push("r2")
    d.halt()
    rep = model(compile_desc(d), Role.P0, peers=False)
    et = rep.trace.engines[0]
    assert et.halted and not et.events and len(et.rx) == 3 and et.rx[0] == cfg[3], (et.events, et.rx)
    await cosim(dut, rep, Role.P0)


def crc_runs():
    """Run A (CRC-16/CCITT-FALSE) leaves a state with bit 15 set; run W, under A's configuration,
    GETs it whole (the host writes width 5 between the runs, then A's configuration); run B, under CRC-8 with
    lsb_first (the host writes the configuration between the runs), GETs it before any RESET, then
    feeds a byte; run L loops RESET and two 16-bit FEEDs, so a CRC op is mid-flight most cycles; run
    C GETs before any RESET under CCITT with an xorout; run S FEEDs until the host stops it. Each
    GET is pushed."""
    def desc(name, cfg):
        d = Description(name, parties=("a", "b"))
        d.line("l", owner="a")
        d.crc(*cfg)
        return d
    d = desc("crc_a", (16, 0x1021, 0xFFFF, 0, False))
    d.li("r1", 0x8F3C)
    d.crc_reset()
    d.crc_feed("r1", 16)
    d.crc_get("r2")
    d.push("r2")
    d.halt()
    rep_a = model(compile_desc(d), Role.P0, peers=False)
    d = desc("crc_w", (16, 0x1021, 0xFFFF, 0, False))
    d.crc_get("r2")
    d.push("r2")
    d.halt()
    img_w = compile_desc(d)
    d = desc("crc_b", (8, 0x07, 0x00, 0x55, True))
    d.crc_get("r2")
    d.push("r2")
    d.li("r1", 0xA5)
    d.crc_feed("r1", 8)
    d.crc_get("r3")
    d.push("r3")
    d.halt()
    img_b = compile_desc(d)
    d = desc("crc_l", (16, 0x1021, 0xFFFF, 0, False))
    d.li("r1", 0xFFFF)
    d.li("r0", 2000)
    d.label("top")
    d.crc_reset()
    d.crc_feed("r1", 16)
    d.crc_feed("r1", 16)
    d.alu("sub", "r0", "r0", 1)
    d.br("top", cond="nz", reg="r0")
    d.halt()
    img_l = compile_desc(d)
    d = desc("crc_c", (16, 0x1021, 0xFFFF, 0x1234, False))
    d.crc_get("r2")
    d.push("r2")
    d.halt()
    rep_c = model(compile_desc(d), Role.P0, peers=False)
    d = desc("crc_s", (16, 0x1021, 0xFFFF, 0, False))
    d.li("r1", 0xFFFF)
    d.label("top")
    d.crc_feed("r1", 16)
    d.crc_feed("r1", 16)
    d.br("top")
    img_s = compile_desc(d)
    return rep_a, img_w, img_b, img_l, rep_c, img_s


CRC_WIDTH = 0x044C   # the host's CRC width register (architecture §4)


@cocotb.test(skip=GATES)
@cocotb.parametrize(k=list(range(10)))
async def test_crc_across_runs(dut, k):
    """What only a run after a run shows of the CRC unit (isa §4.4; architecture §4, §5). The state
    survives RUN and is cut to the width at the next RUN, not when the host writes the width: run W,
    after A and the host writing width 5 and then 16 again, reads all of A's state; run B, after W
    with no reset and under a new width and bit order, reads it cut to 8 bits. SOFT_RESET clears it: run
    C, after B and a SOFT_RESET, reads 0 ^ xorout. Then run L, which keeps a RESET or FEED in flight,
    and a SOFT_RESET mid-run at 10 alignments by k, and C again: a RESET or a FEED's pass that
    outlives the SOFT_RESET shows in C's GET. Last, S, stopped by the host at 10 alignments, then
    width 5 and W again, which reads S's state whole. test_crc runs from a reset only; RTL mutation testing
    (12-24) found every one of these unchecked."""
    from chip import E_ROLE, ENG0, RUN, SOFT_RESET, Host
    rep_a, img_w, img_b, img_l, rep_c, img_s = crc_runs()
    sa = rep_a.trace.engines[0].crc
    assert sa >> 15 and sa & 0xFF, hex(sa)
    rep_w = model(img_w, Role.P0, peers=False, crc=sa, regs=tuple(rep_a.trace.engines[0].regs))
    assert rep_w.trace.engines[0].rx == [sa], (rep_w.trace.engines[0].rx, hex(sa))
    rep_b = model(img_b, Role.P0, peers=False, crc=sa, regs=tuple(rep_w.trace.engines[0].regs))
    eb = rep_b.trace.engines[0]
    assert eb.rx[0] == (sa & 0xFF) ^ 0x55 and eb.crc, (eb.rx, eb.crc)
    assert rep_c.trace.engines[0].rx == [0x1234], rep_c.trace.engines[0].rx
    await cosim(dut, rep_a, Role.P0)
    host = Host(dut)
    await host.write(RUN, [0])
    await host.write(CRC_WIDTH, [5])
    await cosim(dut, rep_w, Role.P0, fresh=False)
    await cosim(dut, rep_b, Role.P0, fresh=False)
    await host.write(SOFT_RESET, [1])
    await cosim(dut, rep_c, Role.P0, fresh=False)
    await host.write(RUN, [0])
    for addr, data in img_l.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    await host.write(RUN, [1])
    await ClockCycles(dut.clk, 400 + k)
    await host.write(SOFT_RESET, [1])
    await cosim(dut, rep_c, Role.P0, fresh=False)
    # S, stopped by the host with a FEED or the BR in flight, then width 5 and W: only the next
    # RUN cuts, so W reads all of S's state, whatever op the stopped engine last decoded
    rep_s = model(img_s, Role.P0, peers=False, regs=tuple(rep_c.trace.engines[0].regs), settle=False,
                  max_ticks=STOP_MIN + 600)
    end = await cosim(dut, rep_s, Role.P0, fresh=False, stop_at=STOP_MIN + 200 + 3 * k)
    ss = cut(rep_s, end).trace.engines[0]
    assert ss.crc >> 5, hex(ss.crc)
    rep_w2 = model(img_w, Role.P0, peers=False, crc=ss.crc, regs=tuple(ss.regs))
    assert rep_w2.trace.engines[0].rx == [ss.crc]
    await host.write(CRC_WIDTH, [5])
    await cosim(dut, rep_w2, Role.P0, fresh=False)


@cocotb.test()
async def test_raw_delay_0(dut):
    """isa §4.1: RAW DELAY 0 takes U, as RAW DELAY 1 does (raw words: the compiler doesn't emit 0).
    The harness compares when ACT falls at the HALT; a mutant that waited 4096 cycles for a 0
    survived RTL mutation testing."""
    words = [Instr(Op.RAW, sub=RawOp.DELAY, operand=0), Instr(Op.RAW, sub=RawOp.DELAY, operand=0),
             Instr(Op.RAW, sub=RawOp.DELAY, operand=1), Instr(Op.HALT)]
    img = replace(frame(), words=[encode(i) for i in words], debug={})
    rep = model(img, Role.P0, peers=False)
    starts = [c for pc, c in rep.trace.engines[0].starts if pc < 4]
    assert [b - a for a, b in zip(starts, starts[1:])] == [U, U, U], starts   # the model first
    await cosim(dut, rep, Role.P0)


@cocotb.test()
async def test_mark_irq(dut):
    """isa §4.5, §7: a MARK with IRQ raises the IRQ pin and latches its id, a later one's id
    replaces it, and a MARK without IRQ changes neither; the harness compares IRQ_ID and the pin.
    (Raw words: a description can't ask for IRQ yet.)"""
    words = [Instr(Op.MARK, flags=F_IRQ, operand=0x12), Instr(Op.MARK, flags=F_IRQ, operand=0x345),
             Instr(Op.MARK, operand=0x7), Instr(Op.HALT)]
    img = replace(frame(), words=[encode(i) for i in words], debug={})
    rep = model(img, Role.P0, peers=False)
    st = status(rep.trace, 0, img)
    assert (st.irq, st.irq_id, st.viol) == (True, 0x345, 0)
    await cosim(dut, rep, Role.P0)


@cocotb.test()
async def test_role_branches(dut):
    """architecture §5: tr_br pulses for ROLE_IF and RAW JPIN, not only for BR."""
    d = Description("roles", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    with d.only("a"):
        d.raw_jpin(ln, 1, "x")
        d.nop()
    d.label("x")
    d.halt()
    rep = model(compile_desc(d), Role.P0, peers=False)
    assert [p.pc for p in rep.expected if p.kind == Kind.BR] == [0, 1]   # ROLE_IF, then RAW JPIN
    await cosim(dut, rep, Role.P0)


# ---------------------------------------------------------------- random programs (emu/gen)
RANDOM_RUNS = int(os.environ.get("COSIM_RANDOM", "24"))
RANDOM_BUS_RUNS = int(os.environ.get("COSIM_RANDOM_BUS", "12"))
RANDOM_LEAD_RUNS = int(os.environ.get("COSIM_RANDOM_LEAD", "6"))
# at gate level 1: a case with its readback of the unit (corpus, bitmap) is ~3.6 ms of simulated time
RANDOM_FZ_RUNS = int(os.environ.get("COSIM_RANDOM_FZ", "1" if GATES else "12"))
RANDOM_BOTH_RUNS = int(os.environ.get("COSIM_RANDOM_BOTH", "1" if GATES else "12"))
RANDOM_CRC_RUNS = int(os.environ.get("COSIM_RANDOM_CRC", "1" if GATES else "9"))
RANDOM_CRC_BOTH_RUNS = int(os.environ.get("COSIM_RANDOM_CRC_BOTH", "1" if GATES else "4"))
# added to every family's first seed, so a run can draw programs no push has run (#133): a
# nightly sets a new one; a failure names its recipe seed, and the same base reruns it
SEED_BASE = int(os.environ.get("COSIM_SEED_BASE", "0"))
# the most recipes a case draws before it fails, so a filter nothing passes fails instead of running forever. The
# rarest, an i2c lead case as P1, fits about one recipe in 700 (one nightly base needs 5986 draws)
SEARCH_DRAWS = 50000
# the most programs random_stop_case and the capture test try (each needed at most 4)
SEARCH_TRIES = 200


def random_case(k: int, family: str = "lines", lead: bool = False, role: Role | None = None, start=None,
                late: bool = False, base: int = 1000, want=None):
    """The k-th random program of `family` for co-sim: the first recipe from seed `base` + 100 k that
    the compiler accepts and whose RTL party needs at most 4 host words (all the harness writes
    before RUN), the RTL in role k mod 3, the peers at a tolerance corner (slow on odd k). Its lines
    are declared in an order and put on pins both drawn from the seed, so the RTL's line indices and
    line-to-pin map vary (the model's don't matter: `test_gen.py` checks it). `lead`:
    only recipes with lead blocks, from seed 50000 + 1000 k (in the i2c family about one in forty
    compiles, so the first accepted recipe is almost never one; spi_lead has nothing else), and only
    runs where a bus exit to abort_pc is taken: by the RTL's role, or for P0 (SCL's or CS's owner,
    which takes none) by a peer (i2c: about one in seven); for spi_lead's P1 on even k, one where
    the RTL leaves by its own block instead (it follows the STOP away: no bus exit).
    `role` overrides k mod 3. `start` = (regs, evt, kept): the RTL's engine starts with what an
    earlier run left, its TX FIFO holding `kept` before this run's words (4 in all).
    `late`: from seed 9000 + 100 k, the RTL as P0 or P1 (k mod 2), its host writing k mod 3 words
    before RUN and the rest (up to 8 in all) during the run, one at a time, a write's length or
    up to 200 cycles more apart; only runs where a POP or a src = FIFO step waits for one.
    `want(recipe, party)`: only recipes it accepts, for the RTL's party ("a", "b" or None)."""
    from emu.gen.check import FAMILIES, compile_recipe, ran_own_exit
    random_recipe = FAMILIES[family]
    role = role if role is not None else (Role.P0, Role.P1)[k % 2] if late else (Role.P0, Role.P1, Role.MON)[k % 3]
    own = family == "spi_lead" and role == Role.P1 and k % 2 == 0
    regs, evt, kept = start or (None, 0, [])
    party = {Role.P0: "a", Role.P1: "b"}.get(role)

    def words_needed(r) -> int:  # an upper bound: every frame runs, every loop (a spi_lead retry: twice)
        d2 = r.lines[r.lane.data2].owner if r.lane is not None and r.lane.data2 is not None else None
        reps = 2 if family == "spi_lead" else r.loops
        return reps * sum((sum(p[0] == "pop" for p in f.prep) if f.owner == party else 0)
                          + (f.src == "fifo" and (f.owner == party or f.kind == "clocked" and d2 == party))
                          for f in r.frames)   # on a duplex lane data2's owner sends `src` too
    def bus_exit(rep) -> bool:
        ets = rep.trace.engines if role == Role.P0 else rep.trace.engines[:1]
        return any(ev.kind == "BUS" for et in ets for ev in et.events)
    seed = SEED_BASE + (50000 + 1000 * k if lead else 9000 + 100 * k if late else base + 100 * k)
    seed0 = seed
    for _ in range(SEARCH_DRAWS):
        r = random_recipe(seed)
        if (not lead or r.abort is not None) and (want is None or want(r, party)):
            img, rejected = compile_recipe(r)
            if rejected is None and (k % 3 < words_needed(r) if late else words_needed(r) <= 4):
                rng = random.Random(seed)
                r = replace(r, order=tuple(rng.sample(range(len(r.lines)), len(r.lines))))
                img, rejected = compile_recipe(r)
                assert rejected is None, f"recipe {seed}: the line order {r.order} changed the verdict"
                img = replace(img, lines=[replace(ln, pin=p)
                                          for ln, p in zip(img.lines, rng.sample(range(8), len(img.lines)))])
                lo = 1000 - r.ppm // 1000
                peer = (lo, 1000) if k % 2 else (1, 1)
                words = {p: [(seed * 7919 + 31 * i) & 0xFFFF for i in range(4 if p == role else 24)]
                         for p in (Role.P0, Role.P1)}
                if role in words:
                    words[role] = list(kept) + words[role][:4 - len(kept)]
                when = []
                if late:
                    n = min(words_needed(r), 8)
                    t = 340 + rng.randrange(64)   # the host's first write starts after its RUN write
                    for _ in range(k % 3, n):
                        when.append(t)
                        t += TX_WRITE_CLK + rng.randrange(200)
                    ws = [(seed * 7919 + 31 * i) & 0xFFFF for i in range(n)]
                    words[role], when = ws[:k % 3], list(zip(when, ws[k % 3:]))
                try:
                    rep = model(img, role, peer, host=words, max_ticks=400_000, regs=regs, evt=evt,
                                late={role: when})
                except ValueError as e:
                    if not late or "entered its TX FIFO" not in str(e):
                        raise
                    rep = None   # its FIFO was full when a word came: a polling host would wait
                if rep is not None and (rep.trace.engines[0].host_waits if late else not lead or (
                        ran_own_exit(rep.image, rep.trace.engines[0]) if own else bus_exit(rep))):
                    return r, rep, role
        seed += 1
    raise AssertionError(f"random_case({k}, {family!r}): no recipe in {SEARCH_DRAWS} from seed {seed0} fits")


def random_both_case(k: int, family: str | None = None, base: int = 3000, want=None):
    """The k-th random program with both parties on the chip: the first recipe from seed `base` + 100 k
    (the lines family on even k, the bus family on odd k, or `family`) that the compiler accepts and whose two
    parties each need at most 4 host words, its lines declared in a drawn order and put on drawn
    pins as in `random_case`. P0 is on engine 0 and P1 on engine 1 when k mod 4 < 2, swapped
    otherwise; both run at the nominal clock, which every accepted recipe allows. `want(recipe)`:
    only recipes it accepts."""
    from emu.gen.check import FAMILIES, compile_recipe
    random_recipe = FAMILIES[family or ("i2c" if k % 2 else "lines")]
    first, second = (Role.P0, Role.P1) if k % 4 < 2 else (Role.P1, Role.P0)

    def words_needed(r, party) -> int:  # an upper bound: every frame runs, every loop
        return r.loops * sum(sum(p[0] == "pop" for p in f.prep) + (f.src == "fifo")
                             for f in r.frames if f.owner == party)
    seed = SEED_BASE + base + 100 * k
    seed0 = seed
    for _ in range(SEARCH_DRAWS):
        r = random_recipe(seed)
        img, rejected = compile_recipe(r) if want is None or want(r) else (None, True)
        if rejected is None and max(words_needed(r, "a"), words_needed(r, "b")) <= 4:
            rng = random.Random(seed)
            r = replace(r, order=tuple(rng.sample(range(len(r.lines)), len(r.lines))))
            img, rejected = compile_recipe(r)
            assert rejected is None, f"recipe {seed}: the line order {r.order} changed the verdict"
            img = replace(img, lines=[replace(ln, pin=p)
                                      for ln, p in zip(img.lines, rng.sample(range(8), len(img.lines)))])
            words = {p: [(seed * 7919 + 31 * i + int(p)) & 0xFFFF for i in range(4)] for p in (Role.P0, Role.P1)}
            specs = [EngineSpec(img, first), EngineSpec(img, second, phase=1, engine=1)]
            rep = replay(specs, 0, engine1=1, tx={0: words[first], 1: words[second]}, max_ticks=400_000)
            return r, rep, first
        seed += 1
    raise AssertionError(f"random_both_case({k}, {family!r}): no recipe in {SEARCH_DRAWS} from seed {seed0} fits")


def random_fz_case(k: int):
    """The k-th random program with the fuzzer (emu/gen's fz family) for co-sim: the first recipe
    from seed 7000 + 100 k that the compiler accepts, whose fuzzing party needs at most 4 host
    words, and that runs a fz.next. The RTL is the fuzzing party (engine 0 has the unit), its
    lines declared in a drawn order on drawn pins, the peers at a tolerance corner on odd k, and
    the unit's configuration and seed slots drawn from the seed too (fz.draw). Most cases also
    glitch one or two of the HOLDs the fuzzing party follows (a start or stop bit, at the wrong
    level around its sample point), or else one of the other party's lines at random, so it logs
    events while armed (the unit's event mask) and its tokens change."""
    from emu.gen.check import compile_recipe
    from emu.gen.randdesc import random_fz_recipe
    seed = SEED_BASE + 7000 + 100 * k
    seed0 = seed
    for _ in range(SEARCH_DRAWS):
        r = random_fz_recipe(seed)
        need = r.loops * sum(sum(p[0] == "pop" for p in f.prep) + (f.src == "fifo")
                             for f in r.frames if f.owner == r.fz)
        img, rejected = compile_recipe(r)
        if rejected is None and need <= 4:
            role = Role.P0 if r.fz == "a" else Role.P1
            rng = random.Random(seed)
            r = replace(r, order=tuple(rng.sample(range(len(r.lines)), len(r.lines))))
            img, rejected = compile_recipe(r)
            assert rejected is None, f"recipe {seed}: the line order {r.order} changed the verdict"
            img = replace(img, lines=[replace(ln, pin=p) for ln, p in zip(img.lines, rng.sample(range(8), len(img.lines)))])
            lo = 1000 - r.ppm // 1000
            peer = (lo, 1000) if k % 2 else (1, 1)
            words = {p: [(seed * 7919 + 31 * i) & 0xFFFF for i in range(4 if p == role else 24)]
                     for p in (Role.P0, Role.P1)}
            cfg, seeds = fz.draw(seed)
            rep = model(img, role, peer, host=words, max_ticks=400_000, fuzz=fz.model_unit(cfg, seeds))
            theirs = [r.order.index(i) for i, ln in enumerate(r.lines) if ln.owner != r.fz]
            instrs = img.instrs()
            held = [rec for rec in rep.trace.engines[0].records if rec.mode == "follow" and rec.op == "HOLD"]
            glitches = []
            if held and rng.random() < 0.6:
                # a followed HOLD (a start or stop bit) at the wrong level around its sample point:
                # the follower samples in the cycle it completes, seeing the wire EDGE_LAT earlier
                for rec in rng.sample(held, min(len(held), rng.randint(1, 2))):
                    ins = instrs[rec.pc]
                    glitches.append(Glitch(ins.line, rec.cycle - EDGE_LAT - r.P // 4, max(2, r.P // 2), 1 - (ins.operand & 1)))
            elif theirs and rng.random() < 0.5:
                t = rep.trace.ticks
                line = rng.choice(theirs)
                idle = r.lane.cpol if r.lane and r.order[line] == r.lane.clk else r.lines[r.order[line]].idle
                glitches.append(Glitch(line, rng.randint(t // 10, max(t // 10, 9 * t // 10)),
                                       rng.randint(1, max(2, r.P // 2)), 1 - idle))
            unit = fz.model_unit(cfg, seeds)
            rep = model(img, role, peer, host=words, max_ticks=400_000, fuzz=unit, glitches=glitches)
            if unit.stats.iterations:
                return r, rep, role, cfg, seeds, unit
        seed += 1
    raise AssertionError(f"random_fz_case({k}): no recipe in {SEARCH_DRAWS} from seed {seed0} fits")


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_FZ_RUNS)))
async def test_random_fz_program(dut, k):
    """A random program with the fuzzer as the RTL's party, with the fuzz unit on and set up from
    the seed: FZ ops amid timed steps (also before steps it only follows), src = FZ in its frames,
    tokens from what it follows. On top of the usual checks, the unit after the run against the
    model's: the findings, FZ_STATUS, the staged message, the corpus and the bitmap, and at RTL
    the LFSR and the fingerprint. COSIM_RANDOM_FZ sets the count."""
    r, rep, role, cfg, seeds, unit = random_fz_case(k)
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role, before_run=lambda host: fz.setup(host, cfg, seeds),
                after_run=lambda host: fz.compare(dut, host, unit, GATES), fuzz_irq=unit.findings_count > 0)
    st = unit.stats
    dut._log.info(f"recipe {r.seed} ({role.name} fuzzes): {st.iterations} fz.next, {unit.findings_count} findings, "
                  f"{st.evictions} evictions, events {unit.events:#x}, {len(unit.tokens)} tokens last")


def fz_tokens_img():
    """b fuzzes: fz.next, then a's 9-bit UART frame (value 0x1A5) and a duplex XFER (a the clock
    and data owner, sending 0xC3; b data2's, sending 0x5A), and HALT with the unit still armed."""
    d = Description("tk", parties=("a", "b"))
    tx = d.line("tx", owner="a", idle=1)
    sck = d.line("sck", owner="a", idle=0)
    mosi = d.line("mosi", owner="a", idle=1)
    miso = d.line("miso", owner="b", idle=1)
    lane = d.lane("L", mosi, clk=sck, cpol=0, cpha=1, data2=miso)
    s = slack(P, 20000)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    with d.only("a"):
        d.li("r1", 0x1A5)
        d.li("r2", 0xC3)
    with d.only("b"):
        d.li("r2", 0x5A)
        d.fz_next("r3")
    with d.only("a"):
        d.raw_delay(120)
    d.cond("fall", tx, owner="a", prof=d.profile("W", nom=10, min=0, max=INF))
    d.hold(tx, 0, owner="a", prof=bit)
    d.xfer(9, tx, owner="a", prof=bit, src="r1", dst="r4")
    d.hold(tx, 1, owner="a", prof=bit)
    d.xfer(8, lane, owner="a", prof=d.profile("HALF", nom=10, min=0, max=40), src="r2", dst="r5")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=GATES)
async def test_fz_auto_tokens(dut):
    """isa §4.6's auto-tokens where the random FZ programs don't go: a followed XFER of 9 bits (two
    tokens; the 12 random FZ cases' 9-bit frames are all the fuzzing party's own, which give none,
    and 10 bits would not tell a cut at 9 from one at 10) and a duplex lane. Run A,
    the RTL as b: fz.next, a's 9-bit frame, then the duplex XFER, where b follows the data line only;
    it halts armed. Run B, no reset, the same image with the RTL as MON: the unit is still armed, so
    MON's steps give tokens too, and on the duplex lane it follows both lines (two tokens, the only
    case where a duplex step gives two: a party follows one line, as R1-owner gives data2 to the
    other party). Then the unit against the model's, the fingerprint included. RTL mutation testing
    left both counts unchecked (a 9-bit XFER's second token, a duplex MON's two)."""
    from emu.fuzz.unit import FuzzConfig
    img = fz_tokens_img()
    cfg, seeds = FuzzConfig(seed=0xACE1, length=1), {0: (bytes([0xA4]), 15, False)}
    unit = fz.model_unit(cfg, seeds)
    rep_a = model(img, Role.P1, fuzz=unit)
    ea, n = rep_a.trace.engines[0], len(unit.tokens)
    assert unit.armed and unit.tokens[1:] == [0xA5, 0x01, 0xC3], unit.tokens   # the COND's latency first
    rep_b = model(img, Role.MON, fuzz=unit, regs=tuple(ea.regs), evt=ea.evt)
    assert unit.armed and unit.tokens[n + 1:] == [0xA5, 0x01, 0xC3, 0x5A], unit.tokens[n:]
    await cosim(dut, rep_a, Role.P1, before_run=lambda host: fz.setup(host, cfg, seeds))
    await cosim(dut, rep_b, Role.MON, fresh=False, sample2=True,
                after_run=lambda host: fz.compare(dut, host, unit, GATES))


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_BOTH_RUNS)))
async def test_random_program_both_engines(dut, k):
    """A random program from the compiler with both of its parties on the chip, one per engine
    (`random_both_case`), against the model's two engines: engine 1's paths through random
    frames, branches and HALTs, and the pins of the two together. COSIM_RANDOM_BOTH sets the
    count."""
    r, rep, first = random_both_case(k)
    assert rep.expected and rep.expected1, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, first)


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_RUNS)))
async def test_random_program(dut, k):
    """A random program from the compiler (verification.md layer 4) in one role against the model's
    peers: what the oracles on the model can't see, such as a latency every model role shares, shows
    here. COSIM_RANDOM sets the count."""
    r, rep, role = random_case(k)
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role)


def sends_crc(r, party) -> bool:
    """`party` sends a value its CRC GET read (emu/gen's crc family)."""
    return any(f.owner == party and f.src in {p[1] for p in f.prep if p[0] == "crc_get"} for f in r.frames)


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_CRC_RUNS)))
async def test_random_crc_program(dut, k):
    """A random program with the CRC unit (emu/gen's crc family, isa §4.4: RESET, FEED and GET in the
    owners' prep, catalogue and random configurations, both bit orders) as P0 on even k and P1 on
    odd k, from seed 70000 + 100 k, a recipe where the RTL's party sends what a GET read: its CRC's
    values reach the wire, where the model's peers and the pulses compare them. COSIM_RANDOM_CRC
    sets the count."""
    r, rep, role = random_case(k, "crc", role=(Role.P0, Role.P1)[k % 2], base=70000, want=sends_crc)
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role)


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_CRC_BOTH_RUNS)))
async def test_random_crc_both(dut, k):
    """The crc family with both parties on the chip (`random_both_case`, from seed 80000 + 100 k),
    each sending what one of its GETs read, so engine 1's CRC unit runs too: P1 on engine 1 for
    k mod 4 < 2, P0 on it otherwise. COSIM_RANDOM_CRC_BOTH sets the count."""
    r, rep, first = random_both_case(k, "crc", base=80000, want=lambda r: sends_crc(r, "a") and sends_crc(r, "b"))
    assert rep.expected and rep.expected1, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, first)


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_BUS_RUNS)))
async def test_random_bus_program(dut, k):
    """A random I2C program (emu/gen's bus family: plain drives on SDA and SCL by both parties,
    HALTs in role blocks) in one role: the RTL's detector and OD drives against the model's.
    COSIM_RANDOM_BUS sets the count."""
    r, rep, role = random_case(k, "i2c")
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role)


RANDOM_LATE_RUNS = int(os.environ.get("COSIM_RANDOM_LATE", "1" if GATES else "8"))


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_LATE_RUNS)))
async def test_random_late_host(dut, k):
    """A random program (emu/gen's lines family) whose RTL party's host writes its words during
    the run, one at a time, after 0 to 2 before RUN (`random_case`'s `late`): a POP or a src = FIFO
    step waits for one (T5-stall keeps the peers' timeline), and the wait, the take and the run after
    it are compared every cycle, TB, r0-r7 and EVT too. COSIM_RANDOM_LATE sets the count."""
    r, rep, role = random_case(k, late=True)
    et = rep.trace.engines[0]
    assert et.host_waits and rep.late, f"recipe {r.seed}: no wait for the host"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role)


RANDOM_SPI_RUNS = int(os.environ.get("COSIM_RANDOM_SPI", "1" if GATES else "12"))


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_SPI_RUNS)))
async def test_random_spi_program(dut, k):
    """A random SPI program (emu/gen's spi family: a SELECT bus on CS, a duplex lane, MISO gated
    or not, every clock mode) in one role: the RTL's SELECT detector, duplex XFERs and gated MISO
    against the model's. COSIM_RANDOM_SPI sets the count."""
    r, rep, role = random_case(k, "spi")
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role, sample2=True)   # a duplex MON samples data2 too


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_LEAD_RUNS)))
async def test_random_lead_program(dut, k):
    """A random I2C program with lead blocks (the library's pairing, or either party's blocks, with
    exits back to abort_pc) in one role, where a bus exit is taken: the RTL's role blocks, bus exits
    and abort_pc against the model's. The bus programs above draw none (their first accepted recipe
    per seed never has lead blocks). COSIM_RANDOM_LEAD sets the count."""
    r, rep, role = random_case(k, "i2c", lead=True)
    assert r.abort is not None and any(ev.kind == "BUS" for et in rep.trace.engines for ev in et.events)
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role)


RANDOM_SPI_LEAD_RUNS = int(os.environ.get("COSIM_RANDOM_SPI_LEAD", "6"))


@cocotb.test()
@cocotb.parametrize(k=[1] if GATES else list(range(RANDOM_SPI_LEAD_RUNS)))   # at gate level P1, which exits
async def test_random_spi_lead_program(dut, k):
    """A random SPI program with lead blocks (emu/gen's spi_lead family) in one role, where a bus
    exit is taken: the controller's block ends a transaction early with its STOP, and the others,
    in the XFER after the block, take it as a SELECT bus exit (MISO's gate shut) back to abort_pc,
    the transaction's START again or the next one's. On k = 4 the RTL, as P1, leaves by its own
    block instead, following the STOP away while the controller finishes alone.
    COSIM_RANDOM_SPI_LEAD sets the count (1 at gate level, k = 1)."""
    from emu.gen.check import ran_own_exit
    r, rep, role = random_case(k, "spi_lead", lead=True)
    assert r.abort is not None and (any(ev.kind == "BUS" for et in rep.trace.engines for ev in et.events)
                                    or ran_own_exit(rep.image, rep.trace.engines[0]))
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    await cosim(dut, rep, role, sample2=True)   # a duplex MON samples data2 too



RANDOM_UNCHECKED_RUNS = int(os.environ.get("COSIM_RANDOM_UNCHECKED", "1" if GATES else "20"))
UNCHECKED_FAMILIES = ("lines", "codec", "spi", "crc", "i2c")


def unchecked_case(k: int):
    """The k-th image the compiler would refuse (`emu/gen/unchecked.py`): family k mod 5, the RTL in
    role k mod 3, from a refused recipe built without the rule checks on even k // 5 and an
    accepted one with changed words on odd, the first from seed 140000 + 100 k whose model run
    replays exactly (no contention, settles in 400,000 ticks) and has pulses to compare; a changed
    one only where the RTL's role then runs differently (its pulses or registers), or it would
    test the legal program again. Its lines on pins drawn from the seed, the peers at a tolerance
    corner (slow on odd k), as `random_case`."""
    from emu.gen.check import compile_recipe
    from emu.gen.unchecked import unchecked_image, unreplayable
    family, role = UNCHECKED_FAMILIES[k % 5], (Role.P0, Role.P1, Role.MON)[k % 3]

    def same_run(rep, r, img):   # the changed words don't change what the RTL's role does
        legal = replace(compile_recipe(r)[0], lines=img.lines)
        try:
            rep0 = model(legal, role, peer, host=words, max_ticks=400_000)
        except ValueError as e:
            if not unreplayable(e):
                raise
            return False
        return rep0.expected == rep.expected and rep0.trace.engines[0].regs == rep.trace.engines[0].regs
    source = ("rejected", "mutated")[k // 5 % 2]
    seed = seed0 = SEED_BASE + 140000 + 100 * k
    for _ in range(SEARCH_TRIES):
        u = unchecked_image(seed, family)
        if u is not None and u[2].startswith(source):
            r, img, how = u
            rng = random.Random(seed)
            img = replace(img, lines=[replace(ln, pin=p)
                                      for ln, p in zip(img.lines, rng.sample(range(8), len(img.lines)))])
            peer = (1000 - r.ppm // 1000, 1000) if k % 2 else (1, 1)
            words = {p: [(seed * 7919 + 31 * i) & 0xFFFF for i in range(4 if p == role else 24)]
                     for p in (Role.P0, Role.P1)}
            try:
                rep = model(img, role, peer, host=words, max_ticks=400_000)
            except ValueError as e:
                if not unreplayable(e):
                    raise
                rep = None      # contention, or it never settles
            if rep is not None and rep.expected and not (source == "mutated" and same_run(rep, r, img)):
                return r, how, rep, role
        seed += 1
    raise AssertionError(f"unchecked_case({k}): no image in {SEARCH_TRIES} seeds from {seed0} fits")


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_UNCHECKED_RUNS)))
async def test_random_unchecked(dut, k):
    """An image the compiler would refuse, in one role against the model's peers: a timing slip, or
    a step's owner, profile or flags changed, a RAW SET or REL dropped in, two steps swapped. isa.md
    says what every word does whatever the compiler says, and raw images (emu/usb_device.py) live
    there; every other random test is legal by construction. COSIM_RANDOM_UNCHECKED sets the count."""
    r, how, rep, role = unchecked_case(k)
    dut._log.info(f"recipe {r.seed}, {how}, as {role.name}")
    await cosim(dut, rep, role)

RANDOM_STOP_RUNS = int(os.environ.get("COSIM_RANDOM_STOP", "2" if GATES else "16"))


def _visible(c):
    """What the host reads of model engine 0 in a cut run (`emu.cosim.cut`), but PC, NOW and TB."""
    et = c.trace.engines[0]
    return et.regs, et.rx, et.tx_left, et.evt, [(ev.kind, ev.pc) for ev in et.events]


def random_stop_case(k: int):
    """The k-th RUN stop case: a random program as `random_case` draws them (the lines family for
    k mod 8 in 0-3, the I2C family for 4-7, from seeds past the ones test_random_program and
    test_random_bus_program use), and the tick at which the host writes RUN 0. The harness's write
    stops the engine RUN_S0 or RUN_S0 + 1 ticks after it starts (the same host write as RUN 1's): a
    RUN write takes effect on a ph = 0 cycle (isa §4.0), so the first stopped cycle has an even
    tick. On even k the tick is drawn from the run, so the stop mostly lands inside a timed step.
    On odd k it is aimed at a cycle that changes what the host reads (a register write, a push, a
    pop, an event): on k mod 4 = 1 the last running cycle is one, where a write still in flight
    would be lost; on k mod 4 = 3 the first stopped cycle is, where a stopped engine that still
    acts would show. Returns the tick the stop must land at for aimed cases, or else None. The
    tick's draws move with COSIM_SEED_BASE as the programs do (the same as before at base 0)."""
    rng = random.Random(SEED_BASE + 9000 + k)
    j = k
    for _ in range(SEARCH_TRIES):
        family = ("lines", "i2c")[k // 4 % 2]
        r, rep, role = random_case(RANDOM_RUNS + RANDOM_BUS_RUNS + j, family)
        et = rep.trace.engines[0]
        end = min(rep.trace.ticks, et.halt_cycle if et.halt_cycle is not None else rep.trace.ticks)
        hi = end - RUN_S0 - 2
        if hi > 10:
            if k % 2 == 0:
                return r, rep, role, rng.randint(3, hi), None
            last = k % 4 == 1                    # aim the last running cycle, or the first stopped one
            cands = sorted({now + d for _, now in et.starts for d in (0, 1)} | {rec.cycle for rec in et.records})
            # aim = t + 1 or t, and a stop can't land before STOP_MIN (issue #203: an aim at 268)
            cands = [t for t in cands if t % 2 == (1 if last else 0) and STOP_MIN <= t + last and t <= end - 2]
            rng.shuffle(cands)
            for t in cands[:60]:
                if _visible(cut(rep, t)) != _visible(cut(rep, t + 1)):   # cycle t changes it
                    aim = t + 1 if last else t
                    return r, rep, role, aim - RUN_S0, aim
        j += 50
    raise AssertionError(f"random_stop_case({k}): no program in {SEARCH_TRIES} tries has a stop to aim at")


@cocotb.test()
@cocotb.parametrize(k=list(range(RANDOM_STOP_RUNS)))
async def test_random_stop(dut, k):
    """A random program stopped by the host mid-run (RUN 1 -> 0, architecture §4's RUN row): what
    the RTL shows after the stop must be the model's state cut after the last cycle it ran
    (`emu.cosim.cut`): its pulses, pins and ACT up to there, every line released after, and r0-r7,
    the FIFOs, VIOL, FIRST_VIOL, IRQ_ID, EVT, PC, NOW and TB. On odd k the stop is aimed so that
    the last running cycle, or the first stopped one, changes what the host reads.
    COSIM_RANDOM_STOP sets the count."""
    r, rep, role, stop_at, aim = random_stop_case(k)
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    end = await cosim(dut, rep, role, stop_at=stop_at)
    assert aim is None or end == aim, f"the stop landed at tick {end}, not the aimed {aim}: has the host write's timing changed?"


# ---------------------------------------------------------------- A30: boundary 0 with max = INF (isa §4.3)
# A follower's edge at boundary 0 of an unclocked XFER with CHK or RESYNC and max = INF. The model
# and the RTL differed here until #216 (12-22). Each case runs twice: with `today` the RTL must match
# today's model; with `before_216` the model gets its old rule back (max = INF left boundary 0
# unbounded too), and co-sim must fail. devOps wrote these from the saved cases (#231).
A30_RULES = ["today", "before_216"]


def _a30_old_span(k, mx):
    """engine._span as it was before #216: 0 · INF is unbounded."""
    from emu.model import engine as model_engine
    return model_engine.BIG if mx == INF else k * mx


def _a30_run(img, role, rule, peers=False, glitches=()):
    from emu.model import engine as model_engine
    specs = [EngineSpec(img, role)]
    if peers:
        specs += [EngineSpec(img, r) for r in Role if r != role]
    span = model_engine._span
    if rule == "before_216":
        model_engine._span = _a30_old_span
    try:
        return replay(specs, 0, glitches=glitches)
    finally:
        model_engine._span = span


async def _a30_check(dut, rule, role, expected, before, **kw):
    """`expected`, `before`: the first pulse that differs, on the RTL and today's model, and on the old model."""
    from emu.cosim import compare
    img = kw.pop("img")
    new, old = _a30_run(img, role, "today", **kw), _a30_run(img, role, "before_216", **kw)
    m = compare(new.expected, old.expected)
    assert m is not None, "today's model and its rule from before #216 agree: _span is reverted"
    assert (m.expected, m.observed) == (expected, before), str(m)
    if rule == "today":
        await cosim(dut, new, role)
        return
    try:
        await cosim(dut, old, role)
    except CosimMismatch as e:
        dut._log.info(f"the difference before #216: {e}")
        return
    raise AssertionError("the model's old rule matches the RTL")


def _a30_late(flags):
    """0 DELAY 14 · 1 XFER 1 on x (a's), P = 16, min 0, max INF, with `flags` · 2 HALT, abort_pc 2.
    Hand-made: the XFER starts at 16, tb is 0 and sample 0 was due at 0 + 16//2 + 3 = 11."""
    from emu.image import Image, LaneCfg, LineCfg, Profile
    from emu.isa import Dst, Owner, Src, xfer_operand
    prog = [Instr(Op.RAW, sub=RawOp.DELAY, operand=14),
            Instr(Op.XFER, owner=Owner.P0, line=0, prof=1, operand=xfer_operand(1, Src.ZERO, Dst.R1), flags=flags),
            Instr(Op.HALT)]
    return Image("a30", ("a", "b"), [encode(i) for i in prog], [Profile("idle", 0, 0, INF), Profile("B", 0, 16, INF)],
                 [LineCfg("x", "pp", Owner.P0, 1)], [LaneCfg(0)], abort_pc=2)


A30_FALL = [Glitch(0, 14, 100, 0)]     # x falls at 14: the edge is seen at 16, in the XFER's start cycle
A30_EDGE = 4                           # isa §7's kind code


@cocotb.test(skip=GATES)
@cocotb.parametrize(rule=A30_RULES, role=[Role.P1, Role.MON])
async def test_a30_chk_abort_late(dut, rule, role):
    """Case 18 (keep18): EDGE(13) and ABORT at 16; the old model took the edge as inside the window, and read
    the bit late (OVERRUN) instead."""
    from emu.isa import F_CHK
    await _a30_check(dut, rule, role, pulse(16, Kind.EVT, 1, A30_EDGE), pulse(16, Kind.STEP, 1, 3, 0, 0, 16),
                     img=_a30_late(F_CHK | F_ABORT), glitches=A30_FALL)


@cocotb.test(skip=GATES)
@cocotb.parametrize(rule=A30_RULES, role=[Role.P1, Role.MON])
async def test_a30_resync_late(dut, rule, role):
    """The same start with RESYNC alone: the out-of-window edge doesn't re-anchor, so the overdue sample is
    taken at 16 with OVERRUN. The old model re-anchored to it and sampled at 24."""
    from emu.isa import F_RESYNC
    await _a30_check(dut, rule, role, pulse(16, Kind.STEP, 1, 3, 0, 0, 16), pulse(24, Kind.STEP, 1, 3, 0, 0, 29),
                     img=_a30_late(F_RESYNC), glitches=A30_FALL)


@cocotb.test(skip=GATES)
@cocotb.parametrize(rule=A30_RULES, role=[Role.P1, Role.MON])
async def test_a30_resync_on_time(dut, rule, role):
    """Case 91 (old_mix_2), whose follower isn't late: every party starts at 2 (tb 0, inside ISSUE) and
    nothing disturbs the wire. a's bit 0 goes out at 2, one cycle past the window [0 - 1, 0 + 1], so it
    doesn't re-anchor: the sample is at 11. The old model re-anchored to it and sampled at 13. The compiler
    accepts the program."""
    d = Description("a30r", parties=("a", "b"))
    x = d.line("x", owner="a", idle=1)
    d.xfer(1, x, owner="a", prof=d.profile("B", nom=16, min=0, max=INF), src="zero", dst="r1", resync=True)
    d.halt()
    await _a30_check(dut, rule, role, pulse(11, Kind.STEP, 0, 3, 0, 0, 16), pulse(13, Kind.STEP, 0, 3, 0, 0, 18),
                     img=compile_desc(d), peers=True)


@cocotb.test(skip=GATES)
@cocotb.parametrize(role=[Role.P1, Role.MON], flag=["check", "resync"])
async def test_a30_control_in_window(dut, role, flag):
    """Control: HOLD 1 (96-104 of 100), then the XFER on time; a's edge at boundary 0 is inside the window.
    Both rules give the same model run (so it is simulated once), and it matches the RTL."""
    d = Description("a30c", parties=("a", "b"))
    x = d.line("x", owner="a", idle=1)
    d.hold(x, 1, owner="a", prof=d.profile("J", nom=100, min=96, max=104))
    d.xfer(1, x, owner="a", prof=d.profile("B", nom=40, min=0, max=INF), src="zero", dst="r1", **{flag: True})
    d.halt()
    img = compile_desc(d)
    rep, old = (_a30_run(img, role, r, peers=True) for r in A30_RULES)
    assert rep == old, "the control differs between the rules: it no longer controls"
    assert not rep.trace.engines[0].events and rep.trace.wire_edges[0]
    await cosim(dut, rep, role)


@cocotb.test(skip=GATES)
@cocotb.parametrize(chk=[True, False])
async def test_a30_control_late_bounded(dut, chk):
    """Control: the late start again, max 20 instead of INF. Both rules give the same model run (so it is
    simulated once), and it matches the RTL, so the late start isn't what differed."""
    from emu.image import Profile
    from emu.isa import F_CHK, F_RESYNC
    img = _a30_late(F_CHK | F_ABORT if chk else F_RESYNC)
    img.profiles[1] = Profile("B", 0, 16, 20)
    rep, old = (_a30_run(img, Role.P1, r, glitches=A30_FALL) for r in A30_RULES)
    assert rep == old, "the control differs between the rules: it no longer controls"
    assert {e.kind for e in rep.trace.engines[0].events} == ({"EDGE", "ABORT"} if chk else {"OVERRUN"})
    await cosim(dut, rep, Role.P1)


# ---------------------------------------------------------------- known gaps (README §3): none open
async def expect_gap(dut, rep, role, gap):
    """Fail on exactly the known gap. Any other failure raises RuntimeError, which `expect_fail`
    doesn't absorb, so a half fix or an unrelated mismatch still shows. When the gap is fixed the
    test passes, cocotb reports that as a failure, and the mark comes off."""
    try:
        await cosim(dut, rep, role)
    except CosimMismatch as e:
        if e.mismatch is None or not gap(e.mismatch):
            raise RuntimeError(f"failed for another reason than its gap:\n{e}") from e
        raise


# ---------------------------------------------------------------- held-out controllers into our targets
# toolchain/tests/heldout: oracles written apart from the repository (its README). Their controller
# drives the RTL's target or monitor through forced lows, as in toolchain/tests/test_heldout.py,
# here on the RTL: timing our own controller never makes (other half periods, CS leads, MDC at
# 2.5 MHz), compared step by step with the model.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "toolchain" / "tests" / "heldout"))
import i2c as HI  # noqa: E402
import jtag as HJ  # noqa: E402
import mdio as HM  # noqa: E402
import onewire as HO  # noqa: E402
import spi as HS  # noqa: E402

HELD_OFFSET = 400   # ticks before the controller's tick 0: the RTL's engine starts first


HELD_CLOCKS = {"sclk", "scl", "mdc", "tck"}   # the oracles' clock lines


def their_glitches(img, drive, names, hold=2000):
    """A controller's drive (Z released) as forced lows from HELD_OFFSET. A line that ends low stays
    low past the drive's last change, then reads its pull-up's 1: a data line `hold` // 2 ticks
    after it, a clock `hold`. The followers sample those lines at the clock's edge (MDIO's and
    JTAG's do, after every frame), so no data line changes in the tick of a clock edge."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    last = max(c[-1][0] for c in drive.values()) + HELD_OFFSET
    out = []
    for name, changes in drive.items():
        if name not in names:
            continue
        end = last + (hold if name in HELD_CLOCKS else hold // 2)
        lv = lambda v: 1 if v < 0 else v  # noqa: E731
        segs = [(0, lv(changes[0][1]))] + [(t + HELD_OFFSET, lv(v)) for t, v in changes]
        for (t0, v), nxt in zip(segs, segs[1:] + [None]):
            t1 = nxt[0] if nxt is not None else end
            if v == 0 and t1 > t0:
                out.append(Glitch(idx[names[name]], t0, t1 - t0, 0))
    return out


def held_case(case):
    """(image, the controller's forced lows, the target's host words, RX per role, max ticks)."""
    if case.startswith("spi"):
        mode = int(case[-1])
        mosi, miso = [0x82, 0xB7, 0x0E, 0xEE], [0x50, 0x39, 0xBE, 0xF0]   # TX_DEPTH words, written before RUN
        frames = [{"mosi": bytes(mosi[k:k + 2]), "miso": bytes(miso[k:k + 2]), "mode": mode} for k in (0, 2)]
        img = compile_desc(get("spi").build(half_cycles=10, cpol=mode >> 1, cpha=mode & 1, words=2))
        drive = HS.drives(frames, "arduino_avr_4mhz", 40_000_000)["controller"]
        names = {"cs": "cs", "sclk": "sck", "mosi": "mosi"}
        rx = [(b << 8) | a for a, b in zip(mosi, miso)]
        return img, their_glitches(img, drive, names), miso, {Role.P1: rx, Role.MON: rx}, 50_000
    if case in ("i2c", "i2c_reg"):
        if case == "i2c":
            frames = [[{"addr": 0x5A, "read": False, "data": bytes([0x12, 0x34])}],
                      [{"addr": 0x5A, "read": False, "data": bytes([0xA5, 0x0F])}]]
            rx = {Role.P1: [0x12, 0x34, 0xA5, 0x0F], Role.MON: [0x12, 0x34, 0xA5, 0x0F]}
        else:
            from emu.protocols.i2c_reg import values_for
            vals = values_for(2)
            frames = [[{"addr": 0x5A, "read": False, "data": bytes([r])}, {"addr": 0x5A, "read": True, "data": bytes(vals)}]
                      for r in (0x0F, 0x75)]
            rx = {Role.P1: [0x0F, 0x75], Role.MON: [0x0F] + vals + [0x75] + vals}
        img = compile_desc(get(case).build(half_cycles=200, data_bytes=2))
        drive = HI.drives(frames, "fast_fastest", 40_000_000)["controller"]
        return img, their_glitches(img, drive, {"sda": "sda", "scl": "scl"}), [], rx, 50_000
    if case.startswith("mdio"):
        op = case.split("_")[1]
        regs, value = [29, 3, 17], get("mdio").defaults["value"]
        data = [value] * 3 if op == "read" else [0xA55A, 0x0001, 0xFFFE]
        frames = [{"op": op, "phyad": 1, "regad": r, "data": v} for r, v in zip(regs, data)]
        img = compile_desc(get("mdio").build(op=op))
        drive = HM.drives(frames, "spec_fastest", 40_000_000)["controller"]
        heads = [(read_header if op == "read" else write_header)(1, r) for r in regs]
        both = [w for h, v in zip(heads, data) for w in (h, v)]
        rx = {Role.P1: heads if op == "read" else both, Role.MON: both}
        return img, their_glitches(img, drive, {"mdc": "mdc", "mdio": "mdio"}), [], rx, 50_000
    if case == "jtag":
        tdi = 0x13579BDF
        frames = [{"op": "reset"}, {"op": "dr", "len": 32, "tdi": tdi, "tdo": DEFAULT_IDCODE}]
        img = compile_desc(get("jtag").build())
        drive = HJ.drives(frames, "bitbang_100khz_late_data", 40_000_000)["controller"]
        names = {"tck": "tck", "tms": "tms", "tdi": "tdi"}
        rx = {Role.P1: [tdi & 0xFFFF, tdi >> 16], Role.MON: [DEFAULT_IDCODE & 0xFFFF, DEFAULT_IDCODE >> 16]}
        return img, their_glitches(img, drive, names), [], rx, 100_000
    assert case == "onewire"
    rom = bytes(default_rom())
    frames = [{"presence": True, "rom_cmd": READ_ROM, "rom": rom, "data": b"", "dirs": ""}]
    img = compile_desc(get("onewire").build())
    drive = HO.drives(frames, "an126_standard", 40_000_000)["controller"]
    rx = {Role.P1: [READ_ROM], Role.MON: [READ_ROM] + list(rom)}
    return img, their_glitches(img, drive, {"dq": "dq"}), [], rx, 400_000


HELD_CASES = ["spi_mode0", "spi_mode3", "i2c", "i2c_reg", "mdio_read", "mdio_write", "jtag", "onewire"]
# a 1-Wire monitor pushes 9 words, past RX_DEPTH, and the harness reads RX after the run
HELD = [(c, r) for c in HELD_CASES for r in (Role.P1, Role.MON) if (c, r) != ("onewire", Role.MON)]
# gate level: three short targets (the rest take cosim_gl 10 minutes more; AN126's 1-Wire alone 7)
HELD_GL = [("spi_mode0", Role.P1), ("i2c", Role.P1), ("mdio_read", Role.P1)]


@cocotb.test()
@cocotb.parametrize(cr=HELD_GL if GATES else HELD)
async def test_their_controllers_into_our_targets(dut, cr):
    """A held-out controller (Arduino's 4 MHz SPI, fast mode I2C at its fastest, MDIO at Clause
    22's 2.5 MHz, a 100 kHz bit-banged JTAG, AN126's 1-Wire) drives the RTL's target, or its
    monitor with the model's target beside it, and no controller of ours: the RTL must push what
    the controller sent, with nothing logged, and match the model step by step."""
    case, role = cr
    img, gl, words, rx, ticks = held_case(case)
    specs = [EngineSpec(img, role)] + ([EngineSpec(img, Role.P1)] if role == Role.MON else [])
    rep = replay(specs, 0, glitches=gl, tx={0 if role == Role.P1 else 1: words}, max_ticks=ticks)
    et = rep.trace.engines[0]
    assert et.rx == rx[role] and not et.events, (et.rx, et.events)
    await cosim(dut, rep, role, sample2=case.startswith(("spi", "jtag")))   # a duplex MON samples data2 too



# ---- the fuzz campaign as the chip runs it: no host in the loop (emu/fuzz/onchip.py) ----------
# RTL: 120 iterations (5 new, 9 saves, 4 hangs with ring4's pick). Gate level, ~10x slower: 16, with
# an LFSR seed whose first 16 still have 4 new and 2 hangs.
LOOP_ITERS, LOOP_SEED = (16, 2311) if GATES else (120, 0x1246)


def loop_case():
    """The hang device (5A then C3 stalls it past ctrl's RDY timeout), seeded so that a short run
    has new findings, hangs and their bus exits: slot 0 the all-zero seed, slot 1 `5A C3 00 00`."""
    from emu.fuzz import onchip
    from emu.fuzz.devices import DEVICES
    dev = DEVICES["hang"]()
    cfg = onchip.config(dev, LOOP_SEED)
    seeds = {0: (bytes(4), 15, False), 1: (bytes([0x5A, 0xC3, 0, 0]), 15, False)}
    return dev, cfg, seeds


@cocotb.test()
async def test_fuzz_campaign_loops_on_the_chip(dut):
    """bus-fuzzer.md §4's loop with no host in it (demo step 13): engine 0 fuzzes engine 1 under
    LOOPBACK, both running emu/fuzz/onchip.py's looping image of the hang device for LOOP_ITERS
    iterations, a hang being a fatal abort on engine 0 that ends in a bus exit on engine 1. Then
    the unit (findings, IRQ, status, LFSR, staged message, corpus, bitmap) against the oracle's
    run of the same campaign, which the toolchain's tests check against the whole loop on the
    model. The model first: the run has new findings, saves and hangs."""
    from chip import E_HALTED, E_ROLE, E_STATUS, ENG0, PIN_CTRL, RUN, Host, eng_read, reset
    from emu.fuzz import onchip
    dev, cfg, seeds = loop_case()
    unit = onchip.run(onchip.Oracle(dev), LOOP_ITERS, cfg, seeds)
    st = unit.stats
    assert st.new >= 3 and st.saves >= 3 and st.hangs >= 2 and not unit.armed, st
    img = onchip.compile_loop(dev, LOOP_ITERS)
    await reset(dut)
    host = Host(dut)
    await fz.setup(host, cfg, seeds)
    for addr, data in img.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P0)])
    await host.write(ENG0 + 0x100 + E_ROLE, [int(Role.P1)])
    await host.write(PIN_CTRL, [0b10])          # LOOPBACK: the engines see each other's drives
    await host.write(RUN, [0b11])
    budget = 2_000 * (LOOP_ITERS + 2)           # the model's loop takes ~1 600 clk per iteration
    for _ in range(budget // 4_000 + 1):
        await ClockCycles(dut.clk, 4_000)
        if await eng_read(host, E_STATUS, 1, 0) & E_HALTED:
            break
    else:
        raise AssertionError(f"engine 0 still running after {budget} clk")
    bad = await fz.compare(dut, host, unit, GATES)
    assert not bad, bad
    dut._log.info(f"{LOOP_ITERS} iterations: {st.new} new, {st.saves} saves, {st.hangs} hangs, "
                  f"coverage {unit.coverage}, all as the model")


# ---- the capture writer on, under random programs --------------------------------------------
CAPTURE_RUNS = int(os.environ.get("COSIM_CAPTURE", "1" if GATES else "12"))
MEM2_MODE, CAP_CTRL, CAP_COUNT, CAP_LOST = 0x0A, 0x10, 0x12, 0x14   # global registers (architecture §4)


def capture_hooks(want, want_lost, shift):
    """cosim's before_run and after_run for a run captured on engine 0 (MEM2_MODE 1, CAP_CTRL with
    a Δt shift of `shift`): column 2's records and CAP_LOST must be the model's (`want`,
    `want_lost`: emu.capture.records). The first record's Δt counts from the CAP_CTRL write, so it
    isn't checked, nor the TIME_EXT records that carry it."""
    from chip import COL2
    from emu.capture import T_TIME_EXT, parse, same

    async def before(host):
        await host.write(MEM2_MODE, [1])
        await host.write(CAP_CTRL, [1 | shift << 2])   # enable, engine 0

    async def after(host):
        await host.write(CAP_CTRL, [0])
        b = await host.read(CAP_COUNT, 2)
        n = b[0] | b[1] << 8
        raw = bytes(await host.read(COL2, 4 * n)) if n else b""
        got = parse(int.from_bytes(raw[4 * i:4 * i + 4], "little") for i in range(n))
        while got and got[0][0] == T_TIME_EXT:
            got.pop(0)
        b = await host.read(CAP_LOST, 2)
        lost = b[0] | b[1] << 8
        await host.write(MEM2_MODE, [0])
        if same(got, want) and lost == want_lost:
            return []
        return [f"records (CAP_LOST {lost}): {got}", f"the model's (CAP_LOST {want_lost}): {want}"]
    return before, after


@cocotb.test()
@cocotb.parametrize(k=list(range(CAPTURE_RUNS)))
async def test_random_program_captured(dut, k):
    """A random program (lines and I2C in turn, a monitor or a follower) with the capture writer
    on engine 0 (MEM2_MODE 1, CAP_CTRL with a Δt shift of k mod 3). Besides every co-sim check,
    column 2's records and CAP_LOST must be the model's (emu/capture.py; isa §7, architecture §7),
    as the board's debug layer checks them for two library cases. The first record's Δt counts
    from the CAP_CTRL write, so it isn't checked, nor the TIME_EXT records that carry it."""
    from emu.capture import records
    family, role, shift = ("lines", "i2c")[k % 2], (Role.MON, Role.P1)[k // 2 % 2], k % 3
    j = 300 + k
    for _ in range(SEARCH_TRIES):   # a draw with records; a first one at cycle 3000 or later would need a TIME_EXT
        r, rep, role = random_case(j, family, role=role)   # the model can't place
        try:
            want, want_lost = records(rep.trace, 0, rep.image, role, shift)
            if want:
                break
        except ValueError:
            pass
        j += 100
    else:
        raise AssertionError(f"no program with records in {SEARCH_TRIES} tries")

    before, after = capture_hooks(want, want_lost, shift)
    await cosim(dut, rep, role, before_run=before, after_run=after)
    dut._log.info(f"recipe {r.seed} as {role.name}: {len(want)} records, CAP_LOST {want_lost}, shift {shift}")


# ---- programs back to back: no reset between runs, as the board runs them --------------------
B2B_RUNS = int(os.environ.get("COSIM_B2B", "4"))


@cocotb.test(skip=GATES)
@cocotb.parametrize(k=list(range(B2B_RUNS)))
async def test_back_to_back(dut, k):
    """Three random programs one after another with no reset between, as the board and a host run
    them, from the lines and I2C families in turn. What a run leaves carries into the next (isa §1, §4.1, §4.5, architecture §4): r0-r7,
    `evt` (the bus flags included), the TX words it didn't pop and IRQ_ID. The model starts each
    run from what the last one left; the host stops the engine and clears VIOL and IRQ between.
    I2C runs play the target, the others P0 and P1 in turn (a monitor pops nothing, so the FIFO's
    words would outlive it).
    Every other co-sim test resets first, so none checks that the chip keeps exactly this state
    and nothing else: a pending let-go, a bus detector's or a FIFO's state left from the last run."""
    regs, evt, kept, irq_id = None, 0, [], 0
    for j in range(3):
        family = ("i2c", "lines")[(k // 2 + j) % 2]
        # an I2C target, so its detector's START and STOP flags can carry in evt
        role = Role.P1 if family == "i2c" else (Role.P0, Role.P1)[(k + j) % 2]
        r, rep, role = random_case(200 + 3 * k + j, family, role=role, start=(regs, evt, kept))
        assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
        await cosim(dut, rep, role, fresh=j == 0, tx_kept=len(kept), irq_id_kept=irq_id)
        et = rep.trace.engines[0]
        regs, evt = tuple(et.regs), et.evt
        kept = list(rep.tx[len(rep.tx) - et.tx_left:]) if et.tx_left else []
        st = status(rep.trace, 0, rep.image)
        irq_id = st.irq_id if st.irq else irq_id
        dut._log.info(f"run {j}: {family} recipe {r.seed} as {role.name}, then r0-r7 {[hex(v) for v in regs]}, "
                      f"evt {evt:#04x}, {len(kept)} TX words kept, IRQ_ID {irq_id:#05x}")


def select_cs(name: str):
    d = Description(name, parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    u = d.line("u", owner="a", idle=1)
    d.bus("select", cs)
    return d, cs, u


@cocotb.test(skip=GATES)
async def test_back_to_back_flags(dut):
    """What only a run after a run shows (isa §4.1, §4.5, §4.7). Run A: a followed FALL on a line
    nobody drives times out (`evt` TIMEOUT), a glitch on CS that no step follows leaves START and
    STOP set, and a MARK with IRQ leaves IRQ_ID. Run B, with no reset: RAW EVT reads all three, and
    a followed START completes at once (m = 0) on the kept flag, where after a reset it would wait
    for an edge that never comes. IRQ_ID still reads A's id (only the IRQ was cleared). The random
    programs above never leave an `evt` bit or an IRQ_ID."""
    d, cs, u = select_cs("flags_a")
    d.cond("fall", u, owner="a", prof=d.profile("T", nom=10, min=0, max=30))
    d.raw_delay(300)
    d.mark(0x123, irq=True)
    d.halt()
    rep_a = model(compile_desc(d), Role.P1, peers=False, glitches=[Glitch(0, 60, 40, 0)])
    ea = rep_a.trace.engines[0]
    assert ea.evt == 0b111 and status(rep_a.trace, 0, rep_a.image).irq_id == 0x123, (ea.evt, ea.events)
    await cosim(dut, rep_a, Role.P1)
    d, cs, u = select_cs("flags_b")
    d.raw_evt("r2", 0)
    d.cond("start", owner="a", prof=d.profile("W", nom=60, min=0, max=INF), meas="r1")
    d.halt()
    rep_b = model(compile_desc(d), Role.P1, peers=False, regs=tuple(ea.regs), evt=ea.evt)
    eb = rep_b.trace.engines[0]
    assert eb.halted and eb.regs[1:3] == [0, 0b111] and eb.records[0].tb == 0, (eb.regs, eb.records)
    await cosim(dut, rep_b, Role.P1, fresh=False, irq_id_kept=0x123)


# ---- SOFT_RESET: the engine as a reset left it ------------------------------------------------
def soft_reset_programs():
    """Run A leaves everything SOFT_RESET clears (isa §1, §4.1, §4.5; architecture §4, §5): r3,
    r4 and r7 set, `evt` START, STOP, TIMEOUT and OVERFLOW, IRQ_ID and the engine's IRQ, VIOL and
    FIRST_VIOL, a full RX FIFO, 2 TX words left, and pin v driven high (b's push-pull line, at
    idle from RUN), most of it before a 2000-cycle delay, so a SOFT_RESET can land in it. Run B
    reads `evt` into r2 and halts. A is run with the host's 3 TX words."""
    def lines(name):
        d, cs, u = select_cs(name)
        return d, cs, u, d.line("v", owner="b", idle=1)

    d, cs, u, v = lines("soft_reset_a")
    d.li("r3", 0x5A5A)
    d.li("r7", 0x00FF)
    d.cond("fall", u, owner="a", prof=d.profile("T", nom=10, min=0, max=30))
    d.pop("r4")          # after the timed steps (a POP can stall: T5-stall)
    for _ in range(9):   # RX holds 8: the 9th overflows
        d.push("r3")
    d.raw_delay(2000)
    d.mark(0x2C5, irq=True)
    d.halt()
    rep_a = model(compile_desc(d), Role.P1, peers=False, glitches=[Glitch(0, 60, 40, 0)],
                  host={Role.P1: [0x1111, 0x2222, 0x3333]})
    d, cs, u, v = lines("soft_reset_b")
    d.raw_evt("r2", 0)
    d.li("r1", 7)
    d.halt()
    rep_b = model(compile_desc(d), Role.P1, peers=False)
    return rep_a, rep_b


@cocotb.test(skip=GATES)
@cocotb.parametrize(k=[0, 1, 2, 3])
async def test_soft_reset(dut, k):
    """SOFT_RESET clears the engine's state and FIFOs and its RUN bit (architecture §4, §5; isa §1:
    r0-r7, `evt`, IRQ_ID). Run A (soft_reset_programs) leaves every piece of that state set and
    halts (the harness has read RX out); SOFT_RESET then: from the write on, the pins are never
    driven beyond what A drove, and are all released after it; the engine's page reads as after a
    chip reset; r0-r7 read 0; RUN, IRQ and the ERR and IRQ pins read 0. Run B, with no chip reset,
    must then match the model run from a fresh engine. Then A runs again and SOFT_RESET lands
    mid-run, at 4 alignments by k (in A's delay: pin v driven, the RX FIFO full, 2 TX words left),
    with the same checks, and B runs again.
    The other co-sim tests never SOFT_RESET; devOps's test_soft_reset_leaves_other_engine compares
    the page, but after a run with no `evt` bit, IRQ or violation."""
    from chip import E_FIFO_COUNTS, E_ROLE, E_RUNNING, E_STATUS, E_TXDATA, ENG0, IRQ, RUN, SOFT_RESET, Host, \
        eng_read, get_reg
    from cocotb.triggers import RisingEdge

    rep_a, rep_b = soft_reset_programs()
    ea, st = rep_a.trace.engines[0], status(rep_a.trace, 0, rep_a.image)
    assert ea.halted and ea.evt == 0b10111 and st.irq and st.irq_id == 0x2C5 and st.viol and len(ea.rx) == 8, \
        (ea.evt, st, ea.events)
    assert ea.tx_left == 2 and all(ea.regs[i] for i in (3, 4, 7)), (ea.tx_left, ea.regs)
    page = []

    async def before(host):
        page.append(await host.read(ENG0, 0x1D))

    async def soft_reset(host, when):
        oe = []
        stop = []

        async def watch():
            while not stop:
                await RisingEdge(dut.clk)
                oe.append(int(dut.uio_oe.value))

        before_oe = int(dut.uio_oe.value)
        if not before_oe:
            raise RuntimeError(f"{when}: no pin driven before the SOFT_RESET: no case")
        w = cocotb.start_soon(watch())
        await host.write(SOFT_RESET, [1])
        await ClockCycles(dut.clk, 4)
        stop.append(True)
        await w
        errs = []
        extra = next(((n, x) for n, x in enumerate(oe) if x & ~before_oe), None)
        if extra is not None:
            errs.append(f"uio_oe {extra[1]:#04x} at clk {extra[0]} of the SOFT_RESET write: more than the "
                        f"{before_oe:#04x} driven before it")
        if oe[-1]:
            errs.append(f"uio_oe {oe[-1]:#04x} after the SOFT_RESET")
        got = await host.read(ENG0, 0x1D)
        if got != page[0]:
            errs.append(f"engine 0's page {[hex(b) for b in got]}, after a chip reset {[hex(b) for b in page[0]]}")
        regs = [await get_reg(host, i) for i in range(8)]
        if any(regs):
            errs.append(f"r0-r7 {[hex(r) for r in regs]}")
        run, irq = (await host.read(RUN, 1))[0], (await host.read(IRQ, 1))[0]
        uo = int(dut.uo_out.value)
        if run or irq or uo & 0b110:
            errs.append(f"RUN {run:#x}, IRQ {irq:#x}, (ERR, IRQ) pins {((uo >> 2) & 1, (uo >> 1) & 1)}")
        if errs:
            raise CosimMismatch(f"{when}:\n  " + "\n  ".join(errs))

    await cosim(dut, rep_a, Role.P1, before_run=before)
    host = Host(dut)
    await soft_reset(host, "SOFT_RESET after run A halted")
    await cosim(dut, rep_b, Role.P1, fresh=False)
    # A again, after B (stopped first: a 0 -> 1 RUN starts it), and SOFT_RESET mid-run
    await host.write(RUN, [0])
    for addr, data in rep_a.image.host_writes():
        await host.write(addr, data)
    await host.write(ENG0 + E_ROLE, [int(Role.P1)])
    await host.write(ENG0 + E_TXDATA, [b for w in rep_a.tx for b in (w & 0xFF, w >> 8)], pair=True)
    await host.write(RUN, [1])
    await ClockCycles(dut.clk, 100 + 3 * k)
    running, counts = await eng_read(host, E_STATUS) & E_RUNNING, await eng_read(host, E_FIFO_COUNTS)
    if not running or counts != 2 | 8 << 4:
        raise RuntimeError(f"k={k}: running {running}, FIFO counts {counts:#04x} before the SOFT_RESET: no case")
    await soft_reset(host, f"SOFT_RESET mid-run (k={k})")
    await cosim(dut, rep_b, Role.P1, fresh=False)
    dut._log.info(f"SOFT_RESET after a halt and mid-run (k={k}): pins, the page, r0-r7, RUN, IRQ and the pins "
                  f"read as after a reset, and run B matches a fresh engine both times")


# ---------------------------------------------------------------- the blind trial's rtl check
# emu/trial.py grades an attempt at a pool task on the model; `grade --rtl` runs this with
# COSIM_TRIAL_TASK (the task's directory) and COSIM_TRIAL_IMAGE (the graded image's JSON file) set
TRIAL_TASK, TRIAL_IMAGE = os.environ.get("COSIM_TRIAL_TASK"), os.environ.get("COSIM_TRIAL_IMAGE")


def trial(role):
    from emu.image import Image
    from emu.trial import load_task, rtl_words
    task = load_task(Path(TRIAL_TASK))
    img = Image.from_json(Path(TRIAL_IMAGE).read_text(encoding="utf-8"))
    words, reply, whole = rtl_words(task)    # written before RUN; whole: every push fits RX (read after the run)
    return task, words, reply, whole, model(img, role, host=task.hosts(words, reply), max_ticks=task.max_ticks,
                                            settle=False)


@cocotb.test(skip=not (TRIAL_TASK and TRIAL_IMAGE))
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON])
async def test_trial(dut, role):
    """A blind-trial attempt (emu/trial.py) on the RTL against the model in every role, the RTL's
    peers on the model: the sender's host writes the task's first words, and every role
    must push what the task expects, with no violation, on the model first (not where the FIFOs
    hold no whole frame: then the RTL is only compared with the model). Both hosts write their
    words (a task's `reply` too), as many as fit the FIFOs (emu/trial.py's `rtl_words`)."""
    task, words, reply, whole, rep = trial(role)
    et = rep.trace.engines[0]
    want = task.want(role, words, reply)
    assert not whole or et.rx == want and not et.violations, \
        f"on the model: pushed {et.rx}, want {want}; logged {et.violations[:4]}"
    if rep.settled or et.halt_cycle is not None:   # a role that HALTed is done, whatever the others still do
        await cosim(dut, replace(rep, settled=True), role)
    else:   # a receiver that polls never goes idle (the library's Wiegand): the host stops the run near its end
        await cosim(dut, rep, role, stop_at=task.max_ticks - 1000)


# ---------------------------------------------------------------- last: tb.v's invariants
@cocotb.test(skip=GATES)
async def test_no_invariant_fired(dut):
    """Last in the module: none of tb.v's always-on invariants (test/test_inv.py's rules, on both
    engines every cycle) fired in any co-sim test before this one, the random programs included.
    The RTL suite checks them over its own tests; until this, co-sim ran them unread."""
    bad = []
    for e in (dut.u_inv.u_e0, dut.u_inv.u_e1):
        if int(e.n.value):
            codes = [c for c in range(16) if int(e.codes.value) >> c & 1]
            bad.append(f"{e._name}: {int(e.n.value)} hits of rules {codes}, the first rule "
                       f"{int(e.first_code.value)} at {int(e.first_t.value)}")
    assert not bad, "; ".join(bad) + " (grep the log for INV)"
