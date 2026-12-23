"""The RC servo PWM library protocol (emu/protocols/servo.py): a controller's pulses on one push-pull
line, idle low, in every role assignment, with drift, the wire to the cycle, and the servo and a
monitor against pulse trains built here from the servo signal's description, not by the library:
nominal, at the edges of the width and gap windows and past them, a pulse too short to sample, one
too long to measure, a missing frame, a high glitch in the gap, and receivers started mid-frame.

Words: the controller's host pushes the width in µs (bits 11-0) and a repeat count (bits 15-12:
that many more frames); the receivers push each new width they measure, with RANGE (0x1000) and
GAP (0x2000). The expected words come from the test's own widths: clamped to [lo, hi] for the
controller, then each change pushed once."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

PWM = 0
RANGE, GAP = 0x1000, 0x2000
FAST = dict(unit=4, lo=100, hi=200, gap=600)     # SPEC's defaults: a tenth of a servo's widths


def build(**kw):
    return get("servo").build(**{**FAST, **kw})


def word(width, repeat=0):
    """Written here from the format, not with the library's word()."""
    return repeat << 12 | width


def frames(words, lo=FAST["lo"], hi=FAST["hi"]):
    """The width of every frame the controller sends: each word's width clamped, repeat + 1 times."""
    return [min(max(w & 0xFFF, lo), hi) for w in words for _ in range((w >> 12) + 1)]


def pushed(widths, deadband=0):
    """What a receiver pushes for those frames: each width more than `deadband` from the last pushed."""
    out = []
    for x in widths:
        if not out or abs(x - out[-1]) > deadband:
            out.append(x)
    return out


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


# all-zero and all-one words (clamped to lo and hi, the all-one repeated 16 times), alternating
# bits, the window's ends and the centre, repeats
MIXED = [0x0000, 0xFFFF, word(150), 0x5555, word(100, 2), 0xAAAA, word(101), word(199, 1),
         word(0x0AA), word(0x055), word(123)]


def test_mixed_words():
    assert frames(MIXED) == [100] + [200] * 16 + [150] + [200] * 6 + [100] * 3 + [200] * 11 + [101] + [199] * 2 + \
        [170, 100, 123]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_servo_all_role_permutations(perm):
    data = MIXED + get("servo").payload(random.Random(1), 4, **FAST)["ctl"]
    t = run_roles(build(), perm, {"ctl": data}, max_ticks=1_000_000)
    assert t.quiescent
    assert_clean(t, perm, pushed(frames(data)))


def test_word_and_window():
    from emu.protocols.servo import window, word as lib_word
    assert lib_word(1500, 3) == 0x35DC == word(1500, 3)
    for bad in ((4096, 0), (1500, 16), (-1, 0)):
        with pytest.raises(ValueError):
            lib_word(*bad)
    # the library's slack either side (two clocks each 2% off, and a µs): 1000 - 41, 2000 + 81
    assert window(1000, 2000) == (959, 2081)
    assert window(1000, 2000, tolerance_ppm=0) == (999, 2001)


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_servo_drift_2pct(ctl_fast, phase):
    """The controller 2% faster or slower than the servo and the monitor, at sub-cycle phases: each
    width comes out as the receivers' clock measures it, 2% short or long, to the µs (within one
    for the rounding of a cycle either way), with no flag and nothing logged: [lo, hi] and the
    gap are widened by the tolerance."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    ratio = SLOW[0] / BASE[0] if ctl_fast else BASE[0] / SLOW[0]     # receiver cycles per controller cycle
    data = [word(100), word(200, 1), word(150), word(103), word(197)]
    t = run_roles(build(), perm, {"ctl": data}, clocks=clocks, phases={1: phase, 2: phase}, max_ticks=1_000_000)
    want = pushed(frames(data))
    for i in (1, 2):
        et = t.engines[i]
        assert not et.events, et.events
        assert len(et.rx) == len(want), [hex(w) for w in et.rx]
        for got, w in zip(et.rx, want):
            assert abs(got - w * ratio) <= 1, (hex(got), w)
    assert not t.engines[0].events and t.engines[0].rx == []


def test_shortest_gap_runs_clean_at_2pct():
    """Rule cross-check: the shortest gap the compiler takes at 2% is 141 µs at 4 cycles a µs
    (T5-watch: the receivers' arithmetic after the gap XFER's last sample must end before the
    rise can come), and it runs clean at the full 2% drift either way, at every sub-cycle phase,
    in every role assignment."""
    g = shortest(lambda n: build(gap=n), 130, 300, "gap")
    assert g == 141
    data = [word(100), word(200), word(173)]
    for perm in sweep(PERMS, 2):
        ctl = perm.index(Role.P0)
        for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), sweep(range(4), 3)):
            t = run_roles(build(gap=g), perm, {"ctl": data}, clocks={i: fast if i == ctl else slow for i in range(3)},
                          phases={i: phase for i in range(3) if i != ctl}, max_ticks=1_000_000)
            ratio = slow[0] / fast[0]       # receiver cycles per controller cycle
            for i, r in enumerate(perm):
                et = t.engines[i]
                assert not et.events, (perm, et.events)
                if r != Role.P0:
                    assert len(et.rx) == 3 and all(abs(x - w * ratio) <= 1 for x, w in zip(et.rx, frames(data))), et.rx


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_servo_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0, at the shortest gap."""
    data = MIXED[:5]
    t = run_roles(build(gap=141), perm, {"ctl": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, pushed(frames(data)))


def test_deadband():
    """With deadband 4 a width within 4 µs of the last one pushed isn't pushed again: 150, 153 (no),
    155 (yes, 5 from 150), 151 (no, 4), 150 (yes, 5 from 155)."""
    data = [word(150), word(153), word(155), word(151), word(150)]
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(deadband=4), perm, {"ctl": data})
    assert_clean(t, perm, [150, 155, 150])
    assert pushed(frames(data), 4) == [150, 155, 150]


def test_host_running_dry_leaves_the_line_low_and_the_gap_is_flagged():
    """With no word waiting the controller waits in its POP with the line low, and the receivers
    wait for the next rise with no limit: the run goes quiescent. Words written later (the host
    paused for 20000 ticks) start the pulses again, and the first pulse after the pause comes
    with GAP: its rise was late."""
    img = compile_desc(build())
    perm = (Role.P0, Role.P1, Role.MON)
    s = System([EngineSpec(img, r) for r in perm])
    s.host_push(0, [word(150), word(120)])
    s.host_push(0, [word(180), word(190)], at_tick=20_000)
    t = s.run(200_000)
    assert t.quiescent
    for i in (1, 2):
        assert not t.engines[i].events
        assert t.engines[i].rx == [150, 120, GAP | 180, 190]
    e = t.wire_edges[PWM]
    assert len(e) % 2 == 1                  # the start-up edge, then each pulse's rise and fall: low at the end
    assert e[1:][2 * 2] > 20_000            # the third pulse's rise, after the host's write
    t = run_roles(build(), perm, {"ctl": []}, max_ticks=50_000)
    assert t.quiescent and t.wire_edges[PWM] == [1] and not any(et.rx or et.events for et in t.engines)


@pytest.mark.parametrize("unit,gap", [(4, 600), (40, 1000), (6, 300)])
def test_the_wire_to_the_cycle(unit, gap):
    """At 40 cycles a µs (the 40 MHz sign-off clock) and others: every pulse is its clamped width,
    and every gap `gap` µs, to the cycle, so a frame is the width plus the gap; a word with a
    repeat count makes that many more pulses; a monitor decodes them."""
    lo, hi = (1000, 2000) if unit == 40 else (100, 200)
    data = [word(1500 if unit == 40 else 150, 1), word(0), word(0xFFF), word(hi - 1), word(lo + 1, 15)]
    t = run_roles(get("servo").build(unit=unit, lo=lo, hi=hi, gap=gap), (Role.P0, Role.MON), {"ctl": data},
                  max_ticks=2_000_000)
    assert_clean(t, (Role.P0, Role.MON), pushed(frames(data, lo, hi)))
    e = t.wire_edges[PWM][1:]               # the start-up edge (an idle-0 line reads its pull-up at RUN, isa §2)
    widths = frames(data, lo, hi)
    assert [b - a for a, b in zip(e[::2], e[1::2])] == [w * unit for w in widths]
    assert [b - a for a, b in zip(e[1::2], e[2::2])] == [gap * unit] * (len(widths) - 1)


def test_the_default_build_is_50hz_at_40mhz():
    """The default build (40 cycles a µs, 1000-2000 µs, gap 18500 µs), as built: the gap XFER's
    slots and the rise's nominal make the gap 18500 µs to the cycle, in at most 16 slots of at
    most 65534 cycles; fixed() is 701 µs. So a centred 1500 µs pulse repeats every 20 ms, the
    extremes every 19.5 and 20.5 ms (the sigrok test measures them on the wire)."""
    d = get("servo").build()
    compile_desc(d)
    compile_desc(get("servo").build(tolerance_ppm=0))
    prof = {p.name: p for p in d.profiles}
    gx = [s for s in d.steps if s.kind == "xfer"]
    assert len(gx) == 1 and gx[0].args["n"] <= 16 and prof["GAP"].nom <= 65534
    assert gx[0].args["n"] * prof["GAP"].nom + prof["RISE"].nom == 18500 * 40
    assert prof["FIXED"].nom == 701 * 40


def test_bad_builds_are_refused():
    sb = get("servo").build
    for u in (2, 5):
        with pytest.raises(ValueError, match="unit"):
            sb(unit=u)
    for lo, hi in ((200, 100), (0, 100), (1000, 4050)):
        with pytest.raises(ValueError, match="lo"):
            sb(unit=4, lo=lo, hi=hi)
    with pytest.raises(ValueError, match="lo 500, hi 2500"):
        sb(lo=500, hi=2500)                 # 2 ms of window at 40 cycles a µs: past MEAS's 1638 µs
    with pytest.raises(ValueError, match="deadband"):
        sb(deadband=2048)
    with pytest.raises(ValueError, match="gap"):
        sb(gap=27000)                       # 17 slots
    with pytest.raises(ValueError, match="gap"):
        sb(unit=4, lo=100, hi=200, gap=1)
    with pytest.raises(CompileError):
        compile_desc(build(gap=140))


# ------------------------------------------------- pulse trains built here, apart from the library
TPC = 2                                     # ticks per cycle: an engine at (1, 2)
U = 4                                       # cycles per µs in these builds
REAL = dict(unit=U, lo=1000, hi=2000, gap=2000)     # a servo's widths, at a digital servo's rate
CLOCKS = [((1, TPC), 1.0), ((49, 50 * TPC), 0.98), ((51, 50 * TPC), 1.02)]   # nominal, 2% slow, 2% fast


def train(widths, gap_us=2000.0, lead_us=500.0, gaps=None):
    """(level, µs): the line low `lead_us`, then each pulse high its width and low `gap_us` (or
    gaps[i]) after it."""
    seg = [(0, lead_us)]
    for i, w in enumerate(widths):
        seg += [(1, w), (0, gap_us if gaps is None else gaps[i])]
    return seg


def to_glitches(seg):
    """Forced lows (an undriven line reads its pull-up, 1) at U cycles a µs and TPC ticks a cycle."""
    gl, t = [], 0
    for level, us in seg:
        n = round(us * U * TPC)
        if level == 0:
            gl.append(Glitch(PWM, t, n, 0))
        t += n
    return gl, t


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, **kw):
    gl, end = to_glitches(seg)
    img = compile_desc(get("servo").build(**{**REAL, **kw}))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


WIDTHS = [1500, 1000, 2000, 1234, 1777, 900, 2100]


@pytest.mark.parametrize("clock,ratio", sweep(CLOCKS, 1), ids=["nominal", "2pct-slow", "2pct-fast"])
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_measure_a_train_built_apart(role, clock, ratio):
    """Pulses of 1000-2000 µs, and 900 and 2100 µs (past the window: RANGE) a gap of 2000 µs
    apart: each width pushed as the receiver's clock measures it, to the µs, nothing logged."""
    et = receive(train(WIDTHS), role, clock)
    assert not et.events, et.events
    assert len(et.rx) == len(WIDTHS)
    for got, w in zip(et.rx, WIDTHS):
        flag = 0 if 959 <= w * ratio <= 2081 else RANGE
        assert got & ~0xFFF == flag and abs((got & 0xFFF) - w * ratio) <= 1, (hex(got), w)


def test_widths_round_to_the_nearest_us():
    """A width is measured to the cycle (a quarter µs here) and rounded half up: 1500.25 µs is 1500,
    1600.5 is 1601, 1700.75 is 1701, 1799.75 is 1800."""
    et = receive(train([1500.25, 1600.5, 1700.75, 1799.75]))
    assert not et.events
    assert et.rx == [1500, 1601, 1701, 1800]


def test_the_edges_of_the_width_window():
    """The window is [lo, hi] widened by 4% and 1 µs (two clocks each 2% off): 959 and 2081 µs are
    in, 958 and 2082 out; 500 and 2500 µs (the range many servos take) are measured, with RANGE."""
    ws = [959, 2081, 958, 2082, 500, 2500]
    et = receive(train(ws))
    assert not et.events
    assert et.rx == [959, 2081, RANGE | 958, RANGE | 2082, RANGE | 500, RANGE | 2500]


def test_the_edges_of_the_gap_window():
    """The next rise may come 4% of the gap (80 µs, two clocks each 2% off) and 3 cycles early or
    late: 1920 and 2080 µs pass, 1919 and 2081 µs come with GAP (on the pulse after that gap). A
    width repeated with a good gap isn't pushed again; one after a flagged one is (its flags
    changed)."""
    from emu.protocols.servo import gap_slack
    assert gap_slack(U, 2000) == 4 * 80 + 3
    ws = [1500] * 10
    gaps = [2000, 1920, 2000, 2080, 2000, 1919, 2000, 2081, 2000, 2000]
    et = receive(train(ws, gaps=gaps))
    assert not et.events
    assert et.rx == [1500, GAP | 1500, 1500, GAP | 1500, 1500]


def test_a_pulse_too_short_to_sample_aborts():
    """A 2 µs pulse is low at the HOLD's sample (halfway through fixed(), 4 µs here): LEVEL and
    ABORT, and the receivers push 0 with RANGE; a 6 µs one falls after the sample and before the
    measured part starts, so it is 0 with RANGE too, with nothing logged. The pulse after each is
    measured whole, without GAP (after an abort there is no gap to time)."""
    from emu.protocols.servo import fixed
    assert fixed(U, 1000, 2000) == 8
    for short, kinds in ((2, ["LEVEL", "ABORT"]), (6, [])):
        et = receive(train([1500, short, 1600, 1600]))
        assert [e.kind for e in et.events] == kinds, short
        assert et.rx == [1500, RANGE, 1600], short


def test_pulses_too_long_to_measure():
    """Widths are 12 bits: 4200 µs is pushed as 4095 with RANGE. A 20 ms pulse is past what MEAS
    holds (fixed() plus 65534 cycles, 16391 µs here): 4095 with RANGE too."""
    et = receive(train([1500, 4200, 1500, 20000, 1500]))
    assert not et.events
    assert et.rx == [1500, RANGE | 4095, 1500, RANGE | 4095, 1500]


def test_a_missing_frame_flags_the_next_pulse():
    """One frame dropped (the line low for a whole frame more): the pulse after the gap comes with
    GAP, and the next one is pushed again without it."""
    et = receive(train([1500, 1500, 1500, 1500], gaps=[2000, 2000 + 1500 + 2000, 2000, 2000]))
    assert not et.events
    assert et.rx == [1500, GAP | 1500, 1500]


def test_a_high_glitch_at_a_gap_sample_flags_the_pulse_before():
    """The gap XFER samples the line once a slot (here one slot, sampled halfway): a 40 µs high
    there flags GAP on the pulse before that gap."""
    from emu.protocols.servo import gap_slots
    n, slot, rnom = gap_slots(U, 2000)
    assert n == 1
    at = slot / 2 / U                       # µs after the fall
    seg = train([1500, 1600, 1700])
    i = 4                                   # the gap after the second pulse
    seg[i:i + 1] = [(0, at - 20), (1, 40), (0, 2000 - at - 20)]
    et = receive(seg)
    assert not et.events
    assert et.rx == [1500, GAP | 1600, 1700]


def test_a_high_glitch_in_the_first_gap_and_after_an_abort():
    """The gap samples count on every pulse: a 40 µs high at the sample after the first pulse
    (whose rise isn't timed) flags GAP on it, and likewise after the pulse that follows an abort."""
    from emu.protocols.servo import gap_slots
    at = gap_slots(U, 2000)[1] / 2 / U
    glitch = [(0, at - 20), (1, 40), (0, 2000 - at - 20)]
    seg = train([1500, 1600, 1700])
    seg[2:3] = glitch
    et = receive(seg)
    assert not et.events
    assert et.rx == [GAP | 1500, 1600, 1700]
    seg = train([1500, 2, 1600, 1700])
    seg[6:7] = glitch
    et = receive(seg)
    assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
    assert et.rx == [1500, RANGE, GAP | 1600, 1700]


@pytest.mark.parametrize("cut_us", sweep([100, 700, 1400, 1600, 2500, 3400], 2))
def test_a_receiver_started_mid_frame(cut_us):
    """A receiver started inside the first pulse or its gap misses that pulse (it waits for a rise),
    then measures the rest whole, with no GAP on its first."""
    seg = train([1500, 1200, 1800], lead_us=0)
    out, t = [], 0.0
    for lv, us in seg:
        if t + us > cut_us:
            out.append((lv, t + us - max(t, cut_us)))
        t += us
    et = receive(out)
    assert not et.events
    assert et.rx == [1200, 1800]


def test_a_lost_fall_merges_two_pulses():
    """A fall lost (the line high from one pulse's rise to the next one's fall): one pulse of
    1500 + 2000 + 1500 µs, pushed as 4095 with RANGE (past 12 bits); then back in step."""
    seg = [(0, 500), (1, 1500 + 2000 + 1500), (0, 2000), (1, 1300), (0, 2000), (1, 1300), (0, 2000)]
    et = receive(seg)
    assert not et.events
    assert et.rx == [RANGE | 4095, 1300]


@pytest.mark.xfail(strict=True, reason="documented limit: the rise has no timeout (a POP may wait before it, "
                                       "isa §6 T5-stall), so a dead line is reported only when pulses come back")
def test_limit_a_dead_line_is_reported():
    et = receive(train([1500]) + [(0, 40000)])
    assert et.rx == [1500, GAP | 1500]


@pytest.mark.xfail(strict=True, reason="documented limit: the gap is sampled once a slot")
def test_limit_a_glitch_between_gap_samples_is_seen():
    seg = train([1500, 1600, 1700])
    seg[4:5] = [(0, 100), (1, 20), (0, 1880)]       # the second gap: the first pulse's rise isn't timed
    assert receive(seg).rx == [1500, GAP | 1600, 1700]


@pytest.mark.xfail(strict=True, reason="documented limit: a runt falling in the cycles between the HOLD's "
                                       "sample and the fall's COND isn't latched (isa §4.1)")
def test_limit_a_runt_after_the_hold_sample():
    """A runt of 17-19 cycles (fixed() is 32 here): the fall's COND takes the next pulse's fall, so
    1600 µs is swallowed into one span pushed with RANGE (the next test), and nothing flags it."""
    for cyc in (17, 18, 19):
        et = receive(train([1500, cyc / U, 1600, 1700]))
        assert et.rx in ([1500, RANGE, 1600, 1700], [1500, RANGE | GAP, 1600, 1700]), (cyc, et.rx)


def test_a_runt_after_the_hold_sample_comes_with_range():
    """The limit above, pinned: the merged span (runt, gap, 1600 µs) is pushed with RANGE, and the
    1600 µs frame is lost; runts just shorter or longer are 0 with RANGE."""
    for cyc in (17, 18, 19):
        et = receive(train([1500, cyc / U, 1600, 1700]))
        assert not et.events and et.rx[0] == 1500 and et.rx[1] & RANGE and et.rx[1] & 0xFFF > 3600, (cyc, et.rx)
        assert et.rx[2:] == [1700], (cyc, et.rx)
    for cyc in (16, 20):
        assert receive(train([1500, cyc / U, 1600, 1700])).rx == [1500, RANGE, 1600, 1700], cyc


@pytest.mark.xfail(strict=True, reason="documented limit: MEAS spans 1638 µs at 40 cycles a µs, so one "
                                       "build can't take 500-2500 µs")
def test_limit_500_to_2500_us_at_40mhz():
    get("servo").build(lo=500, hi=2500)
