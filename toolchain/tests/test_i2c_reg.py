"""The I2C register read (emu/protocols/i2c_reg.py) in every role, at 2% drift.

A transaction: START, the address with W, the register number, a repeated START, the address with
R, then `data_bytes` bytes from the target, the controller ACKing each but the last, then STOP.
The target serves `values` (compiled in) and tells its host which register was asked for. On a
NACKed address the controller pushes NACK (0x100) and STOPs."""
import random

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.protocols import get, run_roles
from emu.protocols.i2c_reg import NACK, values_for

from descs import BASE, perm_id, PERMS, shortest, SLOW

SDA, SCL = 0, 1
SPEC = get("i2c_reg")


def params(**kw):
    return {**SPEC.defaults, **kw}


def data(n=2, seed=1, **kw):
    return SPEC.payload(random.Random(seed), n, **params(**kw))


def regs(p):
    return p["ctl"][1::3]                      # each transaction: address W, the register, address R


def want(role, p, **kw):
    vals = values_for(**params(**kw))
    if role == Role.P0:
        return vals * len(regs(p))
    if role == Role.P1:
        return regs(p)
    return [w for r in regs(p) for w in [r] + vals]


def assert_clean(t, perm, p, **kw):
    assert t.quiescent
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == want(role, p, **kw), f"engine {i} ({role.name})"


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_i2c_reg_all_role_permutations(perm):
    p = data()
    assert_clean(run_roles(SPEC.build(), perm, p), perm, p)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_i2c_reg_drift_within_tolerance(ctl_fast, phase):
    perm = (Role.P0, Role.P1, Role.MON)
    p = data(n=2, seed=phase, data_bytes=2)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(SPEC.build(data_bytes=2), perm, p, clocks=clocks, phases={1: phase, 2: 3 - phase})
    assert_clean(t, perm, p, data_bytes=2)


def shortest_half_period(ppm):
    return shortest(lambda H: SPEC.build(half_cycles=H, tolerance_ppm=ppm), 2, 120, "half period")


def test_i2c_reg_at_the_shortest_half_period_runs_clean_at_2pct():
    """The rule cross-check: the shortest H the compiler accepts runs clean at 2% drift."""
    H = shortest_half_period(20000)
    perm = (Role.P0, Role.P1, Role.MON)
    for clocks in ({0: BASE, 1: SLOW, 2: SLOW}, {0: SLOW, 1: BASE, 2: BASE}):
        p = data(n=2)
        t = run_roles(SPEC.build(half_cycles=H), perm, p, clocks=clocks)
        assert_clean(t, perm, p)


def test_a_repeated_start_and_the_last_byte_nacked_on_the_wire():
    """Between the register number and the read address SDA falls while SCL is high with no STOP
    before it (a repeated START); the controller NACKs the last byte (SDA high at its 9th SCL rise)."""
    p = data(n=1)
    t = run_roles(SPEC.build(), (Role.P0, Role.P1), p)
    sda, scl = t.wire_edges[SDA], t.wire_edges[SCL]
    level = lambda edges, tick: 1 ^ (sum(e <= tick for e in edges) & 1)   # both lines idle at 1
    starts = [e for e in sda if level(sda, e) == 0 and level(scl, e) == 1]
    stops = [e for e in sda if level(sda, e) == 1 and level(scl, e) == 1]
    assert len(starts) == 2 and len(stops) == 1 and starts[1] < stops[0]
    rises = scl[1::2]                                       # SCL idles high: odd edges rise
    bits = "".join(str(level(sda, r)) for r in rises)
    byte = lambda v: f"{v:08b}"
    A, reg = SPEC.defaults["address"], p["ctl"][1]
    # address W, ACK; the register, ACK; SCL rising with SDA high for the repeated START; address
    # R, ACK; the value, NACK; SCL rising with SDA low for the STOP
    assert bits == (byte(A << 1) + "0" + byte(reg) + "0" + "1" + byte(A << 1 | 1) + "0"
                    + byte(values_for(**params())[0]) + "1" + "0")


# ---- the review of the register read: what a real device on the other end needs
A = SPEC.defaults["address"]
LD = SPEC.defaults["ldelay"]
HOSTS = {   # one transaction then a good one: a NACK at the write address, at the read address
    "ack": [A << 1, 0x05, A << 1 | 1, A << 1, 0x06, A << 1 | 1],
    "nack_w": [0x11 << 1, 0x05, 0x11 << 1 | 1, A << 1, 0x06, A << 1 | 1],
    "nack_r": [A << 1, 0x05, 0x11 << 1 | 1, A << 1, 0x06, A << 1 | 1],
}


def level(edges, tick):
    return 1 ^ (sum(e <= tick for e in edges) & 1)        # both lines idle at 1


@pytest.mark.parametrize("case", HOSTS)
def test_sda_moves_only_ldelay_after_scl_falls(case):
    """I2C's data hold: with SCL low, SDA moves at least `ldelay` (300 ns by default) after SCL fell,
    on every path, the STOP's SDA fall included (it came 2 cycles after SCL fell)."""
    t = run_roles(SPEC.build(), (Role.P0, Role.P1), {"ctl": HOSTS[case], "tgt": []})
    sda, scl = t.wire_edges[SDA], t.wire_edges[SCL]
    early = [(e, e - max(f for f in scl if f <= e)) for e in sda if level(scl, e) == 0]
    assert [x for x in early if x[1] < LD] == []


@pytest.mark.parametrize("case", HOSTS)
def test_every_role_on_a_nack_and_the_next_transaction(case):
    """The controller pushes NACK for the failed transaction; the target has the register numbers
    it got (both, on a NACKed read address); MON pushes what it saw, its failed transaction marked
    by a BUS event."""
    vals = values_for(**params())
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(SPEC.build(), perm, {"ctl": HOSTS[case], "tgt": []})
    assert t.quiescent
    want = {
        "ack": ([*vals, *vals], [0x05, 0x06], [0x05, *vals, 0x06, *vals], set()),
        "nack_w": ([NACK, *vals], [0x06], [0x06, *vals], {"BUS"}),
        "nack_r": ([NACK, *vals], [0x05, 0x06], [0x05, 0x06, *vals], {"BUS"}),
    }[case]
    assert [t.engines[i].rx for i in range(3)] == list(want[:3])
    assert not t.engines[0].events and not t.engines[1].events
    assert {e.kind for e in t.engines[2].events} == want[3]


def test_a_controller_reading_fewer_bytes_than_the_target_serves():
    """An MCU reading one byte from a target that serves two: the target sees the NACK and waits for
    the STOP instead of sending its second byte (0x25: its first bit, 0, would hold SDA low through
    the STOP), so the next transaction goes through."""
    from emu.model.system import EngineSpec, System
    ctl = compile_desc(SPEC.build(data_bytes=1))
    tgt = compile_desc(SPEC.build(data_bytes=2, values=(0x68, 0x25)))
    s = System([EngineSpec(ctl, Role.P0), EngineSpec(tgt, Role.P1)])
    s.host_push(0, HOSTS["ack"])
    t = s.run(500_000)
    assert t.quiescent and t.engines[0].rx == [0x68, 0x68] and t.engines[1].rx == [0x05, 0x06]
    assert not t.engines[0].events and not t.engines[1].events


def scl_fall(build, k):
    """The tick of SCL's k-th fall in a clean run."""
    t = run_roles(build, (Role.P0, Role.P1), {"ctl": HOSTS["ack"][:3], "tgt": []})
    return t.wire_edges[SCL][0::2][k]


@pytest.mark.parametrize("stretch", [True, False])
def test_a_target_that_stretches_scl(stretch):
    """A real target may hold SCL low (clock stretching): here for 200 cycles, in the data byte's
    third bit. With `stretch` (the default) the controller waits for SCL to rise; without it, it
    clocks on and reads a wrong byte, with no event."""
    from emu.model.system import EngineSpec, Glitch, System
    b = SPEC.build(stretch=stretch)
    at = scl_fall(b, 31) + 1                       # 9 + 9 + 1 + 9 falls, then 3 bits in
    s = System([EngineSpec(compile_desc(b), r) for r in (Role.P0, Role.P1)], glitches=[Glitch(SCL, at, 200, 0)])
    s.host_push(0, HOSTS["ack"][:3])
    t = s.run(500_000)
    assert (t.engines[0].rx == values_for(**params())) == stretch


def test_a_glitch_on_the_idle_bus_costs_no_transaction():
    """As for the write: an SDA low pulse on the idle bus is a START and a STOP no controller made;
    the address XFER bus-exits on the flags and the target re-syncs on the real START."""
    from emu.model.system import EngineSpec, Glitch, System
    img = compile_desc(SPEC.build())
    s = System([EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)], glitches=[Glitch(SDA, 500, 30, 0)])
    s.host_push(0, HOSTS["ack"], at_tick=2000)
    t = s.run(500_000)
    vals = values_for(**params())
    assert t.engines[0].rx == vals * 2 and t.engines[1].rx == [0x05, 0x06]


def test_a_late_host_one_word_at_a_time():
    """The register and the read address come from TX inside XFERs the controller clocks, so a POP
    stall there holds SCL low, which I2C allows; the target follows it."""
    from emu.model.system import EngineSpec, System
    img = compile_desc(SPEC.build())
    s = System([EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)])
    for k, w in enumerate(HOSTS["ack"]):
        s.host_push(0, [w], at_tick=1000 + 1500 * k)
    t = s.run(500_000)
    vals = values_for(**params())
    assert t.engines[0].rx == vals * 2 and t.engines[1].rx == [0x05, 0x06]
    assert all(not et.events for et in t.engines)


def mcu_controller(tlow, n=1, H=20):
    """An MCU-like controller (not the library's): the register read with its STOP keeping SCL low
    for `tlow` in all, SDA low a quarter in. Only P0 runs it; the lines and lane are the library's."""
    from emu.desc import Description
    from emu.isa import INF
    d = Description("mcu", parties=("ctl", "tgt"), tolerance_ppm=20000)
    sda = d.line("sda", "od", owner="shared", idle=1)
    scl = d.line("scl", "od", owner="ctl", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, ldelay=12, stretch=True)
    half, wait = d.profile("HALF", nom=H, min=0, max=INF), d.profile("WAIT", nom=H, min=0, max=INF)
    q = max(2, tlow // 4)
    pq, pr, p0 = d.profile("Q", nom=q), d.profile("R", nom=tlow - q), d.profile("Z", nom=0, min=0, max=INF)
    d.label("frame")
    with d.only("ctl"):
        d.pop("r1")
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="r1", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    d.cond("fall", scl, owner="ctl", prof=wait)
    d.cond("rise", scl, owner="ctl", prof=wait)
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    for i in range(n):
        d.xfer(8, lane, owner="tgt", prof=half, src="r5", dst="fifo", msb_first=True)
        d.xfer(1, lane, owner="ctl", prof=half, src="ones" if i == n - 1 else "zero")
    d.cond("fall", scl, owner="ctl", prof=wait)
    d.hold(scl, 0, owner="ctl", prof=pq)
    d.hold(sda, 0, owner="ctl", prof=pr)
    d.cond("rise", scl, owner="ctl", prof=p0)
    d.cond("stop", owner="ctl", prof=wait)
    d.br("frame")
    return compile_desc(d, check_timing=False, check_levels=False)


@pytest.mark.parametrize("tlow", [12, 16, 20, 24])
def test_the_target_follows_a_controller_with_a_short_stop(tlow):
    """The second review: a STOP holding SCL low for SETTLE first made the target watch for SCL's
    rise that much later, so an MCU's STOP with SCL low under 1.2 H went unseen and its next
    transaction was NACKed. The STOP is now a ZERO bit, which a target follows like any bit."""
    from emu.model.system import EngineSpec, System
    tgt = compile_desc(SPEC.build())
    s = System([EngineSpec(mcu_controller(tlow), Role.P0), EngineSpec(tgt, Role.P1)])
    s.host_push(0, [A << 1, 0x44, A << 1 | 1] * 3)
    t = s.run(600_000)
    assert t.engines[0].rx == [0x68] * 3 and t.engines[1].rx == [0x44] * 3
    assert not t.engines[1].events


def test_an_mcu_reading_more_bytes_than_the_target_serves_gets_ff():
    """It ACKs the target's last byte and clocks on: the target, done, leaves SDA released and waits
    for the STOP, with no violation, and the next transaction goes through."""
    from emu.model.engine import VIOLATIONS
    from emu.model.system import EngineSpec, System
    tgt = compile_desc(SPEC.build(data_bytes=1))
    s = System([EngineSpec(mcu_controller(20, n=2), Role.P0), EngineSpec(tgt, Role.P1)])
    s.host_push(0, [A << 1, 0x44, A << 1 | 1] * 2)
    t = s.run(600_000)
    assert t.engines[0].rx == [0x68, 0xFF] * 2 and t.engines[1].rx == [0x44] * 2
    assert [e.kind for e in t.engines[1].events if e.kind in VIOLATIONS] == []


# ---- a register map (`regs`) and the device stand-in (plan B1): monitor a device, then serve
# what the monitor saw
from emu.protocols.i2c_reg import register_map, serves   # noqa: E402

# a sensor-like map: an ID register, configuration, and data registers read in pairs
SENSOR = {0x75: 0x68, 0x6B: 0x40, 0x19: 0x07, 0x1A: 0x00, 0x1B: 0x18, 0x1C: 0x10,
          0x3B: 0x01, 0x3C: 0xF4, 0x3D: 0xFE, 0x3E: 0x0C, 0x41: 0x0D, 0x42: 0x80, 0xFF: 0x5C, 0x00: 0x99}
# mapped; unmapped between keys and outside them; a read starting just below a key (auto-increment
# into it); 0xFF, whose second byte wraps to 0x00
ASKED = [0x75, 0x6B, 0x74, 0x01, 0xC0, 0x3A, 0x3B, 0x3D, 0x41, 0xFF, 0x00]


def reads(asked, address=A):
    return {"ctl": [w for r in asked for w in (address << 1, r, address << 1 | 1)], "tgt": []}


def want_regs(role, asked, regs, data_bytes):
    if role == Role.P0:
        return [b for r in asked for b in serves(r, data_bytes, regs)]
    if role == Role.P1:
        return list(asked)
    return [w for r in asked for w in [r] + serves(r, data_bytes, regs)]


def test_serves_is_written_from_the_map_not_from_the_lookup():
    """The test's expectation, spelled out: byte i of a read is the map's register reg + i."""
    assert serves(0x3A, 2, SENSOR) == [0xFF, 0x01]
    assert serves(0xFF, 2, SENSOR) == [0x5C, 0x99]
    assert serves(0x75, 1, SENSOR) == [0x68]


@pytest.mark.parametrize("data_bytes", [1, 2, 4])
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_a_register_map_in_every_role_permutation(perm, data_bytes):
    """The target serves regs[reg + i] (else `default`) and pushes the register; MON pushes the
    register and the bytes, as without a map. 400 kHz (H = 50)."""
    asked = ASKED if data_bytes < 4 else ASKED[:6]
    t = run_roles(SPEC.build(half_cycles=50, data_bytes=data_bytes, regs=SENSOR), perm, reads(asked),
                  max_ticks=3_000_000)
    assert t.quiescent
    for i, role in enumerate(perm):
        assert not t.engines[i].events, f"engine {i} ({role.name}): {t.engines[i].events}"
        assert t.engines[i].rx == want_regs(role, asked, SENSOR, data_bytes), f"engine {i} ({role.name})"


def test_a_map_of_one_register_and_another_default():
    regs = {0x10: 0xAB}
    p = reads([0x10, 0x0F, 0x11])
    t = run_roles(SPEC.build(half_cycles=50, regs=regs, default=0x00), (Role.P0, Role.P1), p)
    assert t.engines[0].rx == [0xAB, 0x00, 0x00]


def every_register_map(n, seed=5):
    rng = random.Random(seed)
    return {r: rng.randrange(256) for r in rng.sample(range(256), n)}


# the largest maps that fit in 512 words, their registers `data_bytes` apart so that no two reads
# share a leaf (the worst case; contiguous registers share them: 64 at 2 bytes, 46 at 4)
LARGEST = {1: 77, 2: 32, 4: 12}


@pytest.mark.parametrize("data_bytes", [1, 2, 4])
def test_the_largest_maps_fit_and_run_at_400_khz(data_bytes):
    """The lookup is a binary search: a map as large as the program holds still compiles at 400 kHz
    and serves the registers in it; one more register is rejected (S-range)."""
    n = LARGEST[data_bytes]
    spread = {r: (r * 7 + 1) & 0xFF for r in range(0, n * data_bytes, data_bytes)}
    build = lambda regs: SPEC.build(half_cycles=50, data_bytes=data_bytes, regs=regs)
    compile_desc(build(spread))
    with pytest.raises(Exception, match="S-range"):
        compile_desc(build({**spread, n * data_bytes: 1}))
    asked = sorted(spread)[::max(1, n // 6)] + [n * data_bytes + 7]
    t = run_roles(build(spread), (Role.P0, Role.P1, Role.MON), reads(asked), max_ticks=4_000_000)
    assert t.quiescent and t.engines[0].rx == want_regs(Role.P0, asked, spread, data_bytes)
    assert t.engines[2].rx == want_regs(Role.MON, asked, spread, data_bytes)


@pytest.mark.parametrize("n,data_bytes", [(1, 1), (16, 1), (77, 1), (8, 2), (12, 4)])
def test_a_register_map_at_the_shortest_half_period_runs_clean_at_2pct(n, data_bytes):
    """The rule cross-check with a map: the lookup sits in the target's role block while the
    controller makes the repeated START, so the compiler raises the shortest H (T5-watch) by the
    lookup's worst path, and at that H every role is on time at 2% drift."""
    regs = every_register_map(n)
    H = shortest(lambda H: SPEC.build(half_cycles=H, data_bytes=data_bytes, regs=regs), 2, 120, "half period")
    assert H <= 50                                  # 400 kHz with any map that fits
    asked = sorted(regs)[:3] + [r ^ 0x80 for r in sorted(regs)[:2]]
    perm = (Role.P0, Role.P1, Role.MON)
    for clocks in ({0: BASE, 1: SLOW, 2: SLOW}, {0: SLOW, 1: BASE, 2: BASE}):
        t = run_roles(SPEC.build(half_cycles=H, data_bytes=data_bytes, regs=regs), perm, reads(asked), clocks=clocks)
        assert t.quiescent
        for i, role in enumerate(perm):
            assert not t.engines[i].events, f"{clocks} engine {i}: {t.engines[i].events}"
            assert t.engines[i].rx == want_regs(role, asked, regs, data_bytes)


def test_register_map_reads_a_monitors_rx():
    with pytest.raises(ValueError):
        register_map([0x75, 0x68, 0x3B, 0x01], 2)       # not reads of 3 words
    assert register_map([0x75, 0x68, 0x00, 0x3B, 0x01, 0xF4], 2) == {0x75: 0x68, 0x76: 0x00, 0x3B: 0x01, 0x3C: 0xF4}
    assert register_map([0xFF, 0x01, 0x02], 2) == {0xFF: 0x01, 0x00: 0x02}
    assert register_map([0x3B, 0x01, 0x3B, 0x02], 1) == {0x3B: 0x02}       # a live register: the last
    with pytest.raises(ValueError, match="0x3b"):
        register_map([0x3B, 0x01, 0x3B, 0x02], 1, strict=True)


def test_values_or_regs_not_both_and_bytes_only():
    with pytest.raises(ValueError):
        SPEC.build(values=(1,), regs={1: 1})
    for bad in ({}, {256: 1}, {1: 256}):
        with pytest.raises(ValueError):
            SPEC.build(regs=bad)
    with pytest.raises(ValueError):
        SPEC.build(regs={1: 1}, default=256)


def test_the_device_stand_in_monitor_then_emulate():
    """Plan B1. An MCU's driver (a controller written apart from the library) reads a device; a
    monitor, built with no map and 2% slow, watches; `register_map` turns what it saw into a map,
    and a target built from that map replaces the device. The same driver then reads the same
    bytes, and both runs put the same bits on the wire. The stand-in knows only what was read:
    a register the driver never asked for reads `default`."""
    from emu.model.system import EngineSpec, System
    H, n = 200, 2                                            # 100 kHz, 2 bytes a read
    asked = [0x75, 0x6B, 0x19, 0x1B, 0x3B, 0x3D, 0x41]

    def drive(tgt, mon=None):
        specs = [EngineSpec(mcu_controller(H, n=n, H=H), Role.P0), EngineSpec(tgt, Role.P1)]
        if mon is not None:
            specs.append(EngineSpec(mon, Role.MON, clock=SLOW))
        s = System(specs)
        s.host_push(0, reads(asked)["ctl"])
        t = s.run(5_000_000)
        assert t.quiescent and not t.engines[1].events
        return t

    device = compile_desc(SPEC.build(half_cycles=H, data_bytes=n, regs=SENSOR))
    seen = drive(device, mon=compile_desc(SPEC.build(half_cycles=H, data_bytes=n)))
    assert not seen.engines[2].events
    regs = register_map(seen.engines[2].rx, n, strict=True)
    assert regs == {r + i: SENSOR.get(r + i, 0xFF) for r in asked for i in range(n)}
    standin = compile_desc(SPEC.build(half_cycles=H, data_bytes=n, regs=regs))
    again = drive(standin)
    assert again.engines[0].rx == seen.engines[0].rx == [b for r in asked for b in serves(r, n, SENSOR)]
    assert again.wire_edges == seen.wire_edges
    s = System([EngineSpec(mcu_controller(H, n=n, H=H), Role.P0), EngineSpec(standin, Role.P1)])
    s.host_push(0, reads([0xFF])["ctl"])
    assert s.run(1_000_000).engines[0].rx == [0xFF, 0xFF]   # 0xFF (0x5C, 0x99 on the device) was never read


def fast_mode_controller(high, low, n, H=50):
    """An MCU-like controller (not the library's) at 400 kHz whose repeated START holds SCL high
    `high` cycles after the register's ACK and then low `low` cycles: I2C fast mode allows a high
    of 0.6 us (24 cycles at 40 MHz) and asks a low of 1.3 us (52 cycles)."""
    from emu.desc import Description
    from emu.isa import INF
    d = Description("mcu", parties=("ctl", "tgt"), tolerance_ppm=20000)
    sda = d.line("sda", "od", owner="shared", idle=1)
    scl = d.line("scl", "od", owner="ctl", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, ldelay=12, stretch=True)
    half, wait = d.profile("HALF", nom=H, min=0, max=INF), d.profile("WAIT", nom=H, min=0, max=INF)
    hi, lo = d.profile("HI", nom=high, min=0, max=INF), d.profile("LO", nom=low, min=0, max=INF)
    d.label("frame")
    with d.only("ctl"):
        d.pop("r1")
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="r1", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    d.cond("fall", scl, owner="ctl", prof=hi)
    d.cond("rise", scl, owner="ctl", prof=lo)
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", msb_first=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero")
    for i in range(n):
        d.xfer(8, lane, owner="tgt", prof=half, src="r5", dst="fifo", msb_first=True)
        d.xfer(1, lane, owner="ctl", prof=half, src="ones" if i == n - 1 else "zero")
    d.cond("fall", scl, owner="ctl", prof=wait)
    d.xfer(1, lane, owner="ctl", prof=half, src="zero")
    d.cond("stop", owner="ctl", prof=wait)
    d.br("frame")
    return compile_desc(d, check_timing=False, check_levels=False)


@pytest.mark.parametrize("data_bytes", [1, 2, 4])
def test_a_map_target_keeps_up_with_a_fast_mode_controller(data_bytes):
    """The review of 12-22: the lookup first ran with SCL high after the register's ACK, so a
    controller whose SCL high there was shorter than the lookup (fast mode allows 24 cycles; a 70
    register map needed 40) left the target behind, serving wrong bytes with no event. It runs
    with SCL low now: the largest maps keep up with SCL high for 2 cycles and low for fast mode's
    least, and one cycle under the lookup's need is too short (so the test can fail)."""
    from emu.model.system import EngineSpec, System
    n = LARGEST[data_bytes]
    regs = {r: (r * 7 + 1) & 0xFF for r in range(0, n * data_bytes, data_bytes)}
    tgt = compile_desc(SPEC.build(half_cycles=50, data_bytes=data_bytes, regs=regs))
    asked = [sorted(regs)[0], sorted(regs)[-1], sorted(regs)[n // 2], 0xF0]

    def run(high, low):
        s = System([EngineSpec(fast_mode_controller(high, low, data_bytes), Role.P0), EngineSpec(tgt, Role.P1)])
        s.host_push(0, reads(asked)["ctl"])
        t = s.run(2_000_000)
        return t.engines[0].rx == want_regs(Role.P0, asked, regs, data_bytes) and not t.engines[1].events

    assert run(2, 52)
    assert not run(2, 30)


@pytest.mark.parametrize("case", HOSTS)
def test_a_map_target_on_a_nack_and_the_next_transaction(case):
    """As without a map: the NACKed transaction, then a good one, in every role."""
    regs = {0x05: 0x11, 0x06: 0x22, 0x07: 0x33}
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(SPEC.build(half_cycles=50, data_bytes=2, regs=regs), perm, {"ctl": HOSTS[case], "tgt": []})
    assert t.quiescent
    want = {
        "ack": ([0x11, 0x22, 0x22, 0x33], [0x05, 0x06], [0x05, 0x11, 0x22, 0x06, 0x22, 0x33], set()),
        "nack_w": ([NACK, 0x22, 0x33], [0x06], [0x06, 0x22, 0x33], {"BUS"}),
        "nack_r": ([NACK, 0x22, 0x33], [0x05, 0x06], [0x05, 0x06, 0x22, 0x33], {"BUS"}),
    }[case]
    assert [t.engines[i].rx for i in range(3)] == list(want[:3])
    assert not t.engines[0].events and not t.engines[1].events
    assert {e.kind for e in t.engines[2].events} == want[3]
