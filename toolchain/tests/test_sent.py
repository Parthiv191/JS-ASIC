"""The SAE J2716 SENT library protocol (emu/protocols/sent.py): a sensor's fast-channel messages
on one line, in every role assignment, with drift and with the sensor's tick up to 25% off, the
wire to the cycle, and the receivers against waveforms built here from J2716's pulse rules, not by
the library: nominal, at the limits of the nibble windows and past them, a bad CRC, a lost edge,
syncs too short and too long, and receivers started mid-message.

Words: the sensor's host pushes status, signal 1, signal 2 a message; the ECU and a monitor push
the same three, ERR (0x1000) on a word one of whose pulses was out of 11.5-27.5 ticks, CRC
(0x2000) on the third when the CRC nibble is wrong. Expected words come from the test's inputs
and the test's own CRC (below), written from J2716's description, not from the library's."""
import random

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

from descs import BASE, diags, perm_id, PERMS, SLOW
from simutil import sweep

LINE = 0
T = 44                                       # the shortest tick without a pause
ERR, CRC = 0x1000, 0x2000


def build(**kw):
    return get("sent").build(**{"tick": T, **kw})


def crc4(data, augment=True):
    """J2716's CRC-4 written here from its description: polynomial x^4 + x^3 + x^2 + 1, seed
    0101, the data nibbles' bits shifted through MSB first; the recommended form (APR2010) shifts
    one 0 nibble more, the legacy form doesn't."""
    reg = 0b0101
    for n in list(data) + ([0] if augment else []):
        for i in (3, 2, 1, 0):
            reg = reg << 1 | (n >> i & 1)
            if reg & 0x10:
                reg ^= 0b11101
    return reg


def test_crc4_against_a_worked_example():
    """TI's AM263Px SDK SENT decoder example receives data nibbles 7 4 8 7 4 8 with CRC 3: the
    recommended form gives 3, the legacy form 5. The library's table form agrees with the test's
    bit-serial one everywhere sampled."""
    from emu.protocols.sent import crc4 as lib_crc4
    assert crc4([7, 4, 8, 7, 4, 8]) == lib_crc4([7, 4, 8, 7, 4, 8]) == 3
    assert crc4([7, 4, 8, 7, 4, 8], augment=False) == 5
    rng = random.Random(4)
    for _ in range(2000):
        data = [rng.randrange(16) for _ in range(6)]
        assert crc4(data) == lib_crc4(data)


def nibbles(status, sig1, sig2):
    data = [sig1 >> 8 & 15, sig1 >> 4 & 15, sig1 & 15, sig2 >> 8 & 15, sig2 >> 4 & 15, sig2 & 15]
    return [status] + data + [crc4(data)]


# (status, signal 1, signal 2): all 0s, all 1s, alternating, the worked example's data, mixed
MSGS = [(0, 0x000, 0x000), (15, 0xFFF, 0xFFF), (5, 0xA5A, 0x5A5), (8, 0x748, 0x748), (3, 0x123, 0xFED)]
WORDS = [w for m in MSGS for w in m]


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_sent_all_role_permutations(perm):
    t = run_roles(build(), perm, {"sensor": WORDS})
    assert t.quiescent
    assert_clean(t, perm, WORDS)


@pytest.mark.parametrize("frame", [284, 920])
def test_with_a_pause_pulse(frame):
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(frame=frame), perm, {"sensor": WORDS[:9]}, max_ticks=1_000_000)
    assert t.quiescent
    assert_clean(t, perm, WORDS[:9])


@pytest.mark.parametrize("low", [4, 6])
def test_other_low_times(low):
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(low=low, tick=44), perm, {"sensor": WORDS[:9]})
    assert_clean(t, perm, WORDS[:9])


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("fast", [True, False], ids=["sensor-fast", "sensor-slow"])
def test_sent_drift_2pct(fast, phase):
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(build(), perm, {"sensor": WORDS[:9]}, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, perm, WORDS[:9])


def sensor_clock(f):
    """The sensor's clock for a tick `f` times the receivers' (at BASE): f < 1 is a fast sensor."""
    return (round(2500 / f), 10000)


# the extremes on every push, the rest sampled
@pytest.mark.parametrize("f,phase", [(0.75, 0), (1.25, 1)] + sweep([(0.75, 3), (0.8, 1), (1.2, 2), (1.25, 0)], 2))
@pytest.mark.parametrize("low,frame", [(5, None), (4, None), (5, 284)])
def test_the_sensors_tick_25pct_off(f, phase, low, frame):
    """J2716 receivers scale every nibble by the sync: a sensor whose tick is 25% short or long
    against the receivers' nominal one decodes clean, at the shortest tick build() takes."""
    tick = {(5, None): 44, (4, None): 44, (5, 284): 36}[(low, frame)]
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(tick=tick, low=low, frame=frame), perm, {"sensor": WORDS[3:9]},
                  clocks={0: sensor_clock(f), 1: BASE, 2: BASE}, phases={1: phase, 2: phase})
    assert_clean(t, perm, WORDS[3:9])


def test_shortest_tick_runs_clean_at_2pct():
    """Rule cross-check: the shortest tick build() and the compiler take at low 5 (44 cycles)
    runs clean in every role assignment with the full 2% drift at sub-cycle phases, either way."""
    def ok(n):
        try:
            return not diags(build(tick=n))
        except ValueError:
            return False
    assert [n for n in range(20, 50, 2) if ok(n)][0] == T
    for perm in PERMS:
        for (f, s), phase in zip(((BASE, SLOW), (SLOW, BASE)) * 2, sweep(range(4), 1)):
            clocks = {i: (f if r == Role.P0 else s) for i, r in enumerate(perm)}
            phases = {i: phase for i, r in enumerate(perm) if r != Role.P0}
            t = run_roles(build(), perm, {"sensor": WORDS[3:6]}, clocks=clocks, phases=phases)
            assert_clean(t, perm, WORDS[3:6])


def test_tolerance_limit():
    """The compiler takes tolerance_ppm up to 35000 (37500 at tick 1000): T1-sample on the sync's
    last HOLD sample, 31.25 ticks from its anchor. The receivers take a sensor 25% off anyway (the
    HOLDs check a level the whole sync holds), which the rule can't show."""
    assert not diags(build(tolerance_ppm=35000))
    assert [r for r, _ in diags(build(tolerance_ppm=37500))][:1] == ["T1-sample"]
    assert not diags(build(tick=1000, tolerance_ppm=37500))
    assert [r for r, _ in diags(build(tick=1000, tolerance_ppm=40000))][:1] == ["T1-sample"]


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_sent_on_chip_engine_1_one_clk_behind(perm):
    t = run_roles(build(), perm, {"sensor": WORDS[:9]}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, WORDS[:9])


def widths(e):
    return [b - a for a, b in zip(e, e[1:])]


@pytest.mark.parametrize("tick,low,frame", [(120, 5, None), (44, 5, None), (120, 5, 300), (44, 4, 920)])
def test_the_wire_to_the_cycle(tick, low, frame):
    """At 3 µs (120 cycles) and at short ticks: each pulse low `low` ticks, the sync 56 ticks
    fall to fall, each nibble 12 + its value, and with a pause every message `frame` ticks."""
    perm = (Role.P0, Role.P1, Role.MON)
    msgs = MSGS[:2] if tick == 120 or frame == 920 else MSGS
    words = [w for m in msgs for w in m]
    t = run_roles(build(tick=tick, low=low, frame=frame), perm, {"sensor": words}, max_ticks=2_000_000)
    assert_clean(t, perm, words)
    e = t.wire_edges[LINE]
    per = 2 * (9 + (frame is not None))
    assert len(e) == per * len(msgs) + 1                # and the next sync's fall, held low
    for m, msg in enumerate(msgs):
        w = widths(e[m * per:(m + 1) * per + 1])
        assert w[0::2] == [low * tick] * (per // 2), m
        periods = [a + b for a, b in zip(w[0::2], w[1::2])]
        want = [56] + [12 + n for n in nibbles(*msg)]
        if frame is not None:
            want.append(frame - sum(want))
            assert e[(m + 1) * per] - e[m * per] == frame * tick
        assert periods == [x * tick for x in want], m


def test_host_running_dry_holds_the_syncs_low():
    """With no words, the sensor waits after the next sync's falling edge, the line low: the
    message before is whole (its CRC nibble ended at that edge), and the receivers, which take
    the sync's low from the status nibble's, decode the next message clean however long it was."""
    perm = (Role.P0, Role.P1, Role.MON)
    s = System([EngineSpec(compile_desc(build()), r) for r in perm])
    s.host_push(0, WORDS[:3])
    s.host_push(0, WORDS[3:6], at_tick=40_000)
    t = s.run(200_000)
    assert t.quiescent
    assert_clean(t, perm, WORDS[:6])
    e = t.wire_edges[LINE]
    fall, rise = e[18], e[19]                       # the second sync
    assert fall < 15_000 and rise > 40_000
    assert all(dr[LINE] == 0 for dr in t.engines[0].drives[fall + 2:rise - 2])


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 2                                         # ticks per cycle: a receiver at (1, 2)
WT = 44                                         # the receivers' tick, in cycles


def msg_runs(status, sig1, sig2, crc=None, low=5, sync=56, sync_low=None, period=None, pause=None):
    """(level, ticks) runs for one message on the line (1 high): each pulse low `low` ticks, then
    high to its period. `crc` replaces the right CRC; `period` maps a pulse's index (0 the sync,
    1 status, 2-7 data, 8 the CRC) to its own period."""
    nib = nibbles(status, sig1, sig2)
    if crc is not None:
        nib[-1] = crc
    periods = [sync] + [12 + n for n in nib] + ([pause] if pause else [])
    for k, v in (period or {}).items():
        periods[k] = v
    runs = []
    for k, p in enumerate(periods):
        lo = sync_low if k == 0 and sync_low else low
        runs += [(0, lo), (1, p - lo)]
    return runs


def wave(msgs, scale=1.0, gap=100, drop=()):
    """Forced lows for `msgs` (lists of runs) back to back after `gap` ticks of idle, each tick
    `scale` receiver ticks, ending in a sync's fall held low (as a sensor whose host ran dry);
    a falling edge whose index is in `drop` is left out (the low it starts is high)."""
    u = WT * TPC * scale
    seg, t, k = [], gap * WT * TPC, 0
    for runs in msgs:
        for level, n in runs:
            ticks = round(n * u)
            if level == 0:
                if k not in drop:
                    seg.append(Glitch(LINE, round(t), ticks, 0))
                k += 1
            t += ticks
    end = round(t) + 2 * WT * TPC * 60
    seg.append(Glitch(LINE, round(t), end, 0))
    return seg, end


def receive(msgs, role=Role.MON, clock=(1, TPC), phase=0, cut=0, params=None, **wkw):
    """One receiver on the waveform, started `cut` ticks into it, built with `params`."""
    gl, end = wave(msgs, **wkw)
    gl = [Glitch(LINE, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in gl if g.start + g.length > cut]
    img = compile_desc(get("sent").build(tick=WT, **(params or {})))
    t = System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - cut + 1000)
    return t.engines[0], t


def heard(msgs, flags=None):
    """The words for `msgs`, (status, sig1, sig2) each, with `flags` {(message, word): bits}."""
    out = [w for m in msgs for w in m]
    for (m, k), f in (flags or {}).items():
        out[3 * m + k] |= f
    return out


def clean(**kw):
    return [msg_runs(*m, **kw) for m in MSGS]


CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), 1), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("clock,phase", CLOCKS, ids=["nominal", "2pct-slow", "2pct-fast"])
@pytest.mark.parametrize("role", [Role.MON, Role.P1])
def test_messages_built_apart(clock, phase, role):
    et, _ = receive(clean(), role=role, clock=clock, phase=phase)
    assert not et.events
    assert et.rx == WORDS


@pytest.mark.parametrize("scale", [0.75, 0.8, 1.2, 1.25])
def test_a_sensor_tick_25pct_off_built_apart(scale):
    et, _ = receive(clean(), scale=scale)
    assert not et.events
    assert et.rx == WORDS


EDGES = {
    "low 4 ticks": dict(low=4),
    "low 8 ticks": dict(low=8),
    "sync low 4": dict(sync_low=4),
}


@pytest.mark.parametrize("shape", EDGES, ids=list(EDGES))
def test_inside_the_windows(shape):
    """Other lows (the receivers measure fall to fall;
    the sync's low may differ from the nibbles' by a little): every word as sent."""
    msgs = [msg_runs(*m, **EDGES[shape]) for m in MSGS[4:]] + [msg_runs(*m) for m in MSGS[:2]]
    et, _ = receive(msgs)
    assert not et.events
    assert et.rx == heard(MSGS[4:] + MSGS[:2])


def words_read(nib):
    """(status, signal 1, signal 2) from 8 nibbles as read, CRC when the CRC nibble isn't theirs."""
    w = [nib[0], nib[1] << 8 | nib[2] << 4 | nib[3], nib[4] << 8 | nib[5] << 4 | nib[6]]
    if crc4(nib[1:7]) != nib[7]:
        w[2] |= CRC
    return w


@pytest.mark.parametrize("pulse,period,word", [
    (1, 11.3, 0), (1, 27.7, 0), (2, 11.3, 1), (4, 28, 1), (5, 30, 2), (7, 11, 2), (8, 28, 2)])
def test_a_pulse_out_of_window_flags_its_word(pulse, period, word):
    """A pulse outside 11.5-27.5 ticks reads 15, with ERR on its word (the CRC nibble's: the
    third); CRC when the CRC no longer matches what was read; the next message is clean."""
    nib = nibbles(*MSGS[2])
    nib[pulse - 1] = 15
    want = words_read(nib)
    want[word] |= ERR
    msgs = [msg_runs(*MSGS[2], period={pulse: period}), msg_runs(*MSGS[3])]
    et, _ = receive(msgs)
    assert not et.events
    assert et.rx == want + heard(MSGS[3:4])


def test_an_err_nibble_leaves_the_crc_alone():
    """All 15s with d1 28 ticks long: d1 reads 15 with ERR, so the CRC still matches. (The
    receivers keep ERR beside the running CRC; its rotation must not take ERR in.)"""
    et, _ = receive([msg_runs(*MSGS[1], period={2: 28}), msg_runs(*MSGS[3])])
    assert not et.events
    assert et.rx == [0xF, 0xFFF | ERR, 0xFFF] + heard(MSGS[3:4])


# every value 0-15 in the status and data nibbles
ALL = [(0, 0x012, 0x345), (15, 0x678, 0x9AB), (7, 0xCDE, 0xF00)]


@pytest.mark.parametrize("scale", [0.75, 0.9, 1.1])
@pytest.mark.parametrize("jitter", [0.35, -0.35])
def test_jitter_within_035_tick(scale, jitter):
    """Every nibble's period 0.35 tick long or short, at paces in ±25%: each still reads its
    value (the receivers' scaled arithmetic keeps about 0.38 of J2716's half tick)."""
    msgs = [msg_runs(*m, period={k: 12 + n + jitter for k, n in enumerate(nibbles(*m), 1)}) for m in ALL]
    et, _ = receive(msgs, scale=scale)
    assert not et.events
    assert et.rx == heard(ALL)


@pytest.mark.parametrize("scale", [0.75, 0.85, 1.0, 1.25])
def test_a_sensor_with_a_4_tick_low(scale):
    """J2716 asks a low of 4 ticks or more: receivers built for a 5-tick sensor take a 4-tick one
    at any pace in ±25% (their work is sized for it)."""
    et, _ = receive(clean(low=4), scale=scale)
    assert not et.events
    assert et.rx == WORDS


def test_a_bad_crc_comes_with_crc():
    good = nibbles(*MSGS[2])[-1]
    et, _ = receive([msg_runs(*MSGS[2], crc=good ^ 1), msg_runs(*MSGS[3])])
    assert not et.events
    assert et.rx == heard(MSGS[2:4], {(0, 2): CRC})


def test_a_lost_falling_edge():
    """Message 0's d3 falling edge lost: d2 and d3 read as one pulse (ERR on signal 1); the
    receiver is a pulse late, so its CRC slot gets the next sync (ERR on signal 2), and it looks
    for the sync in message 1's status: it aborts, and finds message 2's sync. Message 1 is lost."""
    msgs = [msg_runs(*m) for m in MSGS[2:]]
    et, _ = receive(msgs, drop={4})                 # falls: 0 sync, 1 status, 2 d1, 3 d2, 4 d3
    assert et.rx[0] == MSGS[2][0]
    assert et.rx[1] & ERR and et.rx[2] & ERR
    assert et.rx[3:] == heard(MSGS[4:])
    assert {e.kind for e in et.events} == {"LEVEL", "ABORT"}


@pytest.mark.parametrize("sync,kind", [(30, "LEVEL"), (34, "LEVEL"), (72, "TIMEOUT"), (90, "TIMEOUT")])
def test_a_sync_out_of_window_drops_the_message(sync, kind):
    """A sync too short (its high doesn't outlast the HOLD samples: LEVEL) or too long (its end
    not by 66 ticks after its rise: TIMEOUT) aborts: that message isn't pushed, and the
    receiver takes the next (the message before is whole: its CRC ended at the bad sync's fall)."""
    msgs = [msg_runs(*MSGS[0]), msg_runs(*MSGS[1], sync=sync), msg_runs(*MSGS[2])]
    et, _ = receive(msgs)
    assert et.events[0].kind == kind
    assert et.rx == heard([MSGS[0], MSGS[2]])


def test_syncs_at_the_windows_edges_are_taken():
    """A sync of 42 ticks (56 at a tick 25% short) and 69 (its high, 64 ticks, just inside the limit) is taken, with nibbles at
    nominal: the receivers take the tick from the sync, so these nibbles read scaled, and wrong."""
    for sync in (42, 69):
        et, _ = receive([msg_runs(*MSGS[3], sync=sync)])
        assert not et.events, sync
        assert len(et.rx) == 3 and et.rx != heard(MSGS[3:4]), sync


SHAPES = {"nominal": {}, "fast": dict(scale=0.8), "slow": dict(scale=1.2)}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("cut", sweep([8, 30, 57, 70, 90, 110, 130, 150], 2))
def test_a_receiver_started_mid_message_never_pushes_a_fake_word(cut, shape):
    """Started anywhere in message 0 after its sync's low (in the sync's high, its nibbles, its
    CRC), a monitor aborts on every pulse until a real sync, and pushes the later messages only."""
    kw = SHAPES[shape]
    s = kw.get("scale", 1.0)
    cut_ticks = round((100 + cut * s) * WT * TPC)
    et, _ = receive(clean(), cut=cut_ticks, **kw)
    assert et.rx == heard(MSGS[1:])


def test_started_in_the_syncs_low_takes_that_message():
    """In the sync's low the receiver takes the line's fall from its preloaded idle as the edge,
    and decodes message 0: it uses only the sync's high and the status's low."""
    et, _ = receive(clean(), cut=round(102 * WT * TPC))
    assert not et.events and et.rx == WORDS


def test_bad_parameters_are_refused():
    s = get("sent")
    for kw in (dict(tick=35), dict(tick=18), dict(tick=1002), dict(tick=34), dict(low=3), dict(low=7),
               dict(frame=283), dict(frame=921), dict(tick=42, low=4), dict(tick=42), dict(tick=34, frame=284)):
        with pytest.raises(ValueError):
            s.build(**kw)
    s.build(tick=1000, frame=920)
    s.build(tick=36, low=6, frame=284)


# ------------------------------------------------- limits
@pytest.mark.xfail(strict=True, reason="the 1/64 rule (successive syncs within 1.5625%) isn't checked")
def test_limit_successive_syncs_differing_by_4pct_are_flagged():
    """J2716 receivers flag a sync more than 1/64 off the one before. Here a message whose whole
    timing is 4% slow after one at nominal decodes clean."""
    et, _ = receive([msg_runs(*MSGS[0]), [(lv, n * 1.04) for lv, n in msg_runs(*MSGS[1])]])
    assert et.rx[3:] != heard(MSGS[1:2])


@pytest.mark.xfail(strict=True, reason="the sync's low isn't measured: the status nibble's stands in")
def test_limit_a_sync_whose_low_differs():
    """A sensor whose sync is low 14 ticks (and high 42) and its nibbles 5: J2716 counts the
    sync fall to fall, 56 ticks; the receivers take 47, and misread."""
    et, _ = receive([msg_runs(*m, sync_low=14) for m in MSGS[:2]])
    assert et.rx == heard(MSGS[:2])


@pytest.mark.xfail(strict=True, reason="a receiver out of step takes a sync-length pause for a sync")
def test_limit_a_sync_length_pause():
    """With a pause about as long as the sync (here 60 ticks), a receiver started mid-message can
    lock onto the pauses, a pulse late, and flag every message."""
    msgs = [msg_runs(*m, pause=60) for m in MSGS]
    et, _ = receive(msgs, cut=round((100 + 150) * WT * TPC), params=dict(frame=284))
    assert et.rx == heard(MSGS[1:])


@pytest.mark.xfail(strict=True, reason="the sensor's tick may be about 29% long at most (the sync's end by 66 ticks from its rise)")
def test_limit_a_sensor_tick_35pct_long():
    et, _ = receive(clean(), scale=1.35)
    assert et.rx == WORDS
