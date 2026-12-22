"""The S/PDIF library protocol (emu/protocols/spdif.py): a transmitter sending biphase-mark frames,
in every role assignment, at 2% drift, and the receiver and a monitor against streams built here
from IEC 60958's description, not by the library: nominal, the pace off, highs stretched, V, U
and aux bits set, odd parity, preambles of the wrong kind, a lost boundary edge, and a receiver
started at every edge of a stream.

The transmitter's host pushes (left, right) a frame; the receivers push (left, right, status):
status bits 0-3 the right subframe's PERR, V, U, C, bits 4-7 the left's, 0x100 a B preamble."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

LINE = 0
FAST = 40                                   # a short half-cell keeps the runs fast
BLK = 4                                     # and a short block
CS = 0b1011                                 # channel status: C = 1, 1, 0, 1 in frames 0-3


def build(half=FAST, block=BLK, channel_status=CS, **kw):
    return get("spdif").build(half=half, block=block, channel_status=channel_status, **kw)


# ------------------------------------------------------------ IEC 60958, written here from the standard
# Preambles after a line at 0 (IEC 60958-1, 7.2: "preceding state 0"); after a 1, their complements
PRE = {"B": [1, 1, 1, 0, 1, 0, 0, 0], "M": [1, 1, 1, 0, 0, 0, 1, 0], "W": [1, 1, 1, 0, 0, 1, 0, 0]}


def slots(sample, v=0, u=0, c=0, aux=0, lsb=0, parity_flip=0):
    """Time slots 4-31 of a subframe: aux (4 bits), the 20-bit audio word LSB first (its 4 LSBs
    `lsb`, then the 16-bit sample), validity, user, channel status, then even parity over 4-31."""
    audio = lsb | sample << 4
    bits = [aux >> k & 1 for k in range(4)] + [audio >> k & 1 for k in range(20)] + [v, u, c]
    return bits + [(sum(bits) & 1) ^ parity_flip]


def bmc(subframes, level=0):
    """Half-cell levels of a run of subframes, each (preamble kind, slots 4-31), from a line at
    `level`: a preamble as above, then every slot inverts the line at its start, and again in its
    middle for a 1."""
    out = []
    for kind, bits in subframes:
        out += [lv ^ level for lv in PRE[kind]]
        level = out[-1]
        for b in bits:
            level ^= 1
            out.append(level)
            level ^= b
            out.append(level)
    return out


def stream(frames, block=BLK, cs=CS, first=0, **kw):
    """(subframes, expected receiver words) for (left, right) samples, frame `first` of the block
    first, as the library's transmitter sends them (V = U = 0, C from `cs`, aux and LSBs 0)."""
    sub, want = [], []
    for i, (left, right) in enumerate(frames):
        f = (first + i) % block
        c = cs >> f & 1 if f < 32 else 0
        sub += [("B" if f == 0 else "M", slots(left, c=c, **kw)), ("W", slots(right, c=c, **kw))]
        want += [left, right, (0x100 if f == 0 else 0) | c << 7 | c << 3]
    return sub, want


def tx_frames(n=3, seed=1):
    w = get("spdif").payload(random.Random(seed), n)["tx"]
    return list(zip(w[::2], w[1::2]))


def flat(frames):
    return [w for fr in frames for w in fr]


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name})"


# all-zero and all-one samples, a lone LSB and MSB, alternating bits, then random ones
MIXED = [(0x0000, 0xFFFF), (0x0001, 0x8000), (0x5555, 0xAAAA), (0x1234, 0xABCD), (0xFFFF, 0x0000)]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_spdif_all_role_permutations(perm):
    """Six frames: a block of 4, then the next block's B; C from the channel status."""
    frames = MIXED + tx_frames(1)
    t = run_roles(build(), perm, {"tx": flat(frames)})
    assert t.quiescent
    assert_clean(t, perm, stream(frames)[1])


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_spdif_drift_within_tolerance(tx_fast, phase):
    """The transmitter 2% faster or slower than the receiver and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    frames = MIXED[:3] + tx_frames(2, seed=phase)
    t = run_roles(build(), perm, {"tx": flat(frames)}, clocks=clocks, phases={1: phase, 2: phase},
                  max_ticks=4_000_000)
    assert_clean(t, perm, stream(frames)[1])


def test_spdif_shortest_half_runs_clean_at_2pct():
    """Rule cross-check: the shortest half-cell the compiler takes at 2% is 29 cycles (T5-watch: a
    receiver turns from a cell's sample to the next boundary within half a half-cell), and it runs
    clean with the full 2% drift at every sub-cycle phase, either way. 128 × 29 cycles a frame is
    a 10.8 kHz sample rate at 40 MHz."""
    h = shortest(lambda n: build(half=n), 8, 200, "half")
    assert h == 29
    assert round(40e6 / (128 * h)) == 10776
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), range(4)):
        frames = MIXED[:2] + tx_frames(2, seed=phase)
        t = run_roles(build(half=h), perm, {"tx": flat(frames)}, clocks={0: fast, 1: slow, 2: slow},
                      phases={1: phase, 2: phase}, max_ticks=2_000_000)
        assert_clean(t, perm, stream(frames)[1])


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_spdif_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    frames = MIXED[:3]
    t = run_roles(build(half=29), perm, {"tx": flat(frames)}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, stream(frames)[1])


@pytest.mark.parametrize("half", [29, 40, 37])
def test_the_wire_to_the_cycle(half):
    """While the host keeps up, the frames follow each other with no gap: every edge of five frames
    (past a block's end) where IEC 60958's encoding puts it, k half-cells from the first edge, to
    the cycle. The line rests at 0 after the last frame."""
    frames = MIXED
    t = run_roles(build(half=half), (Role.P0, Role.MON), {"tx": flat(frames)})
    sub, want = stream(frames)
    assert_clean(t, (Role.P0, Role.MON), want)
    hs = bmc(sub)
    e = t.wire_edges[LINE]
    assert e[0] == 1                # the pin's pull-up reads 1 at now 0 until the drive to idle (isa §2)
    e = e[1:]
    assert [x - e[0] for x in e] == [k * half for k in range(len(hs)) if hs[k] != (hs[k - 1] if k else 0)]
    assert hs[-1] == 0 and len(e) % 2 == 0


def test_the_host_running_dry_pauses_with_the_line_at_0():
    """With no words waiting the transmitter waits in its POP with the line at 0, and the receivers
    wait for the next preamble with no limit: nothing is logged."""
    perm = (Role.P0, Role.P1, Role.MON)
    frames = MIXED[:2]
    specs = [EngineSpec(compile_desc(build()), r) for r in perm]
    s = System(specs)
    s.host_push(0, flat(frames[:1]))
    s.host_push(0, flat(frames[1:]), at_tick=40_000)
    t = s.run(200_000)
    assert t.quiescent
    assert_clean(t, perm, stream(frames)[1])
    e = t.wire_edges[LINE][1:]      # (past the start-up fall, isa §2)
    gaps = [b - a for a, b in zip(e, e[1:]) if b - a > 4 * FAST]     # (a preamble's run is 3 half-cells)
    assert len(gaps) == 1 and len(e) % 2 == 0


def test_channel_status_bits_32_up_are_0():
    """C is channel status bit f in frame f; bits 32-191 of a 192-frame block are sent 0. 35 frames
    of a block whose bits 0-31 are all 1, at the shortest half-cell."""
    cs = 0xFFFF_FFFF
    frames = tx_frames(35, seed=5)
    perm = (Role.P0, Role.MON)
    t = run_roles(build(half=29, block=192, channel_status=cs), perm, {"tx": flat(frames)}, max_ticks=1_000_000)
    want = stream(frames, block=192, cs=cs)[1]
    assert_clean(t, perm, want)
    assert [w >> 3 & 1 for w in want[2::3]] == [1] * 32 + [0] * 3


def test_the_default_channel_status_is_a_48khz_consumer_block():
    """IEC 60958-3: byte 0 bit 0 = 0 (consumer), bit 1 = 0 (PCM audio); byte 3 bits 0-3 = 0010
    (48 kHz)."""
    from emu.protocols.spdif import DEFAULT_CS
    assert DEFAULT_CS & 3 == 0 and (DEFAULT_CS >> 24) & 0xF == 0b0010


def test_bad_builds_are_refused():
    for h in (7, 65535):
        with pytest.raises(ValueError, match="half"):
            get("spdif").build(half=h)
    for b in (0, 4096):
        with pytest.raises(ValueError, match="block"):
            get("spdif").build(block=b)
    for c in (-1, 1 << 32):
        with pytest.raises(ValueError, match="channel_status"):
            get("spdif").build(channel_status=c)
    with pytest.raises(CompileError):
        compile_desc(build(half=28))


def test_the_default_build_compiles():
    compile_desc(get("spdif").build())
    compile_desc(get("spdif").build(tolerance_ppm=0))
    compile_desc(get("spdif").build(half=65534))
    assert len(compile_desc(get("spdif").build()).instrs()) <= 512


# ------------------------------------------------- streams built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WH = 100                                    # the streams' half-cell, in cycles


def to_glitches(halves, half=WH, scale=1.0, skew=0.0, lead=2000, tail=2000):
    """Forced lows (an undriven line reads its pull-up's 1, isa §2) at TPC ticks a cycle: `lead`
    cycles low, the stream with each half-cell `half` × `scale` cycles, every high run `skew`
    half-cells longer and every low run as much shorter (an optical receiver's duty-cycle
    distortion), then `tail` cycles at the last level. Returns (glitches, the tail's end)."""
    runs = [[0, 0]]
    for lv in halves:
        if lv == runs[-1][0]:
            runs[-1][1] += 1
        else:
            runs.append([lv, 1])
    gl, t = [], 0
    for i, (lv, n) in enumerate(runs):
        ticks = round((n * scale + (skew if lv else -skew)) * half * TPC) if n else 0
        if i == 0:
            ticks += lead * TPC
        if i == len(runs) - 1 and lv == 0:
            ticks += tail * TPC
        if lv == 0:
            gl.append(Glitch(LINE, t, ticks, 0))
        t += ticks
    if runs[-1][0]:
        t += tail * TPC                                  # the line rests at 1 (undriven)
    return gl, t


def receive(halves, role=Role.MON, clock=(1, TPC), phase=0, half=WH, **kw):
    gl, end = to_glitches(halves, half, **kw)
    img = compile_desc(build(half=half))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end).engines[0]


FRAMES = [(0x0000, 0xFFFF), (0x1234, 0xABCD), (0x8001, 0x7FFE), (0x5555, 0xAAAA), (0x0F0F, 0xF0F0)]
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_stream_built_apart(role):
    """Five frames over a block's end from IEC 60958's encoding: every frame and its status, nothing
    logged, with the receiver's clock nominal or 2% off either way."""
    sub, want = stream(FRAMES)
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(bmc(sub), role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == want, clock


def test_v_u_and_c_come_out_as_sent():
    """Every V, U, C combination, in either subframe: each lands in its status bit."""
    sub, want = [], []
    for i, (v, u, c) in enumerate(itertools.product((0, 1), repeat=3)):
        sub += [("B" if i == 0 else "M", slots(i, v=v, u=u, c=c)), ("W", slots(0x100 | i, v=c, u=v, c=u))]
        want += [i, 0x100 | i, (0x100 if i == 0 else 0) | (v << 1 | u << 2 | c << 3) << 4 | c << 1 | v << 2 | u << 3]
    et = receive(bmc(sub))
    assert not et.events and et.rx == want


def test_aux_and_the_audio_lsbs_are_dropped():
    """A 24-bit word (aux and the 20-bit audio's 4 LSBs set) comes out as its top 16 bits."""
    sub, want = stream(FRAMES[:3], aux=0xF, lsb=0x9)
    et = receive(bmc(sub))
    assert not et.events and et.rx == want


@pytest.mark.parametrize("flips", [(2, 7), (6, 9)], ids=["frames-1-3", "frames-3-4"])
def test_odd_parity_flags_perr_and_the_complement_preambles_decode(flips):
    """Two subframes with odd parity: PERR in their status, and from the first to the second the
    line sits at 1 before each preamble, which comes in its complement form. Frame 1's left to
    frame 3's right: W, M and W from 1; frame 3's left to frame 4's right: W and B from 1. Every
    frame decodes."""
    sub, want = stream(FRAMES)
    for k in flips:
        f, side = divmod(k, 2)
        sub[k] = (sub[k][0], slots(FRAMES[f][side], c=CS >> (f % BLK) & 1, parity_flip=1))
        want[3 * f + 2] |= 1 if side else 1 << 4
    hs = bmc(sub)
    first, last = flips
    assert [hs[64 * k] for k in range(10)] == [0 if first < k <= last else 1 for k in range(10)]
    for role in (Role.P1, Role.MON):
        et = receive(hs, role)
        assert not et.events and et.rx == want


@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_a_stream_at_polarity_1_decodes(role):
    """An even-parity stream keeps the polarity it starts with, so one whose line rests at 1 (a
    transmitter idling high, or an inverting optical receiver) sends every preamble in its
    complement form. A receiver that finds the line at 1 at RUN hunts for a fall first, and
    decodes every frame."""
    sub, want = stream(FRAMES)
    et = receive([1] * 40 + bmc(sub, level=1), role, lead=0)
    assert not et.events and et.rx == want


def test_an_abort_at_polarity_1_recovers():
    """The same stream with frame 1's slot 20 boundary edge lost: TIMEOUT, ABORT. After an abort a
    receiver hunts from 0 first (its registers are tainted, isa §5 R2-branch); at polarity 1 that
    hunt catches frame 2's complement M's inner run (h3-h5), rejects it at h7 and turns to hunt
    from 1. So frame 2 is lost too, and frames 3 and 4 decode."""
    sub, want = stream(FRAMES)
    hs = [1] * 40 + bmc(sub, level=1)
    k = 40 + 2 * 64 + 2 * 20
    hs[k] = hs[k - 1]
    et = receive(hs, lead=0)
    assert [e.kind for e in et.events] == ["TIMEOUT", "ABORT"]
    assert et.rx == want[:3] + want[9:]


@pytest.mark.parametrize("swap", ["W-left", "M-right", "B-right"])
def test_a_preamble_of_the_wrong_kind_drops_the_frame(swap):
    """Frame 1's preamble swapped (W where a left subframe starts, M or B where a right one does):
    that frame is dropped, and the receivers hunt for the next left preamble at the same polarity,
    hunting on past data edges without an abort, and take the next frame whole: nothing logged."""
    sub, want = stream(FRAMES)
    k = {"W-left": 2, "M-right": 3, "B-right": 3}[swap]
    sub[k] = ({"W-left": "W", "M-right": "M", "B-right": "B"}[swap], sub[k][1])
    et = receive(bmc(sub))
    assert not et.events
    assert et.rx == want[:3] + want[6:]


def test_a_lost_boundary_edge_drops_the_frame():
    """Frame 1's left subframe with slot 20's boundary edge lost (its first half at the last half's
    level, and the rest of the stream as sent from there, so at polarity 1): TIMEOUT, ABORT,
    nothing pushed for that frame. The receiver hunts from 0 first, so it loses frame 2 as well
    (test_an_abort_at_polarity_1_recovers), and pushes frames 3 and 4 whole."""
    sub, want = stream(FRAMES)
    hs = bmc(sub)
    k = 2 * 64 + 2 * 20                                  # slot 20's first half
    hs[k] = hs[k - 1]
    hs[k + 1:] = [1 - x for x in hs[k + 1:]]             # (the rest as sent from there, so inverted)
    et = receive(hs)
    assert [e.kind for e in et.events] == ["TIMEOUT", "ABORT"]
    assert et.rx == want[:3] + want[9:]


def test_the_pace_window():
    """A stream from 8% fast to 10% slow decodes; 9% fast or 11% slow doesn't. Data cells re-anchor
    on every boundary, but a preamble's h3-h7 are timed from its fall at 3h: h7, sampled 4.5h
    after it, must still be at its level, so a stream's pace s must keep 4.5 inside [4s, 5s], and
    fast, the first data cell's boundary must come after the receiver's turn from that sample."""
    sub, want = stream(FRAMES[:3])
    for scale, ok in ((0.92, True), (1.10, True), (0.91, False), (1.11, False)):
        et = receive(bmc(sub), scale=scale)
        assert (et.rx == want) == ok, scale
        assert (not et.events) == ok, scale


def test_the_skew_window():
    """Duty-cycle distortion: highs 0.25 half-cells longer than nominal (lows as much shorter)
    decode, 0.3 doesn't; highs 0.3 shorter do. The right subframe's parity cell is sampled a
    quarter into its second half (spdif.py, LAST): a 1 there whose first half is high, the only
    kind a stream from 0 has (its subframes end low), is misread once that half lasts 1.25."""
    sub, want = stream(FRAMES[:4])
    hs = bmc(sub)
    assert {(hs[64 * k + 62], hs[64 * k + 63]) for k in (1, 3, 5, 7)} == {(1, 0), (0, 0)}
    for skew, ok in ((0.25, True), (0.3, False), (-0.3, True)):
        et = receive(hs, skew=skew)
        assert (et.rx == want) == ok, skew


def test_no_fake_frame_from_a_receiver_started_at_any_edge():
    """A receiver started just before any edge of a frame (any but its first preamble's rise) takes
    a later edge for a preamble's: it pushes nothing until the next left preamble, then frames
    whole. Swept over every edge of the first frame (all 0s left, all 1s right) of a 3-frame stream, at a
    40-cycle half-cell to keep it short. A receiver that finds the line at 1 at RUN hunts at
    polarity 1 first, catches the next left preamble's inner run, and so takes the frame after."""
    h = 40
    img = compile_desc(build(half=h))
    for frames in (FRAMES[:3],):
        sub, want = stream(frames)
        gl, end = to_glitches(bmc(sub), half=h, lead=200, tail=500)
        edges = sorted({g.start for g in gl} | {g.start + g.length for g in gl})
        rise = gl[0].length                              # the first preamble's rise
        for x in sweep([x for x in edges if rise < x < rise + 128 * h * TPC], 4):
            cut = x - 8
            g2 = [Glitch(LINE, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
                  for g in gl if g.start + g.length > cut]
            et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=g2).run(end - cut).engines[0]
            assert et.rx in (want[3:], want[6:]), (frames, x)
            assert set(e.kind for e in et.events) <= {"TIMEOUT", "LEVEL", "ABORT"}, (frames, x)


@pytest.mark.xfail(strict=True, reason="documented limit (spdif.py): a boundary COND's nominal is 0 after the "
                                       "sample, so its min is 0 (isa §6 T2) and an early edge can't log EARLY")
def test_an_early_boundary_edge_logs_early():
    """Every half-cell 0.92 of nominal, so each boundary 8% of a cell early: the stream decodes
    (test_the_pace_window); a receiver that checked boundaries against a lower limit at the 2%
    tolerance would log EARLY."""
    sub, want = stream(FRAMES[:2])
    et = receive(bmc(sub), scale=0.92)
    assert et.rx == want
    assert any(e.kind == "EARLY" for e in et.events)
