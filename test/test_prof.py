"""PROF (isa §4.8): a program sets profile 7 from a value it measured. A prototype: the build is make's
PROF (project.v): 1 as the spec reads, 2 with no shared PROF7, 3 with one PROF7 for both engines, 4 with
only nom written.
The reference is `ref` below: the model halts on PROF. PROF = 0 runs the last tests alone: UART
receivers that learn an unknown bit time on the chip as it is today."""

import os
import random

import cocotb
from cocotb.triggers import ClockCycles, Timer

from chip import (COL1, DBG, E_FV_KIND, E_NOW, E_ROLE, E_RXDATA, E_TB, E_TXDATA, E_VIOL, ENG0, GL, HALT, LINE,
                  LOOPBACK, PIN_CTRL, RUN,
                  Bench, Host, eng_read, host_err, line_byte, lines_with, reset, set_reg, wait_halted,
                  words, write_tables)

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import (F_ABORT, F_CHK, F_REG, F_RESYNC, AluOp, BrCond, CondKind, Dst, Instr, Op, Owner, RawOp, Src,
                     cond_operand, li, xfer_operand)

BUILT = int(os.environ.get("PROF") or "0")
SHARED, NOM_ONLY = BUILT == 3, BUILT == 4
off = not BUILT
PROF_SHIFT, DBG_HALT, DBG_EXEC = 0x0457, 0x0008, 0x20
EARLY, TIMEOUT, K_ILLEGAL = 1, 2, 10
INF = 0xFFFF
CLK = 20_000          # ps (chip.reset's clock)
E = 3                 # EDGE_LAT
HOST7 = (0, 347, INF) if NOM_ONLY else (300, 347, 400)
PP0, PP2 = line_byte(0, owner=0), line_byte(2, owner=1)
LINES = lines_with(L0=PP0, L2=PP2)


def ref(ra, s):
    """isa §4.8: (min, nom, max)."""
    v = max(ra, 1)
    if NOM_ONLY:
        return HOST7[0], v, HOST7[2]
    return v - (v >> s), v, min(v + (v >> s), 0xFFFE)


def prof(ra):
    return Instr(Op.PROF, ra=ra, sub=7)


def cond(kind, p, owner=Owner.P0, meas=None, flags=0):
    return Instr(Op.COND, owner=owner, line=0, prof=p, operand=cond_operand(kind, meas), flags=flags)


def hold(level, p, owner=Owner.P0, line=0, flags=0):
    return Instr(Op.HOLD, owner=owner, line=line, prof=p, operand=level, flags=flags)


def alu(op, rd, ra, operand, flags=0):
    return Instr(Op.ALU, rd=rd, ra=ra, sub=int(op), operand=operand, flags=flags)


def br(c, target, ra=0):
    return Instr(Op.BR, ra=ra, sub=int(c), operand=target)


def base(eng):
    return ENG0 + 0x100 * eng


async def boot(dut, prog, shift=4, profs=None, role=1, uio=1):
    await reset(dut)
    dut.uio_in.value = uio
    host = Host(dut)
    await write_tables(host, {7: HOST7, **(profs or {})}, lanes={0: 0}, abort_pc=0)
    await host.write(PROF_SHIFT, [shift])
    await host.write(LINE, LINES)
    await host.write_words(COL1, words(prog))
    for e in (0, 1):
        await host.write(base(e) + E_ROLE, [role])
    return host


async def go(host, engines=1):
    await host.write(RUN, [0])
    await host.write(RUN, [engines])


async def tb(host, eng=0):
    return await eng_read(host, E_TB, 3, eng)


# ---------------------------------------------------------------- the value, seen from outside

EDGES = [(v, s) for v in (0, 1, 2, 15, 16, 17, 100, 347) for s in (0, 3, 4, 15)] + [(5000, 1), (20000, 4), (32768, 0)]


@cocotb.test(skip=off or NOM_ONLY)
@cocotb.parametrize(eng=(0, 1))
async def test_window(dut, eng):
    """A bounded COND right after PROF, on a line that never moves: tb moves by nom and the HALT comes
    where max + QUANT says. So the step that starts 2 cycles after PROF sees all of the new profile."""
    prog = [prof(1), cond(CondKind.FALL, 7), HALT]
    host = await boot(dut, prog)
    for v, s in EDGES:
        lo, nom, hi = ref(v, s)
        await host.write(PROF_SHIFT, [s])
        await set_reg(host, 1, v, eng)
        await go(host, 1 << eng)
        await ClockCycles(dut.clk, hi)
        await wait_halted(host, eng)
        assert await tb(host, eng) == nom, (v, s)
        c = max(hi + 1 + E + 1, 4)                     # TIMEOUT when now - E > max + QUANT; the COND starts at 4
        assert await eng_read(host, E_NOW, 3, eng) == max(c + 1, 6) + (max(c + 1, 6) & 1), (v, s)
        assert await eng_read(host, E_VIOL, 2, eng) == 1 << TIMEOUT
        await host.write(base(eng) + E_VIOL, [0xFF, 0xFF])


@cocotb.test(skip=off or NOM_ONLY)
async def test_min(dut):
    """EARLY one cycle inside min - QUANT and not on it."""
    prog = [prof(1), cond(CondKind.FALL, 7), HALT]
    for v, s, d in [(v, s, d) for v, s in ((100, 4), (100, 2), (347, 5), (33, 4)) for d in (-2, -1)]:
        lo, nom, hi = ref(v, s)
        host = await boot(dut, prog, shift=s)
        bench = Bench(dut)
        await set_reg(host, 1, v)
        bench.at[lo + d + 1] = 0            # on the wire from e + 1, with m = e = min + d
        await go(host)
        await wait_halted(host)
        assert await tb(host) == lo + d
        assert await eng_read(host, E_VIOL, 2) == (1 << EARLY if d == -2 else 0), (v, s, d)


@cocotb.test(skip=off or GL)
async def test_values(dut):
    """Random values and shifts on both engines at once, starting a clk apart: every bit of the profile."""
    rng = random.Random(48)
    host = await boot(dut, [prof(1), HALT])
    top = dut.user_project
    cases = [(0, 0), (1, 0xFFFF), (0xFFFF, 0xFFFE), (0x8000, 0x7FFF), (0xF0F0, 0xF0F1), (0xF0F1, 0xF0F2)]
    cases += [(rng.getrandbits(16) >> rng.randrange(16), rng.getrandbits(16)) for _ in range(250)]
    for i, (v0, v1) in enumerate(cases):
        s = 4 if i < 6 else rng.randrange(16)
        await host.write(PROF_SHIFT, [s])
        await set_reg(host, 1, v0, 0)
        await set_reg(host, 1, v1, 1)
        await go(host, 3)
        await ClockCycles(dut.clk, 20)
        for sig, v in ((top.e0_p7, v1 if SHARED else v0), (top.e1_p7, v1)):   # shared: engine 1 writes last
            got = int(sig.value)
            assert tuple(got >> k & 0xFFFF for k in (0, 16, 32)) == ref(v, s), (v, s, f"{got:012x}")


# ---------------------------------------------------------------- whose it is, and for how long

@cocotb.test(skip=off)
async def test_whose(dut):
    """Engine 0's PROF changes engine 1's profile 7 only when it is shared; then what a RUN keeps."""
    prog = [br(BrCond.ROLE, 4, ra=1),       # P0 (engine 0) goes to 4
            Instr(Op.RAW, sub=int(RawOp.DELAY), operand=40),
            hold(1, 7, Owner.P0), HALT,      # P1 follows
            prof(1), hold(1, 7, Owner.P0), HALT]
    host = await boot(dut, prog)
    await host.write(base(0) + E_ROLE, [0])
    await set_reg(host, 1, 200)
    await go(host, 3)
    for e in (0, 1):
        await wait_halted(host, e)
    assert [await tb(host, 0), await tb(host, 1)] == [200, 200 if SHARED else 347]
    await host.write_words(COL1 + 16, words([Instr(Op.NOP)]))   # the PROF at 4 goes
    await go(host, 3)
    for e in (0, 1):
        await wait_halted(host, e)
    kept = {1: [347, 347], 2: [200, 347], 3: [200, 200], 4: [200, 347]}[BUILT]
    assert [await tb(host, 0), await tb(host, 1)] == kept
    await host.write(RUN, [0])
    await write_tables(host, {7: (90, 100, 110)})
    await go(host, 3)
    for e in (0, 1):
        await wait_halted(host, e)
    assert [await tb(host, 0), await tb(host, 1)] == [100, 100]


@cocotb.test(skip=off)
@cocotb.parametrize(sub=[0, 6, 8, 15])
async def test_other_profiles_illegal(dut, sub):
    host = await boot(dut, [li(1, 200), Instr(Op.PROF, ra=1, sub=sub), HALT])
    await go(host)
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == 1 << K_ILLEGAL and await eng_read(host, E_FV_KIND) == K_ILLEGAL


@cocotb.test(skip=not off)
async def test_off_is_illegal(dut):
    host = await boot(dut, [li(1, 200), prof(1), HALT])
    await go(host)
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == 1 << K_ILLEGAL and await eng_read(host, E_FV_KIND) == K_ILLEGAL


@cocotb.test(skip=off or not DBG & 4)
@cocotb.parametrize(eng=(0, 1))
async def test_exec(dut, eng):
    """DBG_EXEC runs a PROF, at either phase: the resumed program's HOLD has its nom."""
    host = await boot(dut, [Instr(Op.NOP), hold(1, 7), HALT])
    for v in range(150, 158):
        await host.write(DBG_HALT, [1 << eng])
        await go(host, 1 << eng)
        await set_reg(host, 1, v, eng)
        await ClockCycles(dut.clk, v & 1)
        await host.write(base(eng) + DBG_EXEC, words([prof(1)])[0].to_bytes(4, "little"))
        assert not await host_err(host)
        await host.write(DBG_HALT, [0])
        await wait_halted(host, eng)
        assert await tb(host, eng) == v


# ---------------------------------------------------------------- UART at an unknown rate

async def send(dut, data, bit, gap=0.0):
    """8N1 on pin 0, `bit` cycles a bit (not a whole number, and at any phase to the clock)."""
    t = 0.0
    start = cocotb.utils.get_sim_time("ps")
    async def to(cycles):
        at = start + int(cycles * CLK)
        await Timer(max(at - cocotb.utils.get_sim_time("ps"), 1), unit="ps")
    for b in data:
        for level in [0] + [b >> k & 1 for k in range(8)] + [1]:
            dut.uio_in.value = level
            t += bit
            await to(t)
        t += gap * bit
        await to(t)


async def frames(host, eng=0, n=8):
    b = await host.read(base(eng) + E_RXDATA, 2 * n, pair=True)
    return [b[2 * i] | b[2 * i + 1] << 8 for i in range(n)]


# r0 := the bit time, from a first byte 0x55: its five falling edges are 8 bits apart
MEASURE = [cond(CondKind.FALL, 0), cond(CondKind.FALL, 0, meas=0)] + \
          [i for _ in range(3) for i in (cond(CondKind.FALL, 0, meas=1), alu(AluOp.ADD, 0, 0, 1, F_REG))] + \
          [alu(AluOp.ADD, 0, 0, 4), alu(AluOp.SHR, 0, 0, 3)]


def timed_rx(at):
    """8N1 on the timed steps with profile 7, as the compiler's UART receiver, from pc `at`."""
    return [cond(CondKind.FALL, 0), hold(0, 7, flags=F_ABORT),
            Instr(Op.XFER, owner=Owner.P0, line=0, prof=7, operand=xfer_operand(8, Src.ZERO, Dst.FIFO),
                  flags=F_CHK | F_RESYNC),
            hold(1, 7, flags=F_ABORT), br(BrCond.ALWAYS, at)]


HW_RX = MEASURE + [prof(0)] + timed_rx(len(MEASURE) + 1)
RATES = [16.3, 19.2, 20.4, 26.67, 43.4, 86.8, 160, 347.2, 534.4, 1280, 4166.7]    # cycles a bit
BYTES = 7


async def receive(dut, prog, bit, profs=None, seed=0):
    rng = random.Random(f"{bit}{seed}")
    data = [rng.randrange(256) for _ in range(BYTES)]
    host = await boot(dut, prog, profs=profs)
    await go(host)
    await Timer(rng.randrange(CLK), unit="ps")
    await send(dut, [0x55] + data, bit)
    await ClockCycles(dut.clk, 8)
    return data, await frames(host, n=BYTES + 1), await eng_read(host, E_VIOL, 2)


@cocotb.test(skip=off)
@cocotb.parametrize(bit=RATES)
async def test_autobaud(dut, bit):
    """A receiver that measures the first byte's bit time, sets profile 7 and receives what follows, back
    to back: no error and no violation, and the measured time is right to a cycle."""
    for seed in range(3 if bit < 1000 else 1):
        data, got, viol = await receive(dut, HW_RX, bit, seed=seed)
        assert got[:BYTES] == data and got[BYTES] == 0, (bit, got, data)
        assert viol == 0, f"{viol:#x}"


@cocotb.test(skip=off)
@cocotb.parametrize(bit=[b for b in RATES if b < 300 or 500 < b < 600])
async def test_autobaud_needs_prof(dut, bit):
    """The control: the same program without the PROF, so on the host's 347 cycles a bit, gets it wrong."""
    data, got, viol = await receive(dut, MEASURE + [Instr(Op.NOP)] + timed_rx(len(MEASURE) + 1), bit)
    assert got[:BYTES] != data


# ---------------------------------------------------------------- the same without PROF, on today's chip

LOOP = 18          # the software receiver's cycles a bit besides its wait loop


def soft_send(d, line, tx_bit):
    d.li("r5", 8)
    d.raw_delay(tx_bit - 8)
    d.label("send")
    d.alu("and", "r6", "r4", 1)
    d.br("one", "nz", "r6")
    d.raw_set(line, 0)
    d.br("sent")
    d.label("one")
    d.raw_set(line, 1)
    d.nop()
    d.label("sent")
    d.alu("shr", "r4", "r4", 1)
    d.raw_delay(tx_bit - 14)
    d.alu("sub", "r5", "r5", 1)
    d.br("send", "nz", "r5")
    d.nop()
    d.nop()
    d.raw_set(line, 1)
    d.raw_delay(tx_bit)


def soft_desc(tx_bit=100, send=False):
    """The receiver in software: measure the first byte, then time each bit with a counted loop (4 cycles
    a turn, the remainder carried into the next bit, so the error stays under 4 cycles however long the
    byte is) and sample with RAW GET. The compiler takes it with its timing rules off (a wait that a
    register counts has no bound), as they would be for a PROF profile (isa §4.8, `dynamic`).
    send: the tx role sends its FIFO too. The compiler refuses that (R2-edge: a monitor could take a data
    edge for the next start), so such an image needs check_levels off as well; PROF's wouldn't."""
    d = Description("softuart", parties=("tx", "rx"))
    line = d.line("line", owner="tx", idle=1)
    bit = d.profile("BIT", nom=tx_bit, min=0, max=INF)
    d.li("r0", 0)
    d.cond("fall", line, owner="tx")
    for k in range(8):                           # 0x55: an edge a bit
        d.cond("fall" if k & 1 else "rise", line, owner="tx", prof=bit, meas="r1")
        d.alu("add", "r0", "r0", "r1")
    d.cond("rise", line, owner="tx", prof=bit)
    with d.only("rx", "mon"):
        d.alu("add", "r0", "r0", 4)
        d.alu("shr", "r0", "r0", 3)              # T
        d.alu("shr", "r7", "r0", 1)
        d.alu("add", "r7", "r7", "r0")
        d.alu("sub", "r7", "r7", FIRST)          # the first wait: 1.5 T less what comes before its sample
        d.alu("sub", "r1", "r0", LOOP)           # the others: T less the loop's own cycles
    d.label("frame")
    if send:
        with d.only("tx"):
            d.pop("r4")
    d.cond("fall", line, owner="tx", prof=bit)   # after a whole stop bit; the receiver waits for ever
    with d.only("tx"):
        if send:
            soft_send(d, line, tx_bit)
        else:
            d.raw_delay(4000)
            d.raw_set(line, 1)
    with d.only("rx", "mon"):
        d.alu("add", "r2", "r7", 0)
        d.li("r4", 0)
        d.li("r5", 8)
        d.label("bit")
        d.alu("shr", "r3", "r2", 2)
        d.alu("and", "r2", "r2", 3)
        d.label("wait")
        d.alu("sub", "r3", "r3", 1)
        d.br("wait", "nz", "r3")
        d.raw_get("r6", line)
        d.alu("shl", "r6", "r6", 7)
        d.alu("shr", "r4", "r4", 1)
        d.alu("or", "r4", "r4", "r6")
        d.alu("add", "r2", "r2", "r1")
        d.alu("sub", "r5", "r5", 1)
        d.br("bit", "nz", "r5")
        d.alu("shr", "r3", "r2", 2)
        d.nop()
        d.label("stop")
        d.alu("sub", "r3", "r3", 1)
        d.br("stop", "nz", "r3")
        d.raw_get("r6", line)
        d.alu("shl", "r6", "r6", 8)              # the stop bit goes out as bit 8
        d.alu("or", "r4", "r4", "r6")
        d.push("r4")
    d.br("frame")
    return d


FIRST = 14         # its cycles from the start edge to its first sample, besides the wait loop


def table(img):
    return {i: (p.min, p.nom, p.max) for i, p in enumerate(img.profiles) if i}


@cocotb.test()
@cocotb.parametrize(bit=[b for b in RATES if b > 26])
async def test_software_autobaud(dut, bit):
    """No PROF anywhere: a role-block receiver does the same job and passes the stop bit on."""
    img = compile_desc(soft_desc(), check_timing=False)
    for seed in range(3 if bit < 1000 else 1):
        data, got, viol = await receive(dut, list(img.words), bit, profs=table(img), seed=seed)
        assert got[:BYTES] == [0x100 | b for b in data], (bit, got, data)
        assert viol == 0, f"{viol:#x}"


@cocotb.test()
async def test_host_autobaud(dut):
    """No PROF either, for a sender that waits: the engine measures and halts, and the host writes PROF7
    and runs the ordinary receiver."""
    for bit in (43.4, 86.8, 1280):
        host = await boot(dut, MEASURE + [Instr(Op.PUSH, ra=0), HALT])
        await go(host)
        await send(dut, [0x55], bit)
        await wait_halted(host)
        t = (await frames(host, n=1))[0]
        assert abs(t - bit) <= 1
        await host.write(RUN, [0])
        await write_tables(host, {7: ref(t, 4)})
        await host.write_words(COL1, words(timed_rx(0)))
        await host.write(RUN, [1])
        data = [0x00, 0xFF, 0xA5, 0x31]
        await send(dut, data, bit)
        await ClockCycles(dut.clk, 8)
        assert (await frames(host, n=5)) == data + [0] and await eng_read(host, E_VIOL, 2) == 0


@cocotb.test()
async def test_software_autobaud_both_roles(dut):
    """The same image in both roles, on the chip's own two engines over LOOPBACK: engine 1 sends 0x55 and
    then its FIFO at a rate engine 0 isn't told."""
    for bit in (40, 100, 348):
        img = compile_desc(soft_desc(bit, send=True), check_timing=False, check_levels=False)
        host = await boot(dut, list(img.words), profs=table(img), uio=0)
        await host.write(PIN_CTRL, [LOOPBACK])
        await host.write(base(1) + E_ROLE, [0])
        data = [0x00, 0xFF, 0xA5, 0x31]
        await host.write(base(1) + E_TXDATA, [x for b in data for x in (b, 0)], pair=True)
        await go(host, 3)
        await ClockCycles(dut.clk, 60 * bit)
        got = await frames(host, n=5)
        assert got == [0x100 | b for b in data] + [0], (bit, [hex(g) for g in got])
        assert [await eng_read(host, E_VIOL, 2, e) for e in (0, 1)] == [0, 0]


# a receiver per host-written profile, the shortest bit first
LADDER = [16.3, 20, 26.67, 43.4, 86.8, 160, 347.2]


def ladder():
    """Measure, then branch to the receiver whose profile's bit time is nearest: 7 rates known beforehand.
    Raw words: the compiler takes neither a branch on a measured value outside a role block nor a timed
    step in one (isa §5 R2-branch, R3-timed-in-role)."""
    n = len(LADDER)
    at = len(MEASURE) + 2 * (n - 1)
    prog = list(MEASURE)
    for k in range(n - 1):
        prog += [alu(AluOp.LT, 1, 0, int((LADDER[k] + LADDER[k + 1]) / 2) + 1), br(BrCond.NZ, at + 5 * k, ra=1)]
    # the last receiver first, so that falling through reaches it
    order = [n - 1] + list(range(n - 1))
    start = {k: at + 5 * i for i, k in enumerate(order)}
    for k in range(n - 1):
        prog[len(MEASURE) + 2 * k + 1] = br(BrCond.NZ, start[k], ra=1)
    for k in order:
        prog += [Instr(i.op, owner=i.owner, line=i.line, prof=k + 1 if i.prof else 0, operand=i.operand, flags=i.flags)
                 if i.op != Op.BR else i for i in timed_rx(start[k])]
    return prog


@cocotb.test()
@cocotb.parametrize(bit=LADDER)
async def test_ladder_autobaud(dut, bit):
    """No PROF: seven standard rates told apart by the first byte, up to the timed steps' own limit."""
    profs = {k + 1: ref(round(b), 4) for k, b in enumerate(LADDER)}
    for seed in range(3 if bit < 1000 else 1):
        data, got, viol = await receive(dut, ladder(), bit, profs=profs, seed=seed)
        assert got[:BYTES] == data and viol == 0, (bit, got, data, f"{viol:#x}")
