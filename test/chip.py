"""Shared test helpers: pin constants, the SPI host, reset, and engine access."""

import os
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))   # so test modules import chip before emu

from emu.isa import Instr, Op, encode  # noqa: E402

GL = os.environ.get("GATES") == "yes"   # a gate-level run (make GATES=yes)
DBG = int(os.environ.get("DBG") or "0")  # the Plus debug commands in this build (make DBG=<bits>)

SCK, MOSI, CS_N = 1 << 0, 1 << 1, 1 << 2
TM_DIR, TM_STRAP = 1 << 6, 1 << 7

ID, VERSION = 0x5E, 0x01
STATUS_BOOT_DONE, STATUS_TESTMODE, STATUS_LOOPBACK = 1 << 0, 1 << 4, 1 << 5
UO_RESET = 0x50  # flash CS_N and REPORT high, the rest low (architecture §2)

PIN_CTRL, PINS, PIN_OE, PIN_OUT, PIN_OE_SET = 0x0B, 0x0C, 0x0D, 0x0E, 0x0F
OVERRIDE, LOOPBACK = 1 << 0, 1 << 1

COL1, COL2 = 0x1000, 0x3000
WORDS = 512


class Host:
    """Bit-banged SPI host, mode 0. `half` is the SCK half period in clk (>= 4: SCK <= clk/8)."""

    def __init__(self, dut, half=4):
        self.dut, self.half = dut, half
        self.ui = CS_N

    def _set(self, mask, on):
        self.ui = (self.ui | mask) if on else (self.ui & ~mask)
        self.dut.ui_in.value = self.ui

    async def frame(self, out, n_in=0):
        """Send `out`, then clock `n_in` more bytes. Returns every byte read back."""
        clk, h = self.dut.clk, self.half
        got = []
        self._set(CS_N, 0)
        await ClockCycles(clk, h)
        for b in list(out) + [0] * n_in:
            r = 0
            for i in range(7, -1, -1):
                self._set(MOSI, (b >> i) & 1)
                await ClockCycles(clk, h)
                r = (r << 1) | (int(self.dut.uo_out.value) & 1)  # sample MISO at the rise
                self._set(SCK, 1)
                await ClockCycles(clk, h)
                self._set(SCK, 0)
            got.append(r)
        await ClockCycles(clk, h)
        self._set(CS_N, 1)
        await ClockCycles(clk, 6)  # CS high >= 4 clk between frames
        return got

    async def write(self, addr, data, pair=False):
        await self.frame([0x40 if pair else 0x00, addr >> 8, addr & 0xFF] + list(data))

    async def read(self, addr, n, pair=False):
        got = await self.frame([0xC0 if pair else 0x80, addr >> 8, addr & 0xFF], n + 1)
        return got[4:]  # drop CMD, ADDR_H, ADDR_L and the dummy byte

    async def write_words(self, addr, words):
        await self.write(addr, b"".join(w.to_bytes(4, "little") for w in words))

    async def read_words(self, addr, n):
        b = bytes(await self.read(addr, 4 * n))
        return [int.from_bytes(b[4 * i:4 * i + 4], "little") for i in range(n)]


async def reset(dut, ui=CS_N):
    """Reset with `ui` on ui_in (the straps are sampled as reset releases)."""
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())  # 50 MHz
    dut.ena.value = 1
    dut.ui_in.value = ui
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)


RUN, SOFT_RESET, IRQ, ERR_CLR, DBG_HALT, DBG_STEP = 0x0004, 0x0005, 0x0006, 0x0007, 0x0008, 0x0009
MEM2_MODE, CAP_CTRL, CAP_COUNT = 0x000A, 0x0010, 0x0012   # MEM2_MODE: 0 = column 2 is the fuzz unit's, 1 = capture's
LINE = 0x0430
ENG0 = 0x2000
E_ROLE, E_STATUS, E_PC, E_VIOL, E_EVT, E_IRQ_ID = 0x00, 0x02, 0x04, 0x06, 0x08, 0x0A
E_FV_PC, E_FV_KIND, E_REG_SEL, E_REG_DATA, E_TB, E_NOW = 0x0C, 0x0E, 0x12, 0x14, 0x16, 0x1A
STATUS, STATUS_HOST_ERR = 0x0003, 1 << 2
E_RUNNING, E_HALTED = 1 << 0, 1 << 1
E_TX_FULL, E_TX_EMPTY, E_RX_FULL, E_RX_EMPTY = 1 << 2, 1 << 3, 1 << 4, 1 << 5
FIFOS_EMPTY = E_TX_EMPTY | E_RX_EMPTY
E_FIFO_COUNTS, E_TXDATA, E_RXDATA = 0x03, 0x30, 0x32
E_BREAK, E_EXEC = 0x10, 0x20
K_ILLEGAL = 10   # isa §7


def line_byte(pin, od=False, owner=2, idle=1, gated=False):
    """LINE[i]: pin[2:0] od[3] owner[5:4] idle[6] gated[7] (architecture §4)."""
    return pin | int(od) << 3 | owner << 4 | idle << 6 | int(gated) << 7


HALT = Instr(Op.HALT)
UNUSED = [line_byte(i, od=True, owner=2, idle=1) for i in range(8)]   # LINE with every line unused


def lines_with(**cfg):
    """UNUSED with some entries set: lines_with(L0=...) sets LINE[0]."""
    t = list(UNUSED)
    for k, v in cfg.items():
        t[int(k[1:])] = v
    return t


def br(cond, target, ra=0):
    return Instr(Op.BR, ra=ra, sub=int(cond), operand=target)


def raw(op, line=0, rd=0, operand=0):
    return Instr(Op.RAW, rd=rd, ra=line, sub=int(op), operand=operand)


def push(ra):
    return Instr(Op.PUSH, ra=ra)


def pop(rd):
    return Instr(Op.POP, rd=rd)


def words(prog):
    """Encode a program; a plain int is a raw word (e.g. a free opcode the encoder refuses)."""
    return [i if isinstance(i, int) else encode(i) for i in prog]


def even_up(t):
    return t + (t & 1)


def nxt(start, done):
    """isa §4.0: the successor's start."""
    return even_up(max(done + 1, start + 2))


def after_abort(t):
    return even_up(t + 1) + 2


def wire_from(drives, t, idle):
    """The level on the wire during cycle t for drives [(cycle, level)] (on the wire from cycle + 1)."""
    v = idle
    for c, lv in sorted(drives):
        if c < t:
            v = lv
    return v


def check_wave(bench, pin, drives, idle, t0, t1, what=None):
    """Every cycle in [t0, t1): `pin` driven (oe 1) at wire_from(drives)."""
    for t in range(t0, t1):
        out, oe = bench.pin(t, pin)
        want = wire_from(drives, t, idle)
        assert oe == 1 and out == want, \
            f"{what + ': ' if what else ''}pin {pin} at now {t}: out {out} oe {oe}, want {want}"


def model(img, role, glitches=(), tx=None):
    """The model's run of `img` for a co-sim: the RTL's engine 0 in `role`, the others in every other role.
    `tx`: {engine: its TX FIFO's words at the start}."""
    from emu.cosim import replay
    from emu.isa import Role
    from emu.model.system import EngineSpec
    specs = [EngineSpec(img, role)] + [EngineSpec(img, r) for r in Role if r != role]
    return replay(specs, 0, glitches=glitches, tx=tx)


async def host_err(host):
    return bool((await host.read(STATUS, 1))[0] & STATUS_HOST_ERR)


def eng_base(eng):
    return ENG0 + 0x100 * eng


async def eng_read(host, off, n=1, eng=0):
    """An engine register, little-endian."""
    return int.from_bytes(bytes(await host.read(eng_base(eng) + off, n)), "little")


async def get_reg(host, i, eng=0):
    await host.write(eng_base(eng) + E_REG_SEL, [i])
    return await eng_read(host, E_REG_DATA, 2, eng)


async def set_reg(host, i, v, eng=0):
    await host.write(eng_base(eng) + E_REG_SEL, [i])
    await host.write(eng_base(eng) + E_REG_DATA, [v & 0xFF, v >> 8])


async def rx_read(host, n, eng=0):
    """n words of RXDATA in one pair-mode frame; each pops once its high byte has shifted out."""
    b = await host.read(eng_base(eng) + E_RXDATA, 2 * n, pair=True)
    return [b[2 * i] | b[2 * i + 1] << 8 for i in range(n)]


async def wait_halted(host, eng=0, tries=50):
    for _ in range(tries):
        if await eng_read(host, E_STATUS, 1, eng) & E_HALTED:
            return
    raise AssertionError("engine never halted")


async def load_image(host, img, role=None):
    """Write a compiled image, then engine 0's role if given."""
    for addr, data in img.host_writes():
        await host.write(addr, data)
    if role is not None:
        await host.write(ENG0 + E_ROLE, [int(role)])


async def run_program(host, words, role=0, lines=None):
    """Stop, load `words` at column 1 address 0, set the role (and LINE table), run."""
    await host.write(RUN, [0])
    await host.write_words(COL1, words)
    await host.write(ENG0 + E_ROLE, [role])
    if lines is not None:
        await host.write(LINE, list(lines))
    await host.write(RUN, [1])


PROF, LANE_T, ABORT_PC = 0x0400, 0x0438, 0x044A
IRQ_PIN, ERR_PIN, ACT = 1 << 1, 1 << 2, 1 << 7   # uo_out


def clocked_lane(data, clk, cpol=0, cpha=0, ldelay=0, data2=None, stretch=False):
    """LANE[i] bytes: b0 data[2:0] clk[5:3] has_clk cpol · b1 cpha data2[3:1] has_d2 stretch ·
    b2 ldelay[3:0] (architecture §4)."""
    d2 = 0 if data2 is None else (data2 & 7) << 1 | 1 << 4
    return [data | clk << 3 | 1 << 6 | cpol << 7, cpha | d2 | int(stretch) << 5, ldelay, 0]


async def write_tables(host, profs=None, lanes=None, abort_pc=None):
    """profs: {i: (min, nom, max)}; lanes: {i: data line (unclocked) or clocked_lane(...)};
    abort_pc: a word address."""
    for i, (lo, nom, hi) in (profs or {}).items():
        await host.write(PROF + 6 * i, [lo & 0xFF, lo >> 8, nom & 0xFF, nom >> 8, hi & 0xFF, hi >> 8])
    for i, data in (lanes or {}).items():
        await host.write(LANE_T + 4 * i, [data & 7, 0, 0, 0] if isinstance(data, int) else list(data))
    if abort_pc is not None:
        await host.write(ABORT_PC, [abort_pc & 0xFF, abort_pc >> 8])


class Bench:
    """Samples the pins every clk and maps each sample to the engine's `now`.

    The ACT pin (uo_out[7], a flop of engine 0's running) first reads high in the cycle with
    now = 2. A cocotb read at a rising edge returns the value during the cycle that edge ends,
    so sample k has now = k - k_act + 2. `at[w] = v` puts uio_in = v on the wire from now = w:
    a write made right after the edge ending cycle w - 1 is on the wire during cycle w."""

    def __init__(self, dut, probe=None):
        self.dut, self.k, self.k_act, self.probe = dut, 0, None, probe
        self.samples = []      # (uo_out, uio_out, uio_oe) per cycle
        self.probed = []       # probe() per cycle, if given (RTL-only signals)
        self.at = {}           # now -> uio_in from that cycle on
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        from cocotb.triggers import RisingEdge
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            uo = int(d.uo_out.value)
            self.samples.append((uo, int(d.uio_out.value), int(d.uio_oe.value)))
            if self.probe:
                self.probed.append(self.probe())
            if self.k_act is None and uo & ACT:
                self.k_act = self.k
            if self.k_act is not None:
                now = self.k - self.k_act + 2
                if now + 1 in self.at:          # on the wire from the next cycle
                    d.uio_in.value = self.at[now + 1]
            self.k += 1

    def now_of(self, k):
        return k - self.k_act + 2

    def pin(self, now, p):
        """(uio_out bit, uio_oe bit) of pin p during cycle `now`."""
        _, out, oe = self.samples[now + self.k_act - 2]
        return (out >> p) & 1, (oe >> p) & 1
