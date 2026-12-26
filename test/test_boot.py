"""Standalone boot (architecture §6), in a build with it (`make BOOT=1`): a 25-series flash model on
uo[3..5] and ui[3], and images built from the toolchain's Image.host_writes().

The flash starts in deep power-down and answers only after 0xAB and its tRES1, as a real one may.
Where the text leaves a choice, the reading tested is in the test's docstring."""

import random

import cocotb
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from emu.compiler import compile_desc
from emu.isa import li
from emu.protocols import uart

from chip import (ACT, COL1, COL2, CS_N, E_ROLE, ENG0, HALT, ID, RUN, STATUS,
                  STATUS_BOOT_DONE, STATUS_HOST_ERR, TM_DIR, TM_STRAP, Host, get_reg, reset, wait_halted, words)

BOOT_STRAP, MISO = 1 << 4, 1 << 3
F_SCK, F_CS_N, F_MOSI = 1 << 3, 1 << 4, 1 << 5
FLASH_IDLE = F_CS_N
SCRATCH = 0x0002
STATUS_BOOT_ERR = 1 << 1
E1, E2, E3, E4 = 1, 2, 3, 4


def crc16(data):
    """CRC-16/CCITT-FALSE, bit by bit."""
    c = 0xFFFF
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = (c << 1 ^ 0x1021 if c & 0x8000 else c << 1) & 0xFFFF
    return c


assert crc16(b"123456789") == 0x29B1   # the catalogue's check value


def records(writes):
    """Host writes as records of at most 252 bytes, so a program word never spans two."""
    out = b""
    for addr, data in writes:
        for i in range(0, len(data), 252):
            part = bytes(data[i:i + 252])
            out += (addr + i).to_bytes(2, "big") + bytes([len(part)]) + part
    return out


def image(writes, magic=b"PE", version=1, end=b"\0\0\0"):
    body = magic + bytes([version]) + records(writes) + end
    return body + crc16(body).to_bytes(2, "big")


class Flash:
    """A mode 0 SPI NOR flash: MISO moves `delay` clk after SCK falls on the pin, and is `idle` (a
    floating pin's level) while CS_N is high or nothing answers."""

    T_RES1 = 120   # 3 us at 40 MHz
    T_RST = 1200   # 30 us

    def __init__(self, dut, host, data, delay=0, idle=0):
        self.dut, self.host, self.data, self.delay, self.idle = dut, host, data, delay, idle
        self.log = []            # (first byte, clk at the CS fall, clk at the CS rise)
        self.period = set()      # SCK's rise to rise, in clk, inside a byte
        self.k = 0
        self.awake = self.enabled = False
        self.ready_at = 0
        self.wake_at = None      # the power-on wait: the first CS fall, counted from 10 clk after the reset
        self.task = cocotb.start_soon(self._run())

    def _drive(self, v):
        self.host._set(MISO, v)

    async def _run(self):
        d, pipe = self.dut, []
        sck = bits = n = first = start = last_rise = 0
        cs, out = True, None
        self._drive(self.idle)
        while True:
            await RisingEdge(d.clk)
            self.k += 1
            uo = int(d.uo_out.value)
            cs2, sck2, mosi = bool(uo & F_CS_N), bool(uo & F_SCK), int(bool(uo & F_MOSI))
            if cs and not cs2:
                bits = n = first = 0
                start, out = self.k, None
                self.wake_at = self.wake_at or self.k
                assert not sck2, "SCK is high at the CS fall"
            if not cs2 and sck2 and not sck:
                if n % 8:
                    self.period.add(self.k - last_rise)
                last_rise = self.k
                bits, n = (bits << 1 | mosi) & 0xFFFFFFFF, n + 1
                if n == 8:
                    first = bits
            if not cs2 and sck and not sck2 and n >= 32 and first == 0x03 and self.awake and start >= self.ready_at:
                assert bits & 0xFFFFFF == 0 or n > 32, "the read starts at address 0"
                i = n - 32
                out = self.data[i // 8] >> 7 - i % 8 & 1 if i // 8 < len(self.data) else 1
            if cs2 and not cs:
                self.log.append((first, start, self.k))
                assert n % 8 == 0, f"{n} clocks in a frame"
                if first == 0xAB:
                    self.awake, self.ready_at = True, self.k + self.T_RES1
                elif first == 0x99 and self.awake:
                    assert self.enabled, "a reset with no reset enable just before it"
                    self.ready_at = self.k + self.T_RST
                self.enabled = first == 0x66
                out = None
            cs, sck = cs2, sck2
            pipe.append(self.idle if out is None else out)
            if len(pipe) > self.delay:
                self._drive(pipe.pop(0))


async def boot(dut, data, delay=0, idle=0, ui=BOOT_STRAP, flash=True):
    """Reset with the BOOT strap high and the flash holding `data`."""
    host = Host(dut)
    host.ui = CS_N | ui
    await reset(dut, host.ui)
    return host, Flash(dut, host, data, delay, idle) if flash else None


async def boot_ends(dut, clk=400_000):
    """Wait for the boot to end: CS_N up for longer than any wait inside a boot after a read began."""
    seen = 0
    for _ in range(clk // 8):
        await ClockCycles(dut.clk, 8)
        assert int(dut.uio_oe.value) == 0 or int(dut.uo_out.value) & F_CS_N, "a pin is driven during boot"
        if dut.user_project.boot_busy.value == 0:
            seen += 1
            if seen == 4:
                return
    raise AssertionError("the boot never ended")


async def status(host):
    return (await host.read(STATUS, 1))[0]


R3 = 0x5AA5
PROG = words([li(3, R3), HALT])


def simple(prog=PROG, extra=()):
    """An image that runs `prog` on engine 0."""
    data = b"".join(w.to_bytes(4, "little") for w in prog)
    return [(COL1, data), (ENG0 + E_ROLE, bytes([0])), *extra, (RUN, bytes([1]))]


@cocotb.test()
async def test_good_boot(dut):
    """The library UART's image, padded to fill column 1, with seeds in column 2: the wake sequence, SCK at
    clk/8, every byte where the host's own writes put it, and both engines run it to the end."""
    img = compile_desc(uart.build())
    rnd = random.Random(1)
    fill = bytes(rnd.randrange(256) for _ in range(2048 - 4 * len(img.words)))
    seeds = bytes(rnd.randrange(256) for _ in range(512))
    writes = img.host_writes() + [(COL1 + 4 * len(img.words), fill), (COL2, seeds), (SCRATCH, b"\x3C")]
    host, flash = await boot(dut, image(writes))
    await boot_ends(dut)
    assert await status(host) == STATUS_BOOT_DONE
    assert [c for c, _, _ in flash.log] == [0xAB, 0x66, 0x99, 0x03]
    gaps = [b[1] - a[2] for a, b in zip(flash.log, flash.log[1:])]
    assert flash.wake_at + 10 >= 1 << 16 and gaps[0] >= 256 and gaps[2] >= 2048, f"{flash.wake_at} {gaps}"
    assert flash.period == {8}, f"SCK periods {flash.period}"
    flash.task.cancel()   # it drives ui_in, and can't read the X that MISO shows past the last seed
    assert (await host.read(SCRATCH, 1)) == [0x3C]
    want = img.program_bytes() + fill
    assert bytes(await host.read(COL1, 2048)) == want
    assert bytes(await host.read(COL2, 512)) == seeds
    # the tables have no read port: compare the registers with the same image written by the host
    u = dut.user_project
    regs = ("prof_all", "line_cfg", "lane_all", "abort_pc", "bus_cfg", "crc_width", "crc_poly", "crc_init")
    booted = [int(getattr(u, r).value) for r in regs]
    await reset(dut)
    host2 = Host(dut)
    for addr, data in img.host_writes():
        await host2.write(addr, data)
    assert booted == [int(getattr(u, r).value) for r in regs]


@cocotb.test()
@cocotb.parametrize(delay=[0, 1, 2])
async def test_run_and_miso_delay(dut, delay):
    """The image's RUN takes effect only once the boot has passed, and its program runs. The pin's level
    reaches the first synchronizer flop at edge 2 + `delay` after the SCK fall's; the sample needs it by edge 3
    (challenge §5), so 0 and 1 boot and 2 must fail."""
    host, flash = await boot(dut, image(simple()), delay=delay)
    u = dut.user_project
    while int(u.boot_busy.value):
        assert int(u.run_eff.value) == 0
        await RisingEdge(dut.clk)
    s = await status(host)
    if delay == 2:
        assert s & STATUS_BOOT_ERR
        return
    assert s == STATUS_BOOT_DONE, f"STATUS {s:#x}"
    await wait_halted(host)
    assert await get_reg(host, 3) == R3


async def failed(dut, host, code):
    """The boot failed with `code`: no engine ran, ACT blinks until the host's first frame, and the host can
    then load and run a program itself."""
    u = dut.user_project
    assert int(u.g_boot.u_boot.err.value) == 1 and int(u.run.value) == 0
    assert host.code == code, f"E{host.code}, want E{code}"
    acts = set()
    for _ in range(300):
        await ClockCycles(dut.clk, 65536 // 2)
        acts.add(int(dut.uo_out.value) & ACT)
        if len(acts) == 2:
            break
    assert acts == {0, ACT}, "ACT doesn't blink"
    s = await status(host)
    assert s & (STATUS_BOOT_DONE | STATUS_BOOT_ERR | STATUS_HOST_ERR) == STATUS_BOOT_DONE | STATUS_BOOT_ERR
    await ClockCycles(dut.clk, 4)
    assert not int(dut.uo_out.value) & ACT, "ACT still on after the host came"
    await host.write_words(COL1, words([li(2, 7), HALT]))
    await host.write(RUN, [1])
    await wait_halted(host)
    assert await get_reg(host, 2) == 7


async def code_of(dut, host):
    """Record the boot's result code as it is reported to REPORT."""
    u = dut.user_project
    host.code = None
    while host.code is None:
        await FallingEdge(dut.clk)
        if int(u.boot_msg_v.value):
            host.code = int(u.boot_msg.value)


BAD = {
    "magic0": (image(simple(), magic=b"QE"), E1),
    "magic1": (image(simple(), magic=b"PF"), E1),
    "version": (image(simple(), version=2), E2),
    "crc": (image(simple())[:-1] + bytes([image(simple())[-1] ^ 1]), E3),
    "bit": (bytes(b ^ (0x10 if i == 7 else 0) for i, b in enumerate(image(simple()))), E3),
    "past_col1": (image([(0x17FC, bytes(8))] + simple()), E4),
    "past_block": (image([(0x04FE, bytes(3))] + simple()), E4),
    "truncated": (image(simple())[:-6], E3),
}


@cocotb.test()
@cocotb.parametrize(what=list(BAD))
async def test_bad_image(dut, what):
    """Bad magic E1, version E2, CRC E3 (a flipped trailer or data bit, a cut image), and a record running on
    past its SRAM or its 256-byte register page E4. A cut image reads 0xFF from erased flash."""
    data, code = BAD[what]
    host, flash = await boot(dut, data)
    t = cocotb.start_soon(code_of(dut, host))
    if what == "truncated":
        # erased flash: 0xFF records run until one crosses the end of the address space's page
        await boot_ends(dut, 1_500_000)
        await t
        assert host.code == E4, f"E{host.code}"
        return
    await boot_ends(dut)
    await t
    await failed(dut, host, code)


@cocotb.test()
async def test_sram_page_is_legal(dut):
    """A record may cross 256 bytes inside an SRAM, and may end on its last byte."""
    a, b = bytes(range(8)), bytes(range(100, 108))
    host, flash = await boot(dut, image([(0x10FC, a), (0x17F8, b)] + simple()))
    await boot_ends(dut)
    assert await status(host) == STATUS_BOOT_DONE
    assert bytes(await host.read(0x10FC, 8)) == a and bytes(await host.read(0x17F8, 8)) == b


@cocotb.test()
@cocotb.parametrize(idle=[0, 1])
async def test_no_flash(dut, idle):
    """No flash fitted: MISO floats, here at 0 or 1. The magic check stops the boot."""
    host, _ = await boot(dut, b"", idle=idle, flash=False)
    host._set(MISO, idle)
    t = cocotb.start_soon(code_of(dut, host))
    await boot_ends(dut)
    await t
    await failed(dut, host, E1)


@cocotb.test()
async def test_host_locked_out(dut):
    """The host sends frames through the whole boot, at any phase, cut mid-byte or not: nothing it writes lands,
    its reads return 0 and the image loads whole. A write sets host_err, and a frame still open as the boot
    ends is ignored to its end (the reading built)."""
    prog = PROG + [0x1000_0000 + i for i in range(100)]
    host, flash = await boot(dut, image(simple(prog)))
    rnd = random.Random(5)
    u = dut.user_project
    n = 0
    while int(u.boot_busy.value):
        got = []
        kind = rnd.randrange(3)
        if kind == 0:
            await host.write(COL1, [0xEE] * 4)
        elif kind == 1:
            got = await host.read(0x0000, 2)
        else:
            host._set(CS_N, 0)
            await ClockCycles(dut.clk, rnd.randrange(3, 40))
            host._set(CS_N, 1)
        if int(u.boot_own.value):
            assert not any(got), f"a read during boot returned {got}"
        await ClockCycles(dut.clk, rnd.randrange(4, 60))
        n += 1
    assert n > 100
    s = await status(host)
    assert s == STATUS_BOOT_DONE | STATUS_HOST_ERR, f"STATUS {s:#x}"
    await wait_halted(host)
    assert await get_reg(host, 3) == R3
    assert await host.read_words(COL1, len(prog)) == prog


@cocotb.test()
async def test_frame_across_the_end(dut):
    """A host frame open as the boot ends is ignored to its last bit; the next one is served. Reads alone set no
    host_err."""
    host, flash = await boot(dut, image(simple()))
    u = dut.user_project
    while int(u.g_boot.u_boot.st.value) != 22:   # the CRC's last byte
        await RisingEdge(dut.clk)
    await host.frame([0x80, 0x00, 0x00], 3)
    assert await host.read(0x0000, 1) == [ID] and await status(host) == STATUS_BOOT_DONE


@cocotb.test()
@cocotb.parametrize(ui=[0, BOOT_STRAP | TM_STRAP | TM_DIR])
async def test_no_boot(dut, ui):
    """BOOT low, or TESTMODE with it (the reading built: the pad test wins): the flash pins stay idle, and with
    the strap low the host is served at once."""
    host = Host(dut)
    host.ui = CS_N | ui
    await reset(dut, host.ui)
    if not ui:
        assert await host.read(0x0000, 1) == [ID] and await status(host) == STATUS_BOOT_DONE
    for _ in range(9000):
        await ClockCycles(dut.clk, 8)
        assert int(dut.uo_out.value) & (F_SCK | F_CS_N | F_MOSI) == FLASH_IDLE
