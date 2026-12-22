"""The EM4100 RFID library protocol (emu/protocols/em4100.py): a tag sending its 64-bit Manchester
frame on a reader front end's demodulated line, in every role assignment, at 2% drift, and the reader
and a monitor against waveforms built here from the EM4102 datasheet, not by the library: nominal,
the tag's pace off, highs stretched and lows squeezed as a front end's output does, the
complement polarity, a bad row parity, column parity or stop bit, a lost mid-bit edge, a short
frame, and a receiver started at every edge of a frame.

Three host words an ID: the version byte, the serial's high and low 16 bits. The receivers push
the three words of every clean frame."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.em4100 import NOM_HALF, half_cycles

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

DATA = 0
FAST = 100                                  # a short half-bit keeps the runs fast


def words(ids):
    return [w for v, s in ids for w in (v, s >> 16, s & 0xFFFF)]


def tag_ids(n=3, seed=1):
    rng = random.Random(seed)
    return [(rng.randrange(256), rng.randrange(1 << 32)) for _ in range(n)]


def build(half=FAST, **kw):
    return get("em4100").build(half=half, **kw)


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


# all-zero and all-one fields, alternating bits, a run of 1s after the header (version 0xF?), and
# nibbles that make the longest runs of 1s and 0s a frame can have
MIXED = [(0x00, 0), (0xFF, 0xFFFF_FFFF), (0xAA, 0xAAAA_AAAA), (0x55, 0x5555_5555), (0xF0, 0x0F0F_0F0F),
         (0x77, 0xF7F7_0000)]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_em4100_all_role_permutations(perm):
    data = words(MIXED[:4] if perm[0] != Role.P0 else MIXED)
    t = run_roles(build(), perm, {"tag": data}, max_ticks=1_000_000)
    assert t.quiescent
    assert_clean(t, perm, data)


@pytest.mark.parametrize("frames", [2, 3])
def test_each_id_is_sent_frames_times(frames):
    """The tag sends each ID `frames` times back to back, and the receivers push every frame."""
    ids = tag_ids(2, seed=frames)
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(frames=frames), perm, {"tag": words(ids)}, max_ticks=2_000_000)
    assert_clean(t, perm, [w for i in ids for _ in range(frames) for w in words([i])])


def test_version_bits_above_7_are_ignored():
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"tag": [0xAB12, 0x1234, 0x5678, 0xFF00, 0, 1]}, max_ticks=400_000)
    assert_clean(t, perm, [0x12, 0x1234, 0x5678, 0x00, 0, 1])


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_em4100_drift_within_tolerance(tx_fast, phase):
    """The tag 2% faster or slower than the reader and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = words(MIXED[1:2] + tag_ids(n=1, seed=phase))
    t = run_roles(build(), perm, {"tag": data}, clocks=clocks, phases={1: phase, 2: phase}, max_ticks=3_000_000)
    assert_clean(t, perm, data)


@pytest.mark.parametrize("polarity", ["active-low", "active-high"])
def test_em4100_shortest_half_runs_clean_at_2pct(polarity):
    """Rule cross-check: the shortest half-bit the compiler accepts at 2% is 80 cycles at
    active-low and 78 at active-high (T5-overrun: the tag's own turn, its bit's state update and its
    choice of the next bit, before the next first half), and it runs clean with the full 2% drift at
    every sub-cycle phase, either way."""
    h = shortest(lambda n: build(half=n, polarity=polarity), 8, 200, "half")
    assert h == {"active-low": 80, "active-high": 78}[polarity]
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), sweep(range(4), 2)):
        data = words([(0xAA, 0x5555_AAAA)])
        t = run_roles(build(half=h, polarity=polarity), perm, {"tag": data}, clocks={0: fast, 1: slow, 2: slow},
                      phases={1: phase, 2: phase}, max_ticks=1_000_000)
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_em4100_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = words(MIXED[:3])
    t = run_roles(build(half=80), perm, {"tag": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


@pytest.mark.parametrize("polarity,idle", [("active-low", 0), ("active-high", 1)])
def test_em4100_host_running_dry_stops_after_a_stop_bit(polarity, idle):
    """With no ID waiting the tag stops after a stop bit, the line at its second half (the idle
    level), and the receivers wait for the next header with no limit: nothing is logged."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = words([(0x01, 0x2345_6789)])
    t = run_roles(build(polarity=polarity), perm, {"tag": data})
    assert t.quiescent
    assert_clean(t, perm, data)
    assert len(t.wire_edges[DATA]) % 2 == (1 if idle == 0 else 0)    # an idle-0 line's start-up pulse: one more


def test_a_late_id_follows_a_gap():
    """An ID pushed long after the first: the tag waits in its POP, the receivers in the next
    header's first mid-bit edge, and the second ID comes out clean."""
    perm = (Role.P0, Role.P1, Role.MON)
    img = compile_desc(build())
    s = System([EngineSpec(img, r) for r in perm])
    s.host_push(0, words([(1, 2)]))
    s.host_push(0, words([(3, 4)]), at_tick=60_000)
    t = s.run(500_000)
    assert t.quiescent
    assert_clean(t, perm, words([(1, 2), (3, 4)]))


def test_frames_0_repeats_the_first_id_for_ever():
    """`frames=0`: the tag sends its first ID for ever, as a real tag does, and never takes another."""
    perm = (Role.P0, Role.MON)
    t = run_roles(build(frames=0), perm, {"tag": words([(9, 0xDEAD_BEEF), (1, 1)])}, max_ticks=5 * 128 * FAST + 500)
    assert not t.quiescent
    assert t.engines[1].rx == words([(9, 0xDEAD_BEEF)]) * 5 and not t.engines[1].events
    assert t.engines[0].tx_left == 3


def test_bad_builds_are_refused():
    for h in (7, 65535):
        with pytest.raises(ValueError, match="half"):
            get("em4100").build(half=h)
    for f in (-1, 4096):
        with pytest.raises(ValueError, match="frames"):
            get("em4100").build(frames=f)
    with pytest.raises(ValueError, match="polarity"):
        get("em4100").build(polarity="inverted")
    with pytest.raises(ValueError, match="rate"):
        half_cycles(48)
    with pytest.raises(CompileError):
        compile_desc(build(half=79))


def test_the_default_build_compiles_at_every_rate():
    """RF/64 (the default), RF/32 and RF/16 at 125 kHz: 512, 256 and 128 µs a bit."""
    assert [half_cycles(r) for r in (64, 32, 16)] == [NOM_HALF, 5120, 2560] == [10240, 5120, 2560]
    for r in (64, 32, 16):
        compile_desc(get("em4100").build(half=half_cycles(r)))
    compile_desc(get("em4100").build(tolerance_ppm=0, polarity="active-high"))


# ------------------------------------------------- waveforms built here, apart from the library
def frame_of(version, serial):
    """The 64 bits sent, from the EM4102 datasheet's Fig. 5: nine 1s; ten rows of four data bits
    (the version byte, then the serial, MSB first) each followed by its even parity; the four
    column parities (even); a stop bit 0."""
    data = [version >> (7 - i) & 1 for i in range(8)] + [serial >> (31 - i) & 1 for i in range(32)]
    rows = [data[4 * r:4 * r + 4] for r in range(10)]
    bits = [1] * 9
    for row in rows:
        bits += row + [sum(row) % 2]
    return bits + [sum(row[c] for row in rows) % 2 for c in range(4)] + [0]


def halves(bits, polarity="active-low"):
    """Fig. 6: a 1 is low then high on the amplitude line (sigrok's active-low); active-high the
    complement."""
    out = [lv for b in bits for lv in (1 - b, b)]
    return out if polarity == "active-low" else [1 - lv for lv in out]


TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WH = 100                                    # the waveforms' half-bit: 256 µs is 100 cycles
HALF_US = 256.0


def segments(frames, scale=1.0, skew=0.0, gap_us=3000.0, polarity="active-low", edit=None):
    """(level, µs): the line idle `gap_us` (at the stop bit's second-half level), the frames (bit
    lists) back to back, each half-bit stretched by `scale`, with `skew` µs added to every high run
    and taken off every low one (a front end's duty-cycle distortion), then idle again.
    `edit(i, halves)` may change frame i's halves."""
    idle = 0 if polarity == "active-low" else 1
    hs = []
    for i, bits in enumerate(frames):
        h = halves(bits, polarity)
        if edit:
            edit(i, h)
        hs += h
    runs = [[idle, 0]]
    for lv in hs:
        if lv == runs[-1][0]:
            runs[-1][1] += 1
        else:
            runs.append([lv, 1])
    seg = [(idle, gap_us)]
    for lv, n in runs:
        if n:
            seg.append((lv, n * HALF_US * scale + (skew if lv else -skew)))
    return seg + [(idle, gap_us)]


def to_glitches(seg, half=WH, tpc=TPC):
    """Forced levels at `tpc` ticks a cycle, 256 µs = `half` cycles, and the run's end. An undriven
    line reads 1 (its pull-up), so the lows are forced, and the highs too, so that a glitch list cut
    anywhere keeps its levels; the last level holds 2000 ticks past the end."""
    gl, t = [], 0
    for level, us in seg:
        n = round(us * half * tpc / HALF_US)
        gl.append(Glitch(DATA, t, n, level))
        t += n
    gl[-1] = Glitch(DATA, gl[-1].start, gl[-1].length + 2000, gl[-1].value)
    return gl, t


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, half=WH, **kw):
    gl, end = to_glitches(seg, half)
    img = compile_desc(build(half=half, **kw))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


IDS = [(0x00, 0), (0xFF, 0xFFFF_FFFF), (0x12, 0x3456_789A), (0xA5, 0x5A5A_C3C3), (0xF0, 0x0F0F_0F0F)]
DECODE = [IDS[0], IDS[1], IDS[3]]           # each test's frames: few, to keep the runs short
TIMINGS = {                                 # (scale, skew µs)
    "nominal": (1.0, 0.0),
    "10pct-fast": (0.9, 0.0),
    "10pct-slow": (1.1, 0.0),
    "highs-long": (1.0, 60.0),              # a front end's output: highs +60 µs, lows -60
    "highs-short": (1.0, -60.0),
}
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("name", list(TIMINGS))
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_waveform_built_apart(name, role):
    """Frames from the datasheet, back to back, nominal, uniformly 10% off either way, and with every
    high run 60 µs long or short (lows as much the other way): the reader and a monitor push every
    frame, nothing logged, with their clock nominal or 2% off either way."""
    seg = segments([frame_of(*i) for i in DECODE], *TIMINGS[name])
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(seg, role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == words(DECODE), clock


def test_the_complement_polarity():
    """`polarity="active-high"`: the complement waveform, the line idle high."""
    for role in (Role.P1, Role.MON):
        et = receive(segments([frame_of(*i) for i in IDS[:3]], polarity="active-high"), role,
                     polarity="active-high")
        assert not et.events and et.rx == words(IDS[:3])
    # the default reads none of it: not one frame comes out
    assert receive(segments([frame_of(*i) for i in IDS[:3]], polarity="active-high")).rx == []


def test_the_pace_window():
    """A tag from 22% fast to 26% slow decodes; 24% fast or 28% slow doesn't. A mid-bit edge must
    come by 2.5h (the COND's max, h/2 after its nominal), and after the sample at 1.5h plus the
    receiver's turn, a few cycles: about 0.03h here, nothing at 10240."""
    ids = IDS[1:3]
    for scale, ok in ((0.78, True), (1.26, True), (0.76, False), (1.28, False)):
        et = receive(segments([frame_of(*i) for i in ids], scale))
        assert (et.rx == words(ids)) == ok, scale
        assert not et.events if ok else et.events, scale


def test_the_skew_window():
    """Highs up to 110 µs long or short (lows as much the other way) decode, 120 µs doesn't. The skew
    moves every fall against every rise, so a mid-bit edge after one of the other kind comes 2h
    plus or minus the skew after it: past 2.5h (the COND's max), or before the sample at 1.5h plus
    the receiver's turn."""
    ids = IDS[1:3]
    for skew, ok in ((110.0, True), (-110.0, True), (120.0, False), (-120.0, False)):
        et = receive(segments([frame_of(*i) for i in ids], 1.0, skew))
        assert (et.rx == words(ids)) == ok, skew


def corrupt(i_bad, pos):
    """A bit flipped in frame i_bad, its halves swapped (still Manchester)."""
    def edit(i, hs):
        if i == i_bad:
            hs[2 * pos], hs[2 * pos + 1] = hs[2 * pos + 1], hs[2 * pos]
    return edit


@pytest.mark.parametrize("pos,what", [(13, "row 0's parity"), (9, "a data bit"), (58, "row 9's parity"),
                                      (59, "column parity 0"), (62, "column parity 3")])
def test_a_bad_parity_drops_the_frame(pos, what):
    """One bit of frame 1 of 3 flipped (a data bit fails its row and column; a parity bit its own):
    the receivers push frames 0 and 2 whole, and log nothing (a bad frame isn't a timing failure)."""
    ids = IDS[2:5]
    et = receive(segments([frame_of(*i) for i in ids], edit=corrupt(1, pos)), Role.P1 if pos % 2 else Role.MON)
    assert not et.events, what
    assert et.rx == words([ids[0], ids[2]]), what


def test_a_stop_bit_1_drops_that_frame_and_the_next():
    """Frame 1 of 4 with its stop bit 1: dropped, and frame 2 too, as its header then follows a 1,
    not a 0 (nine 1s after a 0 is the header); frames 0 and 3 come out."""
    ids = IDS[1:5]
    et = receive(segments([frame_of(*i) for i in ids], edit=corrupt(1, 63)))
    assert et.rx == words([ids[0], ids[3]])


def test_a_lost_mid_bit_edge_drops_the_frame():
    """Frame 1 of 3 with a data bit's mid-bit edge lost (its second half at its first half's level):
    the receivers log TIMEOUT or LEVEL then ABORT, wait for the next 1's mid-bit edge, and push
    frames 0 and 2 whole."""
    ids = IDS[2:5]

    def lose(i, hs):
        if i == 1:
            hs[2 * 20 + 1] = hs[2 * 20]
    for role in (Role.P1, Role.MON):
        et = receive(segments([frame_of(*i) for i in ids], edit=lose), role)
        kinds = [e.kind for e in et.events]
        assert kinds[0] in ("TIMEOUT", "LEVEL") and kinds[1] == "ABORT", kinds
        assert set(kinds) <= {"TIMEOUT", "LEVEL", "ABORT"}, kinds
        assert et.rx == words([ids[0], ids[2]])


@pytest.mark.parametrize("n", [10, 40, 63])
def test_a_short_frame_pushes_nothing(n):
    """A frame cut after n bits, then the line idle, then a whole frame: only that one comes out."""
    a, b = IDS[2], IDS[3]
    seg = segments([frame_of(*a)[:n]]) + segments([frame_of(*b)])
    et = receive(seg)
    assert et.rx == words([b])


def cut_at(gl, cut):
    """The glitches from tick `cut` on, as a run started then sees them."""
    return [Glitch(DATA, max(0, g.start - cut), g.length - max(0, cut - g.start), g.value)
            for g in gl if g.start + g.length > cut]


LEAD = 15       # cycles a receiver starts before a rise: its first COND watches from about 8 in


def test_no_fake_id_from_a_receiver_started_at_any_edge():
    """A receiver started just before any rise of a frame (one started before a fall waits for the
    next rise, so it is the same) never pushes anything but whole frames that followed. Before the
    header's first mid-bit rise it takes all three frames. It takes a boundary edge between two 0s
    for a mid-bit edge and runs out of step until the 0s end, or a 1's mid-bit edge for a header's
    first bit, and a false header then fails a parity or the stop bit. Started before header bit j's
    rise, j from 1 to the number of 1s the version begins with (at most 4), it finds a false header
    j bits late, whose stop bit falls on the next header's bit j - 1, a 1: that header then doesn't
    follow a 0, and the frame after it is the first out. From any later rise it pushes the next frame
    whole. Every rise of the header and D00-D03 for an ID of 1s, a sample of them for the others,
    and a sample of the rest (all with TOOLCHAIN_LONG=1), of frames with long runs of equal bits
    (each boundary an edge) and alternating ones, the receiver at the waveform's clock (1 tick a
    cycle) to keep it quick."""
    img = compile_desc(build(half=WH))
    for first in ((0xFF, 0xFFFF_FFFF), (0x00, 0), (0xF7, 0xAAAA_5555)):
        ids = [first, (0x31, 0x4159_2653), (0x27, 0x1828_1828)]
        ones = next(k for k in range(5) if k == 4 or not first[0] >> 7 - k & 1)
        gl, end = to_glitches(segments([frame_of(*i) for i in ids], gap_us=600.0), tpc=1)
        f0 = gl[1].start                                            # frame 0's first half-bit
        rises = [g.start for g in gl[2:] if g.start < f0 + 128 * WH and g.value == 1]
        head = [x for x in rises if x < f0 + 2 * 13 * WH]            # the header and D00-D03
        for x in (sweep(head, {0xFF: 1, 0xF7: 2, 0x00: 3}[first[0]])
                  + sweep([x for x in rises if x not in head], 10)):
            k = rises.index(x)
            et = System([EngineSpec(img, Role.MON)], glitches=cut_at(gl, x - LEAD)).run(end - x + LEAD + 1000).engines[0]
            want = ids if k == 0 else ids[2:] if k <= ones else ids[1:]
            assert et.rx == words(want), (first, k)
            assert set(e.kind for e in et.events) <= {"TIMEOUT", "LEVEL", "ABORT"}, (first, k)


@pytest.mark.parametrize("gap_h,lost", [(0, True), (0.5, True), (0.6, True), (0.65, False), (1.0, False),
                                        (5.0, False)])
def test_a_false_header_before_a_pause(gap_h, lost):
    """A receiver started at header bit 2's or 4's rise of an ID whose false frame (2 or 4 bits late)
    passes every row and column parity, so that only its stop bit, past the real frame's end, can
    show it; and the tag pausing for `gap_h` half-bits before its next ID (B, then C): no fake push.
    Up to h/2 the false stop bit's mid-bit edge waits the pause out and comes from B's header, a 1,
    so B is lost as above; past h/2 the receiver times out in the gap, and until about 0.6h its abort and restart
    end after B's first rise, so it loses B too; from 0.65h it takes B and C."""
    img = compile_desc(build(half=WH))
    B, C = (0x31, 0x4159_2653), (0x27, 0x1828_1828)
    for j, A in ((2, (0xFD, 0x1F0D_3D2E)), (4, (0xF9, 0xA905_FCF9))):
        seg = (segments([frame_of(*A)], gap_us=600.0)[:-1] + [(0, gap_h * HALF_US)]
               + segments([frame_of(*B), frame_of(*C)], gap_us=600.0)[1:])
        gl, end = to_glitches([x for x in seg if x[1] > 0], tpc=1)
        x = [g.start for g in gl[2:] if g.value == 1][j]
        et = System([EngineSpec(img, Role.MON)], glitches=cut_at(gl, x - LEAD)).run(end - x + LEAD + 1000).engines[0]
        assert et.rx == words([C] if lost else [B, C]), j
        assert [e.kind for e in et.events] == ([] if gap_h <= 0.5 else ["TIMEOUT", "ABORT"]), j


def test_a_frame_15_percent_fast_decodes():
    """Every half-bit 0.85 of 256 µs: the frame decodes, with nothing logged (the next test)."""
    et = receive(segments([frame_of(0x12, 0x3456_789A)], 0.85))
    assert et.rx == words([(0x12, 0x3456_789A)]) and not et.events


@pytest.mark.xfail(strict=True, reason="documented limit (em4100.py): the mid-bit COND's nominal is 0 after "
                                       "the sample, so its min is 0 (isa §6 T2) and an early edge can't log EARLY")
def test_an_early_mid_bit_edge_logs_early():
    """The same frame: a receiver that checked mid-bit edges against a lower limit would log EARLY."""
    assert any(e.kind == "EARLY" for e in receive(segments([frame_of(0x12, 0x3456_789A)], 0.85)).events)


def test_the_wire_at_40mhz():
    """The library's tag at the sign-off clock, RF/64: every half-bit of a frame as the datasheet's
    to the cycle (25 ns), each level from the ID sent. (Receivers at RF/64: test_sigrok's run.)"""
    ident = (0x5C, 0x0FF1_CE00)
    t = run_roles(get("em4100").build(), (Role.P0,), {"tag": words([ident])}, max_ticks=1_500_000)
    assert t.quiescent and not t.engines[0].events
    h = NOM_HALF
    e = t.wire_edges[DATA]
    assert e[0] == 1                                    # the idle-0 line's start-up pulse (isa §2) falls
    lv = halves(frame_of(*ident))
    start = e[1] - h                                    # the header's first half begins h before its rise
    want = [start + i * h for i in range(1, len(lv)) if lv[i] != lv[i - 1]]
    assert e[1:] == want


def test_frames_back_to_back_to_the_cycle():
    """While the host keeps up, frames follow with no gap, to the cycle, across a change of ID too:
    the wire is the frames' halves at exactly `half` cycles each."""
    ids = [(0x01, 0x0000_0001), (0xFE, 0xFFFF_FFFE)]
    t = run_roles(build(frames=2), (Role.P0, Role.MON), {"tag": words(ids)}, max_ticks=500_000)
    assert_clean(t, (Role.P0, Role.MON), words([ids[0], ids[0], ids[1], ids[1]]))
    lv = [x for i in ids for _ in range(2) for x in halves(frame_of(*i))]
    e = t.wire_edges[DATA]
    start = e[1] - FAST
    assert e[1:] == [start + i * FAST for i in range(1, len(lv)) if lv[i] != lv[i - 1]]
