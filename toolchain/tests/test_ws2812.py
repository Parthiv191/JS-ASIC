"""The WS2812 library protocol (emu/protocols/ws2812.py): a controller sending colour bytes to
LEDs, in every role assignment, at 2% drift, and against the datasheet's pulse widths.

The controller's host pushes the bytes; a frame is `leds` x 3 bytes after a reset low. The LED
and a monitor push each byte they receive."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.protocols import get, run_roles
from emu.protocols.ws2812 import BYTE_GAP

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


def test_ws2812_pulse_widths_meet_the_datasheet_at_40mhz():
    """At 40 MHz (25 ns a cycle) a 0 is high 425 ns, a 1 850 ns (0.4 and 0.8 µs, ±150 ns); a low
    is 425 or 850 ns (0.45 and 0.85 µs, ±150 ns), BYTE_GAP more before a byte, and the reset is
    the frame's lead-in. Each high time matches the bit sent, MSB first."""
    data = [0xA5, 0x3C, 0x00, 0xFF, 0x69, 0x96]
    t = run_roles(get("ws2812").build(leds=2), (Role.P0,), {"ctl": data}, max_ticks=100_000)
    highs, lows = pulses(t.wire_edges[DIN])
    bits = [b >> (7 - k) & 1 for b in data for k in range(8)]
    assert highs == [34 if b else 17 for b in bits]
    ns = 25
    for h, b in zip(highs, bits):
        assert abs(h * ns - (800 if b else 400)) <= 150
    data_lows = [lo for lo in lows if lo < 1000]
    assert sorted(set(data_lows)) == [17, 17 + BYTE_GAP, 34, 34 + BYTE_GAP]
    for lo in data_lows:
        assert 300 <= lo * ns <= 1000                 # 0.45 - 0.15 .. 0.85 + 0.15 µs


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


def shortest_sub_bit(ppm):
    for c in range(2, 40):
        try:
            compile_desc(get("ws2812").build(cycles=c, reset=RESET, tolerance_ppm=ppm))
            return c
        except CompileError:
            pass
    raise AssertionError("no sub-bit compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_ws2812_shortest_sub_bit_runs_clean_at_2pct(ctl_fast, perm):
    """Rule cross-check: at 2% the shortest sub-bit the compiler accepts is 13 cycles (T5-watch:
    at 12 the LED's decode, between the controller's two XFERs, ends after its first sample of
    the low sub-bit). It runs clean with the full 2% drift at every sub-cycle phase, in every
    role assignment."""
    c = shortest_sub_bit(20000)
    assert c == 13
    ctl = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
    clocks = {i: fast if i == ctl else slow for i in range(3)}
    for phase in range(4):
        data = ctl_bytes(frames=1, seed=phase)
        t = run_roles(get("ws2812").build(cycles=c, leds=2, reset=RESET), perm, {"ctl": data},
                      clocks=clocks, phases={i: phase for i in range(3) if i != ctl})
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_ws2812_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = ctl_bytes(frames=1)
    t = run_roles(get("ws2812").build(cycles=13, leds=2, reset=RESET), perm, {"ctl": data}, phases={1: 1})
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
    (a real strip latches after 50-280 µs), the LED has the 4 bytes, and nothing is logged."""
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
