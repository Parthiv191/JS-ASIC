"""The Wiegand library protocol (emu/protocols/wiegand.py): a card reader sending frames to a door
panel, in every role assignment, at 2% drift both ways, with bad parity, a lost pulse and a late
receiver, and a waveform built here, apart from the library, forced onto the lines.

The reader's host pushes each frame as raw words (parity included); the panel and a monitor push
the frames they read in the same words, with ERR (0x8000) in the first when a check fails or the
frame stops short. The receivers poll (they never go quiescent), so every run has a fixed length."""
import random

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.wiegand import ERR, frame_bits, frame_ok, frame_words, resync_gap, to_words, words

from descs import BASE, perm_id, PERMS, SLOW

D0, D1 = 0, 1                                     # line indices: the glitches' wires
Q = dict(pulse_cycles=40, interval_cycles=600, timeout_cycles=2000)   # short timing keeps runs fast
ALL = (Role.P0, Role.P1, Role.MON)


def h10301(facility: int, card: int) -> list[int]:
    """The 26 bits on the wire, first first, worked out here: even parity over the next 12, the
    facility code, the card number, odd parity over the 12 before it."""
    data = [facility >> (7 - i) & 1 for i in range(8)] + [card >> (15 - i) & 1 for i in range(16)]
    return [sum(data[:12]) % 2] + data + [1 - sum(data[12:]) % 2]


def as_words(bitlist: list[int], n: int = 26) -> list[int]:
    """Bits, right-aligned, as the panel pushes an `n`-bit frame's: `n // 16 + 1` words."""
    v = 0
    for b in bitlist:
        v = v << 1 | b
    return [v >> (16 * (n // 16 - j)) & 0xFFFF for j in range(n // 16 + 1)]


def frames(n, bits=26, seed=1):
    rng = random.Random(seed)
    return [rng.randrange(1 << (bits - 2)) for _ in range(n)]


def host_words(data, bits=26):
    return [w for x in data for w in frame_words(x, bits)]


def ticks_for(nframes, bits=26, pulse_cycles=40, interval_cycles=600, timeout_cycles=2000, gap_cycles=None,
              scale=1, **_):
    gap = resync_gap(timeout_cycles, interval_cycles, pulse_cycles) if gap_cycles is None else gap_cycles
    return scale * (nframes * (bits * interval_cycles + gap + 200) + 1000)


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


# ---------------------------------------------------------------- the format
def test_h10301_layout():
    """Facility 1, card 1: the even half has one 1 (the facility's last bit), so its parity is 1;
    the odd half has one 1 (the card's), so its parity is 0."""
    want = [1] + [0] * 7 + [1] + [0] * 15 + [1] + [0]
    assert h10301(1, 1) == want
    assert frame_words(1 << 16 | 1) == as_words(want) == [0x202, 0x0002]
    for fac, card in ((0, 0), (255, 65535), (123, 4567), (0x5A, 0xC3A5)):
        bits = h10301(fac, card)
        assert frame_words(fac << 16 | card) == as_words(bits)
        assert frame_ok(int("".join(map(str, bits)), 2), 26)


@pytest.mark.parametrize("bits", [4, 26, 34, 37, 48, 63])
def test_word_layout(bits):
    """`bits // 16 + 1` words, the first holding `bits % 16` bits, ERR (bit 15) clear."""
    for x in frames(20, bits):
        w = frame_words(x, bits)
        assert len(w) == words(bits) and w[0] < 1 << (bits % 16) and w[0] & ERR == 0
        assert frame_ok(frame_bits(x, bits), bits)


# ---------------------------------------------------------------- roles and drift
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_wiegand_all_role_permutations(perm):
    data = [0, (1 << 24) - 1, 1 << 16 | 1] + frames(2)
    want = host_words(data)
    t = run_roles(get("wiegand").build(**Q), perm, {"reader": want}, max_ticks=ticks_for(len(data)))
    assert_clean(t, perm, want)


def test_reader_timing_is_exact():
    """Each pulse lasts `pulse_cycles`, bits start `interval_cycles` apart, and the lines stay
    idle a bit interval less a pulse, plus at least `gap_cycles`, between frames."""
    b = get("wiegand").build(**Q)
    data = [0x5A5A5A, 0x0F0F0F]
    t = run_roles(b, (Role.P0, Role.P1), {"reader": host_words(data)}, max_ticks=ticks_for(2))
    falls = sorted([(t0, ln) for ln in (D0, D1) for t0 in t.wire_edges[ln][0::2]])
    rises = sorted(t0 for ln in (D0, D1) for t0 in t.wire_edges[ln][1::2])
    assert len(falls) == 52
    assert all(r - f == 40 for (f, _), r in zip(falls, rises))
    starts = [f for f, _ in falls]
    for k in range(2):
        assert all(b_ - a == 600 for a, b_ in zip(starts[26 * k:26 * k + 25], starts[26 * k + 1:26 * k + 26]))
    gap = resync_gap(2000, 600, 40)
    assert 600 + gap <= starts[26] - starts[25] <= 600 + gap + 60
    wire = [ln for _, ln in falls][:26]
    assert wire == h10301(0x5A, 0x5A5A)


def shortest_timeout(interval, pulse=40, ppm=20000):
    for to in range(interval, 4 * interval):
        try:
            get("wiegand").build(pulse_cycles=pulse, interval_cycles=interval, timeout_cycles=to, tolerance_ppm=ppm)
            return to
        except ValueError:
            pass
    raise AssertionError("no timeout accepted")


@pytest.mark.parametrize("phase", [0, 3])
@pytest.mark.parametrize("reader_fast", [True, False], ids=["reader-fast", "reader-slow"])
def test_wiegand_drift_at_the_tolerance(reader_fast, phase):
    """The reader 2% faster or slower than the panel and the monitor, at the shortest timeout the
    build accepts for the interval and the shortest resync gap: a slow reader's bits come
    closest to the receivers' timeout, a fast one's next frame closest to it."""
    to = shortest_timeout(600)
    b = get("wiegand").build(**{**Q, "timeout_cycles": to})
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if reader_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = frames(3, seed=phase)
    want = host_words(data)
    t = run_roles(b, ALL, {"reader": want}, clocks=clocks, phases={1: phase, 2: phase},
                  max_ticks=ticks_for(3, timeout_cycles=to, scale=4))
    assert_clean(t, ALL, want)


@pytest.mark.parametrize("bits", [4, 34, 37, 48, 63])
def test_wiegand_other_lengths(bits):
    """34-bit, 37-bit (H10304, whose parity halves share a bit), a flag-only first word at 48,
    and the shortest and longest frames."""
    data = [0, (1 << (bits - 2)) - 1] + frames(1, bits)
    want = host_words(data, bits)
    t = run_roles(get("wiegand").build(bits=bits, **Q), ALL, {"reader": want}, max_ticks=ticks_for(3, bits))
    assert_clean(t, ALL, want)


# ---------------------------------------------------------------- errors and recovery
@pytest.mark.parametrize("flip", [0, 5, 25], ids=["even-parity", "data", "odd-parity"])
def test_wiegand_bad_parity_sets_err(flip):
    """The reader sends what its host gives it, so a frame with one bit flipped goes out as
    it is: the panel and the monitor push it with ERR, and the next frame clean. With
    `parity=False` they push it as it came."""
    good = frame_bits(0x12ABCD)
    bad = good ^ 1 << (25 - flip)
    pushed = frame_words(0x0F0F0F) + to_words(bad, 26) + frame_words(0x123456)
    for parity in (True, False):
        t = run_roles(get("wiegand").build(parity=parity, **Q), ALL, {"reader": pushed}, max_ticks=ticks_for(3))
        want = list(pushed)
        if parity:
            want[2] |= ERR
        assert_clean(t, ALL, want)


@pytest.mark.parametrize("lost", [0, 13, 25])
def test_wiegand_a_lost_pulse_recovers_by_the_next_frame(lost):
    """Bit `lost` of frame 1 held high on its line: the panel and the monitor wait for a 26th
    bit, time out in the gap and push the 25 they got, right-aligned, with ERR; frame 2 is clean."""
    data = [0x0F0F0F, 0x12ABCD, 0x123456]
    pushed = host_words(data)
    b = get("wiegand").build(**Q)
    t0 = run_roles(b, ALL, {"reader": pushed}, max_ticks=ticks_for(3))
    falls = sorted((f, ln) for ln in (D0, D1) for f in t0.wire_edges[ln][0::2])
    at, line = falls[26 + lost]
    t = run_roles(b, ALL, {"reader": pushed}, glitches=[Glitch(line, at - 5, 50, 1)], max_ticks=ticks_for(3))
    bits = h10301(0x12, 0xABCD)
    short = as_words(bits[:lost] + bits[lost + 1:])
    short[0] |= ERR
    assert_clean(t, ALL, frame_words(data[0]) + short + frame_words(data[2]))


@pytest.mark.parametrize("late", [0.1, 0.5, 0.95])
def test_wiegand_a_receiver_started_mid_frame_comes_back(late):
    """The panel and the monitor start partway into frame 0: they push its tail short, with ERR,
    on their timeout in the gap, and frames 1 and 2 clean."""
    data = frames(3, seed=9)
    pushed = host_words(data)
    b = get("wiegand").build(**Q)
    at = int(2000 + late * 26 * 600)
    t = run_roles(b, ALL, {"reader": pushed}, phases={1: at, 2: at}, max_ticks=ticks_for(3) + at)
    for i in (1, 2):
        rx = t.engines[i].rx
        assert not t.engines[i].events
        assert rx[2:] == pushed[2:] and rx[0] & ERR, f"engine {i}: {[hex(w) for w in rx]}"


def test_without_a_gap_a_receiver_out_of_step_stays_so():
    """The limit the docstring states: frames a bit interval apart give a receiver one pulse short
    no gap to time out in, so it takes the next frame's first bit as its last, and so on: every
    frame it pushes is misread (here each fails the parity check too; the last, short, on the
    timeout)."""
    data = frames(3, seed=4)
    pushed = host_words(data)
    b = get("wiegand").build(gap_cycles=0, **Q)
    t0 = run_roles(b, ALL, {"reader": pushed}, max_ticks=ticks_for(3, gap_cycles=0))
    assert t0.engines[1].rx == pushed
    f, line = min((f, ln) for ln in (D0, D1) for f in t0.wire_edges[ln][0::2])
    t = run_roles(b, ALL, {"reader": pushed}, glitches=[Glitch(line, f - 5, 50, 1)],
                  max_ticks=ticks_for(3, gap_cycles=0))
    rx = t.engines[1].rx
    assert len(rx) == 6 and all(rx[j:j + 2] != pushed[j:j + 2] for j in (0, 2, 4)), [hex(w) for w in rx]


def test_build_rejects_timing_the_receivers_cannot_follow():
    get("wiegand").build(**Q)
    least = resync_gap(2000, 600, 40)
    get("wiegand").build(gap_cycles=least, **Q)
    with pytest.raises(ValueError, match="gap_cycles"):
        get("wiegand").build(gap_cycles=least - 2, **Q)
    with pytest.raises(ValueError, match="gap_cycles -1"):
        get("wiegand").build(gap_cycles=-1, **Q)
    with pytest.raises(ValueError, match="timeout_cycles"):
        get("wiegand").build(**{**Q, "timeout_cycles": 600})
    with pytest.raises(ValueError, match="pulse_cycles"):
        get("wiegand").build(**{**Q, "pulse_cycles": 8})
    with pytest.raises(ValueError, match="interval_cycles"):
        get("wiegand").build(**{**Q, "interval_cycles": 200})
    with pytest.raises(ValueError, match="bits"):
        get("wiegand").build(bits=64)


# ---------------------------------------------------------------- a waveform built here
def waveform(frame_list, pulse, intervals, start=3000, gap=0):
    """Forced lows for each frame's bits (lists, first first): bit k of a frame starts
    `intervals(k)` after bit k-1, frames `gap` after the last bit's interval."""
    out, t = [], start
    for bits in frame_list:
        for k, b in enumerate(bits):
            out.append(Glitch(D1 if b else D0, t, pulse, 0))
            t += intervals(k)
        t += gap
    return out, t


def receive(glitches, end, build_kw, roles=(Role.P1, Role.MON)):
    img = compile_desc(get("wiegand").build(**build_kw))
    return System([EngineSpec(img, r) for r in roles], glitches=glitches).run(end)


@pytest.mark.parametrize("pulse, interval, kw", [
    (800, 8000, dict(pulse_cycles=800, interval_cycles=8000, timeout_cycles=20000)),    # 20 µs, 200 µs
    (4000, 8000, dict(pulse_cycles=4000, interval_cycles=8000, timeout_cycles=20000)),  # 100 µs, 200 µs
    (2000, 40000, dict()),                                                              # 50 µs, 1 ms: the defaults
], ids=["20us-200us", "100us-200us", "50us-1ms"])
def test_a_waveform_built_here_into_panel_and_mon(pulse, interval, kw):
    """H10301 frames computed here, put on the lines as forced lows at the field's typical and
    corner timings, into the panel and a monitor alone; the second frame's odd parity is wrong."""
    good, bad = h10301(0x2C, 0x1F40), h10301(0x01, 0x0001)
    bad[-1] ^= 1
    gap = kw.get("timeout_cycles", 1_000_000) + 5000 if kw else 0
    frame_list = [good, bad] if kw else [good]     # one frame at 1 ms: 26 ms already
    g, end = waveform(frame_list, pulse, lambda k: interval, gap=gap)
    t = receive(g, end + 1000, kw)
    want = as_words(good) + ([as_words(bad)[0] | ERR, as_words(bad)[1]] if kw else [])
    for i in (0, 1):
        assert t.engines[i].rx == want and not t.engines[i].events, f"engine {i}: {[hex(w) for w in t.engines[i].rx]}"


def test_a_waveform_with_uneven_intervals():
    """A reader whose bits don't come evenly (its firmware busy between bits): intervals drawn
    from 400 to 14000 cycles, inside the 20000-cycle timeout, pulses 800 to 4000; three frames
    with long gaps, the middle one cut short by a reader reset after 10 bits."""
    rng = random.Random(5)
    f0, f1, f2 = h10301(0x7E, 0x0102), h10301(0xA5, 0xFFFE), h10301(0x00, 0x8001)
    out, t = [], 3000
    for bits, upto in ((f0, 26), (f1, 10), (f2, 26)):
        for b in bits[:upto]:
            w = rng.randrange(800, 4001)
            out.append(Glitch(D1 if b else D0, t, w, 0))
            t += w + rng.randrange(400, 10001)
        t += 30000
    kw = dict(pulse_cycles=800, interval_cycles=14800, timeout_cycles=20000)
    r = receive(out, t, kw)
    short = as_words(f1[:10])
    short[0] |= ERR
    want = as_words(f0) + short + as_words(f2)
    for i in (0, 1):
        assert r.engines[i].rx == want, f"engine {i}: {[hex(w) for w in r.engines[i].rx]}"


def test_a_replay_that_never_settles_says_so():
    """`replay(settle=False)` marks the run unsettled, so co-sim's harness refuses it without a stop
    (test/cosim/harness.py): the RTL would go on polling while the host read registers."""
    from emu.cosim import replay
    from emu.model.system import EngineSpec
    img = compile_desc(get("wiegand").build(**Q))
    specs = [EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)]
    rep = replay(specs, 1, tx={0: frame_words(17 << 16 | 4242)}, max_ticks=20_000, settle=False)
    assert not rep.settled and rep.trace.engines[1].rx == frame_words(17 << 16 | 4242)
    with pytest.raises(ValueError, match="settle"):
        replay(specs, 1, tx={0: frame_words(17 << 16 | 4242)}, max_ticks=20_000)
