"""The RC-5 IR library protocol (emu/protocols/rc5.py): a remote sending 14-bit Manchester frames on
a receiver module's demodulated output, in every role assignment, at 2% drift, and the receiver
and a monitor against waveforms built here from RC-5's timings, not by the library: nominal, the
remote's pace off, bursts stretched and squeezed as a receiver module's output does, S2 = 0, a
lost mid-bit edge, a 15th bit, a short frame, and a receiver started at every edge of a frame.

One word a frame: toggle << 11 | address << 6 | command, with ERR (0x1000) for S2 = 0. The
receivers push what the remote's host pushed."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.rc5 import ERR, NOM_HALF, fields, gap_cycles, word

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

IR = 0
FAST = 64                                   # a short half-bit keeps the runs fast
PER = 34                                    # and a short period


def tx_words(n=3, seed=1):
    return get("rc5").payload(random.Random(seed), n)["tx"]


def build(half=FAST, period=PER, **kw):
    return get("rc5").build(half=half, period=period, **kw)


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


# all-zero and all-one fields, each toggle, ERR alone and with every field set, alternating bits
MIXED = [0x000, 0xFFF, word(0, 0, 1), word(31, 0), word(0, 63), ERR, 0x1FFF, 0x555, 0xAAA, word(5, 12, 1)]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_rc5_all_role_permutations(perm):
    data = MIXED + tx_words()
    t = run_roles(build(), perm, {"tx": data}, max_ticks=1_000_000)
    assert t.quiescent
    assert_clean(t, perm, data)


def test_word_and_fields():
    """Extended RC-5's command bit 6 is ERR, sent as S2 inverted; the toggle is bit 11."""
    assert word(0x15, 0x2A, 1) == 0x800 | 0x15 << 6 | 0x2A
    assert word(3, 100) == ERR | 3 << 6 | (100 & 0x3F)
    for w in (0, 0x1FFF, word(9, 77, 1), word(31, 0, 0)):
        assert word(*fields(w)) == w
    for bad in ((32, 0), (0, 128), (0, 0, 2)):
        with pytest.raises(ValueError):
            word(*bad)


@pytest.mark.parametrize("perm", [(Role.P0, Role.P1, Role.MON), (Role.MON, Role.P1, Role.P0)], ids=perm_id)
def test_rc5_extended_commands(perm):
    """Commands 64-127 (extended RC-5) and 0-63 mixed: each comes out as it went in."""
    data = [word(a, c, tg) for a, c, tg in ((0, 64, 0), (31, 127, 1), (17, 63, 0), (8, 100, 1), (1, 1, 0))]
    t = run_roles(build(), perm, {"tx": data}, max_ticks=1_000_000)
    assert_clean(t, perm, data)
    assert [fields(w) for w in t.engines[1].rx][:2] == [(0, 64, 0), (31, 127, 1)]


def test_bits_above_12_are_ignored():
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"tx": [0xE123, 0x2FFF]}, max_ticks=400_000)
    assert_clean(t, perm, [0x0123, 0x0FFF])


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_rc5_drift_within_tolerance(tx_fast, phase):
    """The remote 2% faster or slower than the receiver and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = [0x000, 0x1FFF] + tx_words(seed=phase)
    t = run_roles(build(), perm, {"tx": data}, clocks=clocks, phases={1: phase, 2: phase}, max_ticks=3_000_000)
    assert_clean(t, perm, data)


def test_rc5_shortest_half_runs_clean_at_2pct():
    """Rule cross-check: the shortest half-bit the compiler accepts at 2% is 29 cycles (T5-watch: a
    receiver must be watching for a mid-bit edge before it can come, after its sample at 1.5h), and
    it runs clean with the full 2% drift at every sub-cycle phase, either way."""
    h = shortest(lambda n: build(half=n), 8, 200, "half")
    assert h == 29
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), range(4)):
        data = [0x0AAA, 0x1555] + tx_words(n=2, seed=phase)
        t = run_roles(build(half=h), perm, {"tx": data}, clocks={0: fast, 1: slow, 2: slow},
                      phases={1: phase, 2: phase}, max_ticks=1_000_000)
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_rc5_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = MIXED[:4]
    t = run_roles(build(half=29), perm, {"tx": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_rc5_host_running_dry_waits_with_ir_high():
    """With no word waiting the remote waits in its POP with IR high, and the receivers wait for
    the next S1 with no limit: nothing is logged, and IR ends high."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"tx": [0x7FF]})
    assert t.quiescent
    assert_clean(t, perm, [0x7FF])
    assert len(t.wire_edges[IR]) % 2 == 0


@pytest.mark.parametrize("half,period", [(200, 40), (200, 128), (999, 64), (1001, 41)])
def test_the_frame_period(half, period):
    """While the host has words waiting, S1 falls every `period` half-bits, to the cycle (an odd
    period at an odd half-bit is a cycle long: untimed instructions take 2). This pins OVERHEAD,
    the remote's untimed instructions between frames."""
    data = [0x000, 0x001, 0xFFF, ERR]
    t = run_roles(build(half=half, period=period), (Role.P0, Role.MON), {"tx": data},
                  max_ticks=len(data) * period * half + 10_000)
    assert_clean(t, (Role.P0, Role.MON), data)
    e = t.wire_edges[IR]
    s1 = [b for a, b in zip([-10 * half] + e, e) if b - a > 4 * half]      # falls after the idle line
    assert len(s1) == len(data)
    assert [b - a for a, b in zip(s1, s1[1:])] == [period * half + (half * period & 1)] * (len(data) - 1)


def test_rc5_period_at_40mhz_is_rc5s():
    """128 half-bits: RC-5's repeat while a key is held, 113.778 ms start to start. RC-5's half-bit
    is 32 periods of its 36 kHz carrier, 888.9 µs; the default is 35556 cycles."""
    assert abs(128 * NOM_HALF / 40e6 - 128 * 32 / 36e3) / (128 * 32 / 36e3) < 2e-5
    assert gap_cycles(NOM_HALF, 128) > 0


def test_bad_builds_are_refused():
    for h in (7, 65535):
        with pytest.raises(ValueError, match="half"):
            get("rc5").build(half=h)
    with pytest.raises(ValueError, match="period"):
        get("rc5").build(half=FAST, period=31)
    with pytest.raises(CompileError):
        compile_desc(build(half=28))


def test_the_default_build_compiles_at_the_real_half_bit():
    compile_desc(get("rc5").build())
    compile_desc(get("rc5").build(tolerance_ppm=0))


def test_the_wire_at_40mhz():
    """The library's remote at the sign-off clock: every half-bit of two frames as RC-5's to the cycle
    (25 ns), each level from the words sent, and a monitor decoding both."""
    data = [word(5, 53, 1), word(20, 10, 0)]
    t = run_roles(get("rc5").build(period=32), (Role.P0, Role.MON), {"tx": data}, max_ticks=3_000_000)
    assert_clean(t, (Role.P0, Role.MON), data)
    h = NOM_HALF
    e = t.wire_edges[IR]
    for k, w in enumerate(data):
        levels = halves(w)
        start = e[0] - h + k * 32 * h                       # S1's first half begins h before its fall
        want = [start + i * h for i in range(1, len(levels)) if levels[i] != levels[i - 1]]
        if levels[-1] == 0:
            want.append(start + 28 * h)                     # C0 a 1: IR rises at the frame's end
        assert [x for x in e if start <= x <= start + 29 * h] == want, k


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WH = 100                                    # the waveforms' half-bit: 889 µs is 100 cycles
US = WH * TPC / 889                         # ticks per µs


def frame_bits(w):
    """The 14 bits sent, MSB first: S1 = 1, S2 = not ERR, toggle, 5 address bits, 6 command bits."""
    return [1, 0 if w & ERR else 1] + [w >> k & 1 for k in range(11, -1, -1)]


def halves(w, bits=frame_bits):
    """The frame's half-bit levels: a 1 is high then low on this line."""
    return [lv for b in bits(w) for lv in (b, 1 - b)]


def segments(frames, scale=1.0, skew=0.0, gap_us=10000.0, bits=frame_bits, edit=None):
    """(level, µs) for each frame from RC-5's timings, each half-bit stretched by `scale`, with
    `skew` µs added to every low run and taken off every high one (a receiver module's output runs
    long or short), and IR high `gap_us` around. `edit(i, levels)` may change frame i's halves."""
    seg = [(1, gap_us)]
    for i, f in enumerate(frames):
        hs = halves(f, bits)
        if edit:
            edit(i, hs)
        runs = [[hs[0], 0]]                 # S1's first half is the idle line's
        for lv in hs[1:]:
            if lv == runs[-1][0]:
                runs[-1][1] += 1
            else:
                runs.append([lv, 1])
        for lv, n in runs:
            if n:
                seg.append((lv, n * 889 * scale + (skew if lv == 0 else -skew)))
        seg.append((1, gap_us))
    return seg


def to_glitches(seg, half=WH):
    """Forced lows (an undriven IR reads 1) at TPC ticks a cycle, 889 µs = `half` cycles, and the
    run's end."""
    gl, t = [], 0
    for level, us in seg:
        n = round(us * half * TPC / 889)
        if level == 0:
            gl.append(Glitch(IR, t, n, 0))
        t += n
    return gl, t


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, half=WH):
    gl, end = to_glitches(seg, half)
    img = compile_desc(build(half=half))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


FRAMES = [0x000, 0xFFF, word(21, 42, 1), word(10, 21, 0), 0x1555 & 0xFFF, word(31, 1, 1)]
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
    """Frames from RC-5's timings, nominal, uniformly 10% off either way, and with every burst 150 µs
    long or short (spaces as much the other way): the receiver and a monitor push every frame,
    nothing logged, with their clock nominal or 2% off either way."""
    seg = segments(FRAMES, *TIMINGS[name])
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(seg, role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == FRAMES, clock


def test_the_pace_window():
    """A remote from 22% fast to 26% slow decodes; 26% fast or 28% slow doesn't. A mid-bit edge must
    come by 2.5h (the COND's max, h/2 after its nominal), and after the sample at 1.5h plus the
    receiver's turn, about 10 cycles: 0.1h at this half-bit, nothing at 35556."""
    for scale, ok in ((0.78, True), (1.26, True), (0.74, False), (1.28, False)):
        et = receive(segments(FRAMES[:3], scale))
        assert (et.rx == FRAMES[:3]) == ok, scale
        assert not et.events if ok else et.events, scale


def test_the_skew_window():
    """A receiver module's output with bursts 400 µs long or 320 µs short decodes; 440 µs long or
    360 µs short doesn't. Long bursts: a low run of 2h, from a fall to a rise, then lasts past 2.5h;
    short: a 2h low run ends before the sample at 1.5h plus the receiver's turn (above)."""
    for skew, ok in ((400.0, True), (-320.0, True), (440.0, False), (-360.0, False)):
        et = receive(segments(FRAMES[:3], 1.0, skew))
        assert (et.rx == FRAMES[:3]) == ok, skew


def test_s2_zero_sets_err():
    """A standard frame with S2 = 0 (bad, or extended RC-5's command bit 6) comes out with ERR."""
    ws = [ERR | word(3, 4), ERR | 0xFFF, ERR]
    for role in (Role.P1, Role.MON):
        et = receive(segments(ws), role)
        assert not et.events and et.rx == ws
    assert [fields(w)[1] for w in ws] == [68, 127, 64]


def test_a_lost_mid_bit_edge_drops_the_frame():
    """Frame 2 of 3 has command bit 5's mid-bit edge lost (its second half at its first half's
    level): the receivers log TIMEOUT or LEVEL then ABORT, may take the frame's later edges for S1
    and drop each, and push frames 1 and 3 whole."""
    ws = [word(1, 2), word(3, 4, 1), word(5, 6)]

    def lose(i, hs):
        if i == 1:
            hs[2 * 8 + 1] = hs[2 * 8]       # bit 8 of the 14, MSB first
    for role in (Role.P1, Role.MON):
        et = receive(segments(ws, edit=lose), role)
        kinds = [e.kind for e in et.events]
        assert kinds[0] in ("TIMEOUT", "LEVEL") and kinds[1] == "ABORT", kinds
        assert set(kinds) <= {"TIMEOUT", "LEVEL", "ABORT"}, kinds
        assert et.rx == [ws[0], ws[2]]


@pytest.mark.parametrize("c0", [0, 1])
def test_a_15th_bit_after_either_c0_drops_the_frame(c0):
    """As above with C0 a 0 (IR high after its mid-bit rise) and a 1 (it rises at the frame's
    end), each followed by a 15th bit of either value."""
    w0 = 0x0AA | c0
    for extra in (0, 1):
        seg = segments([w0, 0x123], bits=lambda w: frame_bits(w) + ([extra] if w == w0 else []))
        et = receive(seg)
        assert et.rx == [0x123], (c0, extra)


def test_a_short_frame_pushes_nothing():
    """A frame of 13 bits: the receivers wait for a 14th mid-bit edge, time out and push nothing."""
    seg = segments([0x0F0, 0x00F], bits=lambda w: frame_bits(w)[:13] if w == 0x0F0 else frame_bits(w))
    et = receive(seg)
    assert et.rx == [0x00F]
    assert [e.kind for e in et.events][:2] in (["TIMEOUT", "ABORT"], ["LEVEL", "ABORT"])


def test_no_fake_frame_from_a_receiver_started_at_any_edge():
    """A receiver started just before any edge of a frame (any but S1's fall) takes the frames's
    later edges for S1 and decodes out of step: it runs into the idle line before it has 14 bits
    and pushes nothing, then takes the next frame whole. Swept over every edge of frames with
    long runs of equal bits (each boundary an edge) and alternating ones."""
    img = compile_desc(build(half=WH))
    for ws in ([0x000, word(9, 9)], [0xFFF, word(9, 9)], [0x555, word(9, 9)], [ERR, word(9, 9)]):
        gl, end = to_glitches(segments(ws))
        edges = sorted({g.start for g in gl} | {g.start + g.length for g in gl})
        first = [x for x in edges if x < gl[0].start + 30 * WH * TPC]
        for x in first[1:]:
            cut = x - 8
            g2 = [Glitch(IR, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
                  for g in gl if g.start + g.length > cut]
            et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=g2).run(end - cut + 1000).engines[0]
            assert et.rx == [ws[1]], (ws, x)
            assert set(e.kind for e in et.events) <= {"TIMEOUT", "LEVEL", "ABORT"}, (ws, x)


def test_a_frame_15_percent_fast_decodes():
    """Every half-bit 0.85 of 889 µs: the frame decodes, with nothing logged (the next test)."""
    et = receive(segments([0x0F0], 0.85))
    assert et.rx == [0x0F0] and not et.events


@pytest.mark.xfail(strict=True, reason="documented limit (rc5.py): the mid-bit COND's nominal is 0 after the "
                                       "sample, so its min is 0 (isa §6 T2) and an early edge can't log EARLY")
def test_an_early_mid_bit_edge_logs_early():
    """The same frame: a receiver that checked mid-bit edges against a lower limit would log EARLY."""
    assert any(e.kind == "EARLY" for e in receive(segments([0x0F0], 0.85)).events)
