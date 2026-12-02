"""FZ with no fuzz unit (isa §4.6), the path that ships if the fuzz unit is cut.

On engine 0, fz.next, fz.tok and fz.end take 48, 2 and 40 cycles in total and do nothing else;
fz.next and fz.end set rd := 0. FZ is ILLEGAL on engine 1, and FZ subs 3-15 are reserved
(isa §3). src = FZ reads 0 on both engines. Times come from isa §4.0: instruction 0 starts at
now = 2, an untimed instruction costs U = 2, and a halted engine's NOW is its HALT's start."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import CondKind, Dst, FzOp, Instr, Op, Owner, Src, cond_operand, encode, li, xfer_operand

from chip import (COL1, E_FV_KIND, E_FV_PC, E_NOW, E_PC, E_ROLE, E_VIOL, ENG0, LINE, RUN, Host, eng_read,
                  get_reg, line_byte, reset, set_reg, wait_halted, write_tables)

GL = os.environ.get("GATES") == "yes"
U = 2
K_ILLEGAL = 10
FZ_COST = {FzOp.NEXT: 48, FzOp.TOK: 2, FzOp.END: 40}   # isa §4.6, U included
HALT, NOP = Instr(Op.HALT), Instr(Op.NOP)
UNUSED = [line_byte(i, od=True, owner=2, idle=1) for i in range(8)]

if not GL:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "cosim"))
    from harness import cosim
    from emu.compiler import compile_desc
    from emu.cosim import replay
    from emu.desc import Description
    from emu.isa import Role
    from emu.model.system import EngineSpec
    from emu.protocols import slack


def fz(sub, rd=0):
    return Instr(Op.FZ, rd=rd, sub=int(sub))


async def load(host, eng, prog, role=0):
    """Stop both engines, load `prog` and set engine `eng`'s role."""
    await host.write(RUN, [0])
    await host.write_words(COL1, [encode(i) for i in prog])
    await host.write(ENG0 + 0x100 * eng + E_ROLE, [role])


async def run_on(host, eng, prog, role=0):
    """Load `prog` and start engine `eng` alone."""
    await load(host, eng, prog, role)
    await host.write(RUN, [1 << eng])


@cocotb.test()
async def test_fz_costs(dut):
    """Each op on engine 0 after an LI of r3: HALT starts at 2 + U + the op's total, with no VIOL
    bit. fz.next and fz.end (rd = 3) set r3 := 0; fz.tok (rd field 3) leaves it. The line in
    their ra field reads 1, so a write of RAW GET's value would show."""
    await reset(dut)
    dut.uio_in.value = 0xFF
    host = Host(dut)
    await host.write(LINE, UNUSED)
    for op, cost in FZ_COST.items():
        await run_on(host, 0, [li(3, 0xBEEF), fz(op, rd=3), HALT])
        await wait_halted(host)
        assert await eng_read(host, E_VIOL, 2) == 0, op.name
        assert await eng_read(host, E_PC, 2) == 2, op.name
        assert await eng_read(host, E_NOW, 3) == 2 + U + cost, op.name
        assert await get_reg(host, 3) == (0xBEEF if op == FzOp.TOK else 0), op.name


async def assert_illegal(host, eng, name):
    """The FZ word at pc 1 halted as ILLEGAL in its start cycle: VIOL bit 10, FIRST_VIOL (pc 1,
    kind 10), NOW 4, its rd (r3) and r1 untouched. Then clear VIOL for the next run."""
    assert await eng_read(host, E_VIOL, 2, eng) == 1 << K_ILLEGAL, name
    assert await eng_read(host, E_FV_PC, 2, eng) == 1, name
    assert await eng_read(host, E_FV_KIND, 1, eng) == K_ILLEGAL, name
    assert await eng_read(host, E_NOW, 3, eng) == 4, name
    assert await get_reg(host, 3, eng) == 0xBEEF, f"{name}: wrote rd"
    assert await get_reg(host, 1, eng) == 0, f"{name}: ran past it"
    await host.write(ENG0 + 0x100 * eng + E_VIOL, [0xFF, 0xFF])


@cocotb.test()
async def test_fz_illegal(dut):
    """FZ on engine 1 (every op) and the reserved FZ subs 3 and 15 on engine 0 halt as ILLEGAL."""
    await reset(dut)
    host = Host(dut)
    cases = [(1, op.name, int(op)) for op in FzOp] + [(0, "sub 3", 3), (0, "sub 15", 15)]
    for eng, name, sub in cases:
        await host.write(RUN, [0])
        await set_reg(host, 3, 0xBEEF, eng)
        await set_reg(host, 1, 0, eng)
        await run_on(host, eng, [NOP, fz(sub, rd=3), li(1, 1), HALT])
        await wait_halted(host, eng)
        await assert_illegal(host, eng, f"engine {eng} FZ {name}")


@cocotb.test()
async def test_src_fz_zero(dut):
    """src = FZ sends 0 on both engines: a frame whose XFER takes src = FZ shows the same pins
    every cycle, the same r2 (an owner's dst on a PP line is what it sent), VIOL and NOW as one
    with src = ZERO. src = r3 (0xFFFF) must differ, or the check could not see the value."""
    lines = [line_byte(0, od=False, owner=0, idle=1)] + UNUSED[1:]   # line 0: pin 0, PP, P0

    def frame(src):
        return [li(3, 0xFFFF), li(2, 0x1234),
                Instr(Op.COND, owner=Owner.P0, line=0, prof=0, operand=cond_operand(CondKind.FALL)),
                Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=0),
                Instr(Op.XFER, owner=Owner.P0, line=0, prof=1, operand=xfer_operand(8, src, Dst.R2)),
                Instr(Op.HOLD, owner=Owner.P0, line=0, prof=1, operand=1), HALT]

    async def record(eng, src):
        await reset(dut)
        host = Host(dut)
        await write_tables(host, profs={1: (18, 20, 22)}, lanes={0: 0})
        await host.write(LINE, lines)
        await load(host, eng, frame(src))
        pins = []

        async def watch():   # from the RUN write to well past the HALT (~ 260 + 240 clk)
            for _ in range(800):
                await RisingEdge(dut.clk)
                pins.append((int(dut.uio_out.value) & 1, int(dut.uio_oe.value) & 1))

        mon = cocotb.start_soon(watch())
        await host.write(RUN, [1 << eng])
        await mon
        await wait_halted(host, eng)
        return {"pins": pins, "r2": await get_reg(host, 2, eng),
                "viol": await eng_read(host, E_VIOL, 2, eng), "now": await eng_read(host, E_NOW, 3, eng)}

    for eng in (0, 1):
        zero, ones, got = await record(eng, Src.ZERO), await record(eng, Src.R3), await record(eng, Src.FZ)
        assert zero["r2"] == 0 and ones["r2"] == 0xFF and ones["pins"] != zero["pins"], f"engine {eng}"
        assert got == zero, f"engine {eng}: src = FZ {got}, src = ZERO {zero}"


def fz_echo():
    """ctl loads r1 and r4, runs fz.next r1 and sends a src = FZ frame on tx; tgt echoes it
    inverted on rx; ctl gets the echo in r3, then runs fz.tok r3 and fz.end r4."""
    P = 20
    d = Description("fz_off", parties=("ctl", "tgt"))
    tx = d.line("tx", owner="ctl", idle=1)
    rx = d.line("rx", owner="tgt", idle=1)
    s = slack(P, 20000)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)

    def frame(line, owner, src, dst):
        d.cond("fall", line, owner=owner)
        d.hold(line, 0, owner=owner, prof=bit)
        d.xfer(8, line, owner=owner, prof=bit, src=src, dst=dst)
        d.hold(line, 1, owner=owner, prof=bit)

    with d.only("ctl"):
        d.li("r1", 0x1234)
        d.li("r4", 0x5678)
        d.fz_next("r1")
    frame(tx, "ctl", "fz", "r2")
    with d.only("tgt"):
        d.alu("xor", "r2", "r2", 0xFF)
    frame(rx, "tgt", "r2", "r3")
    with d.only("ctl"):
        d.fz_tok("r3")
        d.fz_end("r4")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=GL)
async def test_fz_cosim(dut):
    """Co-sim of fz_echo with the RTL as ctl on engine 0 and the model's engine 0 with no unit:
    the issue timeline (the FZ ops' costs), the src = FZ step's value and pins, and r0-r7.
    On the model first: r1 = r4 = 0, the byte sent is 0 (the echo is 0xFF), and the FZ ops cost
    48, 2 and 40."""
    img = fz_echo()
    specs = [EngineSpec(img, Role.P0)] + [EngineSpec(img, r) for r in Role if r != Role.P0]
    rep = replay(specs, 0)
    et = rep.trace.engines[0]
    assert et.regs[1:5] == [0, 0, 0xFF, 0]
    ins = img.instrs()
    costs = {FzOp(ins[pc].sub): et.starts[k + 1][1] - t
             for k, (pc, t) in enumerate(et.starts) if ins[pc].op == Op.FZ}
    assert costs == FZ_COST
    await cosim(dut, rep, Role.P0)
