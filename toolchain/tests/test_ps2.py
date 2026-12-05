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
from emu.protocols.ps2 import ERR, frame, resync_gap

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
        assert [r.value for r in et.records if r.op == "XFER"] == [frame(b) >> 1 for b in data], f"engine {i}"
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
            compile_desc(get("ps2").build(half_cycles=h, tolerance_ppm=ppm, gap_cycles=0))
            return h
        except CompileError:
            pass
    raise AssertionError("no half period compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("dev_fast", [True, False], ids=["dev-fast", "dev-slow"])
def test_ps2_at_tolerance_edge_min_half_period(dev_fast, perm):
    """Rule cross-check: the shortest half period the compiler accepts at 2%, frames back to back (T5-watch: the
    receivers' checks must end before the device's next falling edge) runs clean with the full
    2% drift at every sub-cycle phase, in every role assignment."""
    h = shortest_half(20000)
    assert h == 26
    dev = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if dev_fast else (SLOW, BASE)
    clocks = {i: fast if i == dev else slow for i in range(3)}
    for phase in range(4):
        data = dev_bytes(n=6, seed=phase)
        t = run_roles(get("ps2").build(half_cycles=h, gap_cycles=0), perm, {"dev": data}, clocks=clocks,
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


# ---------------------------------------------------------------- resynchronizing
GAP = 6 * H   # the device keeps CLK high this long between frames: more than the 4 H timeout


def test_ps2_a_receiver_aborts_a_frame_whose_clock_stops():
    """CLK held high (a missing edge, or a device reset) inside frame 1 for longer than the
    timeout (4 H): the host and the monitor log TIMEOUT and ABORT and go back to wait for a start
    bit. The rest of frame 1 then looks like a new frame to them, which the gap before frame 2
    (longer than the timeout) aborts too, and frame 2 onward arrive clean."""
    data = [0x11, 0x00, 0x5A, 0xC3]
    b = get("ps2").build(half_cycles=H, gap_cycles=GAP)
    t0 = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data})
    assert_clean(t0, (Role.P0, Role.P1, Role.MON), data)
    falls = t0.wire_edges[CLK][0::2]
    stall = Glitch(CLK, falls[11 + 3] - H // 2, 6 * H, 1)    # from inside bit 2 of frame 1, 6 H high
    t = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data}, glitches=[stall])
    assert not t.engines[0].events
    for i in (1, 2):
        kinds = [e.kind for e in t.engines[i].events]
        assert set(kinds) == {"TIMEOUT", "ABORT"}, f"engine {i}: {kinds}"
        rx = t.engines[i].rx
        assert rx[0] == 0x11 and rx[-2:] == [0x5A, 0xC3], f"engine {i}: {[hex(w) for w in rx]}"
        assert len(rx) <= 4 and all(w & ERR for w in rx[1:-2]), f"engine {i}: {[hex(w) for w in rx]}"


def late_starts(b, data, clocks=None):
    """Ticks partway into frame 0, and 12 and 20 cycles before one of its falls."""
    t0 = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data}, clocks=clocks)
    falls = t0.wire_edges[CLK][0::2]
    return [int(falls[0] + late * (falls[10] - falls[0])) for late in (0.3, 0.5, 0.8)] + [falls[5] - 12, falls[5] - 20]


def assert_back_in_step(t, data, engines=(1, 2)):
    """Frame 1 onward arrive clean; before that only bytes with ERR; only TIMEOUT and ABORT logged."""
    for i in engines:
        rx, kinds = t.engines[i].rx, {e.kind for e in t.engines[i].events}
        assert rx[-(len(data) - 1):] == data[1:], f"engine {i}: {[hex(w) for w in rx]}"
        assert len(rx) <= len(data) and all(w & ERR for w in rx[:-(len(data) - 1)]), f"engine {i}: {[hex(w) for w in rx]}"
        assert kinds <= {"TIMEOUT", "ABORT"}, f"engine {i}: {kinds}"


def test_ps2_a_receiver_started_mid_frame_resynchronizes():
    """The host and the monitor start partway into frame 0 (a host plugged in, or reset, while a
    keyboard sends), or just before one of its falls: they take the next CLK fall as a start bit,
    and the gap before frame 1 (longer than the timeout) aborts that false frame, so frame 1
    onward arrive clean."""
    data = [0x1C, 0xF0, 0x1C, 0x5A]
    b = get("ps2").build(half_cycles=H, gap_cycles=GAP)
    for at in late_starts(b, data):
        t = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data}, phases={1: at, 2: at})
        assert_back_in_step(t, data)


@pytest.mark.parametrize("dev_fast", [True, False], ids=["dev-fast", "dev-slow"])
def test_ps2_the_shortest_resync_gap_resynchronizes_at_2_percent(dev_fast):
    """At `resync_gap()`, with the device 2% faster or slower than the receivers, a receiver
    started mid-frame comes back: CLK rises past its timeout and its abort ends before the next
    start bit's fall. (Just below it, at H = 60 on equal clocks, a gap of 184 or 186 leaves the
    start bit's fall inside the abort, and the receiver then misses every one: the review.)"""
    data = [0x1C, 0xF0, 0x1C, 0x5A, 0x33]
    b = get("ps2").build(half_cycles=H, gap_cycles=resync_gap(H))
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if dev_fast else {0: SLOW, 1: BASE, 2: BASE}
    for at in late_starts(b, data, clocks):
        t = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data}, clocks=clocks, phases={1: at, 2: at})
        assert_back_in_step(t, data)


def test_ps2_a_gap_too_short_to_resynchronize_is_rejected():
    for h in (45, 60, 1500):
        least = resync_gap(h)
        get("ps2").build(half_cycles=h, gap_cycles=least)
        with pytest.raises(ValueError, match="gap_cycles"):
            get("ps2").build(half_cycles=h, gap_cycles=least - 1)
    with pytest.raises(ValueError, match="timeout_halves"):
        get("ps2").build(timeout_halves=1)


def test_ps2_without_a_gap_a_late_receiver_stays_out_of_step():
    """The limit the docstring states: with frames back to back (no gap longer than the timeout)
    a receiver that started mid-frame has nothing to resynchronize on, and every frame it pushes
    is misread."""
    data = [0x1C, 0xF0, 0x1C, 0x5A]
    b = get("ps2").build(half_cycles=H, gap_cycles=0)
    t0 = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data})
    falls = t0.wire_edges[CLK][0::2]
    at = int(falls[0] + 0.5 * (falls[10] - falls[0]))
    t = run_roles(b, (Role.P0, Role.P1, Role.MON), {"dev": data}, phases={1: at})
    assert t.engines[1].rx and all(w != d for w, d in zip(t.engines[1].rx, data[1:]))


@pytest.mark.parametrize("half", [60, 1200, 1500, 2000])
def test_ps2_data_falls_before_clk_even_after_a_wait(half):
    """The start bit: DATA low half a half period before CLK's first fall, inside PS/2's 5-25 µs
    at its 30-50 µs halves, also when the device's POP waited for its host (12-04: the review
    found 25.05 µs at 10 kHz with a whole half)."""
    from emu.compiler import compile_desc
    from emu.model.system import EngineSpec, System
    img = compile_desc(get("ps2").build(half_cycles=half))
    s = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)])
    s.host_push(0, [0x5A], at_tick=50_000)      # the device waits 50k cycles for its byte
    t = s.run(200_000)
    data_fall, clk_fall = t.wire_edges[DATA][0], t.wire_edges[CLK][0]
    setup = clk_fall - data_fall
    assert data_fall > 50_000 and setup >= half // 2 - 3
    if half >= 1200:                        # PS/2's 5-25 µs at 40 MHz, at 16.7-10 kHz
        assert 200 <= setup <= 1000
    assert t.engines[1].rx == [0x5A] and not t.engines[1].events


@pytest.mark.parametrize("half, gap", [(26, 0), (60, 0), (60, None), (1500, None), (1500, 40000)])
def test_ps2_clk_is_high_at_least_h_plus_gap_between_frames(half, gap):
    """The device's waits are its own RAW DELAYs, sized with PREP, its role block's count: CLK
    must stay high at least `H + gap_cycles` from a frame's last rise to the next fall (the
    resync bound counts on it), and not much more."""
    b = get("ps2").build(half_cycles=half, gap_cycles=gap)
    g = resync_gap(half) if gap is None else gap
    t = run_roles(b, (Role.P0, Role.P1), {"dev": [0x5A, 0x11, 0x00]})
    edges = t.wire_edges[CLK]
    highs = [edges[22 * k] - edges[22 * k - 1] for k in (1, 2)]   # 22 edges a frame: rise, then fall
    assert all(half + g <= h <= half + g + 60 for h in highs), highs


@pytest.mark.parametrize("ppm", [50000, 100000])
@pytest.mark.parametrize("dev_fast", [True, False], ids=["dev-fast", "dev-slow"])
def test_ps2_shortest_half_runs_clean_at_5_and_10_percent(ppm, dev_fast):
    """Rule cross-check at wide tolerances. The device's wait before a frame is its own untimed
    lead (RAW DELAYs, then a start fall with nom 0); until 12-04 T5-watch took no drift over it,
    and at 5% and 10% the shortest half it accepted (18) misread frames (the review)."""
    def shortest(p):
        for h in range(2, 400):
            try:
                compile_desc(get("ps2").build(half_cycles=h, tolerance_ppm=p, gap_cycles=0))
                return h
            except CompileError:
                pass
    h = shortest(ppm)
    slow = (1_000_000 - ppm, 1_000_000)
    clocks = {0: (1, 1), 1: slow, 2: slow} if dev_fast else {0: slow, 1: (1, 1), 2: (1, 1)}
    perm = (Role.P0, Role.P1, Role.MON)
    for phase in range(3):
        data = dev_bytes(n=5, seed=phase)
        t = run_roles(get("ps2").build(half_cycles=h, tolerance_ppm=ppm, gap_cycles=0), perm, {"dev": data},
                      clocks=clocks, phases={i: phase for i in (1, 2)} if dev_fast else {0: phase})
        assert_clean(t, perm, data)
