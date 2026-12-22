"""The I2S library protocol (emu/protocols/i2s.py): a transmitter that clocks the bus sends stereo
samples, in every role assignment, at 2% drift, at every width, with the host running dry and WS
glitched; its wire decoded here by Philips's rules, apart from the library; and the receiver and a
monitor against an outside transmitter's waveform built here.

Host words: per frame the left sample, then the right; a sample wider than 16 bits is two words,
its high bits first. The receivers push what the transmitter's host pushed."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.i2s import WS_CYCLES, frame_cycles

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

SCK, WS, SD = 0, 1, 2
ALL = (Role.P0, Role.P1, Role.MON)


def host(samples, bits=16):
    """The host words for `samples`, built here: a wide sample's high bits, then its low 16."""
    out = []
    for s in samples:
        out += [s >> 16, s & 0xFFFF] if bits > 16 else [s]
    return out


def rand_samples(n, bits=16, seed=1):
    rng = random.Random(seed)
    return [rng.randrange(1 << bits) for _ in range(n)]


def edges_case(bits):
    """Samples with all 0s, all 1s, only the MSB, only the LSB and alternating bits."""
    top = (1 << bits) - 1
    alt = int("10" * 16, 2) & top
    return [0, top, 1 << (bits - 1), 1, alt, alt ^ top]


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name})"


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_i2s_all_role_permutations(perm):
    samples = edges_case(16) + rand_samples(4)
    t = run_roles(get("i2s").build(), perm, {"tx": host(samples)})
    assert t.quiescent
    assert_clean(t, perm, host(samples))


@pytest.mark.parametrize("bits", [2, 8, 15, 17, 24, 32])
def test_i2s_every_width(bits):
    """Widths at the word boundaries: one host word up to 16 bits, two from 17."""
    samples = edges_case(bits) + rand_samples(2, bits, seed=bits)
    t = run_roles(get("i2s").build(bits=bits), ALL, {"tx": host(samples, bits)})
    assert t.quiescent
    assert_clean(t, ALL, host(samples, bits))


def test_the_shortest_half_period():
    """Rule cross-check (verification.md): the shortest SCK half period the compiler accepts is 13
    cycles at 2% at every width (12 with no drift), set by the receivers' work between steps."""
    for bits in (8, 16, 24, 32):
        assert shortest(lambda h: get("i2s").build(bits=bits, half_cycles=h), 2, 64, "half period") == 13
        assert shortest(lambda h: get("i2s").build(bits=bits, half_cycles=h, tolerance_ppm=0), 2, 64) == 12


@pytest.mark.parametrize("bits", [16, 32])
@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_i2s_drift_at_the_shortest_half_period(tx_fast, phase, bits):
    """At 13 cycles a half, the transmitter 2% faster or slower than the receiver and the monitor,
    at sub-cycle phases."""
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    samples = edges_case(bits) + rand_samples(2, bits, seed=phase)
    t = run_roles(get("i2s").build(bits=bits, half_cycles=13), ALL, {"tx": host(samples, bits)}, clocks=clocks,
                  phases={1: phase, 2: (phase + 2) % 4})
    assert_clean(t, ALL, host(samples, bits))


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_i2s_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    samples = rand_samples(4, seed=7)
    t = run_roles(get("i2s").build(half_cycles=13), perm, {"tx": host(samples)}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, host(samples))


# ------------------------------------------------- the wire, decoded here by Philips's rules
def level_at(edges, tick):
    """A line's level just before `tick`: every line reads 1 at tick 0 (no pin driven yet, the
    pull-ups) and toggles at each wire edge."""
    return 1 ^ (sum(1 for e in edges if e < tick) & 1)


def decode_wire(t):
    """(channel, value, bits) per word, from the wire alone: at each SCK rise, SD and WS as they
    were. A WS change seen at a rise makes that bit its word's last (the LSB, one bit before the
    next word's MSB); the word's channel is WS before the change. Bits before the first change
    belong to no whole word and are dropped."""
    sck, ws, sd = (t.wire_edges[i] for i in (SCK, WS, SD))
    rises = [e for e in sck if level_at(sck, e + 1) == 1]
    words, cur, prev, started = [], [], 1, False
    for r in rises:
        w, b = level_at(ws, r), level_at(sd, r)
        cur.append(b)
        if w != prev:
            if started:
                words.append(("LR"[prev], int("".join(map(str, cur)), 2), len(cur)))
            started, cur = True, []
        prev = w
    return words


@pytest.mark.parametrize("bits,half", [(16, 13), (24, 13), (8, 40)])
def test_the_wire_decoded_apart(bits, half):
    """The transmitter's wire read by Philips's rules: every word `bits` long, MSB first, left
    then right, with the samples the host sent; SD and WS change only with SCK low, at a fall or
    after it, never at a rise; every high half is H and no low half shorter."""
    samples = edges_case(bits) + rand_samples(4, bits, seed=bits)
    t = run_roles(get("i2s").build(bits=bits, half_cycles=half), (Role.P0, Role.MON), {"tx": host(samples, bits)})
    assert decode_wire(t) == [("LR"[i % 2], s, bits) for i, s in enumerate(samples)]
    sck, ws, sd = (t.wire_edges[i] for i in (SCK, WS, SD))
    rises, falls = sck[1::2], sck[2::2]
    assert all(level_at(sck, r + 1) == 1 for r in rises) and all(level_at(sck, f + 1) == 0 for f in falls)
    ws, sd = [e for e in ws if e > 1], [e for e in sd if e > 1]     # tick 1: the start-up drives to idle
    for e in ws + sd:
        assert level_at(sck, e + 1) == 0 and e not in rises, f"edge at {e} with SCK high"
        assert max(s for s in sck if s <= e) in falls + [1]
    assert {f - r for r, f in zip(rises, falls)} == {half}
    assert min(r - f for f, r in zip(falls, rises[1:])) == half
    # the start: WS high for one bit, low for one (the LSB slots of a left and a right word);
    # then WS changes one bit before each MSB, `bits` SCK rises apart
    counts = [sum(1 for r in rises if a < r < b) for a, b in zip(ws, ws[1:])]
    assert level_at(t.wire_edges[WS], rises[0]) == 1 and counts == [1] + [bits] * (len(ws) - 2)


@pytest.mark.parametrize("bits", [16, 24])
@pytest.mark.parametrize("perm", [(Role.P0, Role.MON), (Role.MON, Role.P0)], ids=perm_id)
def test_frame_cycles(perm, bits):
    """`frame_cycles` against the wire: WS fall to WS fall, the host never dry."""
    samples = rand_samples(8, bits)
    t = run_roles(get("i2s").build(bits=bits), perm, {"tx": host(samples, bits)})
    falls = [e for e in t.wire_edges[WS] if e > 1][1::2]    # the start's, then each frame's
    assert {b - a for a, b in zip(falls[1:], falls[2:])} == {frame_cycles(13, bits)}


@pytest.mark.xfail(strict=True, reason="documented limit (i2s.py): the transmitter's clocked steps start a few "
                                       "cycles after SCK's last fall, so the low halves between steps are longer")
def test_sck_is_strictly_periodic():
    t = run_roles(get("i2s").build(), (Role.P0, Role.MON), {"tx": host(rand_samples(4))})
    sck = t.wire_edges[SCK]
    assert {b - a for a, b in zip(sck[1:], sck[2:])} == {13}


def test_the_host_running_dry_stops_sck_low_between_whole_frames():
    """Frame 1, a lone left sample, then (later) its right one and frame 3: the transmitter takes
    a frame only whole, so it waits with SCK low and WS low (left, for the next MSB), and the
    receivers wait in their next step with nothing logged; then the stream goes on."""
    s = rand_samples(6, seed=3)
    img = compile_desc(get("i2s").build())
    sys_ = System([EngineSpec(img, r) for r in ALL])
    sys_.host_push(0, s[:3])
    sys_.host_push(0, s[3:], at_tick=5000)
    t = sys_.run(20_000)
    assert t.quiescent
    assert_clean(t, ALL, s)
    sck, ws = t.wire_edges[SCK], t.wire_edges[WS]
    gap = max(zip(sck, sck[1:]), key=lambda p: p[1] - p[0])
    assert gap[1] >= 5000 and level_at(sck, gap[0] + 1) == 0 and level_at(ws, gap[0] + 1) == 0
    assert level_at(sck, t.ticks) == 0 and level_at(ws, t.ticks) == 0


@pytest.mark.parametrize("bits", [16, 24, 32])
def test_a_ws_that_doesnt_change_aborts_the_receivers_and_they_lose_whole_frames(bits):
    """The receivers read WS mid-HOLD. WS held low through frame 2's rise (before its left LSB):
    they log LEVEL and abort, and resync on WS rising (the glitch's end) and falling (before frame
    2's right LSB), so they lose frame 2 and take frames 3 and 4 whole. WS held high through frame
    2's fall: they abort with WS high, so the next rise is frame 3's, and they lose frames 2 and 3.
    They push a frame only once it can't abort, so RX keeps whole frames, left and right paired,
    two words a sample above 16 bits. The transmitter checks nothing."""
    s = rand_samples(8, bits, seed=4)
    t0 = run_roles(get("i2s").build(bits=bits), ALL, {"tx": host(s, bits)})
    ws = [e for e in t0.wire_edges[WS] if e > 1]     # the start's rise and fall, then each frame's
    for edge, level, frames in ((ws[4], 0, [0, 2, 3]), (ws[5], 1, [0, 3])):
        t = run_roles(get("i2s").build(bits=bits), ALL, {"tx": host(s, bits)},
                      glitches=[Glitch(WS, edge - 1, WS_CYCLES, level)])
        assert not t.engines[0].events
        want = host([x for f in frames for x in s[2 * f:2 * f + 2]], bits)
        for i in (1, 2):
            assert [e.kind for e in t.engines[i].events] == ["LEVEL", "ABORT"]
            assert t.engines[i].rx == want


# ------------------------------------------------- an outside transmitter, built here
TPC = 4                                     # ticks per cycle: the receivers at (1, 4)
CLOCKS = [(c, ph) for c in ((1, TPC), (49, 50 * TPC), (51, 50 * TPC)) for ph in range(TPC)]   # nominal, 2% slow, fast


def slots(samples, bits):
    """(WS, SD) per SCK period, by Philips's rules: each sample MSB first, WS its channel (left 0
    first), but its LSB already with the next word's WS."""
    out = []
    for i, s in enumerate(samples):
        ch = i % 2
        out += [(ch if k else 1 - ch, s >> k & 1) for k in range(bits - 1, -1, -1)]
    return out


def waveform(sl, half, start=40, ws_late=0):
    """Glitches that make the wire (an undriven line reads 1): SCK low `half` cycles then high
    `half`, SD changing at each fall and WS `ws_late` cycles after it; SCK low before and after, WS
    as it was."""
    h, late = half * TPC, ws_late * TPC
    gl, t = [Glitch(SCK, 0, start, 0)], start
    for w, b in sl:
        gl.append(Glitch(SCK, t, h, 0))
        if b == 0:
            gl.append(Glitch(SD, t, 2 * h, 0))
        if w == 0:
            gl.append(Glitch(WS, t + late, 2 * h, 0))
        t += 2 * h
    gl.append(Glitch(SCK, t, 10 ** 7, 0))
    if sl[-1][0] == 0:
        gl.append(Glitch(WS, t + late, 10 ** 7, 0))
    return gl, t


def receive(sl, bits, half, clock=(1, TPC), phase=0, ws_late=0):
    gl, end = waveform(sl, half, ws_late=ws_late)
    img = compile_desc(get("i2s").build(bits=bits))
    t = System([EngineSpec(img, r, clock=clock, phase=phase) for r in (Role.P1, Role.MON)], glitches=gl).run(end + 4000)
    return t.engines


def outside_stream(bits, seed=None):
    """Junk from mid-way through a left sample (WS low), then the samples; and the samples."""
    samples = edges_case(bits) + rand_samples(2, bits, seed=bits if seed is None else seed)
    sl = slots(rand_samples(2, bits, seed=99), bits)[3:] + slots(samples, bits)
    assert sl[0][0] == 0
    return sl, samples


def receives_clean(sl, samples, bits, half, clocks=CLOCKS, ws_late=0):
    for clock, phase in clocks:
        for et in receive(sl, bits, half, clock, phase, ws_late):
            assert not et.events, (clock, phase, et.events)
            assert et.rx == host(samples, bits), (clock, phase)


@pytest.mark.parametrize("bits,half", sweep([(8, 14), (16, 14), (24, 18), (32, 18)], 2))
def test_the_receivers_decode_an_outside_transmitter(bits, half):
    """A transmitter with an even SCK (14 cycles a half, 1.43 MHz at 40 MHz; 18 above 16 bits,
    1.11 MHz), WS and SD changing at its falls, started mid-way through a left sample: the
    receiver and a monitor sync at WS's first rise and the fall after it, and push every sample
    after that, nothing logged, with their clock nominal or 2% off either way at every sub-cycle
    phase. One cycle less fails somewhere (the xfails below)."""
    sl, samples = outside_stream(bits)
    receives_clean(sl, samples, bits, half)


@pytest.mark.xfail(strict=True, reason="documented limit (i2s.py): against an outside transmitter the receivers "
                                       "need 14 cycles a half with 2% drift (48 kHz 16-bit stereo has 13.0)")
def test_the_receivers_at_48khz_16_bit_with_drift():
    sl, samples = outside_stream(16)
    receives_clean(sl, samples, 16, 13)


def test_the_receivers_at_48khz_16_bit_on_a_nominal_clock():
    sl, samples = outside_stream(16)
    receives_clean(sl, samples, 16, 13, clocks=[((1, TPC), ph) for ph in range(TPC)])


@pytest.mark.xfail(strict=True, reason="documented limit (i2s.py): above 16 bits the receivers push three words "
                                       "between the right sample's WS check and its LSB, so they need 18 cycles a half")
def test_the_wide_receivers_at_17_cycles():
    sl, samples = outside_stream(24)
    receives_clean(sl, samples, 24, 17)


def test_the_receivers_take_ws_up_to_4_cycles_after_sck_falls():
    """Philips lets a transmitter's outputs lag SCK's edge; the receivers read WS's level
    `WS_CYCLES` / 2 = 5 cycles after they see SCK fall, so WS must have settled by then: 4 cycles
    late is clean with 2% drift either way (at 20 cycles a half)."""
    sl, samples = outside_stream(16)
    receives_clean(sl, samples, 16, 20, ws_late=4)


@pytest.mark.xfail(strict=True, reason="documented limit (i2s.py): WS settling 6 cycles after SCK falls is read "
                                       "before it changes: LEVEL every frame")
def test_ws_6_cycles_late():
    sl, samples = outside_stream(16)
    receives_clean(sl, samples, 16, 20, clocks=[((1, TPC), 0)], ws_late=6)


def test_slots_shorter_than_bits_push_a_wrong_frame_then_level():
    """An outside transmitter with 12-bit slots to receivers built for 16: they push one frame of
    wrong samples (left and right, still paired) before a WS check fails, then LEVEL and ABORT, and
    after the resync it goes on (pinned: a level check can't see every misfit)."""
    s = rand_samples(8, 12, seed=5)
    sl = slots(rand_samples(2, 12, seed=6), 12)[3:] + slots(s, 12)
    for et in receive(sl, 16, 20):
        assert [e.kind for e in et.events][:2] == ["LEVEL", "ABORT"]
        assert len(et.rx) % 2 == 0 and not set(et.rx) & set(s)


def test_a_receiver_started_in_a_right_word_loses_a_frame():
    """Started with WS high (mid right word), a receiver sees no rise until the next left
    sample's LSB, and syncs at the fall after it: it pushes from the frame after, nothing logged.
    Its input starts at WS's idle 0, but it is in its first step only after the start-up, so the
    1 it sees then is no rise (isa §4.1, §6 T5-startup)."""
    junk = rand_samples(2, seed=98)
    samples = rand_samples(6, seed=97)
    sl = slots(junk, 16)[20:] + slots(samples, 16)
    assert sl[0][0] == 1
    for et in receive(sl, 16, 20):
        assert not et.events
        assert et.rx == samples[2:]


@pytest.mark.xfail(strict=True, reason="documented limit (i2s.py): against an outside transmitter the receivers "
                                       "need 18 cycles a half above 16 bits; 32-bit slots at 48 kHz (3.072 MHz SCK) have 6.5")
def test_the_receivers_at_3mhz(half=7):
    """As test_the_receivers_decode_an_outside_transmitter, at 7 cycles a half (2.86 MHz); passes
    at 18."""
    samples = rand_samples(4, 32, seed=5)
    sl = slots(rand_samples(2, 32, seed=6), 32)[3:] + slots(samples, 32)
    for et in receive(sl, 32, half):
        assert not et.events and et.rx == host(samples, 32)


def test_bad_parameters_are_refused():
    for kw in (dict(bits=1), dict(bits=33), dict(half_cycles=1), dict(half_cycles=0x10000)):
        with pytest.raises(ValueError):
            get("i2s").build(**kw)
    from emu.protocols.i2s import words
    with pytest.raises(ValueError, match="fit"):
        words(1 << 16, 16)
    with pytest.raises(CompileError):
        compile_desc(get("i2s").build(half_cycles=12))
