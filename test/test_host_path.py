"""The host read path and column 2's clients (architecture §3, §4; bus-fuzzer §7.2 #7, #19): the
defects the 12-04 review reported there, reproduced from the host's side (bytes read and
STATUS.host_err), so the tests survive a restructure of project.v."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.compiler import compile_desc
from emu.desc import Description
from emu.fuzz.unit import FuzzConfig
from emu.isa import BrCond, FzOp, Instr, Op, RawOp, Role, encode

from chip import (ACT, COL1, COL2, E_ROLE, ENG0, ERR_CLR, RUN, STATUS_HOST_ERR, Host, reset, set_reg,
                  wait_halted)
from test_fuzz import (FINDING, FINDINGS_COUNT, FZ, K_BASE, LFSR_SEED, LP_BASE, SLOT_META, SLOT_SEL, fz_read,
                       fz_setup, wait_idle)

GL = os.environ.get("GATES") == "yes"
STATUS, MEM2_MODE, CAP_CTRL, CAP_COUNT = 0x0003, 0x000A, 0x0010, 0x0012
FL_BASE = K_BASE + 8                 # the findings ring's two words (fuzz.v, 32 slots)
PRIME = 0x130                        # unused column 2 words (fuzz.v's regions)
SENTINEL = 0xEEEEEEEE


def br_self(at):
    return Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=at)


async def host_err(host):
    return bool((await host.read(STATUS, 1))[0] & STATUS_HOST_ERR)


async def wait_act(dut):
    while not int(dut.uo_out.value) & ACT:
        await RisingEdge(dut.clk)


# ---------------------------------------------------------------- (a) a high byte read alone
@cocotb.test()
async def test_high_byte_alone(dut):
    """Reading the low byte of a multi-byte register snapshots it (architecture §4). A frame that
    starts at a high byte has no low byte before it: RXDATA reads 0 then (12-02); every other
    multi-byte register reads the shared snapshot, whichever register took it. Here REG_DATA's
    0xBEEF, read in an earlier frame, comes back as CAP_COUNT's and engine 1's PC's high byte,
    both 0."""
    await reset(dut)
    host = Host(dut)
    await set_reg(host, 0, 0xBEEF)
    got = {}
    for name, addr in (("CAP_COUNT hi", CAP_COUNT + 1), ("engine 1 PC hi", ENG0 + 0x100 + 0x05)):
        assert await host.read(ENG0 + 0x14, 2, pair=True) == [0xEF, 0xBE]   # pair: the read-ahead stays on REG_DATA
        got[name] = (await host.read(addr, 1))[0]
    assert got == {"CAP_COUNT hi": 0, "engine 1 PC hi": 0}, f"lone high bytes: {got}"


# ---------------------------------------------------------------- (c) column 1 refusal on read-ahead
@cocotb.test()
async def test_col1_readahead_no_err(dut):
    """Read-ahead never has side effects (architecture §4). With an engine running, a read of the
    unmapped bytes just below column 1 fetches 0x1000 ahead, and a column 1 read cut right after
    its address fetches 0x1000 for a byte the host never clocks out: neither sends a column 1
    byte, so neither may set host_err. A read the host does receive still does."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL1, [encode(br_self(0))])
    await host.write(RUN, [1])
    got = {}
    for name, frame in (("0x0FFD 1 byte (control: no column 1 fetch)", lambda: host.read(0x0FFD, 1)),
                        ("0x0FFE 1 byte", lambda: host.read(0x0FFE, 1)),
                        ("0x1000 cut after the address", lambda: host.frame([0x80, 0x10, 0x00])),
                        ("0x1000 1 byte (sent: refused)", lambda: host.read(COL1, 1))):
        await host.write(ERR_CLR, [1])
        await frame()
        got[name] = await host_err(host)
    want = {k: k.endswith("(sent: refused)") for k in got}
    assert got == want, f"host_err by frame: {got}"


# ---------------------------------------------------------------- (e) FINDING in capture mode
async def mode1_setup(dut, word):
    """Column 2: FL[0] = word, PRIME = SENTINEL; then MEM2_MODE 1 and a raw read of PRIME, so the
    host path's last column 2 word is SENTINEL."""
    await reset(dut)
    host = Host(dut)
    await host.write_words(COL2 + 4 * FL_BASE, [word])
    await host.write_words(COL2 + 4 * PRIME, [SENTINEL, SENTINEL])
    await host.write(MEM2_MODE, [1])
    assert await host.read_words(COL2 + 4 * PRIME, 1) == [SENTINEL]
    return host


@cocotb.test()
async def test_finding_mode1_busy(dut):
    """While capture runs (MEM2_MODE 1, CAP_CTRL.enable) column 2 is busy and a raw read returns 0
    (architecture §3). A FINDING read goes to the same column 2 word with no mode or busy check:
    it returns what the column holds there (in capture mode, record 280 once written)."""
    word = 0x01234567
    host = await mode1_setup(dut, word)
    await host.write(CAP_CTRL, [1])
    raw = await host.read_words(COL2 + 4 * FL_BASE, 1)
    finding = int.from_bytes(bytes(await fz_read(host, FINDING, 4)), "little")
    assert raw == [0], raw
    assert finding == 0, f"FINDING[0] in capture mode, column 2 busy: {finding:#010x}"


@cocotb.test()
async def test_finding_mode1_collision(dut):
    """FINDING[0]'s low byte read while engine 0's MARKs are captured, swept over 8 start cycles: a
    read in the cycle the capture writer writes column 2 loses the port, and returns the host
    path's previous column 2 word (SENTINEL's byte) with no host_err (#19 refuses only a read
    lost to the fuzz unit)."""
    word = 0x01234567
    prog = [Instr(Op.MARK, operand=1), br_self(0)]
    seen = []
    for x in range(8):
        host = await mode1_setup(dut, word)
        await host.write_words(COL1, [encode(i) for i in prog])
        await host.write(RUN, [1])
        await host.write(CAP_CTRL, [1])
        await ClockCycles(dut.clk, x)
        got = (await fz_read(host, FINDING, 1))[0]
        await host.write(RUN, [0])
        seen.append((x, got, await host_err(host)))
    stale = [s for s in seen if s[1] == SENTINEL & 0xFF and not s[2]]
    dut._log.info(f"(start, FINDING[0] byte 0, host_err): {seen}")
    assert not stale, f"silent stale reads (start, byte, host_err): {stale}"
