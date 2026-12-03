"""The 1-Wire library protocol (emu/protocols/onewire.py): reset and presence, write slots and
read slots, in every role assignment, at 2% drift, with no device on the bus, and against a
controller with other timings.

A transaction: reset, the controller's `wbytes` bytes (Read ROM: 0x33), the device's `rbytes`
ROM bytes. The device and a monitor push the written bytes; the controller and a monitor push
the read bytes, and NOPRES when nobody answered the reset."""
import itertools

import pytest

from emu.compiler import CompileError, compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.model.system import EngineSpec, System
from emu.protocols import get, run_roles
from emu.protocols.onewire import NOPRES, READ_ROM, crc8, default_rom

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
US = 4                                      # cycles per µs: a 4 MHz clock keeps the runs short
ROM = list(default_rom())


def rx_of(role, writes, reads, present=True):
    """RX per role for transactions, each its written bytes (writes[k]) then `reads`."""
    out = []
    for wr in writes:
        if role == Role.P0:
            out += ([] if present else [NOPRES]) + reads
        elif role == Role.P1:
            out += wr
        else:
            out += ([] if present else [NOPRES]) + wr + reads
    return out


def assert_clean(t, perm, writes, reads, present=True):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == rx_of(role, writes, reads, present), f"engine {i} ({role.name})"


def test_crc8_matches_maxims_example():
    """Maxim application note 27's example ROM: CRC 0xA2. The default ROM carries its own CRC."""
    assert crc8([0x02, 0x1C, 0xB8, 0x01, 0x00, 0x00, 0x00]) == 0xA2
    assert crc8(ROM[:7]) == ROM[7] and crc8(ROM) == 0


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_read_rom_all_role_permutations(perm):
    t = run_roles(get("onewire").build(us=US), perm, {"ctl": [READ_ROM, READ_ROM]})
    assert t.quiescent
    assert_clean(t, perm, [[READ_ROM]] * 2, ROM)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_read_rom_drift_within_tolerance(ctl_fast, phase):
    """The controller 2% faster or slower than the device and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(get("onewire").build(us=US), perm, {"ctl": [READ_ROM]}, clocks=clocks,
                  phases={1: phase, 2: phase}, max_ticks=2_000_000)
    assert_clean(t, perm, [[READ_ROM]], ROM)


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_skip_rom_and_two_bytes_back(perm):
    """Two written bytes (Skip ROM 0xCC, Read Scratchpad 0xBE) and two read back (a DS18B20's
    temperature at power-up, 85 °C = 0x0550, LSB first), against a device 2% slow."""
    vals = (0x50, 0x05)
    desc = get("onewire").build(us=US, wbytes=2, rbytes=2, rom=vals)
    dev = perm.index(Role.P1)
    t = run_roles(desc, perm, {"ctl": [0xCC, 0xBE, 0xCC, 0xBE]}, clocks={dev: (49, 50)})
    assert_clean(t, perm, [[0xCC, 0xBE]] * 2, list(vals))


@pytest.mark.parametrize("perm", [(Role.P0, Role.MON), (Role.MON, Role.P0), (Role.P0,)],
                         ids=lambda p: "-".join(r.name for r in p))
def test_no_device_answers(perm):
    """Nobody pulls DQ low for presence: the controller and a monitor push NOPRES, and every read
    slot reads 1s (0xFF), as on a real bus with nothing on it."""
    t = run_roles(get("onewire").build(us=US), perm, {"ctl": [READ_ROM]})
    assert t.quiescent
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        want = [NOPRES] + ([] if role == Role.P0 else [READ_ROM]) + [0xFF] * 8
        assert et.rx == want, f"engine {i} ({role.name})"


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P1)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. A monitor with
    the device and no controller hears nothing and pushes nothing."""
    t = run_roles(get("onewire").build(us=US), perm, {"ctl": [READ_ROM]}, phases={1: 1})
    assert t.quiescent
    if Role.P0 not in perm:
        assert all(not et.rx and not et.events for et in t.engines)
        return
    if Role.P1 not in perm:
        assert_clean(t, perm, [[READ_ROM]], [0xFF] * 8, present=False)
        return
    assert_clean(t, perm, [[READ_ROM]], ROM)


def smallest_us(ppm):
    for us in range(1, 20):
        try:
            compile_desc(get("onewire").build(us=us, tolerance_ppm=ppm))
            return us
        except CompileError:
            pass
    raise AssertionError("no clock compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_slowest_clock_the_compiler_accepts_runs_clean_at_2pct(perm):
    """Rule cross-check: at 2% the compiler accepts 1-Wire down to 4 cycles per µs (T1-sample:
    at 3 the read pulse's 3 µs sub-bits, 9 cycles, leave P//2 = 4, no more than drift, QUANT and
    ISSUE), and that clock runs clean with the full 2% drift at every sub-cycle phase, in every
    role assignment."""
    us = smallest_us(20000)
    assert us == 4
    ctl = perm.index(Role.P0)
    for ctl_fast, phase in itertools.product((True, False), range(2)):
        fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
        clocks = {i: fast if i == ctl else slow for i in range(3)}
        t = run_roles(get("onewire").build(us=us), perm, {"ctl": [READ_ROM]}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != ctl}, max_ticks=2_000_000)
        assert_clean(t, perm, [[READ_ROM]], ROM)


def test_at_40mhz_with_drift():
    """The sign-off clock (us = 40): one Read ROM, the device and the monitor 2% slow."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("onewire").build(), perm, {"ctl": [READ_ROM]}, clocks={1: (49, 50), 2: (49, 50)},
                  phases={1: 1, 2: 1}, max_ticks=1_000_000)
    assert_clean(t, perm, [[READ_ROM]], ROM)


def arduino_controller(us: int = US) -> Description:
    """A controller written apart from the library, with the Arduino OneWire library's timings:
    reset low 480 µs, presence sampled 70 µs after the release, 410 µs more; a 1 written as 10 µs
    low and 55 µs high, a 0 as 65 µs low and 5 µs high; a read as 3 µs low, sampled 13 µs after
    the fall, then 53 µs. Its device steps are only what it samples, so the device sends ONES
    in them. It pushes the presence sample (0: present), then each byte it reads."""
    d = Description("ow_arduino", parties=("ctl", "dev"))
    dq = d.line("dq", "od", owner="shared", idle=1)
    gap = d.profile("GAP", nom=16 * us, min=0, max=INF)
    rstl = d.profile("RSTL", nom=480 * us, min=0, max=INF)
    t60 = d.profile("T60", nom=60 * us)
    t20 = d.profile("T20", nom=20 * us)
    t410 = d.profile("T410", nom=400 * us)
    t5 = d.profile("T5", nom=5 * us)
    t3 = d.profile("T3", nom=3 * us)
    d.label("frame")
    d.cond("fall", dq, owner="ctl", prof=gap)
    d.cond("rise", dq, owner="ctl", prof=rstl)
    d.hold(dq, 1, owner="ctl", prof=t60)
    d.xfer(1, dq, owner="dev", prof=t20, src="ones", dst="r3")   # sampled at 70 µs
    d.hold(dq, 1, owner="ctl", prof=t410)
    with d.only("ctl"):
        d.push("r3")
    with d.only("ctl"):
        d.pop("r0")
    d.li("r1", 8)
    d.label("wbit")
    with d.only("ctl"):
        # 13 sub-bits of 5 µs: a 1 is low for 2 (0xFFFC), a 0 for all 13
        d.alu("and", "r2", "r0", 1)
        d.alu("xor", "r2", "r2", 1)
        d.alu("sub", "r2", "r2", 1)
        d.alu("shl", "r2", "r2", 2)
        d.alu("shr", "r0", "r0", 1)
    d.cond("fall", dq, owner="ctl", prof=gap)
    d.xfer(13, dq, owner="ctl", prof=t5, src="r2")
    d.xfer(1, dq, owner="ctl", prof=t5, src="ones")
    d.alu("sub", "r1", "r1", 1)
    d.br("wbit", cond="nz", reg="r1")
    d.li("r4", 8)
    d.label("rbyte")
    d.li("r1", 8)
    d.label("rbit")
    d.cond("fall", dq, owner="ctl", prof=gap)
    d.xfer(1, dq, owner="ctl", prof=t3, src="zero")
    d.xfer(1, dq, owner="ctl", prof=t20, src="ones", dst="r3")   # released 3-23 µs: read at 13 µs
    d.xfer(1, dq, owner="dev", prof=t60, src="ones")
    with d.only("ctl"):
        d.alu("shl", "r3", "r3", 7)
        d.alu("shr", "r5", "r5", 1)
        d.alu("or", "r5", "r5", "r3")
    d.alu("sub", "r1", "r1", 1)
    d.br("rbit", cond="nz", reg="r1")
    with d.only("ctl"):
        d.push("r5")
    d.alu("sub", "r4", "r4", 1)
    d.br("rbyte", cond="nz", reg="r4")
    d.br("frame")
    return d


def test_the_library_device_answers_a_controller_with_arduino_timings():
    """Interop: the library's device and monitor against a controller written with other timings
    (arduino_controller). The device reads the command, its ROM goes out on the wire, and the
    controller's samples of the read slots (13 µs after each fall) read it back."""
    ard = compile_desc(arduino_controller())
    lib = compile_desc(get("onewire").build(us=US))
    s = System([EngineSpec(ard, Role.P0), EngineSpec(lib, Role.P1, clock=(49, 50)), EngineSpec(lib, Role.MON)])
    s.host_push(0, [READ_ROM])
    t = s.run(400_000)
    assert t.quiescent
    for i in (1, 2):
        assert not t.engines[i].events, f"engine {i}: {t.engines[i].events}"
    # present, the ROM as it sampled it, and present again: it resets the bus before it waits
    # for its next byte, unlike the library's controller
    assert t.engines[0].rx == [0] + ROM + [0]
    assert t.engines[1].rx == [READ_ROM]
    assert t.engines[2].rx == [READ_ROM] + ROM


def test_every_onewire_space_point_compiles():
    spec = get("onewire")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
