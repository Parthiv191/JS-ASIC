"""The WS2812 library protocol (emu/protocols/ws2812.py): a controller sending colour bytes to
LEDs, in every role assignment, at 2% drift, against the datasheets' pulse widths, and the LED and
monitor against waveforms built from real controllers' timings, not by the library.

The controller's host pushes the bytes; a frame is `leds` x 3 bytes after a reset low. The LED
and a monitor push each byte they receive."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
DIN = 0
RESET = 200                                 # a short reset keeps the runs fast


def ctl_bytes(frames=2, leds=2, seed=1):
    return get("ws2812").payload(random.Random(seed), frames, leds=leds)["ctl"]


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


def pulses(edges, scale=1):
    """(high, low) widths on DIN, in cycles at `scale` ticks per cycle. The wire reads the pull-up
    until the controller's first drive, so its first edge is a fall: skip it."""
    e = [x / scale for x in edges[1:]]
    highs = [b - a for a, b in zip(e[0::2], e[1::2])]
    lows = [b - a for a, b in zip(e[1::2], e[2::2])]
    return highs, lows


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_ws2812_all_role_permutations(perm):
    data = [0x00, 0xFF, 0xA5, 0x5A, 0x01, 0x80] + ctl_bytes()   # no ones, all ones, then random
    t = run_roles(get("ws2812").build(leds=2, reset=RESET), perm, {"ctl": data})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_ws2812_pulse_widths_meet_the_datasheets_at_40mhz():
    """At 40 MHz (25 ns a cycle) a 0 is high 300 ns and low 950, a 1 high 700 and low 550: inside
    WS2812B's 0.4/0.85 and 0.8/0.45 us and SK6812's 0.3/0.9 and 0.6/0.6 us, +-150 ns each, with
    no longer low between bytes. Each high time matches the bit sent, MSB first."""
    data = [0xA5, 0x3C, 0x00, 0xFF, 0x69, 0x96]
    t = run_roles(get("ws2812").build(leds=2), (Role.P0,), {"ctl": data}, max_ticks=100_000)
    highs, lows = pulses(t.wire_edges[DIN])
    bits = [b >> (7 - k) & 1 for b in data for k in range(8)]
    assert highs == [28 if b else 12 for b in bits]
    assert lows[:len(bits) - 1] == [22 if b else 38 for b in bits[:-1]]
    ns = 25
    for h, lo, b in zip(highs, lows, bits):
        for high, low in (((800, 450) if b else (400, 850)), ((600, 600) if b else (300, 900))):
            assert abs(h * ns - high) <= 150 and abs(lo * ns - low) <= 150


# ------------------------------------------------- the receivers against real controllers' waveforms
TPC = 4                                     # ticks per cycle: a 40 MHz engine at (1, 4)
NS = 25 / TPC                               # ns per tick


def waveform(data, t0h, t0l, t1h, t1l, reset_ns=50_000, byte_gap_ns=0):
    """DIN as Glitch runs for `data` (frames of bytes) at these times in ns: a reset low, then each
    bit high and low, MSB first, then a reset low after each frame. Built from the timings alone,
    as a controller apart from the library would drive it."""
    segs = [(0, reset_ns)]
    for frame in data:
        for byte in frame:
            for k in range(7, -1, -1):
                bit = byte >> k & 1
                low = (t1l if bit else t0l) + (byte_gap_ns if k == 0 else 0)
                segs += [(1, t1h if bit else t0h), (0, low)]
        segs.append((0, reset_ns))
    gl, t = [], 0
    for v, ns in segs:
        n = round(ns / NS)
        gl.append(Glitch(DIN, t, n, v))
        t += n
    # DIN idles low: the last reset holds past any run (released, the line would read 1, a bit's rise)
    gl[-1] = Glitch(DIN, gl[-1].start, gl[-1].length + 10 * t, 0)
    return gl, t


def receive(gl, end, role=Role.MON, leds=1, clock=(1, TPC), phase=0, **kw):
    img = compile_desc(get("ws2812").build(leds=leds, **kw))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


CONTROLLERS = {   # T0H, T0L, T1H, T1L in ns
    "ws2812b": (400, 850, 800, 450),               # WS2812B datasheet, nominal
    "ws2812b-t1h-min": (400, 850, 650, 450),       # its 1 at the shortest the datasheet allows
    "ws2812b-t0h-480": (480, 770, 800, 450),
    "ws2812": (350, 800, 700, 600),                # the original WS2812
    "sk6812": (300, 900, 600, 600),
    "ws2812b-v5": (300, 900, 580, 670),            # V5's shortest 1
    "fastled-pio": (250, 1000, 875, 375),          # FastLED, and the RP2040 PIO example
    "pio-3pct-fast": (242, 970, 849, 364),         # a 1.212 us bit
    "spi-3.2mhz": (312, 938, 625, 625),            # SPI, 4 bits a bit: 1000 and 1100
    "spi-2.4mhz": (417, 833, 833, 417),            # SPI, 3 bits a bit: 100 and 110
}


@pytest.mark.parametrize("name", list(CONTROLLERS))
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_real_controllers(name, role):
    """Three frames of two LEDs, bytes back to back, from a controller's timings: the LED and a
    monitor take every byte, with their clock nominal or 2% off either way, at two phases."""
    rng = random.Random(7)
    data = [[0x00, 0xFF, 0xA5, 0x5A, 0x01, 0x80]] + [[rng.randrange(256) for _ in range(6)] for _ in range(2)]
    gl, end = waveform(data, *CONTROLLERS[name])
    for clock, phase in itertools.product(((1, TPC), (49, 50 * TPC), (51, 50 * TPC)), (0, TPC // 2)):
        et = receive(gl, end, role, leds=2, clock=clock, phase=phase)
        assert not et.events, (clock, phase, et.events)
        assert et.rx == [b for f in data for b in f], (clock, phase)


def test_a_bit_must_be_at_least_875_ns():
    """The receivers sample a bit 500 ns after its rise and are back for the next rise about
    8 cycles later, 12 after a byte's last bit: bits of 875 ns decode, and the WS2812B-V5's
    shortest, 220/580 ns (800 ns), don't."""
    data = [[0x00, 0xFF, 0x00, 0x55, 0xAA, 0x0F]]
    gl, end = waveform(data, 300, 575, 700, 175)
    assert receive(gl, end, leds=2).rx == data[0]
    gl, end = waveform(data, 220, 580, 580, 220)
    assert receive(gl, end, leds=2).rx != data[0]


def test_the_threshold_between_a_0_and_a_1():
    """One sample 500 ns after the rise: a 0 high for up to 480 ns and a 1 for 540 ns or more
    decode; a 0 high for 550 ns, which WS2812B allows, reads as a 1."""
    data = [[0x00, 0xFF, 0xA5]]
    gl, end = waveform(data, 480, 770, 540, 710)
    assert receive(gl, end).rx == data[0]
    gl, end = waveform(data, 550, 700, 800, 450)
    assert receive(gl, end).rx == [0xFF, 0xFF, 0xFF]


def test_a_reset_inside_a_byte_lines_the_receivers_up_again():
    """A monitor that starts mid-frame, 3 bits into a byte, counts the bytes wrong until the reset
    comes inside what it counts as a byte: it logs TIMEOUT, aborts to the frame's start, and takes
    the next frame whole."""
    data = [[0x12, 0x34, 0x56], [0x9A, 0xBC, 0xDE]]
    gl, end = waveform(data, 400, 850, 800, 450)
    third = [g.start for g in gl if g.value == 1][3]
    gl = [Glitch(DIN, 0, third, 0)] + [g for g in gl if g.start >= third]   # nothing before bit 3
    et = receive(gl, end)
    assert [e.kind for e in et.events] == ["TIMEOUT", "ABORT"]
    assert et.rx[-3:] == data[1]


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_ws2812_drift_within_tolerance(ctl_fast, phase):
    """The controller 2% faster or slower than the LED and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = ctl_bytes(seed=phase)
    t = run_roles(get("ws2812").build(leds=2, reset=RESET), perm, {"ctl": data}, clocks=clocks,
                  phases={1: phase, 2: phase})
    assert_clean(t, perm, data)


def shortest_period(ppm):
    for c in range(40, 80):             # t0h + t1h at least
        try:
            compile_desc(get("ws2812").build(period=c, reset=RESET, tolerance_ppm=ppm))
            return c
        except CompileError:
            pass
    raise AssertionError("no period compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_ws2812_shortest_period_runs_clean_at_2pct(ctl_fast, perm):
    """Rule cross-check: at 2% the shortest bit the compiler accepts from its own controller is 41
    cycles (T5-watch: at 40, with no low beyond the controller's own work, a byte's first rise
    can be visible before the LED watches for it, with the drift). It runs clean with the full 2%
    drift at every sub-cycle phase, in every role assignment."""
    c = shortest_period(20000)
    assert c == 41
    ctl = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
    clocks = {i: fast if i == ctl else slow for i in range(3)}
    for phase in range(4):
        data = ctl_bytes(frames=1, seed=phase)
        t = run_roles(get("ws2812").build(period=c, leds=2, reset=RESET), perm, {"ctl": data},
                      clocks=clocks, phases={i: phase for i in range(3) if i != ctl})
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_ws2812_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = ctl_bytes(frames=1)
    t = run_roles(get("ws2812").build(period=41, leds=2, reset=RESET), perm, {"ctl": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_ws2812_at_40mhz_with_drift():
    """The sign-off clock and a 300 µs reset, the LED and the monitor 2% slow."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = ctl_bytes(frames=2, leds=1)
    t = run_roles(get("ws2812").build(), perm, {"ctl": data}, clocks={1: (49, 50), 2: (49, 50)},
                  phases={1: 1, 2: 1}, max_ticks=200_000)
    assert_clean(t, perm, data)


def test_ws2812_host_running_dry_mid_frame_stretches_a_low():
    """A frame of 2 LEDs with only 4 of its 6 bytes: the controller waits in its POP with DIN low
    (a real strip latches after 6-10 µs to 280 µs), the LED has the 4 bytes, and nothing is
    logged: the receivers wait for a byte's first bit with no limit."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = [0x11, 0x22, 0x33, 0x44]
    t = run_roles(get("ws2812").build(leds=2, reset=RESET), perm, {"ctl": data})
    assert t.quiescent
    assert_clean(t, perm, data)
    assert len(t.wire_edges[DIN]) % 2 == 1        # the start-up fall, then whole pulses: DIN ends low


def test_every_ws2812_space_point_compiles():
    spec = get("ws2812")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))


def test_no_leds_is_refused():
    """leds = 0 would wrap the 16-bit byte count (review #133)."""
    import pytest
    from emu.protocols import get
    with pytest.raises(ValueError, match="leds"):
        get("ws2812").build(leds=0)
