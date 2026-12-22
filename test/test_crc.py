"""The CRC unit (isa §4.4) on both engines, against a bit-at-a-time reference written here in the CRC
catalogue's form (an unreflected register, MSB out first), not the model. `make CUT=crc` builds the
chip without the unit: only test_cut_is_illegal runs there."""

import os
import random
from dataclasses import dataclass

import cocotb
from cocotb.triggers import ClockCycles

from chip import (COL1, E_FV_KIND, E_FV_PC, E_NOW, E_PC, E_ROLE, E_RXDATA, E_VIOL, ENG0, ERR_CLR, GL, HALT, LINE, RUN,
                  SOFT_RESET, Host, eng_read, get_reg, host_err, line_byte, lines_with, reset, set_reg, wait_halted,
                  words, write_tables)

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import F_REG, AluOp, BrCond, CrcOp, Instr, Op, Owner, RawOp, U, li, li_imm, xfer_operand

CUT = "crc" in os.environ.get("CUT", "")
CRC_CFG = 0x044C       # width, flags (bit 0 lsb_first), poly, init, xorout (architecture §4)
DBG_HALT = 0x0008
K_ILLEGAL = 10         # isa §7
BOTH = (0, 1)


# ---------------------------------------------------------------- the reference

@dataclass(frozen=True)
class Cfg:
    width: int
    poly: int
    init: int
    xorout: int
    lsb_first: bool

    def bytes(self):
        return bytes([self.width, self.lsb_first]) + b"".join(
            v.to_bytes(2, "little") for v in (self.poly, self.init, self.xorout))


def reflect(v, w):
    return int(f"{v:0{w}b}"[::-1], 2)


class Ref:
    """One engine: r0-r7 and the CRC state, `held` as isa §4.4 has it (reflected when lsb_first)."""

    def __init__(self):
        self.r = [0] * 8
        self.held = 0

    def run(self, prog, cfg):
        """Execute a program of LI, CRC, PUSH and ALU ADD, XOR (of registers), SHL and SHR (by an
        immediate) with no branches. Returns the pushed words."""
        r, w, out = self.r, cfg.width, []
        self.held &= (1 << w) - 1
        for i in prog:
            k = i.operand
            if i.op == Op.LI:
                r[i.rd] = li_imm(i)
            elif i.op == Op.PUSH:
                out.append(r[i.ra])
            elif i.op == Op.ALU:
                r[i.rd] = {AluOp.ADD: r[i.ra] + k, AluOp.XOR: r[i.ra] ^ r[k & 7],
                           AluOp.SHL: r[i.ra] << k, AluOp.SHR: r[i.ra] >> k}[i.sub] & 0xFFFF
            elif i.sub == CrcOp.RESET:
                self.held = reflect(cfg.init, w) if cfg.lsb_first else cfg.init
            elif i.sub == CrcOp.FEED:
                self.feed(cfg, r[i.ra], (k & 15) + 1)
            else:
                r[i.rd] = self.held ^ cfg.xorout
        return out

    def feed(self, cfg, v, n):
        w = cfg.width
        bits = [v >> i & 1 for i in range(n)]
        if not cfg.lsb_first:
            bits.reverse()
        reg = reflect(self.held, w) if cfg.lsb_first else self.held
        for b in bits:
            top = reg >> (w - 1)
            reg = (reg << 1) % (1 << w) ^ (cfg.poly if top ^ b else 0)
        self.held = reflect(reg, w) if cfg.lsb_first else reg


# ---------------------------------------------------------------- helpers

RESET = Instr(Op.CRC, sub=int(CrcOp.RESET))


def feed(ra, n):
    return Instr(Op.CRC, ra=ra, sub=int(CrcOp.FEED), operand=n - 1)


def get(rd):
    return Instr(Op.CRC, rd=rd, sub=int(CrcOp.GET))


def push(ra):
    return Instr(Op.PUSH, ra=ra)


def alu(op, rd, ra, operand, flags=0):
    return Instr(Op.ALU, rd=rd, ra=ra, sub=int(op), operand=operand, flags=flags)


def base(eng):
    return ENG0 + 0x100 * eng


def rand_cfg(rng, w, lsb_first):
    return Cfg(w, rng.getrandbits(w), rng.getrandbits(w), rng.getrandbits(w), lsb_first)


async def load(host, prog, cfg=None):
    """Stop both engines, then load the program and the CRC configuration, if given."""
    await host.write(RUN, [0])
    if cfg is not None:
        await host.write(CRC_CFG, cfg.bytes())
    await host.write_words(COL1, words(prog))


async def go(host):
    await host.write(RUN, [3])
    for e in BOTH:
        await wait_halted(host, e)


async def pushed(host, eng, n):
    b = await host.read(base(eng) + E_RXDATA, 2 * n, pair=True)
    return [b[2 * i] | b[2 * i + 1] << 8 for i in range(n)]


# ---------------------------------------------------------------- results

CATALOGUE = {   # name: (configuration, check value of "123456789"); the first three are isa §4.4's
    "CCITT-FALSE": (Cfg(16, 0x1021, 0xFFFF, 0, False), 0x29B1),
    "MODBUS": (Cfg(16, 0x8005, 0xFFFF, 0, True), 0x4B37),
    "CRC-5/USB": (Cfg(5, 0x05, 0x1F, 0x1F, True), 0x19),
    "CRC-16/USB": (Cfg(16, 0x8005, 0xFFFF, 0xFFFF, True), 0xB4C8),
    "CRC-8/SMBUS": (Cfg(8, 0x07, 0, 0, False), 0xF4),
    "CRC-8/MAXIM": (Cfg(8, 0x31, 0, 0, True), 0xA1),
    "CRC-15/CAN": (Cfg(15, 0x4599, 0, 0, False), 0x059E),
}


@cocotb.test(skip=CUT)
@cocotb.parametrize(name=list(CATALOGUE))
async def test_check_value(dut, name):
    """The catalogue's check value on both engines, from an image compiled and loaded as a host does
    it, so the packing of the CRC table counts too."""
    cfg, want = CATALOGUE[name]
    d = Description("crc", parties=("a", "b"))
    d.crc(cfg.width, cfg.poly, cfg.init, cfg.xorout, cfg.lsb_first)
    d.crc_reset()
    for c in b"123456789":
        d.li("r1", c)
        d.crc_feed("r1", 8)
    d.crc_get("r2")
    d.halt()
    await reset(dut)
    host = Host(dut)
    for addr, data in compile_desc(d).host_writes():
        await host.write(addr, data)
    await go(host)
    got = [await get_reg(host, 2, e) for e in BOTH]
    assert got == [want, want], [f"{g:#x}" for g in got]


@cocotb.test(skip=CUT)
@cocotb.parametrize(lsb_first=[False, True])
async def test_every_width_and_length(dut, lsb_first):
    """Widths 1-16 with random poly, init and xorout, and every FEED length, on both engines at once
    with different data. The FEEDs go two at a time with a GET right after each pair, eight pairs to
    fill the RX FIFO; an xorshift of r1 makes the next pair's data."""
    rng = random.Random(f"crc sweep {lsb_first}")
    ns = rng.sample(range(1, 17), 16)
    prog = [RESET]
    for n, m in zip(ns[::2], ns[1::2]):
        prog += [feed(1, n), feed(1, m), get(2), push(2)]
        for op, k in ((AluOp.SHL, 7), (AluOp.SHR, 9), (AluOp.SHL, 8)):
            prog += [alu(op, 3, 1, k), alu(AluOp.XOR, 1, 1, 3, F_REG)]
    await reset(dut)
    host = Host(dut)
    await load(host, prog + [HALT])
    bad = []
    for w in (1, 5, 8, 15, 16) if GL else range(1, 17):
        cfg = rand_cfg(rng, w, lsb_first)
        await host.write(RUN, [0])
        await host.write(CRC_CFG, cfg.bytes())
        refs = [Ref(), Ref()]
        for e in BOTH:
            refs[e].r[1] = rng.randrange(1, 1 << 16)
            await set_reg(host, 1, refs[e].r[1], e)
        await go(host)
        for e in BOTH:
            want, got = refs[e].run(prog, cfg), await pushed(host, e, 8)
            if got != want:
                bad.append((e, cfg, got, want))
    assert not bad, f"{len(bad)} wrong, the first: {bad[0]}"


# ---------------------------------------------------------------- op sequences

@cocotb.test(skip=CUT)
async def test_random_ops(dut):
    """Random ops back to back, on random registers and with random bits in the fields each op ignores,
    on both engines at once with their own data. The state carries over from run to run, also under a
    new configuration, unless a SOFT_RESET clears that engine's. After each run r0-r7 are compared,
    and NOW: every op costs U."""
    rng = random.Random("crc ops")
    await reset(dut)
    host = Host(dut)
    refs = [Ref(), Ref()]
    for k in range(4 if GL else 40):
        cfg = rand_cfg(rng, rng.choice((rng.randint(1, 16), 16, 8, 3)), bool(rng.getrandbits(1)))
        # r0 is each engine's own; mixed into r1-r7
        prog = [li(i, rng.getrandbits(16)) for i in range(1, 8)]
        prog += [alu(AluOp.XOR, i, i, 0, F_REG) for i in range(1, 8)]
        prog += [Instr(Op.CRC, rd=rng.randrange(8), ra=rng.randrange(8), sub=int(sub), operand=rng.getrandbits(12),
                       flags=rng.getrandbits(5))
                 for sub in rng.choices((CrcOp.RESET, CrcOp.FEED, CrcOp.GET), (1, 6, 4), k=24)]
        prog += [get(rng.randrange(8))] + [push(i) for i in range(8)]
        await load(host, prog + [HALT], cfg)
        if rng.random() < 0.2:
            e = rng.randrange(2)
            await host.write(SOFT_RESET, [1 << e])
            refs[e] = Ref()
        for e in BOTH:
            refs[e].r[0] = rng.getrandbits(16)
            await set_reg(host, 0, refs[e].r[0], e)
        await go(host)
        for e in BOTH:
            want, got = refs[e].run(prog, cfg), await pushed(host, e, 8)
            assert got == want, f"run {k}, engine {e}, {cfg}: r0-r7 {got}, want {want}"
            assert await eng_read(host, E_NOW, 3, e) == 2 + U * len(prog), f"run {k}, engine {e}: NOW"
            assert await eng_read(host, E_VIOL, 2, e) == 0, f"run {k}, engine {e}: VIOL"


@cocotb.test(skip=CUT)
@cocotb.parametrize(lsb_first=[False, True])
async def test_state_under_a_new_configuration(dut, lsb_first):
    """isa §4.4: the state is `width` bits, held reflected when lsb_first, and survives RUN. A GET first
    thing in a run reads what the last run held: in the bit order it was held in, and only its low
    `width` bits, the rest dropped for the runs after too."""
    held = 0x0BD1 if lsb_first else 0x8BD0
    steps = [(Cfg(16, 0x1021, 0x8BD0, 0, lsb_first), [RESET], held),
             (Cfg(16, 0x8005, 0, 0, not lsb_first), [], held),
             (Cfg(9, 0x31, 0, 0x155, lsb_first), [], held & 0x1FF ^ 0x155),
             (Cfg(16, 0x1021, 0, 0, lsb_first), [], held & 0x1FF)]
    await reset(dut)
    host = Host(dut)
    for cfg, ops, want in steps:
        await load(host, ops + [get(2), HALT], cfg)
        await go(host)
        got = [await get_reg(host, 2, e) for e in BOTH]
        assert got == [want, want], f"{cfg}: {[f'{g:#x}' for g in got]}, want {want:#x}"


# ---------------------------------------------------------------- RUN, SOFT_RESET and reset

LOOP = [RESET, alu(AluOp.ADD, 1, 1, 1), feed(1, 16), feed(1, 5), Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=1)]
READ = [get(2), HALT]


@cocotb.test(skip=CUT)
async def test_run_stop_ends_the_feed(dut):
    """A RUN stop keeps what the instructions that ran did (architecture §4, RUN). PC names the last one
    that started, so the state must hold every FEED up to it, all 16 bits of the last included. The
    stops land on each instruction of the loop. The host can't write the configuration meanwhile."""
    cfg = Cfg(16, 0x1021, 0xFFFF, 0x0F0F, False)
    await reset(dut)
    host = Host(dut)
    last = set()
    for delay in range(0, 8, 2):       # the loop takes 8 clk, an instruction 2
        await load(host, LOOP, cfg)
        for e in BOTH:
            await set_reg(host, 1, 0, e)
        await host.write(RUN, [3])
        await host.write(CRC_CFG, Cfg(7, 0x55, 0x2A, 0x11, True).bytes())
        await ClockCycles(dut.clk, delay)
        await host.write(RUN, [0])
        assert await host_err(host), "a write while running wasn't refused"
        await host.write(ERR_CLR, [1])
        stops = [(await eng_read(host, E_PC, 2, e), await get_reg(host, 1, e)) for e in BOTH]
        await load(host, READ)
        await go(host)
        for e, (pc, turns) in enumerate(stops):
            ref = Ref()
            ref.run([RESET] + LOOP[1:4] * (turns - 1) + LOOP[1:pc + 1][:3], cfg)
            assert ref.r[1] == turns > 10, f"engine {e}: r1 = {turns} at pc {pc}"
            got = await get_reg(host, 2, e)
            assert got == ref.held ^ cfg.xorout, f"engine {e}, stopped at pc {pc} in turn {turns}: {got:#x}"
            last.add((e, pc))
    assert last == {(e, pc) for e in BOTH for pc in (1, 2, 3, 4)}, f"the stops missed an instruction: {last}"


@cocotb.test(skip=CUT)
async def test_resets_clear_the_state(dut):
    """Reset and SOFT_RESET clear the state, so GET reads 0 ^ xorout. SOFT_RESET clears only its own
    engine's, and also a FEED that is under way."""
    cfg = Cfg(16, 0x1021, 0xFFFF, 0xA5C3, False)
    feeds = [RESET, li(1, 0x1234), feed(1, 16)]
    ref = Ref()
    ref.run(feeds, cfg)
    kept, clear = ref.held ^ cfg.xorout, cfg.xorout
    await reset(dut)
    host = Host(dut)

    async def expect(want, when):
        await load(host, READ, cfg)
        await go(host)
        got = [await get_reg(host, 2, e) for e in BOTH]
        assert got == want, f"{when}: {[f'{g:#x}' for g in got]}, want {[f'{x:#x}' for x in want]}"

    await expect([clear, clear], "after reset")
    for e, want in enumerate(([clear, kept], [kept, clear])):
        await load(host, feeds + [HALT])
        await go(host)
        await host.write(SOFT_RESET, [1 << e])
        await expect(want, f"SOFT_RESET of engine {e}")
    for delay in range(8):             # each clk of the loop
        await load(host, LOOP)
        await host.write(RUN, [3])
        await ClockCycles(dut.clk, delay)
        await host.write(SOFT_RESET, [3])
        await expect([clear, clear], f"SOFT_RESET in the loop, delay {delay}")
    await load(host, feeds + [HALT])
    await go(host)
    await reset(dut)
    host = Host(dut)
    await expect([clear, clear], "after a second reset")


@cocotb.test(skip=CUT)
async def test_width_written_twice_while_stopped(dut):
    """Only the start of a run cuts the state: width 5, then 16 again with no run between, keeps all 16 bits."""
    cfg = Cfg(16, 0x1021, 0x8BD0, 0, False)
    await reset(dut)
    host = Host(dut)
    await load(host, [RESET, HALT], cfg)
    await go(host)
    await host.write(RUN, [0])
    for w in (5, 16):
        await host.write(CRC_CFG, [w])
    await load(host, READ)
    await go(host)
    assert [await get_reg(host, 2, e) for e in BOTH] == [cfg.init] * 2


# ---------------------------------------------------------------- next to other steps, and under DBG_HALT

@cocotb.test(skip=CUT)
@cocotb.parametrize(n=[1, 2, 3, 4])
async def test_feed_right_after_a_step_writes_ra(dut, n):
    """XFER of n bits into r1, then FEED r1 in the next slot: the FEED takes the bits just received. A
    nominal bit of 9 clk puts the XFER's end on either of the engine's cycles as n changes."""
    cfg = Cfg(16, 0x1021, 0xFFFF, 0, False)
    v = 0xFFFF >> (16 - n)
    xfer = Instr(Op.XFER, owner=int(Owner.P0), line=0, prof=1, operand=xfer_operand(n, 8 + 4, 8 + 1))
    await reset(dut)
    host = Host(dut)
    await host.write(LINE, lines_with(L0=line_byte(0, owner=0)))
    await write_tables(host, profs={1: (0, 9, 0xFFFF)}, lanes={0: 0})
    await load(host, [li(1, 0), li(4, v), RESET, xfer, feed(1, 8), get(2), HALT], cfg)
    await host.write(ENG0 + E_ROLE, [0])
    await host.write(RUN, [1])
    await wait_halted(host, 0)
    ref = Ref()
    ref.run([RESET, li(1, v), feed(1, 8)], cfg)
    assert [await get_reg(host, r) for r in (1, 2)] == [v, ref.held]


@cocotb.test(skip=CUT)
async def test_dbg_halt_before_a_feed(dut):
    """DBG_HALT at a FEED's boundary: the FEED runs once, after the resume."""
    cfg = Cfg(16, 0x1021, 0xFFFF, 0, False)
    fed = [RESET, li(3, 0xA5C3), feed(3, 16)]
    await reset(dut)
    host = Host(dut)
    await load(host, fed[:2] + [Instr(Op.RAW, sub=int(RawOp.DELAY), operand=2000), fed[2], get(2), HALT], cfg)
    await host.write(RUN, [3])
    await host.write(DBG_HALT, [3])
    for e in BOTH:
        await wait_halted(host, e)
        assert await eng_read(host, E_PC, 2, e) == 2      # the DELAY: the FEED hasn't started
    await host.write(DBG_HALT, [0])
    await ClockCycles(dut.clk, 20)
    ref = Ref()
    ref.run(fed, cfg)
    assert [await get_reg(host, 2, e) for e in BOTH] == [ref.held] * 2


@cocotb.test(skip=CUT)
@cocotb.parametrize(lsb_first=[False, True])
async def test_width_changed_under_dbg_halt(dut, lsb_first):
    """A resume uses the tables written while both engines were halted (architecture §4): the state is cut
    to the new width, as at the start of a run."""
    wide, cfg = Cfg(16, 0x8005, 0xFFFF, 0, lsb_first), Cfg(5, 0x05, 0, 0, lsb_first)
    spin, tail = Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=1), [li(3, 1), feed(3, 1)]
    await reset(dut)
    host = Host(dut)
    await load(host, [RESET, spin, get(1), *tail, get(2), HALT], wide)
    await host.write(RUN, [3])
    await host.write(DBG_HALT, [3])
    for e in BOTH:
        await wait_halted(host, e)
    await host.write(CRC_CFG, cfg.bytes())
    await host.write_words(COL1 + 4, words([Instr(Op.NOP)]))       # over the spin
    assert not await host_err(host)
    await host.write(DBG_HALT, [0])
    await ClockCycles(dut.clk, 60)
    ref = Ref()
    ref.held = 0x1F
    ref.run(tail, cfg)
    assert [[await get_reg(host, r, e) for r in (1, 2)] for e in BOTH] == [[0x1F, ref.held]] * 2


# ---------------------------------------------------------------- ILLEGAL

async def check_illegal(host, subs):
    """Each CRC sub in `subs`, with random other bits, at pc 1 on both engines: the engine halts there as
    ILLEGAL in the start cycle (isa §3), having written no register."""
    rng = random.Random("crc illegal")
    for sub in subs:
        w = int(Op.CRC) << 27 | rng.getrandbits(27) & ~(15 << 17) | sub << 17
        await load(host, [li(3, 0xBEEF), w, li(3, 1), HALT])
        for e in BOTH:
            await host.write(base(e) + E_VIOL, [0xFF, 0xFF])
        await go(host)
        for e in BOTH:
            got = (await eng_read(host, E_VIOL, 2, e), await eng_read(host, E_FV_PC, 2, e),
                   await eng_read(host, E_FV_KIND, 1, e), await eng_read(host, E_PC, 2, e),
                   await eng_read(host, E_NOW, 3, e), await get_reg(host, 3, e))
            assert got == (1 << K_ILLEGAL, 1, K_ILLEGAL, 1, 2 + U, 0xBEEF), f"CRC sub {sub}, engine {e}: {got}"


@cocotb.test(skip=CUT)
async def test_reserved_subs_illegal(dut):
    """CRC subs 3-15 are ILLEGAL and leave the state alone."""
    cfg = Cfg(16, 0x1021, 0x5AA5, 0, False)
    await reset(dut)
    host = Host(dut)
    await load(host, [RESET, HALT], cfg)
    await go(host)
    await check_illegal(host, (3, 9, 15) if GL else range(3, 16))
    await load(host, READ)
    await go(host)
    assert [await get_reg(host, 2, e) for e in BOTH] == [cfg.init] * 2


@cocotb.test(skip=not CUT)
async def test_cut_is_illegal(dut):
    """Without the unit every CRC op is ILLEGAL (isa §4.4)."""
    await reset(dut)
    host = Host(dut)
    await host.write(CRC_CFG, CATALOGUE["MODBUS"][0].bytes())
    await check_illegal(host, range(16))
