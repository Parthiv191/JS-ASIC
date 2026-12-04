"""The PS/2 library protocol (emu/protocols/ps2.py): a device sending bytes to a host, in every
role assignment, at 2% drift, and with the start, stop and parity checks failing on purpose.

The device's host pushes bytes; the device sends each as an 11-bit frame on a clock it drives.
The host and a monitor push each byte, with ERR (0x100) added when a frame's checks fail."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import Glitch
from emu.protocols import get, run_roles
from emu.protocols.ps2 import ERR, frame

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
DATA, CLK = 0, 1                            # line indices: the glitches' wires
H = 60                                      # a short half period keeps the runs fast


def dev_bytes(n=6, seed=1):
    return get("ps2").payload(random.Random(seed), n)["dev"]


def assert_clean(t, perm, data, want_rx=None):
    """No events; every engine reads the frames off the wire; the host and a monitor get the
    bytes (or `want_rx`)."""
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert [r.value for r in et.records if r.op == "XFER"] == [frame(b) for b in data], f"engine {i}"
        want = [] if role == Role.P0 else (data if want_rx is None else want_rx)
        assert et.rx == want, f"engine {i} ({role.name})"


def test_frame_layout():
    assert frame(0x00) == 0b1_1_00000000_0       # stop, parity 1 (no ones), data, start
    assert frame(0x01) == 0b1_0_00000001_0       # one 1 already makes the count odd
    assert frame(0xFF) == 0b1_1_11111111_0
    for b in range(256):
        assert bin(frame(b) >> 1 & 0x1FF).count("1") % 2 == 1


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_ps2_all_role_permutations(perm):
    data = [0x00, 0xFF, 0x1C, 0xF0, 0x1C] + dev_bytes()  # no ones, all ones, then 'A' pressed and released
    t = run_roles(get("ps2").build(half_cycles=H), perm, {"dev": data})
    assert t.quiescent
    assert_clean(t, perm, data)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("dev_fast", [True, False], ids=["dev-fast", "dev-slow"])
def test_ps2_drift_within_tolerance(dev_fast, phase):
    """The device 2% faster or slower than the host and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if dev_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = dev_bytes(n=8, seed=phase)
    t = run_roles(get("ps2").build(half_cycles=H), perm, {"dev": data}, clocks=clocks,
                  phases={1: phase, 2: phase})
    assert_clean(t, perm, data)


def shortest_half(ppm):
    for h in range(2, 200):
        try:
            compile_desc(get("ps2").build(half_cycles=h, tolerance_ppm=ppm))
            return h
        except CompileError:
            pass
    raise AssertionError("no half period compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("dev_fast", [True, False], ids=["dev-fast", "dev-slow"])
def test_ps2_at_tolerance_edge_min_half_period(dev_fast, perm):
    """Rule cross-check: the shortest half period the compiler accepts at 2% (T5-watch: the
    receivers' checks must end before the device's next falling edge) runs clean with the full
    2% drift at every sub-cycle phase, in every role assignment."""
    h = shortest_half(20000)
    assert h == 49
    dev = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if dev_fast else (SLOW, BASE)
    clocks = {i: fast if i == dev else slow for i in range(3)}
    for phase in range(4):
        data = dev_bytes(n=6, seed=phase)
        t = run_roles(get("ps2").build(half_cycles=h), perm, {"dev": data}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != dev})
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_ps2_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = dev_bytes(n=4)
    t = run_roles(get("ps2").build(half_cycles=49), perm, {"dev": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_ps2_at_a_real_clock_rate():
    """13.3 kHz at 40 MHz (H = 1500), with 2% drift."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = dev_bytes(n=3)
    t = run_roles(get("ps2").build(), perm, {"dev": data}, clocks={0: BASE, 1: SLOW, 2: SLOW},
                  phases={1: 1, 2: 2}, max_ticks=1_000_000)
    assert_clean(t, perm, data)


def clean_falls(data):
    """Each CLK falling edge of a clean run (the host samples DATA there), by frame and bit."""
    t = run_roles(get("ps2").build(half_cycles=H), (Role.P0, Role.P1, Role.MON), {"dev": data})
    falls = t.wire_edges[CLK][0::2]   # CLK idles high: its edges are fall, rise, fall, ...
    assert len(falls) == 11 * len(data)
    return lambda f, k: falls[11 * f + k]


@pytest.mark.parametrize("bit, what", [(0, "start"), (3, "data"), (9, "parity"), (10, "stop")])
def test_ps2_a_bad_frame_is_flagged_and_the_next_is_clean(bit, what):
    """DATA pulled high or low around one bit's falling edge breaks frame 1's check: the start bit
    reads 1, a data bit flips (so the parity is even), the parity bit flips, or the stop bit reads
    0. The host and the monitor push that byte with ERR, and frame 2 arrives clean. The device
    logs nothing: it doesn't check what it reads back."""
    data = [0x11, 0x00, 0x5A]         # frame 1 (0x00): start 0, data 0, parity 1, stop 1
    fall = clean_falls(data)(1, bit)
    level = 1 if bit in (0, 3) else 0  # pull the opposite of what the device sends
    glitch = Glitch(DATA, fall - H // 2, H, level)
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("ps2").build(half_cycles=H), perm, {"dev": data}, glitches=[glitch])
    for i in range(3):
        assert not t.engines[i].events, f"engine {i}: {t.engines[i].events}"
    got = t.engines[1].rx
    assert t.engines[2].rx == got
    flipped = 1 << (bit - 1) if what == "data" else 0x00   # frame bit k is data bit k - 1
    assert got == [0x11, ERR | flipped, 0x5A], what


def test_every_ps2_space_point_compiles():
    spec = get("ps2")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
