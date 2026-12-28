"""Blind acceptance of the CRC unit (isa §4.4), written from the spec before the hardware was read.

Expected values come from accept_ref.py: the public CRC catalogue, the USB-IF's token examples and a
bit-at-a-time division. The chip is driven through its pins and the host port only, so every test
also runs at gate level.

The tests expect a CRC unit. Without one they fail, unless the build says it left it out
(`make CUT=crc`), and then test_crc_declared checks that every CRC op halts as ILLEGAL."""

import os

import cocotb
from cocotb.triggers import ClockCycles

from emu.isa import CrcOp, Instr, Op, li

from accept_ref import (CATALOGUE, CHUNKS, HALT, ILLEGAL, LIFE, LIFE_FED, MON, ODD, P0, P1, PARITY, STOP, lifetime_program,
                        message_program, stop_program, stop_state, tokens_program, tokens_want)
from chip import (ACT, COL1, E_FV_KIND, E_FV_PC, E_NOW, E_ROLE, E_VIOL, ENG0, RUN, SOFT_RESET, Host, eng_read, reset,
                  words, rx_read)
from test_fifo import counts

NO_CRC = "crc" in os.environ.get("CUT", "").split(",")
CRC_TABLE, DBG_HALT = 0x044C, 0x08


async def boot(dut, prog, roles=(P0, P0), cfg=CATALOGUE[0]):
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL1, words(prog))
    await host.write(CRC_TABLE, cfg.table())
    await set_roles(host, *roles)
    return host


async def set_roles(host, *roles):
    for e, r in enumerate(roles):
        await host.write(ENG0 + 0x100 * e + E_ROLE, [r])


async def run(dut, host, mask, cycles):
    """Run the engines in `mask` for a program of `cycles` clk, which must be over by then."""
    await host.write(RUN, [0])
    await host.write(RUN, [mask])
    await ClockCycles(dut.clk, cycles + 20)
    assert not int(dut.uo_out.value) & ACT, f"still running after {cycles} clk"


@cocotb.test()
async def test_crc_declared(dut):
    """The build and the chip agree. A CRC unit: RESET, FEED and GET run at U each and log nothing,
    and every reserved sub tried halts as ILLEGAL. None (CUT=crc): the three halt as ILLEGAL too, at
    their start (now = 4), and GET writes no register."""
    illegal = [int(s) for s in CrcOp] if NO_CRC else []
    host = await boot(dut, [li(5, 0x5A5A), HALT, Instr(Op.PUSH, ra=5), HALT])
    for sub in [int(s) for s in CrcOp] + [3, 4, 9, 14, 15]:   # 4, 9 and 14: RESET, FEED and GET with a high bit set
        await host.write_words(COL1 + 4, words([Instr(Op.CRC, sub=sub, rd=5, ra=5, operand=7)]))
        await run(dut, host, 1, 8)
        now, viol = await eng_read(host, E_NOW, 3), await eng_read(host, E_VIOL, 2)
        if sub in illegal or sub > 2:
            assert (now, viol) == (4, 1 << ILLEGAL), f"CRC sub {sub}: NOW {now}, VIOL {viol:#x}, want ILLEGAL"
            assert await eng_read(host, E_FV_KIND) == ILLEGAL and await eng_read(host, E_FV_PC, 2) == 1
            assert await counts(host) == (0, 0)
            await host.write(ENG0 + E_VIOL, [0xFF, 0xFF])
        else:
            assert (now, viol) == (8, 0), f"CRC sub {sub}: NOW {now}, VIOL {viol:#x}, want a clean halt at 8"
            assert len(await rx_read(host, 1)) == 1
    if NO_CRC:
        await host.write_words(COL1 + 4, words([Instr(Op.NOP)]))
        await run(dut, host, 1, 8)
        assert await rx_read(host, 1) == [0x5A5A], "an ILLEGAL GET wrote its register"


@cocotb.test(skip=NO_CRC)
@cocotb.parametrize(refl=[False, True])
async def test_crc_catalogue(dut, refl):
    """"123456789" under every width 1-16 and every kind of init and xorout, in two splits that feed
    each length 1-16 once or more, with junk above the fed bits. Each FEED follows its LI, and each
    GET its FEED, with no gap. The engines take turns; U each is checked by NOW."""
    prog = message_program(refl)
    host = await boot(dut, prog)
    entries = [c for c in CATALOGUE + PARITY + ODD if c.refl == refl]
    bad = []
    for i, cfg in enumerate(entries):
        e = i & 1
        await host.write(RUN, [0])
        await host.write(CRC_TABLE, cfg.table())
        await run(dut, host, 1 << e, 2 * len(prog))
        got = await rx_read(host, len(CHUNKS), eng=e)
        want = cfg.message(b"123456789") if cfg.check is None else cfg.check
        if got != [want] * len(CHUNKS):
            bad.append(f"{cfg.name} on engine {e}: {[hex(g) for g in got]}, want {want:#x}")
    assert not bad, "; ".join(bad)
    for e in (0, 1):
        assert await eng_read(host, E_NOW, 3, eng=e) == 2 * len(prog)
        assert await eng_read(host, E_VIOL, 2, eng=e) == 0


@cocotb.test(skip=NO_CRC)
async def test_crc_usb_tokens(dut):
    """CRC5 over the 11 token bits in one FEED (more bits than the state is wide), against the USB-IF
    paper's examples; and a whole token leaves USB 2.0's residual 01100 (§8.3.5.1)."""
    prog = tokens_program()
    host = await boot(dut, prog, cfg=CATALOGUE[2])
    await run(dut, host, 1, 2 * len(prog))
    got, want = await rx_read(host, 6), tokens_want()
    assert got == want, f"{[f'{g:05b}' for g in got]}, want {[f'{w:05b}' for w in want]}"


@cocotb.test(skip=NO_CRC)
async def test_crc_state_lifetime(dut):
    """Reset and SOFT_RESET clear the state to 0, not to init; RUN keeps it; GET doesn't change it;
    SOFT_RESET of one engine leaves the other's alone. FEED's unused bits (operand [11:4], rd and the
    flags) are junk here, and r5, which its rd field names, stays as it was."""
    prog = lifetime_program()
    host = await boot(dut, prog, roles=(P0, P1), cfg=LIFE)
    state = [0, 0]
    for step in ("after reset", "RUN again", "SOFT_RESET of engine 1"):
        if step.startswith("SOFT"):
            await host.write(SOFT_RESET, [2])
            state[1] = 0
        await run(dut, host, 3, 2 * len(prog))
        for e in (0, 1):
            after = LIFE.bits(state[e], LIFE.order(LIFE_FED[e], 13))
            want = [LIFE.get(state[e]), LIFE.get(after), 0]
            got = await rx_read(host, 3, eng=e)
            assert got == want, f"{step}, engine {e}: {[hex(g) for g in got]}, want {[hex(w) for w in want]}"
            state[e] = after


@cocotb.test(skip=NO_CRC)
async def test_crc_stopped_mid_feed(dut):
    """Both engines feed different data without a break, and the host stops them. FEED acts in its
    start cycle (isa §4.0), and all the last running cycle did lands (architecture §4, RUN), so the
    state counts every FEED that started. Engine 1's last cycle is always an instruction's first
    (RUN falls on ph = 0), so a unit that takes a second cycle for bits 9-16 loses them there.
    Then the same through a debug halt, and a SOFT_RESET in mid-FEED leaves 0."""
    host = await boot(dut, stop_program(), cfg=STOP)
    for shift, how in ((0, "stop"), (2, "stop"), (4, "stop"), (2, "halt"), (0, "reset")):
        await set_roles(host, P0, P1)
        await host.write(RUN, [3])
        await ClockCycles(dut.clk, shift)
        if how == "reset":
            await host.write(SOFT_RESET, [3])
            state = [0, 0]
        else:
            if how == "halt":
                await host.write(DBG_HALT, [3])
                await host.write(DBG_HALT, [0])
            await host.write(RUN, [0])
            state = []
            for e in (0, 1):
                now = await eng_read(host, E_NOW, 3, eng=e) - (2 if how == "halt" else 0)   # a resume costs 2
                assert now > 32, f"{how} {shift}: engine {e} ran {now} clk"
                state.append(stop_state(e, now))
        await set_roles(host, MON, MON)
        await run(dut, host, 3, 12)
        await host.write(RUN, [0])
        for e in (0, 1):
            got = await rx_read(host, 1, eng=e)
            assert got == [STOP.get(state[e])], f"{how} {shift}: engine {e} {got[0]:#x}, want {STOP.get(state[e]):#x}"
