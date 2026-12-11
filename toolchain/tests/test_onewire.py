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
    """Rule cross-check: at 2% the compiler accepts 1-Wire down to 2 cycles per µs (T1-sample:
    at 1 the 6 µs sub-bits, 6 cycles, leave P//2 = 3, no more than drift, QUANT and ISSUE), and
    that clock runs clean with the full 2% drift at every sub-cycle phase, in every role
    assignment."""
    us = smallest_us(20000)
    assert us == 2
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


def controller(t: dict, us: int = 10):
    """A controller written apart from the library, with a real one's timings (µs, in `t`): reset
    low 480 µs, presence sampled `pres` µs after the release and the first slot `rsth` µs after
    that sample; a 1 written as `w1` µs low, a 0 as
    `w0` µs low, each slot `wslot` µs from fall to fall; a read as `r_low` µs low, sampled `r_at`
    µs after the fall, `rslot` µs from fall to fall. It pushes the presence sample (0: present),
    then each byte it reads, then resets the bus again before it waits for data.

    Its times are chains of 1 µs sub-bits, as the chip's 8 profiles can't hold them all. It runs
    only as the controller, so only its own role's timing is checked: it reads DQ back in its own
    XFERs from ONES, where a device may hold DQ low."""
    d = Description("ow_other", parties=("ctl", "dev"))
    dq = d.line("dq", "od", owner="shared", idle=1)
    q = d.profile("Q", nom=us)                                # 1 µs
    gap = d.profile("GAP", nom=us, min=0, max=INF)            # 1 µs of recovery to the next fall
    rstl = d.profile("RSTL", nom=480 * us, min=0, max=INF)
    rsth = d.profile("RSTH", nom=(t["rsth"] - 1) * us)       # after the 1 µs presence sample

    def run(src: str, n: int, dst: str = "discard") -> None:
        while n > 0:
            k = min(n, 16)
            d.xfer(k, dq, owner="ctl", prof=q, src=src, dst=dst)
            n -= k

    def sample(at: int) -> None:
        """Released from now on; DQ read back in the sub-bit that starts `at` µs from now."""
        run("ones", at)
        run("ones", 1, dst="r3")

    d.label("frame")
    d.cond("fall", dq, owner="ctl", prof=gap)
    d.cond("rise", dq, owner="ctl", prof=rstl)
    sample(t["pres"])
    d.hold(dq, 1, owner="ctl", prof=rsth)
    with d.only("ctl"):
        d.push("r3")
        d.pop("r0")
    d.li("r1", 8)
    d.label("wbit")
    with d.only("ctl"):
        d.alu("and", "r2", "r0", 1)
        d.alu("xor", "r2", "r2", 1)
        d.alu("sub", "r2", "r2", 1)                # r2: all 1s for a 1, all 0s for a 0
    d.cond("fall", dq, owner="ctl", prof=gap)
    run("zero", t["w1"])
    run("r2", t["w0"] - t["w1"])
    run("ones", t["wslot"] - 1 - t["w0"])
    with d.only("ctl"):
        d.alu("shr", "r0", "r0", 1)
    d.alu("sub", "r1", "r1", 1)
    d.br("wbit", cond="nz", reg="r1")
    d.li("r4", 8)
    d.label("rbyte")
    d.li("r1", 8)
    d.label("rbit")
    d.cond("fall", dq, owner="ctl", prof=gap)
    run("zero", t["r_low"])
    sample(t["r_at"] - t["r_low"])
    run("ones", t["rslot"] - 1 - t["r_at"] - 1)
    with d.only("ctl"):
        d.alu("and", "r3", "r3", 1)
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
    return compile_desc(d, check_timing=False, check_levels=False)


CONTROLLERS = {
    # Arduino's OneWire library: reset 480/70/410; write 10 or 65 low, 70 µs slots (its 1 is
    # 65 µs, shorter than this structure allows); read 3 low, sampled at 13, 66 µs slots
    "arduino": dict(pres=70, rsth=410, w1=10, w0=65, wslot=70, r_low=3, r_at=13, rslot=66),
    # Maxim's application note 126, standard speed: write 6 or 60 low, 70 µs; read 6 low, sampled at 15
    "an126": dict(pres=70, rsth=410, w1=6, w0=60, wslot=70, r_low=6, r_at=15, rslot=70),
    # tighter than any of them: 64 µs slots, the shortest the library device follows on a clock
    # 2% slow (63 µs on a nominal one)
    "tight": dict(pres=70, rsth=410, w1=6, w0=60, wslot=64, r_low=3, r_at=13, rslot=64),
}


@pytest.mark.parametrize("dev_clock", [(1, 1), (49, 50)], ids=["dev-nominal", "dev-2pct-slow"])
@pytest.mark.parametrize("name", list(CONTROLLERS))
def test_the_library_device_answers_real_controller_timings(name, dev_clock):
    """Interop: the library's device and monitor against a controller written apart, with a real
    controller's timings and slot lengths (`CONTROLLERS`). The device reads the command, its ROM
    goes out on the wire, and the controller's own samples read it back. At the sign-off clock
    (40 cycles per µs): the device's instructions between slots take fixed cycles, so a slower
    clock leaves it less of each slot."""
    us = 40
    other = controller(CONTROLLERS[name], us)
    lib = compile_desc(get("onewire").build(us=us))
    s = System([EngineSpec(other, Role.P0), EngineSpec(lib, Role.P1, clock=dev_clock),
                EngineSpec(lib, Role.MON, clock=dev_clock)])
    s.host_push(0, [READ_ROM])
    t = s.run(4_000_000)
    assert t.quiescent
    for i in (1, 2):
        assert not t.engines[i].events, f"engine {i}: {t.engines[i].events}"
    assert t.engines[0].rx == [0] + ROM + [0]     # present, the ROM, present again
    assert t.engines[1].rx == [READ_ROM]
    assert t.engines[2].rx == [READ_ROM] + ROM


def low_pulses(t, us):
    """(fall, rise) tick pairs of DQ's low pulses, from its edges (DQ idles high). A release
    shorter than 1 µs is below a real bus's rise time, so it joins the pulses on either side; the
    longest such release is returned too."""
    e = t.wire_edges[0]
    pulses, longest = [], 0
    for f, r in zip(e[0::2], e[1::2]):
        if pulses and f - pulses[-1][1] < us:
            longest = max(longest, f - pulses[-1][1])
            pulses[-1] = (pulses[-1][0], r)
        else:
            pulses.append((f, r))
    return pulses, longest


def test_the_wire_meets_the_datasheet_at_40mhz():
    """An oracle off the wire, independent of the description: one Read ROM at 40 cycles per µs
    with the device 2% slow, every pulse against the 1-Wire standard-speed limits (µs): reset low
    >= 480; presence 15-60 after the release, 60-240 long, covering 60-75 where controllers sample;
    write 1 low 1-15, write 0 low 60-120; a read's 0 low >= 15 from the fall and a read's 1 low
    1-15; every slot >= 60 µs plus >= 1 µs of recovery."""
    us = 40
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("onewire").build(us=us), perm, {"ctl": [READ_ROM]}, clocks={1: (49, 50), 2: (49, 50)},
                  max_ticks=2_000_000)
    assert_clean(t, perm, [[READ_ROM]], ROM)
    merged, longest = low_pulses(t, us)
    assert longest <= 3 * us // 4          # the read slot's 0.5 µs release, at most 0.75 µs
    pulses = [((f / us), (r - f) / us) for f, r in merged]
    reset, presence, slots = pulses[0], pulses[1], pulses[2:]
    assert reset[1] >= 480
    released = reset[0] + reset[1]
    assert 15 <= presence[0] - released <= 60 and 60 <= presence[1] <= 240
    assert presence[0] - released <= 60 <= 75 <= presence[0] + presence[1] - released
    bits = [b >> i & 1 for b in [READ_ROM] for i in range(8)] + [b >> i & 1 for b in ROM for i in range(8)]
    assert len(slots) == len(bits)
    for k, ((fall, low), bit) in enumerate(zip(slots, bits)):
        if k < 8:   # written
            assert (1 <= low <= 15) if bit else (60 <= low <= 120), (k, bit, low)
        else:       # read: a 0 is one low pulse from the fall, held past 15 µs
            assert (1 <= low <= 15) if bit else low >= 15, (k, bit, low)
        if k + 1 < len(slots):
            nxt = slots[k + 1][0]
            assert nxt - fall >= 61 and nxt - (fall + low) >= 1, (k, nxt - fall)


def test_every_onewire_space_point_compiles():
    spec = get("onewire")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))


def test_a_byte_count_of_0_is_refused():
    """wbytes = 0 would wrap the 16-bit count to 65536 bytes (review #133)."""
    with pytest.raises(ValueError, match="wbytes"):
        get("onewire").build(wbytes=0)
