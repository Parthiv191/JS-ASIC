"""The Sony SIRC IR library protocol (emu/protocols/sirc.py): a remote sending 12-, 15- and 20-bit
pulse-width frames on a receiver module's demodulated output, in every role assignment, at 2%
drift, and the receiver and a monitor against waveforms built here from SIRC's timings, not by
the library: nominal, the remote's pace off, bursts stretched and squeezed as a receiver module's
output does, the start burst's limits, a burst on either side of the 0/1 threshold, a lost edge,
frames of the wrong width, and a receiver started at every edge of a frame.

Host words are the frame's bits LSB first: command | address << 7, and for 20 bits a second word,
the extended byte. The receivers push what the remote's host pushed."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.sirc import NOM_UNIT, frame_bits, gap_cycles, words

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

IR = 0
FAST = 64                                   # a short unit keeps the runs fast


def build(unit=FAST, bits=12, **kw):
    return get("sirc").build(unit=unit, bits=bits, **kw)


def tx_words(n=3, seed=1, bits=12):
    return get("sirc").payload(random.Random(seed), n, bits=bits)["tx"]


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


# all-zero and all-one fields, alternating bits, each field alone
MIXED = {
    12: [0x000, 0xFFF, 0x555, 0xAAA, 0x07F, 0xF80],
    15: [0x0000, 0x7FFF, 0x5555, 0x2AAA, 0x007F, 0x7F80],
    20: [0x000, 0x00, 0xFFF, 0xFF, 0x555, 0xAA, 0xAAA, 0x55, 0x07F, 0x00, 0xF80, 0xFF],
}


@pytest.mark.parametrize("bits", [12, 15, 20])
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_sirc_all_role_permutations(perm, bits):
    data = MIXED[bits] + tx_words(bits=bits)
    t = run_roles(build(bits=bits), perm, {"tx": data}, max_ticks=2_000_000)
    assert t.quiescent
    assert_clean(t, perm, data)


def test_words_and_frame_bits():
    """command | address << 7, LSB first on the wire; 20 bits: the extended byte in a second word."""
    assert words(12, 0x15, 0x01) == [0x95]
    assert words(15, 0x7F, 0xFF) == [0x7FFF]
    assert words(20, 0x3A, 0x1A, 0xB7) == [0x3A | 0x1A << 7, 0xB7]
    assert frame_bits(12, [0x95]) == [1, 0, 1, 0, 1, 0, 0, 1, 0, 0, 0, 0]
    assert frame_bits(20, [0x001, 0x80]) == [1] + [0] * 18 + [1]
    for bad in ((12, 128, 0), (12, 0, 32), (15, 0, 256), (12, 0, 0, 1), (20, 0, 0, 256), (16, 0, 0)):
        with pytest.raises(ValueError):
            words(*bad)


@pytest.mark.parametrize("bits", [12, 15, 20])
def test_bits_above_the_frame_are_ignored(bits):
    perm = (Role.P0, Role.P1, Role.MON)
    sent = {12: [0xF123, 0x1FFF], 15: [0x8123, 0xFFFF], 20: [0xF123, 0xFF45]}[bits]
    want = {12: [0x123, 0xFFF], 15: [0x0123, 0x7FFF], 20: [0x123, 0x45]}[bits]
    t = run_roles(build(bits=bits), perm, {"tx": sent})
    assert_clean(t, perm, want)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_sirc_drift_within_tolerance(tx_fast, phase):
    """The remote 2% faster or slower than the receiver and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    bits = (12, 15, 20, 20)[phase]
    data = MIXED[bits][:4] + tx_words(n=2, seed=phase, bits=bits)
    t = run_roles(build(bits=bits), perm, {"tx": data}, clocks=clocks, phases={1: phase, 2: phase},
                  max_ticks=3_000_000)
    assert_clean(t, perm, data)


def test_sirc_shortest_unit_runs_clean_at_2pct():
    """Rule cross-check: the shortest unit the compiler accepts at 2% is 42 cycles for every width
    (T1-sample: the start burst's HOLDs of a third of a unit, the last 2.83 units from its fall),
    and it runs clean with the full 2% drift at every sub-cycle phase, either way."""
    for bits in (12, 15, 20):
        assert shortest(lambda n: build(unit=n, bits=bits, period=120), 8, 200, "unit") == 42, bits
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), range(4)):
        bits = (12, 20)[phase & 1]
        data = MIXED[bits][2:6] + tx_words(n=1, seed=phase, bits=bits)
        t = run_roles(build(unit=42, bits=bits, period=120), perm, {"tx": data},
                      clocks={0: fast, 1: slow, 2: slow}, phases={1: phase, 2: phase}, max_ticks=2_000_000)
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_sirc_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = MIXED[20][:6]
    t = run_roles(build(unit=42, bits=20, period=120), perm, {"tx": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_sirc_host_running_dry_waits_with_ir_high():
    """With no frame waiting the remote waits in its POP with IR high, and the receivers wait for
    the next start burst with no limit: nothing is logged. A lone first word of a 20-bit frame
    sends nothing."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(bits=20), perm, {"tx": [0x123, 0x45, 0x678]})
    assert t.quiescent
    assert_clean(t, perm, [0x123, 0x45])
    assert len(t.wire_edges[IR]) % 2 == 0          # whole bursts: IR ends high


@pytest.mark.parametrize("bits,unit,period", [(12, 200, 75), (15, 64, 75), (20, 200, 75), (12, 42, 120),
                                              (20, 498, 67), (15, 400, 52)])
def test_the_frame_period(bits, unit, period):
    """While the host has frames waiting, start bursts fall every `period` units, to the cycle
    (at an even unit), whatever the frame's bits: a 1 is a unit longer than a 0, and the remote
    waits a unit more after each 0. This pins OVERHEAD, the remote's untimed instructions."""
    data = MIXED[bits] + tx_words(n=2, seed=unit, bits=bits)
    t = run_roles(build(unit=unit, bits=bits, period=period), (Role.P0, Role.MON), {"tx": data},
                  max_ticks=(len(data) + 1) * period * unit)
    assert_clean(t, (Role.P0, Role.MON), data)
    e = t.wire_edges[IR]
    # falls (the even edges) after the idle line: inside a frame IR is high a unit at most
    starts = [e[i] for i in range(0, len(e), 2) if i == 0 or e[i] - e[i - 1] > 2 * unit]
    assert len(starts) == len(data) // (2 if bits == 20 else 1)
    assert [b - a for a, b in zip(starts, starts[1:])] == [period * unit] * (len(starts) - 1)


def test_the_default_period_is_45ms():
    assert 75 * NOM_UNIT == 45 * 40_000
    for bits in (12, 15, 20):
        assert gap_cycles(NOM_UNIT, bits, 75) > 0


def test_bad_builds_are_refused():
    for u in (7, 32767):
        with pytest.raises(ValueError, match="unit"):
            get("sirc").build(unit=u)
    for b in (11, 16):
        with pytest.raises(ValueError, match="bits"):
            get("sirc").build(unit=FAST, bits=b)
    with pytest.raises(ValueError, match="period"):
        get("sirc").build(unit=FAST, bits=20, period=66)
    with pytest.raises(CompileError):
        compile_desc(build(unit=41, period=120))
    compile_desc(build(unit=42, bits=20, period=68))
    with pytest.raises(CompileError):                   # the receivers' push and their turn after it
        compile_desc(build(unit=42, bits=20, period=67))


def test_the_default_build_compiles_at_the_real_unit():
    for bits in (12, 15, 20):
        compile_desc(get("sirc").build(bits=bits))
        compile_desc(get("sirc").build(bits=bits, tolerance_ppm=0))


def test_the_wire_at_40mhz():
    """The library's remote at the sign-off clock: every burst and space of a 12-bit frame as
    SIRC's to the cycle (25 ns), and a monitor decoding it. The run stops after the frame's end
    checks (the 45 ms period is test_the_frame_period's and test_the_default_period_is_45ms's)."""
    w = 0xA95
    t = run_roles(get("sirc").build(), (Role.P0, Role.MON), {"tx": [w]}, max_ticks=1_000_000)
    assert_clean(t, (Role.P0, Role.MON), [w])
    u = 24000
    widths = [4 * u, u] + [x for b in (w >> i & 1 for i in range(12)) for x in ((2 if b else 1) * u, u)]
    e = t.wire_edges[IR]
    want = [e[0]]
    for x in widths[:-1]:                   # the last space runs into the idle line
        want.append(want[-1] + x)
    assert e == want


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WU = 100                                    # the waveforms' unit: 600 µs is 100 cycles
US = WU * TPC / 600                         # ticks per µs


def sirc_bits(command, address, extended=None, abits=5):
    """A frame's bits, LSB first: 7 command bits, the address (5 or 8 bits), the extended byte."""
    out = [command >> k & 1 for k in range(7)] + [address >> k & 1 for k in range(abits)]
    return out + ([extended >> k & 1 for k in range(8)] if extended is not None else [])


def segments(frames, scale=1.0, skew=0.0, gap_us=10000.0, start_us=2400.0, edit=None):
    """(level, µs) for frames (lists of bits) from SIRC's timings: a 2.4 ms start burst, 0.6 ms
    spaces, 1.2 ms bursts for a 1 and 0.6 ms for a 0, each stretched by `scale`, with `skew` µs
    added to every burst and taken off every space (a receiver module's output runs long or
    short), and IR high `gap_us` around. `edit(i, seg)` may change frame i's segments."""
    seg = [(1, gap_us)]
    lo = lambda us: (0, us * scale + skew)          # noqa: E731
    hi = lambda us: (1, us * scale - skew)          # noqa: E731
    for i, bits in enumerate(frames):
        f = [lo(start_us), hi(600)]
        for b in bits:
            f += [lo(1200 if b else 600), hi(600)]
        if edit:
            edit(i, f)
        seg += f + [(1, gap_us)]
    return seg


def to_glitches(seg, unit=WU):
    """Forced lows (an undriven IR reads 1) at TPC ticks a cycle, 600 µs = `unit` cycles, and the
    run's end."""
    gl, t = [], 0
    for level, us in seg:
        n = round(us * unit * TPC / 600)
        if level == 0:
            gl.append(Glitch(IR, t, n, 0))
        t += n
    return gl, t


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, unit=WU, bits=12):
    gl, end = to_glitches(seg, unit)
    img = compile_desc(build(unit=unit, bits=bits))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


# (command, address): all zero, all one, alternating, and a remote's (a TV's power key, 0x15, 1)
CODES = [(0, 0), (127, 31), (0x55, 0x0A), (0x2A, 0x15), (0x15, 1)]
FRAMES = [sirc_bits(c, a) for c, a in CODES]
WANT = [c | a << 7 for c, a in CODES]
TIMINGS = {                                 # (scale, skew µs)
    "nominal": (1.0, 0.0),
    "10pct-fast": (0.9, 0.0),
    "10pct-slow": (1.1, 0.0),
    "bursts-long": (1.0, 150.0),            # a receiver module's output: bursts +150 µs, spaces -150
    "bursts-short": (1.0, -150.0),
}
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("name", list(TIMINGS))
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_waveform_built_apart(name, role):
    """12-bit frames from SIRC's timings, nominal, uniformly 10% off either way, and with every burst
    150 µs long or short (spaces as much the other way): the receiver and a monitor push every frame,
    nothing logged, with their clock nominal or 2% off either way."""
    seg = segments(FRAMES, *TIMINGS[name])
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(seg, role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == WANT, clock


@pytest.mark.parametrize("bits", [15, 20])
def test_15_and_20_bit_frames_built_apart(bits):
    """15 bits: an 8-bit address; 20 bits: a 5-bit address and an extended byte, in a second word."""
    if bits == 15:
        codes = [(0, 0), (127, 255), (0x55, 0xAA), (0x1C, 0x9A)]
        frames = [sirc_bits(c, a, abits=8) for c, a in codes]
        want = [c | a << 7 for c, a in codes]
    else:
        codes = [(0, 0, 0), (127, 31, 255), (0x55, 0x0A, 0xAA), (0x0C, 0x1A, 0xE5)]
        frames = [sirc_bits(c, a, x) for c, a, x in codes]
        want = [w for c, a, x in codes for w in (c | a << 7, x)]
    for scale, skew in ((1.0, 0.0), (0.9, 120.0), (1.1, -120.0)):
        et = receive(segments(frames, scale, skew), bits=bits)
        assert not et.events and et.rx == want, (scale, skew)


def test_the_pace_window():
    """At 400 cycles a unit, a remote from 22% fast to 24% slow decodes; 26% fast or 27% slow
    doesn't: a 1's burst must outlast the sample at 1.5 units and a 0's next burst start after it
    (plus the receiver's turn, about 10 cycles: 0.025 unit here), and a bit's edges after the sample
    come by 2.5 units."""
    for scale, ok in ((0.78, True), (1.24, True), (0.74, False), (1.27, False)):
        et = receive(segments(FRAMES[:3], scale), unit=400)
        assert (et.rx == WANT[:3]) == ok, scale
        assert not et.events if ok else et.events, scale


def test_the_skew_window():
    """A receiver module's output with every burst 240 µs long or short decodes, with nothing
    logged (0.4 units: the windows are half a unit each side, less the receiver's turn and drift);
    290 µs either way doesn't (a 0's burst then reads as a 1, or a 1's as a 0, or a space is gone
    at its sample)."""
    for skew, ok in ((240.0, True), (-240.0, True), (290.0, False), (-290.0, False)):
        et = receive(segments(FRAMES[:3], 1.0, skew))
        assert (et.rx == WANT[:3]) == ok, skew
        assert not et.events if ok else et.events, skew


def test_the_start_burst_window():
    """The start burst must last 2.83 to 5 units (4 units -29% +25%): 1.75 and 2.9 ms decode, 1.65
    and 3.1 ms are dropped. 1.2 ms, a 1's burst, is far from it."""
    for ms, ok in ((1.75, True), (2.9, True), (1.65, False), (3.1, False), (1.2, False)):
        et = receive(segments(FRAMES[:2], start_us=ms * 1000))
        assert et.rx == (WANT[:2] if ok else []), ms
        assert not et.events if ok else et.events, ms


def test_the_threshold_between_a_0_and_a_1():
    """The sample 900 µs (1.5 units) after a burst's fall: a 0's burst of 1.4 units and a 1's of 1.6
    still decode (spaces a unit); a 0's burst of 1.7 units reads as a 1. SIRC has no check field,
    so that frame comes out with the bit set, as any SIRC receiver would read it."""
    bits = sirc_bits(0x2A, 0x0B)                            # bit 0 is a 0

    def frame(zero, one, first=None):
        seg = [(1, 4000), (0, 2400), (1, 600)]
        for k, b in enumerate(bits):
            w = (first if k == 0 and first else one if b else zero) * 600
            seg += [(0, w), (1, 600)]
        return seg + [(1, 4000)]
    et = receive(frame(1.4, 1.6))
    assert et.rx == [0x2A | 0x0B << 7] and not et.events
    et = receive(frame(1.0, 2.0, first=1.7))
    assert et.rx == [0x2B | 0x0B << 7] and not et.events


def test_a_lost_edge_drops_the_frame():
    """Frame 2 of 3 loses the rise after command bit 3 (a 0's burst runs into bit 4's): the
    receivers log TIMEOUT or LEVEL then ABORT, may take the frame's later bursts for start bursts
    and drop each, and push frames 1 and 3 whole."""
    def lose(i, f):
        if i == 1:
            k = 2 + 2 * 3                       # bit 3's burst, then its space
            f[k:k + 3] = [(0, f[k][1] + f[k + 1][1] + f[k + 2][1])]
    codes = [(0x11, 2), (0x55, 0x0A), (0x22, 4)]
    for role in (Role.P1, Role.MON):
        et = receive(segments([sirc_bits(c, a) for c, a in codes], edit=lose), role)
        kinds = [e.kind for e in et.events]
        assert kinds[0] in ("TIMEOUT", "LEVEL") and kinds[1] == "ABORT", kinds
        assert set(kinds) <= {"TIMEOUT", "LEVEL", "ABORT"}, kinds
        assert et.rx == [0x11 | 2 << 7, 0x22 | 4 << 7]


@pytest.mark.parametrize("bits,sent", [(12, 15), (12, 20), (15, 12), (15, 20), (20, 12), (20, 15)])
def test_a_frame_of_another_width_is_dropped(bits, sent):
    """A receiver built for one width drops a frame of another: a wider one has a burst where IR
    must still be high (LEVEL), a narrower one no fall where the next bit's must come (TIMEOUT).
    The rest of a wider frame is dropped as a receiver out of step drops it. The frames of its own
    width around it come whole."""
    def frame(c, a, width):
        return sirc_bits(c, a & (0xFF if width == 15 else 0x1F), 0xA5 if width == 20 else None,
                         abits=8 if width == 15 else 5)

    def want(c, a):
        return [c | (a & (0xFF if bits == 15 else 0x1F)) << 7] + ([0xA5] if bits == 20 else [])
    frames = [frame(0x33, 0x13, bits), frame(0x44, 0x14, sent), frame(0x55, 0x15, bits)]
    et = receive(segments(frames), bits=bits)
    kinds = [e.kind for e in et.events]
    assert kinds[:2] == (["LEVEL", "ABORT"] if sent > bits else ["TIMEOUT", "ABORT"]), kinds
    assert set(kinds[2:]) <= {"LEVEL", "ABORT"}, kinds
    assert et.rx == want(0x33, 0x13) + want(0x55, 0x15)


def started_at_each_edge(first, nxt, want, scale=1.0, skew=0.0, bits=12):
    """A monitor started 2 cycles before each edge of frame `first` but its start burst's fall,
    then frame `nxt`: it pushes `want` (nxt's words) and logs no more than LEVEL, TIMEOUT, ABORT."""
    img = compile_desc(build(unit=WU, bits=bits))
    gl, end = to_glitches(segments([first, nxt], scale, skew))
    edges = sorted({g.start for g in gl} | {g.start + g.length for g in gl})
    for x in [x for x in edges if x < gl[1 + len(first)].start][1:]:        # frame 1's edges
        cut = x - 8
        g2 = [Glitch(IR, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
              for g in gl if g.start + g.length > cut]
        et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=g2).run(end - cut + 1000).engines[0]
        assert et.rx == want, (first, scale, skew, x)
        assert set(e.kind for e in et.events) <= {"LEVEL", "TIMEOUT", "ABORT"}, (first, scale, skew, x)


NXT = {12: (sirc_bits(0x09, 0x09), [0x09 | 0x09 << 7]),
       15: (sirc_bits(0x09, 0x89, abits=8), [0x09 | 0x89 << 7])}


@pytest.mark.parametrize("first", sweep([[1] * 12, [0] * 12, [0, 1] * 6, sirc_bits(0x15, 1)], 2), ids=str)
def test_no_fake_frame_from_a_receiver_started_at_any_edge(first):
    """A receiver started just before any edge of a frame (any but the start burst's fall) takes a
    bit's burst for a start burst: a space follows it within 2.5 units, longer than the third of a
    unit between the start burst's samples, so the receiver drops it (LEVEL), and each later one,
    and pushes nothing until the next frame, which comes whole. Frames of all 1s, all 0s,
    alternating bits and a remote's key (every other one unless TOOLCHAIN_LONG)."""
    started_at_each_edge(first, *NXT[12])


# (scale, skew µs) inside the windows: every frame here decodes when received in step
OFF_PACE = [(0.85, 0.0), (0.85, 150.0), (1.0, -150.0), (1.0, 150.0), (1.15, 0.0), (1.15, -150.0),
            (0.9, 100.0), (1.1, 100.0)]
FIRSTS = {"ones": [1] * 12, "alternating": [0, 1] * 6, "zeros-key": sirc_bits(0x01, 0x10)}


@pytest.mark.parametrize("first,scale,skew", sweep([(f, *p) for p in OFF_PACE for f in FIRSTS], 4))
def test_no_fake_frame_out_of_step_off_pace(first, scale, skew):
    """As above with the remote off its pace and its bursts stretched or squeezed, over a grid
    inside the windows, for all 1s (where samples at 1 and 3 units only took a 1, its space and
    the next 1 for a start burst) and frames with 0s (where samples at 1.125, 2.5 and 3 units took
    a 0 and the next bit for one, once the 0's burst outlasted 1.125 units). Sampled unless
    TOOLCHAIN_LONG."""
    started_at_each_edge(FIRSTS[first], *NXT[12], scale, skew)


F15 = sirc_bits(0x2A, 0x96, abits=8)        # 15 and 20 bits, with 0s
F20 = sirc_bits(0x2A, 0x05, 0x96)
F15_0, F20_0 = [0] * 15, [0] * 20
WIDER = ([(12, "20-bit-0s", 1.0, 150.0), (15, "20-bit-0s", 1.15, 0.0)]       # the review's (12-22)
         + sweep([(rx, f, *p) for p in OFF_PACE for rx, f in ((12, "15-bit"), (12, "20-bit"), (15, "20-bit"))], 12))


@pytest.mark.parametrize("rx,first,scale,skew", WIDER)
def test_no_fake_frame_from_the_rest_of_a_wider_frame(rx, first, scale, skew):
    """A 12- or 15-bit receiver started at each edge of a wider frame: after a fake start burst
    the frame's last bits would make a frame of its width. The start burst's samples drop every one
    (the 12-22 review found a 12-bit receiver pushing 0xFFF or 0x0 from 20-bit frames, and 15-bit
    from 20 and 12-bit from 15 pushing 0x0, at bursts 90-150 µs long or a remote 13-15% slow), and
    the next frame of its width comes whole. Over the grid above, sampled unless TOOLCHAIN_LONG."""
    frame = {"15-bit": F15, "20-bit": F20, "20-bit-0s": F20_0, "15-bit-0s": F15_0}[first]
    started_at_each_edge(frame, *NXT[rx], scale, skew, bits=rx)


def test_a_receiver_started_mid_frame_waits_for_the_next():
    """A monitor that starts 8 ms into a frame drops the rest of it, then takes the next whole."""
    seg = segments(FRAMES[:3])
    gl, end = to_glitches(seg)
    cut = round((10000 + 8000) * US)
    gl = [Glitch(IR, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in gl if g.start + g.length > cut]
    et = System([EngineSpec(compile_desc(build(unit=WU)), Role.MON, clock=(1, TPC))],
                glitches=gl).run(end - cut + 1000).engines[0]
    assert set(e.kind for e in et.events) <= {"LEVEL", "ABORT"}
    assert et.rx == WANT[1:3]


def test_a_0s_next_burst_15_percent_early_decodes():
    """A 0's burst then a space of 0.7 units, so the next burst falls 1.7 units after the 0's, not 2:
    the frame decodes, with nothing logged (the next test)."""
    bits = sirc_bits(0x2A, 0x0B)

    def early(i, f):
        f[3] = (1, 0.7 * 600)                   # bit 0 (a 0): its space
    et = receive(segments([bits], edit=early))
    assert et.rx == [0x2A | 0x0B << 7] and not et.events


@pytest.mark.xfail(strict=True, reason="documented limit (sirc.py): a bit's fall is followed by a COND whose "
                                       "nominal is 0 after the sample, so its min is 0 (isa §6 T2) and an early "
                                       "burst can't log EARLY")
def test_an_early_burst_logs_early():
    """The same frame: a receiver that checked each fall against a lower limit would log EARLY."""
    bits = sirc_bits(0x2A, 0x0B)

    def early(i, f):
        f[3] = (1, 0.7 * 600)
    assert any(e.kind == "EARLY" for e in receive(segments([bits], edit=early)).events)
