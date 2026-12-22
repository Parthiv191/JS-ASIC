"""The Futaba S.BUS library protocol (emu/protocols/sbus.py): an RC receiver's 25-byte frames of 16
packed 11-bit channels on an inverted 8E2 UART line, in every role assignment, at 2% drift, and the
flight controller and a monitor against waveforms built here from S.BUS's public description, not
by the library: nominal, the pace off, gaps between bytes, bad parity, header and footer, a lost
start bit, short and long frames, frame gaps too short, and a receiver started anywhere in a frame.

The tx host pushes `channels` channel words and a flags word a frame; the receivers push the
`channels` channels and a status word: STATUS, the flags byte, and the error bits."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.sbus import ERR_CUT, ERR_FOOTER, ERR_GAP, ERR_HEADER, ERR_PARITY, STATUS, expect, gap_cycles, pack

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

LINE = 0
FAST = 120                                  # a short bit keeps the runs fast (S.BUS's is 400)
CH = 4                                      # channels the hosts carry in most tests
ERRS = ERR_PARITY | ERR_HEADER | ERR_FOOTER | ERR_GAP | ERR_CUT


def build(bit_cycles=FAST, channels=CH, period=None, **kw):
    return get("sbus").build(bit_cycles=bit_cycles, channels=channels, period=period, **kw)


def want(frames, channels=CH):
    """What the receivers push for (channels, flags) frames: the first `channels` channels, then
    STATUS with the flags byte."""
    return [w for chans, flags in frames for w in [c & 0x7FF for c in chans[:channels]] + [STATUS | flags & 0xFF]]


def host(frames, channels=CH):
    return [w for chans, flags in frames for w in list(chans[:channels]) + [flags]]


def assert_clean(t, perm, frames, channels=CH):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want(frames, channels)), f"engine {i} ({role.name})"


def drawn(n, seed=1, channels=16):
    rng = random.Random(seed)
    return [([rng.randrange(2048) for _ in range(channels)], rng.randrange(16)) for _ in range(n)]


# all-zero and all-one channels and flags, alternating bits both ways, each flag alone
MIXED = [([0] * 16, 0), ([0x7FF] * 16, 0xFF), ([0x555, 0x2AA] * 8, 0x0A), ([0x2AA, 0x555] * 8, 0x05),
         ([1, 2, 4, 8] * 4, 0x01), ([1024] * 16, 0x02), ([0x400, 0x3FF] * 8, 0x04), ([172, 1811] * 8, 0x08)]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_sbus_all_role_permutations(perm):
    frames = MIXED[1:3] + drawn(1)
    t = run_roles(build(), perm, {"tx": host(frames)}, max_ticks=1_000_000)
    assert t.quiescent
    assert_clean(t, perm, frames)


def test_all_sixteen_channels_on_the_model():
    """A whole frame from the host, 17 words each way (the model's host reads RX as it goes; on the
    chip the RX FIFO holds 8, so co-sim carries fewer channels)."""
    perm = (Role.P0, Role.P1, Role.MON)
    frames = MIXED[4:] + drawn(2, seed=5)
    t = run_roles(build(channels=16), perm, {"tx": host(frames, 16)}, max_ticks=2_000_000)
    assert t.quiescent
    assert_clean(t, perm, frames, 16)
    assert expect(host(frames, 16), 16) == want(frames, 16)        # the library's host-side helper


def test_host_words_out_of_range_are_masked():
    """Bits above a channel's 11 and the flags' 8 are dropped: 0xFFFF goes out as 0x7FF, 0x8000 and
    0x0800 as 0, flags 0x1FF as 0xFF and 0xFF00 as 0."""
    words = [0xFFFF, 0x8000, 0x0800, 0x7FF, 0x1FF, 0x8001, 0xF800, 0xFFFE, 0x0C00, 0xFF00]
    t = run_roles(build(), (Role.P0, Role.MON), {"tx": words})
    frames = [([0x7FF, 0, 0, 0x7FF], 0xFF), ([1, 0, 0x7FE, 0x400], 0)]
    assert_clean(t, (Role.P0, Role.MON), frames)


# ------------------------------------------------- S.BUS from its public description, written here
def frame_bytes(chans, flags, header=0x0F, footer=0x00):
    """A frame's 25 bytes: the header, 16 channels of 11 bits packed LSB first into 22 bytes
    (channel 1's bit 0 is byte 1's bit 0), the flags, the footer."""
    bits = [c >> k & 1 for c in chans for k in range(11)]
    return [header] + [sum(bits[8 * j + k] << k for k in range(8)) for j in range(22)] + [flags, footer]


def byte_levels(b, parity_flip=0):
    """The line through one byte, one level a bit: the start bit (high), the 8 data bits LSB first
    and even parity, all inverted, then two stop bits (low)."""
    d = [b >> k & 1 for k in range(8)]
    return [1] + [1 - x for x in d + [(sum(d) & 1) ^ parity_flip]] + [0, 0]


def test_pack_and_the_wire_bytes_match_the_description():
    """The library's host-side `pack` and the tx's XFERs (each byte's 9 bits as the line carries
    them) against the bytes written here; channels past `channels` go out as `fill`."""
    chans, flags = [0x7FF, 0, 0x555, 0x123] + [0] * 12, 0x0D
    assert pack(chans, flags) == frame_bytes(chans, flags)
    for f in MIXED:
        assert pack(*f) == frame_bytes(*f)
    t = run_roles(build(channels=4, fill=0x2AA), (Role.P0, Role.MON), {"tx": chans[:4] + [flags]})
    sent = [r.value for r in t.engines[0].records if r.op == "XFER"]
    full = chans[:4] + [0x2AA] * 12
    assert sent == [sum(lv << k for k, lv in enumerate(byte_levels(b)[1:10])) for b in frame_bytes(full, flags)]
    assert t.engines[1].rx == want([(full, flags)])


def test_no_channels_from_the_host():
    """`channels` 0: the host pushes only the flags, every channel goes out as `fill`, and the
    receivers push only status."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(channels=0, fill=2047), perm, {"tx": [0x0F, 0x00, 0x3]})
    assert_clean(t, perm, [([], 0x0F), ([], 0x00), ([], 0x03)], 0)
    assert [r.value for r in t.engines[0].records if r.op == "XFER"][1] == 0x100   # 0xFF inverted, parity 0


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_sbus_drift_within_tolerance(tx_fast, phase):
    """The tx 2% faster or slower than the receiver and the monitor, at sub-cycle phases (every
    other one unless TOOLCHAIN_LONG)."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    frames = drawn(1, seed=phase)
    t = run_roles(build(), perm, {"tx": host(frames)}, clocks=clocks, phases={1: phase, 2: phase},
                  max_ticks=2_000_000)
    assert_clean(t, perm, frames)


def test_sbus_shortest_bit_runs_clean_at_2pct():
    """Rule cross-check: the shortest bit the compiler accepts at 2% is 104 cycles (T1-sample: the
    quiet window's last sample, 23 bits after the footer's edge), and it runs clean with the full
    2% drift at every sub-cycle phase, either way."""
    p = shortest(lambda n: build(bit_cycles=n), 60, 200, "bit")
    assert p == 104
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in sweep(itertools.product(((BASE, SLOW), (SLOW, BASE)), range(4)), 2):
        frames = drawn(1, seed=phase)
        t = run_roles(build(bit_cycles=p), perm, {"tx": host(frames)}, clocks={0: fast, 1: slow, 2: slow},
                      phases={1: phase, 2: phase}, max_ticks=2_000_000)
        assert_clean(t, perm, frames)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_sbus_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    frames = [MIXED[2], MIXED[3]]
    t = run_roles(build(bit_cycles=104), perm, {"tx": host(frames)}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, frames)


def test_the_host_running_dry_mid_frame():
    """The tx's host has a frame and a half: the tx stops before the byte that needs the missing
    channel, with the line low, and the receivers wait. The rest comes later: the frame finishes,
    marked ERR_GAP for the pause, with its channels right; nothing is logged."""
    frames = [MIXED[1], MIXED[2]]
    words = host(frames)
    s = System([EngineSpec(compile_desc(build()), r) for r in (Role.P0, Role.P1, Role.MON)])
    s.host_push(0, words[:8])                         # frame 2's channels 1-3: channel 4 starts in byte 5
    s.host_push(0, words[8:], at_tick=150_000)
    t = s.run(400_000)
    assert t.quiescent and len(t.engines[0].host_waits) == 1 and t.engines[0].host_waits[0] > 140_000
    rises = edges(t)[::2]
    assert [b - a for a, b in zip(rises, rises[1:]) if b - a > 100_000] != []   # the line low meanwhile
    for et in t.engines[1:]:
        assert not et.events
        assert et.rx == want(frames[:1]) + want(frames[1:])[:-1] + [want(frames[1:])[-1] | ERR_GAP]


def edges(t):
    """The line's edges after the start-up fall at tick 1 (an idle-0 line reads its pull-up's 1 at
    now = 0, isa §2)."""
    assert t.wire_edges[LINE][0] == 1
    return t.wire_edges[LINE][1:]


@pytest.mark.parametrize("bit,period", [(120, 40_001), (120, 60_000), (104, 32_448)])
def test_the_frame_period(bit, period):
    """While the host keeps up, headers start every `period` cycles, to the cycle (an odd period is
    a cycle long: untimed instructions take 2). This pins OVERHEAD, the tx's untimed instructions
    between frames; at 60000 the gap is a delay loop (over 4098 cycles); 32448 is the shortest
    at 104 (312 bits)."""
    frames = MIXED[1:4]
    t = run_roles(build(bit_cycles=bit, period=period), (Role.P0, Role.MON), {"tx": host(frames)},
                  max_ticks=4 * period)
    assert_clean(t, (Role.P0, Role.MON), frames)
    rises = edges(t)[::2]
    heads = [b for a, b in zip([-10 * bit * 13] + rises, rises) if b - a > 12 * bit + bit // 2]
    assert len(heads) == len(frames)
    assert [b - a for a, b in zip(heads, heads[1:])] == [period + (period & 1)] * (len(frames) - 1)


def test_the_periods_at_40mhz():
    """14 ms and 7 ms (Futaba's analog and high-speed modes) at 100000 baud both build, with the
    gap a delay loop (more than a 16-bit profile holds)."""
    for period in (560_000, 280_000):
        assert gap_cycles(400, period) > 0xFFFF
        compile_desc(get("sbus").build(period=period))
    compile_desc(get("sbus").build(tolerance_ppm=0))


def test_bad_builds_are_refused():
    for kw, what in ((dict(channels=17), "channels"), (dict(channels=-1), "channels"), (dict(fill=2048), "fill"),
                     (dict(bit_cycles=7), "bit_cycles"), (dict(bit_cycles=16001), "bit_cycles"),
                     (dict(period=312 * 120 - 1), "period")):
        with pytest.raises(ValueError, match=what):
            build(**kw)
    with pytest.raises(CompileError):
        compile_desc(build(bit_cycles=103))


def test_the_wire_at_100000_baud():
    """The library's tx at the sign-off clock, 7 ms apart (Futaba's high-speed mode: the gap a delay
    loop): every bit of two frames on the wire to the cycle (25 ns), the levels from the bytes
    written here, and a monitor decoding both."""
    frames = [MIXED[2], drawn(1, seed=9)[0]]
    P, period = 400, 280_000
    t = run_roles(get("sbus").build(channels=2, period=period), (Role.P0, Role.MON),
                  {"tx": host(frames, 2)}, max_ticks=700_000)
    full = [(list(c[:2]) + [1024] * 14, f) for c, f in frames]
    assert_clean(t, (Role.P0, Role.MON), full, 2)
    e = edges(t)
    s0, out = e[0], []
    for k, (chans, flags) in enumerate(full):
        lv = [x for b in frame_bytes(chans, flags) for x in byte_levels(b)]
        start = s0 + k * period
        out += [start + i * P for i in range(len(lv)) if lv[i] != (lv[i - 1] if i else 0)]
    assert e == out


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 2                                     # ticks per cycle: an engine at (1, 2)
WB = 120                                    # the waveforms' bit: 10 µs is 120 cycles
GAP = 30                                    # bits low between frames (S.BUS's is 400 to 1100)
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), 1), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


def wave(frames, gap=GAP, byte_gap=0, edit=None):
    """Levels, one a bit: GAP low (a receiver's start: a bit, then the quiet window), then each
    frame's bytes (from frame_bytes, or a list of bytes) with `byte_gap` low bits between them, and
    `gap` low after each. `edit(i, levels)` may change frame i's levels."""
    out = [0] * GAP
    for i, f in enumerate(frames):
        bs = f if isinstance(f[0], int) else frame_bytes(*f)
        lv = []
        for j, b in enumerate(bs):
            lv += byte_levels(b) + ([0] * byte_gap if j < len(bs) - 1 else [])
        if edit:
            edit(i, lv)
        out += lv + [0] * gap
    return out


def to_glitches(levels, scale=1.0, bit=WB):
    """Each run of equal levels forced on the line, every bit `bit` × `scale` cycles at TPC ticks a
    cycle; and the run's end."""
    gl, t, i = [], 0, 0
    while i < len(levels):
        j = i
        while j < len(levels) and levels[j] == levels[i]:
            j += 1
        n = round((j - i) * bit * scale * TPC)
        gl.append(Glitch(LINE, t, n, levels[i]))
        t, i = t + n, j
    return gl, t


def receive(levels, role=Role.MON, clock=(1, TPC), phase=0, scale=1.0, channels=16, cut=0):
    """One receiver on the waveform, started `cut` ticks into it."""
    gl, end = to_glitches(levels, scale)
    gl = [Glitch(LINE, max(0, g.start - cut), g.length - max(0, cut - g.start), g.value)
          for g in gl if g.start + g.length > cut]
    img = compile_desc(build(channels=channels))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - cut + 1000).engines[0]


def records(rx):
    """The receivers' words cut into records, each ending at a status word."""
    out, cur = [], []
    for w in rx:
        cur.append(w)
        if w & STATUS:
            out.append(cur)
            cur = []
    assert not cur, rx
    return out


FRAMES = MIXED[:2] + drawn(2, seed=3)


@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_waveform_built_apart(role):
    """Frames from S.BUS's description: every channel and the flags, nothing logged, with the
    receiver's clock nominal or 2% off either way (the monitor, which runs the receiver's steps,
    at the nominal clock)."""
    for clock, phase in sweep(CLOCKS, 2) if role == Role.P1 else CLOCKS[:1]:
        et = receive(wave(FRAMES[:3]), role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == want(FRAMES[:3], 16), clock


def test_the_pace_window():
    """A sender 4% fast or slow decodes clean; 6% fast or slow doesn't (CHK's window is 2·2% a bit,
    and a cycle, each way: EDGE is logged)."""
    for scale, ok in ((0.96, True), (1.04, True), (0.94, False), (1.06, False)):
        et = receive(wave(FRAMES[:2]), scale=scale)
        assert (not et.events and et.rx == want(FRAMES[:2], 16)) == ok, (scale, et.events[:2])


@pytest.mark.parametrize("scale", [0.98, 1.0, 1.02])
def test_gaps_between_bytes(scale):
    """A one-bit gap between bytes decodes clean; two bits mark every frame ERR_GAP, with its
    channels right; the sender nominal or 2% off either way (the receivers measure the gap from
    tb, 13 bits after the last byte's edge, so the limit allows for the drift over those)."""
    et = receive(wave(FRAMES[:2], byte_gap=1), scale=scale)
    assert not et.events and et.rx == want(FRAMES[:2], 16)
    et = receive(wave(FRAMES[:2], byte_gap=2), scale=scale)
    assert not et.events
    assert et.rx == [w | ERR_GAP if w & STATUS else w for w in want(FRAMES[:2], 16)]


def test_bad_parity_header_and_footer_are_flagged():
    """Frame 1 with a data byte's parity wrong, frame 2 with header 0x0E, frame 3 with an S.BUS2
    footer (0x04): each frame's status has its error bit, the channels as sent, and the frames
    around them are clean."""
    fr = FRAMES[:4]
    bad = [frame_bytes(*fr[0]), frame_bytes(*fr[1]), frame_bytes(*fr[2], header=0x0E),
           frame_bytes(*fr[3], footer=0x04)]

    def flip(i, lv):
        if i == 1:
            lv[12 * 7 + 9] ^= 1                    # byte 7's parity bit
    et = receive(wave(bad, edit=flip))
    assert not et.events
    w = want(fr, 16)
    st = [k for k, x in enumerate(w) if x & STATUS]
    for k, err in zip(st, (0, ERR_PARITY, ERR_HEADER, ERR_FOOTER)):
        w[k] |= err
    assert et.rx == w


def assert_safe(rx, sent, first, last):
    """Every record without an error bit is a sent frame's, whole; the first and last are."""
    recs = records(rx)
    good = [want([f], 16) for f in sent]
    assert all(r in good for r in recs if not r[-1] & ERRS), recs
    assert recs[0] == good[first] and recs[-1] == good[last], recs


@pytest.mark.parametrize("byte", [1, 9, 24])
def test_a_lost_start_bit(byte):
    """Frame 1's byte `byte` with its start bit low: the receivers take the byte's first high bit
    for its start, and push frame 1 with an error bit (ERR_CUT when a stop bit then reads high,
    ERR_PARITY for the footer, whose shifted byte reads the stop bit as parity); every frame
    around it comes whole."""
    def lose(i, lv):
        if i == 1:
            lv[12 * byte] = 0
    et = receive(wave(FRAMES, edit=lose))
    assert set(e.kind for e in et.events) <= {"LEVEL", "EDGE", "ABORT"}
    assert_safe(et.rx, FRAMES, 0, 3)
    recs = records(et.rx)
    assert len(recs) == 4 and recs[1][-1] & ERRS and recs[2] == want(FRAMES[2:3], 16)


def test_a_short_and_a_long_frame():
    """Frame 1 a byte short (byte 10 dropped): pushed with the next header as its footer (ERR_GAP,
    ERR_FOOTER), and frame 2 is lost while the receivers resync. Frame 1 a byte long (an extra byte
    after byte 10): its 25th byte is the flags, ERR_FOOTER; the real footer meets the quiet window,
    and frame 2 comes whole."""
    short = [frame_bytes(*f) for f in FRAMES]
    short[1] = short[1][:10] + short[1][11:]
    recs = records(receive(wave(short)).rx)
    assert recs[0] == want(FRAMES[:1], 16) and recs[-1] == want(FRAMES[3:], 16)
    assert recs[1][-1] & (ERR_GAP | ERR_FOOTER) == ERR_GAP | ERR_FOOTER and len(recs) == 3
    long = [frame_bytes(*f) for f in FRAMES]
    long[1] = long[1][:11] + [0x5A] + long[1][11:]
    et = receive(wave(long))
    recs = records(et.rx)
    assert set(e.kind for e in et.events) == {"LEVEL", "ABORT"}
    assert len(recs) == 4 and recs[1][-1] & ERR_FOOTER
    assert recs[:1] + recs[2:] == [want([f], 16) for f in FRAMES[:1] + FRAMES[2:]]


@pytest.mark.xfail(strict=True, reason="documented limit (sbus.py): a byte after the footer meets the quiet "
                                       "window after the frame was pushed: LEVEL and ABORT are logged, "
                                       "but its record stays clean")
def test_a_byte_after_the_footer_is_flagged():
    """A 26th byte (0x00, as a second footer): the first 25 bytes check, so frame 1 is pushed clean."""
    long = [frame_bytes(*f) for f in FRAMES[:3]]
    long[1] = long[1] + [0x00]
    recs = records(receive(wave(long)).rx)
    assert any(r[-1] & ERRS for r in recs)


def test_the_frame_gap_the_receivers_need():
    """A gap of 12 low bits after the stop bits between frames (the tx's own, 312 bits a frame)
    keeps them in step with the receiver's clock or the sender's pace 2% off either way (11 only
    at nominal clocks). With 10 the quiet window after the footer meets the next header: that
    frame is lost, and they resync on the gap after it (from the stop bit's fall, 12 bits low),
    so they take every other frame; with 9 none after the first. S.BUS's gaps are 400 bits and
    more."""
    for (clock, phase), scale in sweep(itertools.product(CLOCKS, (0.98, 1.0, 1.02)), 4):
        et = receive(wave(FRAMES[:3], gap=12), clock=clock, phase=phase, scale=scale)
        assert not et.events and et.rx == want(FRAMES[:3], 16), (clock, scale)
    et = receive(wave(FRAMES[:3], gap=10))
    assert et.rx == want(FRAMES[:3:2], 16)
    assert records(receive(wave(FRAMES[:3], gap=9)).rx) == [want(FRAMES[:1], 16)]


def test_a_receiver_started_anywhere_in_a_frame():
    """A receiver started at any byte of a frame (and mid-bit) pushes nothing from it, then takes
    the next frames whole. Swept over the bytes of a frame of mixed values."""
    lv = wave(FRAMES[:3])
    per_bit = WB * TPC
    first = GAP + 300 + GAP                           # frame 1 starts here, in bits
    for b in sweep(range(25), 4):
        for off in (4.5 if b & 1 else 0,):
            cut = round((first + 12 * b + off) * per_bit)
            et = receive(lv, cut=cut)
            assert et.rx == want(FRAMES[2:3], 16), (b, off, et.rx)
            assert set(e.kind for e in et.events) <= {"LEVEL", "ABORT"}, (b, off)


@pytest.mark.xfail(strict=True, reason="documented limit (sbus.py): the footer must be 0x00, so S.BUS2's "
                                       "telemetry footers come out as ERR_FOOTER")
def test_an_sbus2_footer_is_taken():
    et = receive(wave([frame_bytes(*FRAMES[0], footer=0x14)]))
    assert et.rx == want(FRAMES[:1], 16)


@pytest.mark.xfail(strict=True, reason="documented limit (sbus.py): a frame gap under 12 bits (11 at "
                                       "nominal clocks) isn't a gap to the receivers' quiet window, so "
                                       "they lose frames that close")
def test_frames_10_bits_apart_decode():
    et = receive(wave(FRAMES[:3], gap=10))
    assert et.rx == want(FRAMES[:3], 16)
