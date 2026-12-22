"""The DALI library protocol (emu/protocols/dali.py): a control device's forward frames and a
control gear's backward frames on one open-drain line, in every role assignment, at 2% drift and
more, the wire to the cycle, and the gear and a monitor against waveforms built here from IEC
62386-101's timings, not by the library: nominal and 2% off, a late or early answer, a
missing mid-bit edge, a glitch, and receivers started mid-frame.

Words: the ctl's host pushes `address << 8 | data` per forward frame; the gear and a monitor push
it back. With query=True the gear answers each with a byte (its host's, or `level`), which the
ctl and a monitor push (with ERR for a bad frame): a monitor pushes (forward, reply) pairs."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.dali import ERR, expect

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

DALI = 0
TE = 200                                    # a short half bit keeps the runs fast
PPM = 10000                                 # the default (15000 needs te >= 800)
NAMES = {Role.P0: "ctl", Role.P1: "gear", Role.MON: "mon"}


def build(**kw):
    return get("dali").build(**{"te": TE, "gap_te": 4, "tolerance_ppm": PPM, **kw})


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == want[NAMES[role]], f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


CTL = [0x0000, 0xFFFF, 0x00FF, 0xFF00, 0x5555, 0xAAAA, 0xFFA0, 0x0391, 0x8001]
GEAR = [0x00, 0xFF, 0x55, 0xAA, 0x01, 0x80, 0xFE, 0x7F, 0x3C]


@pytest.mark.parametrize("query", [False, True], ids=["forward", "query"])
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_dali_all_role_permutations(perm, query):
    """No-edge-between-bits bytes (all 0s and all 1s), alternating ones, and queries (QUERY
    ACTUAL LEVEL to broadcast, QUERY CONTROL GEAR to address 1): every word comes back."""
    t = run_roles(build(query=query), perm, {"ctl": CTL, "gear": GEAR})
    assert t.quiescent
    assert_clean(t, perm, expect(CTL, GEAR, query=query))


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_dali_compiled_level(perm):
    """With `level` the gear answers every query with it and its host pushes nothing."""
    t = run_roles(build(query=True, level=0xFE), perm, {"ctl": CTL[:4]})
    assert t.quiescent
    assert_clean(t, perm, expect(CTL[:4], [], query=True, level=0xFE))


def test_dali_random_words():
    pay = get("dali").payload(random.Random(5), 12, query=True)
    t = run_roles(build(query=True), (Role.P0, Role.P1, Role.MON), pay)
    assert_clean(t, (Role.P0, Role.P1, Role.MON), expect(pay["ctl"], pay["gear"], query=True))


def test_a_bad_answer_comes_with_err():
    """ERR on a gear word makes the gear send the byte with its last bit's halves alike: the ctl
    and a monitor push it with ERR, and nothing is logged (no edge is out of place)."""
    gear = [0x12 | ERR, 0x13 | ERR, 0x44]
    t = run_roles(build(query=True), (Role.P0, Role.P1, Role.MON), {"ctl": CTL[:3], "gear": gear})
    assert not any(et.events for et in t.engines)
    assert t.engines[0].rx == gear
    assert t.engines[2].rx == [w for p in zip(CTL[:3], gear) for w in p]


def drift_clocks(sender, x):
    """Engine `sender` x faster (x < 0: slower) than the other two, at the 1/4 tick rate."""
    return {i: ((round(2500 * (1 + x)), 10000) if i == sender else BASE) for i in range(3)}


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("fast", [True, False], ids=["ctl-fast", "ctl-slow"])
@pytest.mark.parametrize("query", [False, True], ids=["forward", "query"])
def test_dali_drift_2pct(query, fast, phase):
    """The ctl 2% faster or slower than the gear and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(build(query=query), perm, {"ctl": CTL[:4], "gear": GEAR[:4]}, clocks=clocks,
                  phases={1: phase, 2: phase}, max_ticks=1_000_000)
    assert_clean(t, perm, expect(CTL[:4], GEAR[:4], query=query))


@pytest.mark.parametrize("query", [False, True], ids=["forward", "query"])
@pytest.mark.parametrize("sender,x", [(0, 0.025), (0, -0.02), (1, 0.025), (1, -0.02)],
                         ids=["ctl+2.5", "ctl-2", "gear+2.5", "gear-2"])
def test_dali_drift_limit_inside(query, sender, x):
    """The edge of what the receivers take (the CHK window is slack(te), 5 cycles at te 200): a
    sender's clock 2.5% fast (half bits 2.4% short) or 2% slow runs clean."""
    if sender == 1 and not query:
        pytest.skip("the gear sends nothing without query")
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(query=query), perm, {"ctl": CTL[:4], "gear": GEAR[:4]}, clocks=drift_clocks(sender, x),
                  max_ticks=1_000_000)
    assert_clean(t, perm, expect(CTL[:4], GEAR[:4], query=query))


@pytest.mark.parametrize("x", [0.03, -0.025])
def test_dali_drift_limit_outside(x):
    """Limit: the ctl's clock 3% fast or 2.5% slow puts a late edge outside its CHK window: the
    receivers log EDGE and abort, and push nothing (no wrong word)."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"ctl": CTL[:4]}, clocks=drift_clocks(0, x), max_ticks=1_000_000)
    for i in (1, 2):
        assert t.engines[i].rx == [] and {"EDGE", "ABORT"} <= {e.kind for e in t.engines[i].events}


def test_a_slow_gear_answer_is_logged_but_decodes():
    """Limit: an answer 2.5% slow has an edge outside its window; nothing in a backward frame
    aborts (the ctl follows it), so the ctl and a monitor log EDGE and still push the byte, which
    the pair check finds right."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(query=True), perm, {"ctl": CTL[:4], "gear": GEAR[:4]}, clocks=drift_clocks(1, -0.025),
                  max_ticks=1_000_000)
    assert {e.kind for i in (0, 2) for e in t.engines[i].events} == {"EDGE"}
    assert t.engines[0].rx == GEAR[:4] and not t.engines[1].events


def test_shortest_te_runs_clean_at_the_declared_tolerance():
    """Rule cross-check: the shortest half bit the compiler accepts at 1% with a 22 Te gap is 24
    cycles (T1-sample: 33 Te from the start bit's rise to the last sample; 25 fails, as P//2
    rounds down), and 800 at 1.5%; at 24 the forward frames run clean with the ctl 1% off
    either way, at every sub-cycle phase."""
    te = shortest(lambda n: get("dali").build(te=n, gap_te=22, tolerance_ppm=PPM), 8, 200, "te")
    assert te == 24
    assert shortest(lambda n: get("dali").build(te=n, gap_te=22, tolerance_ppm=15000), 700, 900, "te") == 800
    perm = (Role.P0, Role.P1, Role.MON)
    for x, phase in itertools.product((0.01, -0.01), range(4)):
        t = run_roles(get("dali").build(te=te, gap_te=22, tolerance_ppm=PPM), perm, {"ctl": CTL[:3]},
                      clocks=drift_clocks(0, x), phases={1: phase, 2: phase}, max_ticks=1_000_000)
        assert_clean(t, perm, expect(CTL[:3], []))


def test_twenty_thousand_ppm_is_refused():
    """Limit: at 2% the forward frame's last sample, 33 Te after the start bit's rise, is past
    T1-sample's bound (RESYNC isn't counted), at every half bit."""
    for te in (TE, 16667, 32767):
        with pytest.raises(CompileError, match="T1-sample"):
            compile_desc(get("dali").build(te=te, tolerance_ppm=20000))


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_dali_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    t = run_roles(build(query=Role.P1 in perm), perm, {"ctl": CTL[:3], "gear": GEAR[:3]}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, expect(CTL[:3], GEAR[:3], query=Role.P1 in perm))


def test_host_running_dry_waits_with_the_bus_idle():
    """With no word waiting the ctl waits in its POP with the bus released, and the receivers
    wait for the next start bit with no limit: nothing is logged."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(query=True), perm, {"ctl": CTL[:2], "gear": GEAR[:3]})
    assert t.quiescent
    assert_clean(t, perm, expect(CTL[:2], GEAR[:2], query=True))
    assert len(t.wire_edges[DALI]) % 2 == 0 and t.engines[1].tx_left == 1


@pytest.mark.parametrize("query", [False, True], ids=["forward", "query"])
def test_no_contention_on_the_shared_line(query):
    """The ctl and the gear never pull the line low in the same tick, and each pulls only in its
    own frames."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(query=query), perm, {"ctl": CTL, "gear": GEAR})
    ctl, gear = t.engines[0].drives, t.engines[1].drives
    assert not any(c[DALI] == 0 and g[DALI] == 0 for c, g in zip(ctl, gear))
    assert any(c[DALI] == 0 for c in ctl) and any(g[DALI] == 0 for g in gear) == query
    assert t.engines[2].drives and all(m[DALI] is None for m in t.engines[2].drives)


def bits_of(value, n):
    return [value >> (n - 1 - i) & 1 for i in range(n)]


def half_levels(bits):
    """A frame's half-bit levels: the start bit (a 1), then each bit, a 1 low then high."""
    return [h for b in [1] + bits for h in ((0, 1) if b else (1, 0))]


def widths(levels):
    """Run lengths (in halves) of a level list."""
    return [len(list(g)) for _, g in itertools.groupby(levels)]


@pytest.mark.parametrize("query", [False, True], ids=["forward", "query"])
def test_the_wire_to_the_cycle(query):
    """Every forward and backward frame on the wire as Manchester at te to the cycle; stop bits
    (the line high 4 Te or more after each frame); each answer 8 Te after the forward frame's stop
    bits (IEC 62386-101: 7-22 Te); `gap_te` Te idle after each transaction."""
    perm = (Role.P0, Role.P1, Role.MON)
    ctl, gear = CTL[:5], GEAR[:5]
    t = run_roles(build(query=query, gap_te=5), perm, {"ctl": ctl, "gear": gear})
    assert_clean(t, perm, expect(ctl, gear, query=query))
    e = t.wire_edges[DALI]
    gaps = [b - a for a, b in zip(e, e[1:])]
    frames = [f for c, g in zip(ctl, gear) for f in ((bits_of(c, 16), bits_of(g, 8)) if query else (bits_of(c, 16),))]
    want = []
    for bits in frames:
        if want:
            want.append(None)                              # the idle between frames
        want += [n * TE for n in widths(half_levels(bits) + [1])[:-1]]   # up to the stop bits' high
    assert len(gaps) == len(want)
    assert [g for g, x in zip(gaps, want) if x is not None] == [x for x in want if x is not None]
    idle = [g for g, x in zip(gaps, want) if x is None]
    # the idle runs from each frame's last edge: the last bit's mid (a 1) or end (a 0)
    for k, (bits, g) in enumerate(zip(frames, idle)):
        to_end = TE if bits[-1] else 0
        if query and k % 2 == 0:
            assert g == to_end + (4 + 8) * TE              # stop bits, then the answer at 8 Te
        else:
            assert g >= to_end + (4 + 5) * TE              # stop bits and the ctl's gap


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WTE = 200                                   # the waveforms' half bit, in cycles


def wave(items, scale=1.0, te=WTE):
    """Forced lows (an undriven line reads 1) for `items`: (idle Te, bits or half levels) each,
    the line high for the idle, then the frame's halves (bits: the start bit, then MSB first),
    each half `scale` Te of `te` cycles; then 24 Te idle. Returns (glitches, end tick)."""
    seg, t = [], 0
    for idle, frame in items:
        t += round(idle * te * TPC)
        lv = frame if len(frame) > 16 else half_levels(frame)         # 34 half levels, or 8 or 16 bits
        for level, n in [(lv_, len(list(g))) for lv_, g in itertools.groupby(lv)]:
            ticks = round(n * scale * te * TPC)
            if level == 0:
                seg.append(Glitch(DALI, t, ticks, 0))
            t += ticks
    return seg, t + 24 * te * TPC


def receive(items, role=Role.MON, query=False, scale=1.0, clock=(1, TPC), phase=0, cut=0, te=WTE, extra=()):
    """One receiver on the waveform (plus `extra` glitches), started `cut` ticks into it."""
    gl, end = wave(items, scale, te)
    gl = [Glitch(DALI, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in list(gl) + list(extra) if g.start + g.length > cut]
    img = compile_desc(build(te=te, query=query))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - cut + 1000).engines[0]


FWD = [0x01A0, 0xFFFF, 0x0000, 0xFE80, 0x5A3C]
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("scale", [1.0, 0.98, 1.02])
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_forward_frames_built_apart(role, scale):
    """Forward frames from IEC 62386-101's timings, at Te and 2% short or long, 22 Te apart: the
    gear and a monitor push every word, nothing logged, with their clock nominal or 2% off either
    way (as long as the two together are within 2%)."""
    items = [(4, bits_of(w, 16)) for w in FWD[:1]] + [(26, bits_of(w, 16)) for w in FWD[1:]]
    for clock, phase in sweep(CLOCKS, 2):
        off = scale * clock[0] * TPC / clock[1]          # the waveform's half bit in receiver half bits
        if abs(off - 1) > 0.021:
            continue
        et = receive(items, role, scale=scale, clock=clock, phase=phase)
        assert not et.events, (clock, et.events)
        assert et.rx == FWD, clock


@pytest.mark.parametrize("scale", [0.9, 1.1, 0.97, 1.03])
def test_dali_timing_tolerance_is_not_dalis(scale):
    """Limit: DALI allows half bits 10% off; these receivers take about 2% (module docstring:
    a wider CHK window lets a glitch slip the sampling). 3% and 10% off: EDGE or TIMEOUT,
    ABORT, and no word."""
    items = [(4, bits_of(w, 16)) for w in FWD[:2]]
    et = receive(items, scale=scale)
    assert et.rx == [] and "ABORT" in {e.kind for e in et.events}


def query_items(reply_te, fwd=0xFFA0, reply=0x96):
    """A forward frame, then an answer `reply_te` Te after its stop bits."""
    return [(4, bits_of(fwd, 16)), (4 + reply_te, bits_of(reply, 8))]


@pytest.mark.parametrize("reply_te", [7, 8, 15, 22, 40])
def test_answers_7_to_22_te_late_decode(reply_te):
    """A monitor takes an answer 7-22 Te after the stop bits (IEC 62386-101), and later ones too
    (limit: no upper check)."""
    et = receive(query_items(reply_te), query=True)
    assert not et.events and et.rx == [0xFFA0, 0x96]


def test_an_early_answer_is_logged():
    """An answer at 6.3 Te logs EARLY (the limit is 6.56 Te at 10000 ppm: 7 Te less the drift
    since the start bit's rise) and still decodes; one at 4.5 Te is low at the 5 Te check of the
    quiet time (LEVEL)."""
    et = receive(query_items(6.3), query=True)
    assert [e.kind for e in et.events] == ["EARLY"] and et.rx == [0xFFA0, 0x96]
    et = receive(query_items(4.5), query=True)
    assert "LEVEL" in [e.kind for e in et.events]


def test_an_answer_low_in_its_start_bits_second_half_comes_with_err():
    """An answer whose start bit falls again after its mid rise (low at the middle of the second
    half, from 0.25 to 0.75 Te after the rise), the bits all good: the byte comes with ERR (the
    start bit check, not the pair check), and the stray edges log EDGE."""
    items = query_items(8)
    fwd, _ = wave(items[:1])
    back = sorted(wave(items)[0], key=lambda g: g.start)[len(fwd)]     # the answer's start bit
    rise = back.start + back.length
    bad = Glitch(DALI, rise + WTE * TPC // 4, WTE * TPC // 2, 0)
    et = receive(items, query=True, extra=[bad])
    assert et.rx == [0xFFA0, 0x96 | ERR] and [e.kind for e in et.events] == ["EDGE"]
    assert receive(items, query=True).rx == [0xFFA0, 0x96]


def test_a_missing_mid_bit_edge():
    """A forward bit with no mid-bit edge (both halves high) breaks no timing, so nothing is
    logged, but its pair fails: the word is dropped, and the next frame comes whole. Half levels
    built by hand: 0x1234 with bit 5 (a 0: high, low) made high, high."""
    lv = half_levels(bits_of(0x1234, 16))
    k = 2 + 2 * 5
    assert lv[k:k + 2] == [1, 0]
    lv[k + 1] = 1
    et = receive([(4, lv), (26, bits_of(0x4321, 16))])
    assert not et.events and et.rx == [0x4321]


def test_a_glitch_drops_the_frame():
    """A 0.2 Te low pulse in bit 0's first half (high), near the start bit's rise: its edges are
    off the half-bit grid (EDGE, ABORT), the frame is dropped, and the receivers take the next
    frame whole."""
    items = [(4, bits_of(0x0000, 16)), (26, bits_of(0x1234, 16))]
    pulse = Glitch(DALI, round((4 + 2.4) * WTE * TPC), round(0.2 * WTE * TPC), 0)
    for role in (Role.P1, Role.MON):
        et = receive(items, role, extra=[pulse])
        assert [e.kind for e in et.events] == ["EDGE", "ABORT"], et.events
        assert et.rx == [0x1234]


@pytest.mark.parametrize("word", [0x0000, 0xFFFF])
def test_a_glitch_anywhere_never_makes_a_wrong_word(word):
    """A 0.2 Te low pulse every 0.6 Te through an all-0s or all-1s forward frame (shifted, still
    Manchester): later in the frame the CHK windows (±k·w) take its edges for re-anchoring, but
    the frame either comes out right (a pulse inside a low half changes nothing) or is dropped,
    never a wrong word. A receiver that aborts late in the frame takes a later fall for a start
    bit, and that frame can run into the next one (22 Te after), lost too; the third comes
    whole. With w at te // 8 a pulse late in an all-0s frame made a wrong word (module
    docstring); a sweep every 0.15 Te of 0.1 and 0.3 Te pulses over 0x0000, 0xFFFF and 0xA5A5
    found none at slack(te)."""
    items = [(4, bits_of(word, 16)), (26, bits_of(0x1234, 16)), (26, bits_of(0x0F0F, 16))]
    for k in sweep(range(int(34 / 0.6)), 5):
        pulse = Glitch(DALI, round((4 + 0.6 * k) * WTE * TPC), round(0.2 * WTE * TPC), 0)
        et = receive(items, extra=[pulse])
        assert et.rx in ([word, 0x1234, 0x0F0F], [0x1234, 0x0F0F], [0x0F0F]), (k, [hex(w) for w in et.rx])


def test_a_low_stop_bit_drops_the_frame():
    """The line pulled low in a stop bit: LEVEL, ABORT, nothing pushed; the next frame comes."""
    items = [(4, bits_of(0xA5A5, 16)), (26, bits_of(0x1234, 16))]
    gl, end = wave(items)
    gl.append(Glitch(DALI, (4 + 34 + 3) * WTE * TPC - WTE * TPC // 4, WTE * TPC // 2, 0))   # 3 Te into the stop bits
    img = compile_desc(build(te=WTE))
    et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=gl).run(end + 1000).engines[0]
    assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
    assert et.rx == [0x1234]


@pytest.mark.parametrize("word", [0x0000, 0xFFFF, 0xA5A5])
def test_a_receiver_started_mid_frame_never_pushes_a_fake_word(word):
    """A monitor started every 3/4 half bit through a forward frame takes a later fall for
    a start bit: the stop bits or the pair check drop that frame (a shifted frame runs into the
    stop bits' high halves). All 0s and all 1s are the hard cases: shifted by whole bits they
    are still Manchester. A fake frame from late in the first one runs into the second (22 Te
    after), which is then lost too; the third always comes whole."""
    items = [(4, bits_of(word, 16)), (26, bits_of(0x6789, 16)), (26, bits_of(0x0F0F, 16))]
    for q in sweep(range(0, 34 * 4, 3), 5):
        cut = 4 * WTE * TPC + q * WTE * TPC // 4 + 1
        et = receive(items, cut=cut)
        assert et.rx in ([0x6789, 0x0F0F], [0x0F0F]), (q, [hex(w) for w in et.rx])
        assert set(e.kind for e in et.events) <= {"LEVEL", "ABORT", "EDGE", "TIMEOUT", "EARLY"}, q


@pytest.mark.xfail(strict=True, reason="documented limit (dali.py): with query=True a monitor counts frames, so one "
                                       "started mid-transaction takes the next forward frame for an answer")
def test_a_query_monitor_started_mid_transaction():
    items = [(4, bits_of(0xFFA0, 16)), (12, bits_of(0x96, 8)), (26, bits_of(0xFF91, 16)), (12, bits_of(0xFF, 8)),
             (26, bits_of(0x0391, 16)), (12, bits_of(0x42, 8))]
    cut = (4 + 8) * WTE * TPC + 1                        # mid way through the first forward frame
    et = receive(items, query=True, cut=cut)
    assert et.rx in ([0xFF91, 0xFF, 0x0391, 0x42], [0x0391, 0x42])


@pytest.mark.xfail(strict=True, reason="documented limit (dali.py): with query=True the ctl waits for every answer "
                                       "with no limit, so a gear that aborts on a forward frame's stop bit, and waits for the next start bit, "
                                       "stops both")
def test_a_corrupted_query_stops_the_ctl():
    perm = (Role.P0, Role.P1)
    first = run_roles(build(query=True), perm, {"ctl": CTL[:1], "gear": GEAR[:1]}).wire_edges[DALI][0]
    pulse = Glitch(DALI, first + round(34.75 * TE), TE // 2, 0)     # on the first stop bit's check: LEVEL, ABORT
    t = run_roles(build(query=True), perm, {"ctl": CTL[:3], "gear": GEAR[:3]}, glitches=[pulse], max_ticks=300_000)
    assert t.engines[0].rx[-2:] == GEAR[1:3]


def test_bad_parameters_are_refused():
    for kw in (dict(te=7), dict(te=32768), dict(query=True, reply_te=6), dict(query=True, reply_te=23),
               dict(te=16667, query=True, reply_te=10), dict(query=True, level=256), dict(gap_te=-1)):
        with pytest.raises(ValueError):
            get("dali").build(**kw)
    get("dali").build(te=16667, query=True, reply_te=9)
