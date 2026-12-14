"""The Basys 3 harness in simulation: the PC's UART frames reach the chip's host SPI port.

Each test drives RsRx bit by bit at 1 Mbaud (40 clk per bit at 40 MHz) and decodes RsTx, the way
the PC's USB-UART does on the board. The frame format is uart_spi_bridge.v's: 0xA5, a 16-bit
length LSB first, then the SPI bytes; one byte comes back per byte sent."""
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer

BIT = 40                     # clk per UART bit
ID = 0x5E                    # architecture §4: global register 0x00
SCRATCH = 0x0002


async def start(dut, sw=0):
    cocotb.start_soon(Clock(dut.clk, 25, unit="ns").start())   # 40 MHz
    dut.RsRx.value = 1
    dut.sw.value = sw
    DEV_LOW.clear()                         # no device pulls a JB pin
    dut.sim_dev_low.value = 0
    dut.btnC.value = 1
    await ClockCycles(dut.clk, 10)
    dut.btnC.value = 0
    await ClockCycles(dut.clk, 20)


async def uart_send(dut, byte):
    for bit in [0] + [(byte >> i) & 1 for i in range(8)] + [1]:
        dut.RsRx.value = bit
        await ClockCycles(dut.clk, BIT)


async def uart_recv(dut, timeout=20000):
    """One byte from RsTx: wait for the start bit, sample mid-bit."""
    for _ in range(timeout):
        await ClockCycles(dut.clk, 1)
        if int(dut.RsTx.value) == 0:
            break
    else:
        raise AssertionError("no byte on RsTx")
    await ClockCycles(dut.clk, BIT // 2)
    v = 0
    for i in range(8):
        await ClockCycles(dut.clk, BIT)
        v |= int(dut.RsTx.value) << i
    await ClockCycles(dut.clk, BIT)
    assert int(dut.RsTx.value) == 1, "no stop bit"
    return v


async def spi(dut, data):
    """One bridge frame: returns the byte read back for each byte sent."""
    got = []

    async def reader():
        for _ in data:
            got.append(await uart_recv(dut))
    r = cocotb.start_soon(reader())
    for b in [0xA5, len(data) & 0xFF, len(data) >> 8] + list(data):
        await uart_send(dut, b)
    await r
    return got


async def read(dut, addr, n):
    got = await spi(dut, [0x80, addr >> 8, addr & 0xFF] + [0] * (n + 1))
    return got[4:]           # CMD, ADDR_H, ADDR_L, then the dummy byte


async def write(dut, addr, data, pair=False):
    await spi(dut, [0x40 if pair else 0x00, addr >> 8, addr & 0xFF] + list(data))


@cocotb.test()
async def test_id_through_the_bridge(dut):
    """Bring-up layer 2 (architecture §5): the ID register reads 0x5E through the bridge."""
    await start(dut)
    assert await read(dut, 0x0000, 1) == [ID]


@cocotb.test()
async def test_scratch_write_then_read(dut):
    """SCRATCH holds what the PC wrote, so writes reach the chip, not only reads."""
    await start(dut)
    for v in (0xA5, 0x3C):
        await write(dut, SCRATCH, [v])
        assert await read(dut, SCRATCH, 1) == [v]


@cocotb.test()
async def test_bytes_before_a_header_are_ignored(dut):
    """Noise on the line before 0xA5 doesn't start a frame or toggle CS."""
    await start(dut)
    for b in (0x00, 0xFF, 0x13):
        await uart_send(dut, b)
    assert int(dut.u_bridge.cs_n.value) == 1
    assert await read(dut, 0x0000, 1) == [ID]


@cocotb.test()
async def test_testmode_echoes_the_switches_on_the_protocol_pins(dut):
    """Bring-up layer 1: with the TESTMODE strap (sw[15]) up at reset and sw[14] = 1, uio
    outputs the registered ui_in, so the Pmod JB pins follow sw[5:0] and the strap bits."""
    sw = (1 << 15) | (1 << 14) | 0b101101
    await start(dut, sw)
    await ClockCycles(dut.clk, 10)
    assert int(dut.JB.value) == ((sw >> 8) & 0xC0) | (sw & 0x3F)


# ---- the later bring-up layers, as host/bringup.py runs them ----
PIN_CTRL, PINS, PIN_OUT, PIN_OE_SET, RUN = 0x0B, 0x0C, 0x0E, 0x0F, 0x04


@cocotb.test()
async def test_gpio_override_drives_and_reads_the_protocol_pins(dut):
    """Layer 3: PIN_CTRL.gpio_override with PIN_OE_SET and PIN_OUT drives Pmod JB, PINS reads it."""
    await start(dut)
    await write(dut, PIN_CTRL, [0b01])
    await write(dut, PIN_OE_SET, [0xFF])
    for v in (0x55, 0xA3):
        await write(dut, PIN_OUT, [v])
        await ClockCycles(dut.clk, 20)
        assert int(dut.JB.value) == v
        assert await read(dut, PINS, 1) == [v]


@cocotb.test()
async def test_program_sram_reads_back_what_was_written(dut):
    """Layer 4: the program SRAM (fpga/sram_fpga.v here) holds a pattern written over the bridge."""
    await start(dut)
    await write(dut, RUN, [0])
    data = [(37 * i + 11) & 0xFF for i in range(32)]
    await write(dut, 0x1000, data)
    assert await read(dut, 0x1000, len(data)) == data


@cocotb.test()
async def test_a_long_back_to_back_frame_loses_no_bytes(dut):
    """Layer 4 as bringup.py runs it on the board: 2048 bytes written in one frame and read back in
    another, the PC sending back to back. Each answer byte must leave as fast as the bytes arrive
    (400 clk), or the bridge falls behind and drops one about every 170 bytes (seen on the board
    with a 2051-byte frame: 12 lost; the 32-byte test above never got far enough)."""
    import random
    await start(dut)
    await write(dut, RUN, [0])
    rng = random.Random(1)
    data = [rng.randrange(256) for _ in range(2048)]
    await write(dut, 0x1000, data)
    assert await read(dut, 0x1000, len(data)) == data


@cocotb.test()
async def test_one_engine_runs_a_tiny_program(dut):
    """Layer 5: load an image, RUN engine 0 as P0, read r0-r2 back through REG_SEL/REG_DATA."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "toolchain"))
    from emu.compiler import compile_desc
    from emu.desc import Description
    d = Description("hello", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.li("r0", 0x1234)
    d.li("r1", 0x0FF0)
    d.alu("xor", "r2", "r0", "r1")
    d.halt()
    await start(dut)
    for addr, blob in compile_desc(d, check_timing=False).host_writes():
        await write(dut, addr, list(blob))
    await write(dut, 0x2000, [0])            # ROLE := P0
    await write(dut, RUN, [0b01])
    await ClockCycles(dut.clk, 200)
    (st,) = await read(dut, 0x2002, 1)
    assert st & 0b10, "engine 0 halted"
    regs = []
    for i in range(3):
        await write(dut, 0x2012, [i])
        lo, hi = await read(dut, 0x2014, 2)
        regs.append(lo | hi << 8)
    assert regs == [0x1234, 0x0FF0, 0x1234 ^ 0x0FF0]


async def uart_line(dut, pin, bit, n):
    """n 8N1 frames decoded from Pmod JB pin `pin` at `bit` clk per bit."""
    got = []
    for _ in range(n):
        for _ in range(40 * bit):
            if not int(dut.JB.value) >> pin & 1:
                break
            await ClockCycles(dut.clk, 1)
        else:
            raise AssertionError(f"no start bit on JB pin {pin} (got {got})")
        await ClockCycles(dut.clk, bit // 2)
        assert int(dut.JB.value) >> pin & 1 == 0, "start bit too short"
        v = 0
        for i in range(8):
            await ClockCycles(dut.clk, bit)
            v |= (int(dut.JB.value) >> pin & 1) << i
        await ClockCycles(dut.clk, bit)
        assert int(dut.JB.value) >> pin & 1 == 1, "no stop bit"
        got.append(v)
    return got


@cocotb.test()
async def test_uart_tx_sends_the_host_bytes_on_io0(dut):
    """Demo step 5 (M1's program): the library UART as tx at 115200 baud (347 clk per bit at
    40 MHz) sends the bytes the PC pushed into TXDATA, on IO0 (JB pin 1), as host/bringup.py's
    uart-tx layer runs it for the microcontroller to receive."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "toolchain"))
    from emu.compiler import compile_desc
    from emu.protocols import get
    await start(dut)
    for addr, blob in compile_desc(get("uart").build(bit_cycles=347)).host_writes():
        await write(dut, addr, list(blob))
    await write(dut, 0x2000, [0])                        # ROLE := P0, the transmitter
    data = [0x4A, 0x53]
    await write(dut, 0x2030, [b for w in data for b in (w, 0)], pair=True)   # TXDATA
    rx = cocotb.start_soon(uart_line(dut, 0, 347, len(data)))
    await write(dut, RUN, [0b01])
    assert await rx == data
    (counts,) = await read(dut, 0x2003, 1)
    (st,) = await read(dut, 0x2002, 1)
    assert counts & 0x7 == 0, "TX drained"
    assert st & 0b11 == 0b01, "still running: POP stalls on the empty TX FIFO"


# ---------------------------------------------------------------- host/ itself, through the bridge
class SimPort:
    """A serial port for host/emu_host.Bridge inside the simulation: write() keeps a bridge frame,
    read(n) sends it on RsRx at 1 Mbaud and decodes n bytes from RsTx. The host code runs in a
    cocotb bridge thread, as blocking code (cocotb.task.bridge); the simulation runs while it
    waits on read(), so its time.sleep() calls take no simulated time."""

    def __init__(self, dut):
        self.dut, self.frame = dut, b""

    def write(self, data):
        self.frame = bytes(data)

    def read(self, n):
        from cocotb.task import resume
        return bytes(resume(self._xfer)(n))

    async def _xfer(self, n):
        got = []

        async def reader():
            for _ in range(n):
                got.append(await uart_recv(self.dut))
        r = cocotb.start_soon(reader())
        for b in self.frame:
            await uart_send(self.dut, b)
        await r
        return got


def host_modules():
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for p in (root / "host", root / "toolchain"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import bringup
    from emu_host import Bridge, Chip

    def check(what, got, want):           # a failure raises, not sys.exit, so the test reports it
        print(f"{'ok  ' if got == want else 'FAIL'} {what}: {got!r}")
        assert got == want, f"{what}: {got!r}, want {want!r}"
    bringup.check = check
    return bringup, Bridge, Chip


# a cut of layer 6 that the simulation runs in a few minutes; the board runs all of LOOPBACK_CASES
SIM_LOOPBACK = ("UART 2.1 Mbaud", "SPI mode 3, 2.0 MHz", "I2C write, 1 MHz", "I2C register read, NACK (address 0x50)")


@cocotb.test()
async def test_loopback_layer_as_bringup_runs_it(dut):
    """Layer 6 (verification.md §4, F2) with host/bringup.py's own code: layer_loopback through
    emu_host and the bridge, on a cut of its cases, both ways each (engine 0 as P0, then engine 1).
    Every pad stays released throughout (uio_oe 0). Then the negative: the same UART case with
    PIN_CTRL.loopback clear drives the pads, so the uio_oe check is one that can fail (on the
    Basys 3 the two engines would still meet through Pmod JB's pins)."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()   # first: it puts toolchain/ on the path for emu
    from emu.isa import Role
    await start(dut)
    oe = []

    async def watch():
        while True:
            await ClockCycles(dut.clk, 1)
            oe.append(int(dut.u_chip.uio_oe.value))
    w = cocotb.start_soon(watch())
    chip = Chip(Bridge(SimPort(dut)))
    cases = [c for c in bringup.LOOPBACK_CASES if c[2] in SIM_LOOPBACK]
    assert len(cases) == len(SIM_LOOPBACK)
    await bridge(bringup.layer_loopback)(chip, cases, wait=600.0)
    assert oe and not any(oe), "a pad was driven under LOOPBACK"
    n = len(oe)
    name, params, what, words = cases[0]
    res = await bridge(bringup.loopback_case)(chip, name, params, words, (Role.P0, Role.P1), 600.0, False)
    w.cancel()
    assert any(oe[n:]), "without LOOPBACK the transmitter drives its pad"
    assert [r[0] for r in res] == [r[1] for r in res], "through the pads the frame arrives too"


@cocotb.test()
async def test_random_layer_as_bringup_runs_it(dut):
    """Layer 6's random programs with host/bringup.py's own code (layer_random through emu_host
    and the bridge): the first program from each of emu/gen's two families, both parties on the
    chip under LOOPBACK, each engine's RX, r0-r7, FIFO counts, HALTED and VIOL against the model.
    No pad is driven. The board runs a thousand of them."""
    from itertools import count
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    oe = []

    async def watch():
        while True:
            await ClockCycles(dut.clk, 1)
            oe.append(int(dut.u_chip.uio_oe.value))
    w = cocotb.start_soon(watch())
    chip = Chip(Bridge(SimPort(dut)))
    for fam in bringup.FAMILIES:
        seed = next(s for s in count(bringup.RANDOM_SEED)
                    if bringup.FAMILIES[s % 2] == fam and bringup.random_case(s, fam) is not None)
        tally = await bridge(bringup.layer_random)(chip, 1, seed)
        assert tally["programs"] == 1
    w.cancel()
    assert oe and not any(oe), "a pad was driven under LOOPBACK"


@cocotb.test()
async def test_library_layer_as_bringup_runs_it(dut):
    """Layer 6's library cases with host/bringup.py's own code (layer_library through emu_host and
    the bridge), on one of them: LIN, where both parties have host words, both ways. The board
    runs all 15 (co-sim's two-engine cases)."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    await bridge(bringup.layer_library)(chip, ("lin",))


@cocotb.test()
async def test_fuzz_layer_as_bringup_runs_it(dut):
    """Layer 6's fz programs with host/bringup.py's own code (layer_fuzz through emu_host and the
    bridge), on the first two, back to back as on the board: the unit set up over the host port
    (FZ_CTRL's clear and reset, the configuration, the seed slots), both engines under LOOPBACK,
    then each engine's end state and the unit's (findings, LFSR, status, staged message, corpus,
    bitmap) against the model. The first logs a finding, so the second fails unless the reset
    clears it."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    tally = await bridge(bringup.layer_fuzz)(chip, 2)
    assert tally["programs"] == 2 and tally["findings"] > 0


@cocotb.test()
async def test_campaign_layer_as_bringup_runs_it(dut):
    """Demo step 13 with host/bringup.py's own code (campaign_run through emu_host and the
    bridge): emu/fuzz/onchip.py's looping image of the hang device, engine 0 fuzzing engine 1
    under LOOPBACK with no host in the loop, 3 iterations seeded so the second hangs (a fatal
    abort on engine 0, a bus exit on engine 1) and the third runs after it; then the unit against
    the model's run of the same campaign."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    seeds = {0: (bytes(4), 15, False), 1: (bytes([0x5A, 0xC3, 0, 0]), 15, False)}
    r = await bridge(bringup.campaign_run)(chip, "hang", 3, 0xEE, seeds=seeds)
    assert r["diffs"] == [], r["diffs"]
    assert (r["hangs"], r["saves"], r["findings"]) == (1, 3, 3), r


@cocotb.test()
async def test_debug_layer_as_bringup_runs_it(dut):
    """F10 with host/bringup.py's own code (layer_debug through the bridge): the capture log of
    engine 1 on two LOOPBACK library runs (an I2C register read, a UART frame) against the model's
    records; then DBG_HALT on a running engine, readback frozen, and the resumed run ending as the
    model's, NOW at HALT included (100 rounds: the host's DBG_HALT lands within the run here)."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    await bridge(bringup.layer_debug)(chip, 100)


@cocotb.test()
async def test_measure_loop_layer_as_bringup_runs_it(dut):
    """F9 on the chip alone with host/bringup.py's own code (layer_measure_loop through the
    bridge): one description under LOOPBACK, one engine making 3, 40, 400 and 4000 clk pulses with
    its CONDs and the other timing them with COND MEAS, then two response latencies (40 and 400
    clk), both ways; RX, registers and NOW at HALT against the model, which gives them exactly."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    await bridge(bringup.layer_measure_loop)(chip)


@cocotb.test()
async def test_measure_layer_times_a_sources_pulses(dut):
    """F9 (MEASURE L1, demo step 12) with host/bringup.py's own code (layer_measure): a source on
    JB pin 1 makes high pulses of 1, 10 and 100 us (40, 400, 4000 clk); the chip's COND MEAS
    gives each to the cycle."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    widths = [40, 400, 4000]
    cocotb.start_soon(pulse_source(dut, widths))
    got = await bridge(bringup.layer_measure)(chip, 3, [1, 10, 100], 600.0)
    assert got == widths, got


@cocotb.test()
async def test_campaign_external_layer_fuzzes_a_device_on_pmod_jb(dut):
    """Demo step 13 against a device outside the chip, with host/bringup.py's own code
    (campaign_external through the bridge): engine 0 alone runs the external loop image on JB
    pins 1-4 and 7, against a model of fpga/arduino/fuzz_target playing the hang device. 3
    iterations seeded so the second hangs: the device never moves RDY, engine 0 times out (1 ms),
    the unit saves the message pinned and raises CS, and the third iteration runs. The chip's
    corpus then holds the hang input, which reaches the hang device's planted state."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()   # puts the toolchain on the path
    from emu.fuzz.devices import DEVICES
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    frames = []
    cocotb.start_soon(fuzz_target(dut, DEVICES["hang"](), frames))
    seeds = {0: (bytes(4), 15, False), 1: (bytes([0x5A, 0xC3, 0, 0]), 15, False)}
    r = await bridge(bringup.campaign_external)(chip, "hang", 3, 0xEE, seeds=seeds)
    assert r["halted"] and r["curve"][-1][0] == 3 and r["curve"][-1][3] == 3, r
    assert [h for _, h in frames] == [False, True, False], frames
    assert len(r["pinned"]) == 1 and set(r["pinned"]) <= set(r["planted"]), r

FZ_EARLY_PAIR = (60082, 60086)   # host/test_emu_host.py pins these against emu/gen


@cocotb.test()
async def test_src_fz_before_fz_next_reads_0_after_another_program(dut):
    """isa §4.6: before the first fz.next after FZ_CTRL.clear nothing is staged, so src = FZ
    reads 0. fz program 60086 sends src = FZ in its first frame. Run right after 60082, the case
    before it as the board runs them, with no chip reset between, the RTL sent 60082's last
    prefetched byte instead, since neither FZ_CTRL bit reset the stream. Found on the board
    (verification.md §5.8); co-sim can't see it, as every co-sim run starts from a chip reset.
    Fixed by #108 (FZ_CTRL.clear empties the stream). RuntimeError if the first program differs,
    or emu/gen no longer draws the pair (as after #114, when the first was 60085)."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    first, second = FZ_EARLY_PAIR
    for s in (first, second):
        case = bringup.fuzz_case(s)
        if case is None:
            raise RuntimeError(f"emu/gen no longer draws fz program {s}: pick a new pair")
        img, roles, words, t, cfg, seeds, unit = case
        d = await bridge(bringup.both_run)(chip, img, roles, words, t,
                                           before_load=lambda c, cfg=cfg, seeds=seeds: bringup.fz_setup(c, cfg, seeds))
        d += await bridge(bringup.fz_compare)(chip, unit)
        if s == first and d:
            raise RuntimeError(f"fz program {s}, before the one under test, differs: {d}")
    assert d == [], f"fz program {second}: {d}"


# ------------------------------------------- layer 7 against device models on Pmod JB (7b, 7c, 7d)
# A device drives a JB pin open drain through basys3_top's sim_dev_low (FPGA_SIM only), against the
# harness's pull-ups, so a line reads 1 unless the chip or the device pulls it low.
def jb(dut, pin):
    return int(dut.JB.value) >> pin & 1


DEV_LOW = {}   # each model's pulls, by model: sim_dev_low is their OR (a wired AND on the pin)


def pull(dut, who, pin, low):
    """Model `who` pulls JB pin `pin` low, or lets it go. Each model's pulls are its own, so one
    letting go doesn't release another's (two on one I2C bus). They are kept here, not read
    back: a write lands at the end of the time step, so two writes in one step would undo each
    other."""
    m = DEV_LOW.get(who, 0)
    DEV_LOW[who] = m | 1 << pin if low else m & ~(1 << pin)
    v = 0
    for m in DEV_LOW.values():
        v |= m
    dut.sim_dev_low.value = v


async def uart_device(dut, pin, bit, data):
    """A device's 8N1 frames on JB pin `pin`, `bit` clk per bit, once engine 0 runs."""
    await engine0_runs(dut, 20 * bit)
    for byte in data:
        for b in [0] + [(byte >> i) & 1 for i in range(8)] + [1]:
            pull(dut, 'uart', pin, b == 0)
            await ClockCycles(dut.clk, bit)


async def i2c_eeprom(dut, addr, mem, log, sda=0, scl=1):
    """An I2C EEPROM at 7-bit `addr`: START, its address with W, the register (it ACKs both), a
    repeated START, its address with R, then mem[register], mem[register + 1], ... until the
    controller NACKs. Any other address it doesn't ACK. `log` gets ("reg", r) and ("read", r)."""
    def pins():
        v = int(dut.JB.value)
        return v >> sda & 1, v >> scl & 1

    async def tick():
        await ClockCycles(dut.clk, 1)
        return pins()

    async def bit_in():
        """SCL's next high: (SDA, None), or (None, "start"/"stop") if SDA moves while SCL is high."""
        s, c = pins()
        while c:
            s, c = await tick()
        while not c:
            s, c = await tick()
        b = s
        while c:
            s, c = await tick()
            if c and s != b:
                return None, "start" if s == 0 else "stop"
        return b, None

    async def byte_in():
        v = 0
        for _ in range(8):
            b, ev = await bit_in()
            if ev:
                return None, ev
            v = v << 1 | b
        return v, None

    async def ack():                      # SCL is low: hold SDA low through the ninth clock
        pull(dut, 'eeprom', sda, True)
        s, c = pins()
        while not c:
            s, c = await tick()
        while c:
            s, c = await tick()
        pull(dut, 'eeprom', sda, False)

    async def byte_out(v):                # SCL is low; returns whether the controller ACKed
        for i in range(7, -1, -1):
            pull(dut, 'eeprom', sda, not v >> i & 1)
            s, c = pins()
            while not c:
                s, c = await tick()
            while c:
                s, c = await tick()
        pull(dut, 'eeprom', sda, False)
        b, _ = await bit_in()
        return b == 0

    ptr = 0
    while True:
        ps, pc = pins()
        while True:                       # a START: SDA falls while SCL is high
            s, c = await tick()
            if pc and c and ps and not s:
                break
            ps, pc = s, c
        while True:                       # after a START or a repeated START: an address byte
            a, ev = await byte_in()
            if ev == "start":
                continue
            if ev or a >> 1 != addr:
                break
            await ack()
            if a & 1:
                log.append(("read", ptr))
                while await byte_out(mem[ptr % len(mem)]):
                    ptr += 1
                ptr += 1
                break
            r, ev = await byte_in()
            if ev == "start":
                continue
            if ev:
                break
            await ack()
            ptr = r
            log.append(("reg", r))
            _, ev = await byte_in()       # the repeated START (a write's data isn't modelled)
            if ev != "start":
                break


async def spi_flash(dut, ident, log, cs=0, sck=1, mosi=2, miso=3):
    """An SPI flash in mode 0: while CS is low the command byte shifts in on SCK's rising edges;
    for 0x9F (JEDEC ID) it shifts `ident` out on MISO, each bit from a falling edge. MISO is let go
    (1) otherwise. `log` gets each command byte."""
    while True:
        while jb(dut, cs):
            await ClockCycles(dut.clk, 1)
        cmd, n, out, prev = 0, 0, [], jb(dut, sck)
        while not jb(dut, cs):
            await ClockCycles(dut.clk, 1)
            s = jb(dut, sck)
            if s and not prev:
                if n < 8:
                    cmd = cmd << 1 | jb(dut, mosi)
                n += 1
                if n == 8:
                    log.append(cmd)
                    out = [b >> i & 1 for b in ident for i in range(7, -1, -1)] if cmd == 0x9F else []
            elif prev and not s and n >= 8 and out:
                pull(dut, 'flash', miso, out.pop(0) == 0)
            prev = s
        pull(dut, 'flash', miso, False)


async def pulse_source(dut, widths, gap=2000, pin=0):
    """A pulse source on JB pin `pin`, held low, then high for each of `widths` clk in turn, `gap`
    clk apart, once engine 0 runs (a microcontroller's timer output, demo step 12)."""
    pull(dut, "pulse", pin, True)          # low before the run: the line idles low
    await engine0_runs(dut, gap)
    for w in widths:
        pull(dut, "pulse", pin, False)
        await ClockCycles(dut.clk, w)
        pull(dut, "pulse", pin, True)
        await ClockCycles(dut.clk, gap)


async def fuzz_target(dut, dev, log, latency=200, sck=0, mosi=1, miso=2, cs=3, rdy=4):
    """fpga/arduino/fuzz_target as the chip sees it: `dev`, a TableDevice of emu/fuzz/devices.py,
    as an SPI peripheral in mode 0 with a ready line. Per byte: shift it in on SCK's rises, step
    the state, put the reply's MSB on MISO, wait `latency` clk (plus the leak device's delay), and
    move RDY (rise, fall, ...); then shift the reply out, a bit after each SCK fall. A hang state
    never moves RDY again. CS rising ends the frame at once: state 0, RDY low, MISO let go.
    `log` gets each frame's (bytes, hung)."""
    leak = {1: 400, 2: 1200, 3: 2800}      # the sketch's 10, 30, 70 us at 40 MHz
    pull(dut, "fz", rdy, True)
    while True:
        while jb(dut, cs):
            await ClockCycles(dut.clk, 1)
        st, i, got, hung, prev, n, b = 0, 0, [], False, jb(dut, sck), 0, 0
        phase, wait, out = "in", 0, []
        while not jb(dut, cs):
            await ClockCycles(dut.clk, 1)
            s = jb(dut, sck)
            rise, fall = s and not prev, prev and not s
            prev = s
            if phase == "in" and rise:
                b, n = b << 1 | jb(dut, mosi), n + 1
                if n == 8:
                    got.append(b)
                    st = dev.rules.get(st, {}).get(b, dev.default.get(st, 0))
                    if st in dev.halt:
                        hung, phase = True, "dead"
                    else:
                        r = dev.reply.get(st, 0)
                        out = [r >> k & 1 for k in range(7, -1, -1)]
                        pull(dut, "fz", miso, out.pop(0) == 0)
                        phase, wait = "ready", latency + (leak.get(st, 0) if dev.delay else 0)
            elif phase == "ready":
                wait -= 1
                if wait <= 0:
                    pull(dut, "fz", rdy, i % 2 == 1)        # rise for byte 0, fall for byte 1, ...
                    phase, n = "out", 0
            elif phase == "out":
                if rise:
                    n += 1
                elif fall and out:
                    pull(dut, "fz", miso, out.pop(0) == 0)
                if n == 8 and fall:
                    pull(dut, "fz", miso, False)
                    i, n, b, phase = i + 1, 0, 0, "in"
        pull(dut, "fz", rdy, True)
        pull(dut, "fz", miso, False)
        log.append((bytes(got), hung))


async def latency_device(dut, lats, ans=0, req=1):
    """A device that answers each rise of the chip's request on JB pin `req` with a rise on JB pin
    `ans`, `lats` clk later in turn, and lowers it when the request ends (the Arduino peer's
    latency mode). The answer idles low. A request is a rise: before RUN the request pin reads 1
    here (the pull-ups; on the board the divider holds it low), so first it waits for a 0."""
    pull(dut, "latency", ans, True)
    while int(dut.JB.value) >> req & 1:
        await RisingEdge(dut.clk)
    k = 0
    while True:
        while not int(dut.JB.value) >> req & 1:
            await RisingEdge(dut.clk)
        await ClockCycles(dut.clk, lats[k % len(lats)])
        pull(dut, "latency", ans, False)
        while int(dut.JB.value) >> req & 1:
            await RisingEdge(dut.clk)
        pull(dut, "latency", ans, True)
        k += 1


@cocotb.test()
async def test_measure_latency_layer_times_a_devices_answers(dut):
    """F9's response latency with host/bringup.py's own code (layer_measure_latency): a device
    answers the chip's request on JB pin 2 with a rise on JB pin 1, 400, 2000 and 8000 clk later in
    turn; the meter skips the first answer and times the next 3 with COND MEAS."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    lats = [400, 2000, 8000]
    cocotb.start_soon(latency_device(dut, lats))
    got = await bridge(bringup.layer_measure_latency)(chip, 3, [10, 50, 200], 600.0)
    # the first answer (400) isn't timed; each later one is its latency and 1 clk, the device
    # seeing the request a clk after the chip drives it
    assert [g - x for g, x in zip(got, lats[1:] + lats[:1])] == [1, 1, 1], got

@cocotb.test()
async def test_uart_rx_layer_receives_a_devices_bytes(dut):
    """Layer 7b with host/bringup.py's own code (layer_uart_rx): a device sends 4 bytes at 115200
    8N1 on IO0 (JB pin 1) once engine 0 runs, and they arrive in RX."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    data = [0x4A, 0x53, 0x00, 0xFF]
    cocotb.start_soon(uart_device(dut, 0, 347, data))
    assert await bridge(bringup.layer_uart_rx)(chip, 4, 600.0) == data


@cocotb.test()
async def test_i2c_read_layer_reads_an_eeprom(dut):
    """Layer 7c (demo step 8) with host/bringup.py's own code (layer_i2c_read) against an EEPROM
    at 0x50 on IO0 and IO1, open drain against the pull-ups: register 0x10, 2 bytes, with the
    repeated START. Then address 0x51, which no device answers: NACK, and the layer's check fails."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    mem, log = [0xC3 ^ i for i in range(64)], []
    cocotb.start_soon(i2c_eeprom(dut, 0x50, mem, log))
    assert await bridge(bringup.layer_i2c_read)(chip, 0x50, 0x10, 2, 600.0) == mem[0x10:0x12]
    assert log == [("reg", 0x10), ("read", 0x10)]
    try:
        await bridge(bringup.layer_i2c_read)(chip, 0x51, 0x10, 1, 600.0)
    except AssertionError as e:
        assert "the device ACKed" in str(e), e
    else:
        raise AssertionError("no device at 0x51, but layer_i2c_read passed")
    assert log == [("reg", 0x10), ("read", 0x10)]


@cocotb.test()
async def test_spi_jedec_layer_reads_a_flashs_id(dut):
    """Layer 7d (demo step 10) with host/bringup.py's own code (layer_spi_jedec) against an SPI
    flash in mode 0 (CS IO0, SCK IO1, MOSI IO2, MISO IO3) answering a Winbond W25Q128's ID."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    log = []
    cocotb.start_soon(spi_flash(dut, (0xEF, 0x40, 0x18), log))
    assert await bridge(bringup.layer_spi_jedec)(chip, 600.0) == [0xEF, 0x40, 0x18]
    assert log == [0x9F]


# ------------------------------------- F5, F7 and F8: the chip as target and monitor, against models
async def engine0_runs(dut, margin):
    """Until engine 0 starts a run, then `margin` clk. If it is running, that is the next run:
    a layer's load stops it first."""
    while int(dut.u_chip.e0_running.value):
        await ClockCycles(dut.clk, 10)
    while not int(dut.u_chip.e0_running.value):
        await ClockCycles(dut.clk, 10)
    await ClockCycles(dut.clk, margin)


async def i2c_controller(dut, ops, half=200, hold=12, sda=0, scl=1):
    """An I2C controller (a microcontroller) at `half` clk per SCL half period, once engine 0 runs.
    Each op is ("w", addr, data) or ("r", addr, reg, n), the read with a repeated START. Returns
    per op its ACKs (True for each ACK) and, for a read, the bytes; then ("stretched clk", k).
    SDA moves `hold` clk after SCL falls. After letting SCL go it waits for SCL to read 1, as a
    real controller waits out a stretching target, and counts those clk."""
    stretched = [0]

    async def wait(n):
        await ClockCycles(dut.clk, n)

    async def scl_up():
        pull(dut, 'i2c ctl', scl, False)
        await wait(1)
        while not jb(dut, scl):
            stretched[0] += 1
            await wait(1)

    async def bit_out(b):                 # SCL is low
        await wait(hold)
        pull(dut, 'i2c ctl', sda, not b)
        await wait(half - hold)
        await scl_up()
        await wait(half)
        pull(dut, 'i2c ctl', scl, True)

    async def bit_in():
        await wait(hold)
        pull(dut, 'i2c ctl', sda, False)
        await wait(half - hold)
        await scl_up()
        await wait(half // 2)
        b = jb(dut, sda)
        await wait(half - half // 2)
        pull(dut, 'i2c ctl', scl, True)
        return b

    async def byte_out(v):
        for i in range(7, -1, -1):
            await bit_out(v >> i & 1)
        return await bit_in() == 0

    async def byte_in(ack):
        v = 0
        for _ in range(8):
            v = v << 1 | await bit_in()
        await bit_out(0 if ack else 1)
        return v

    async def start(repeated):
        if repeated:                      # SCL is low: SDA up, then SCL up
            await wait(hold)
            pull(dut, 'i2c ctl', sda, False)
            await wait(half - hold)
            await scl_up()
            await wait(half)
        pull(dut, 'i2c ctl', sda, True)
        await wait(half)
        pull(dut, 'i2c ctl', scl, True)

    async def stop():                     # SCL is low
        await wait(hold)
        pull(dut, 'i2c ctl', sda, True)
        await wait(half - hold)
        await scl_up()
        await wait(half)
        pull(dut, 'i2c ctl', sda, False)
        await wait(4 * half)

    await engine0_runs(dut, 20 * half)
    out = []
    for op in ops:
        await start(False)
        if op[0] == "w":
            _, addr, data = op
            acks = [await byte_out(addr << 1)]
            if acks[0]:                   # a real controller stops at a NACK
                for b in data:
                    acks.append(await byte_out(b))
                    if not acks[-1]:
                        break
            out.append((acks,))
        else:
            _, addr, reg, n = op
            acks, got = [await byte_out(addr << 1)], []
            if acks[0]:
                acks.append(await byte_out(reg))
                await start(True)
                acks.append(await byte_out(addr << 1 | 1))
                if acks[-1]:
                    got = [await byte_in(i < n - 1) for i in range(n)]
            out.append((acks, got))
        await stop()
    dut._log.info(f"i2c_controller: SCL held low by a target for {stretched[0]} clk")
    out.append(("stretched clk", stretched[0]))
    return out


async def spi_controller(dut, data, half=20, cs=0, sck=1, mosi=2, miso=3):
    """An SPI controller in mode 0 at `half` clk per SCK half period: once engine 0 runs, one CS
    frame of `data`; returns the MISO bytes. SCK is held low from the start (its idle level)."""
    pull(dut, 'spi ctl', sck, True)
    await engine0_runs(dut, 40 * half)
    pull(dut, 'spi ctl', cs, True)
    await ClockCycles(dut.clk, half)
    got = []
    for v in data:
        r = 0
        for i in range(7, -1, -1):
            pull(dut, 'spi ctl', mosi, not v >> i & 1)
            await ClockCycles(dut.clk, half)
            pull(dut, 'spi ctl', sck, False)
            r = r << 1 | jb(dut, miso)
            await ClockCycles(dut.clk, half)
            pull(dut, 'spi ctl', sck, True)
        got.append(r)
    await ClockCycles(dut.clk, half)
    pull(dut, 'spi ctl', cs, False)
    pull(dut, 'spi ctl', mosi, False)
    return got


async def watch_oe(dut, seen):
    """Every uio_oe value other than 0 while the test runs: a monitor drives nothing."""
    while True:
        await ClockCycles(dut.clk, 1)
        v = int(dut.uio_oe.value)
        if v:
            seen.add(v)


@cocotb.test()
async def test_i2c_target_layers_take_a_write_and_serve_a_register_read(dut):
    """F5 with host/bringup.py's own code against an I2C controller model at 100 kHz:
    i2c-target ACKs a 2-byte write to 0x5A, every byte, and the bytes arrive in RX; a write to 0x5B
    isn't ACKed. Then i2c-target-read ACKs a read of register 0x0F with a repeated START and
    serves 68 A5, and the register number arrives in RX. The chip never holds SCL low
    (isa §4.3: it never stretches as a target)."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    ctl = cocotb.start_soon(i2c_controller(dut, [("w", 0x5B, [0x99, 0x98]), ("w", 0x5A, [0x12, 0x34])]))
    assert await bridge(bringup.layer_i2c_target)(chip, 0x5A, 2, 600.0) == [0x12, 0x34]
    got = await ctl
    assert got == [([False],), ([True, True, True],), ("stretched clk", 0)], got
    ctl = cocotb.start_soon(i2c_controller(dut, [("r", 0x5A, 0x0F, 2)]))
    assert await bridge(bringup.layer_i2c_target_read)(chip, 0x5A, 600.0) == 0x0F
    got = await ctl
    assert got == [([True, True, True], list(bringup.I2C_TARGET_VALUES)), ("stretched clk", 0)], got


@cocotb.test()
async def test_spi_target_layer_answers_a_frame(dut):
    """F7 with host/bringup.py's own code against an SPI controller model (mode 0, 1 MHz): the chip
    answers 5E A5 3C 81 on MISO, and the MOSI bytes arrive in RX."""
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    data = [0x9F, 0x01, 0x80, 0x7E]
    ctl = cocotb.start_soon(spi_controller(dut, data))
    assert await bridge(bringup.layer_spi_target)(chip, 600.0) == data
    assert await ctl == list(bringup.SPI_TARGET_REPLY)


async def monitor_case(dut, link, n, models):
    from cocotb.task import bridge
    bringup, Bridge, Chip = host_modules()
    await start(dut)
    chip = Chip(Bridge(SimPort(dut)))
    oe = set()
    cocotb.start_soon(watch_oe(dut, oe))
    tasks = [cocotb.start_soon(m) for m in models]
    words = await bridge(bringup.layer_monitor)(chip, link, n, 600.0)
    assert oe == set(), f"the monitor drove JB: uio_oe {sorted(oe)}"
    return words, tasks


@cocotb.test()
async def test_monitor_layer_follows_a_uart_link(dut):
    """F8, UART: a device sends 4 bytes on IO0 and the chip, as MON, reads the same 4, driving nothing."""
    data = [0x4A, 0x53, 0x00, 0xFF]
    words, _ = await monitor_case(dut, "uart", 4, [uart_device(dut, 0, 347, data)])
    assert words == data


@cocotb.test()
async def test_monitor_layer_follows_an_spi_link(dut):
    """F8, SPI: a controller model reads a flash model's JEDEC ID and the chip, as MON, sees each
    byte as (MISO << 8) | MOSI, driving nothing."""
    log = []
    words, (ctl, _) = await monitor_case(dut, "spi", 4, [spi_controller(dut, [0x9F, 0, 0, 0]),
                                                         spi_flash(dut, (0xEF, 0x40, 0x18), log)])
    assert await ctl == [0xFF, 0xEF, 0x40, 0x18] and log == [0x9F]
    assert words == [0xFF9F, 0xEF00, 0x4000, 0x1800]


@cocotb.test()
async def test_monitor_layer_follows_an_i2c_register_read(dut):
    """F8, I2C: a controller model reads 2 bytes of register 0x10 from an EEPROM model at 0x50 and
    the chip, as MON, sees the register number and the two bytes, driving nothing."""
    mem, log = [0xC3 ^ i for i in range(64)], []
    words, (ctl, _) = await monitor_case(dut, "i2c", 3, [i2c_controller(dut, [("r", 0x50, 0x10, 2)]),
                                                         i2c_eeprom(dut, 0x50, mem, log)])
    assert (await ctl)[0] == ([True, True, True], mem[0x10:0x12])
    assert words == [0x10] + mem[0x10:0x12]
