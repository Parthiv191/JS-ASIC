"""The SAE J1850 VPW library protocol (emu/protocols/j1850.py): a tester's frames and an ECU's
in-frame responses on one open-drain line (the bus seen through an inverting transceiver: the
chip's 0 is the bus's active), in every role assignment, with drift, the wire to the cycle, and
the receivers against waveforms built here from J1850's timings, not by the library: nominal, at
the edges of J1850's receive windows and past them, a bad CRC, an ECU's IFR seen from the
tester's side, and receivers started mid-frame.

Words: the tester's host pushes each frame's bytes and their CRC; every role pushes each byte as
measured, ERR (0x100) for a symbol out of window, CRC (0x200) on a CRC byte that doesn't check,
then the IFR's byte. The expected words below are written out by hand from the J1850 rules (the
CRC values from the CRC-8/SAE-J1850 catalogue entry, check value 0x4B, and the test's own CRC
below), not computed with the library's code."""
import itertools

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

from descs import BASE, diags, perm_id, PERMS, SLOW
from simutil import sweep

VPW = 0
U = 4                                        # a short unit (1 µs) keeps the runs fast
ERR, CRC = 0x100, 0x200
ECU = 0x10                                   # the ECU's address (an engine controller), the default


def build(**kw):
    return get("j1850").build(**{"unit": U, **kw})


def crc8(data):
    """CRC-8/SAE-J1850, written here from its catalogue entry: poly 0x1D, init 0xFF, MSB first,
    xorout 0xFF."""
    reg = 0xFF
    for b in data:
        for i in range(7, -1, -1):
            top = (reg >> 7 & 1) ^ (b >> i & 1)
            reg = (reg << 1 & 0xFF) ^ (0x1D if top else 0)
    return reg ^ 0xFF


def test_crc8_against_the_catalogue():
    """The test's CRC and the library's both give the catalogue's check value, and the OBD-II
    request for mode 1 PID 0 (68 6A F1 01 00) gets the CRC 0x17 a scan tool sends."""
    from emu.protocols.j1850 import crc8 as lib_crc8
    assert crc8(b"123456789") == lib_crc8(b"123456789") == 0x4B
    assert crc8([0x68, 0x6A, 0xF1, 0x01, 0x00]) == 0x17


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == want, f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


# (tester's words, heard) with 3 bytes a frame: header and data, then the CRC
FRAMES = [
    ([0x68, 0x6A, 0xF1, 0x92], [0x68, 0x6A, 0xF1, 0x92, ECU]),            # an OBD-II functional header
    ([0x00, 0x00, 0x00, 0xF1], [0x00, 0x00, 0x00, 0xF1, ECU]),            # all 0s
    ([0xFF, 0xFF, 0xFF, 0x7A], [0xFF, 0xFF, 0xFF, 0x7A, ECU]),            # all 1s
    ([0xAA, 0x55, 0x0F, 0x12], [0xAA, 0x55, 0x0F, 0x12 | CRC, ECU]),      # a wrong CRC (0x8A is right)
    ([0x6C, 0x10, 0xF1, 0x7D], [0x6C, 0x10, 0xF1, 0x7D, ECU]),
]
SENT = [w for s, _ in FRAMES for w in s]
HEARD = [w for _, h in FRAMES for w in h]
NO_IFR = [w for _, h in FRAMES for w in h[:-1]]


def test_the_frames_crcs():
    """The table's CRCs, from the test's own CRC: right on every frame but the 4th."""
    for k, (sent, _) in enumerate(FRAMES):
        assert (crc8(sent[:3]) == sent[3]) == (k != 3), k
    assert crc8([0xAA, 0x55, 0x0F]) == 0x8A


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_j1850_all_role_permutations(perm):
    """Frames of all 0s, all 1s, mixed bytes and a wrong CRC, each answered by the ECU's IFR:
    every role pushes each byte as measured, CRC on the bad frame's CRC byte."""
    t = run_roles(build(), perm, {"tester": SENT})
    assert t.quiescent
    assert_clean(t, perm, HEARD)


@pytest.mark.parametrize("nbytes", [1, 11])
def test_shortest_and_longest_frames(nbytes):
    """A frame of one byte and the longest, 11 bytes and the CRC (J1850's 12)."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = [(0x35 * k + 7) & 0xFF for k in range(nbytes)]
    sent = data + [crc8(data)]
    t = run_roles(build(nbytes=nbytes), perm, {"tester": sent * 2}, max_ticks=2_000_000)
    assert_clean(t, perm, (sent + [ECU]) * 2)


def test_no_ifr_and_another_address():
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(ifr=False), perm, {"tester": SENT})
    assert_clean(t, perm, NO_IFR)
    t = run_roles(build(addr=0x28), perm, {"tester": SENT[:8]})
    assert_clean(t, perm, [0x68, 0x6A, 0xF1, 0x92, 0x28, 0x00, 0x00, 0x00, 0xF1, 0x28])


def test_without_the_crc_unit_the_crc_byte_is_pushed_unchecked():
    """crc=False (a chip without the Plus CRC unit): no CRC op, and the bad CRC isn't flagged."""
    perm = (Role.P0, Role.P1, Role.MON)
    d = build(crc=False)
    assert not any(s.kind.startswith("crc") for s in d.steps)
    t = run_roles(d, perm, {"tester": SENT})
    assert_clean(t, perm, [w & 0xFF for w in HEARD])


def drift_clocks(perm, who, x):
    """Engine clocks: the role `who` off by `x`, the others at BASE."""
    return {i: ((round(2500 * (1 + x)), 10000) if r == who else BASE) for i, r in enumerate(perm)}


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("fast", [True, False], ids=["tester-fast", "tester-slow"])
def test_j1850_drift_2pct(fast, phase):
    """The tester 2% faster or slower than the ECU and the monitor, at sub-cycle phases: every
    symbol, measured on the receiver's clock, stays in its window, and the ECU's IFR, timed from
    the tester's last edge on its own clock, too."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(build(), perm, {"tester": SENT[:12]}, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, perm, HEARD[:15])


@pytest.mark.parametrize("who,x", [(Role.P0, -0.04), (Role.P1, -0.04), (Role.P0, 0.04), (Role.P1, 0.04)],
                         ids=["tester-slow4", "ecu-slow4", "tester-fast4", "ecu-fast4"])
def test_j1850_drift_4pct_at_40000_ppm(who, x):
    """At tolerance_ppm 40000, the most the compiler takes at unit 4, one party 4% off still
    decodes."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(tolerance_ppm=40000), perm, {"tester": SENT[:12]}, clocks=drift_clocks(perm, who, x))
    assert_clean(t, perm, HEARD[:15])


def test_tolerance_limit():
    """Rule cross-check: 40000 ppm compiles at unit 4 and 45000 doesn't, as the SOF's second
    sample, 8 µs into a 16 µs HOLD 152 µs after its start, can't hold the drift; at unit 40 the
    cycles of ISSUE and QUANT weigh less, and 45000 compiles."""
    assert not diags(build(tolerance_ppm=40000))
    assert [r for r, _ in diags(build(tolerance_ppm=45000))][:1] == ["T1-sample"]
    assert not diags(build(unit=40, tolerance_ppm=45000))
    assert [r for r, _ in diags(build(unit=40, tolerance_ppm=50000))][:1] == ["T1-sample"]


def test_shortest_unit_runs_clean_at_2pct():
    """At unit 4, the shortest build() takes, every role assignment runs clean with the full 2%
    drift at every sub-cycle phase, either way."""
    sent, heard = SENT[:8], HEARD[:10]
    for perm in PERMS:
        for (f, s), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), sweep(range(4), 4)):
            clocks = {i: (f if r == Role.P0 else s) for i, r in enumerate(perm)}
            phases = {i: phase for i, r in enumerate(perm) if r != Role.P0}
            t = run_roles(build(), perm, {"tester": sent}, clocks=clocks, phases=phases)
            assert_clean(t, perm, heard)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_j1850_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. Without the ECU
    there is no IFR, so those pairs run ifr=False."""
    ifr = Role.P1 in perm
    t = run_roles(build(ifr=ifr), perm, {"tester": SENT[:12]}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, HEARD[:15] if ifr else NO_IFR[:12])


def test_host_running_dry_before_a_frame_waits_with_the_bus_passive():
    """With no word waiting before a frame, the tester waits in its POP with the line released,
    and starts the frame IFS or more after the last edge when its host's words come."""
    perm = (Role.P0, Role.P1, Role.MON)
    d = build()
    s = System([EngineSpec(compile_desc(d), r) for r in perm])
    s.host_push(0, SENT[:4])
    s.host_push(0, SENT[4:8], at_tick=60_000)
    t = s.run(400_000)
    assert t.quiescent
    assert_clean(t, perm, HEARD[:10])
    e = t.wire_edges[VPW]
    sof2 = e[2 + 32 + 2 + 8]                        # after the first frame and its IFR
    assert sof2 >= 60_000 and sof2 - e[2 + 32 + 2 + 8 - 1] > 300 * U
    assert all(dr[VPW] is None for dr in t.engines[0].drives[e[-1] + 10:sof2 - 10])


def test_host_running_dry_mid_frame_is_flagged():
    """A POP that waits mid-frame stretches that byte's first symbol (0xF1's, a passive long):
    the ECU and the monitor measure it too long and flag that byte ERR. The tester measures its own
    symbols from its timeline, which the stall re-bases (isa §4.1): it reads that symbol as short,
    so it pushes 0x71 and a CRC that doesn't check, which shows the stall too."""
    perm = (Role.P0, Role.P1, Role.MON)
    s = System([EngineSpec(compile_desc(build()), r) for r in perm])
    s.host_push(0, SENT[:2])
    s.host_push(0, SENT[2:4], at_tick=12_000)
    t = s.run(400_000)
    assert t.quiescent and not any(et.events for et in t.engines)
    assert t.engines[0].rx == [0x68, 0x6A, 0x71, 0x92 | CRC, ECU]
    for et in t.engines[1:]:
        assert et.rx == [0x68, 0x6A, 0xF1 | ERR, 0x92, ECU]


def widths(e):
    return [b - a for a, b in zip(e, e[1:])]


def symbols(data):
    """J1850's symbol lengths in µs for bytes sent after an active symbol (SOF or NB), written
    here from the bit table: passive 64 a 0, 128 a 1; active 64 a 1, 128 a 0."""
    out = []
    for b in data:
        for i in range(8):
            bit = b >> (7 - i) & 1
            passive = i % 2 == 0
            out.append(128 if bit == passive else 64)
    return out


@pytest.mark.parametrize("unit", [4, 5, 40])
def test_the_wire_to_the_cycle(unit):
    """Every frame on the wire to the cycle: SOF 200 µs, each symbol 64 or 128 µs, EOD 200 µs, the
    NB 64 µs and the IFR's address; then IFS, 300 µs, from the IFR's last edge to the next SOF.
    The ECU times its IFR from an edge it detected, so its long symbols may be a cycle short."""
    perm = (Role.P0, Role.P1, Role.MON)
    frames = FRAMES if unit < 40 else FRAMES[:2]
    sent = [w for s, _ in frames for w in s]
    t = run_roles(build(unit=unit), perm, {"tester": sent}, max_ticks=3_000_000)
    assert_clean(t, perm, [w for _, h in frames for w in h])
    e = t.wire_edges[VPW]
    per = 2 + 32 + 2 + 8                            # edges a frame: SOF, 32 symbols, EOD-NB, the IFR
    assert len(e) == per * len(frames)
    for m, (s, _) in enumerate(frames):
        w = widths(e[m * per:(m + 1) * per])
        assert w[:33] == [x * unit for x in [200] + symbols(s)], m
        assert w[33:35] == [200 * unit, 64 * unit], m
        ifr = [x * unit for x in symbols([ECU])]
        assert all(b - (b > 64 * unit) <= a <= b for a, b in zip(w[35:], ifr)), (m, w[35:], ifr)
        if m:
            assert e[m * per] - e[m * per - 1] == 300 * unit


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                         # ticks per cycle: an engine at (1, 4)
WU = 4                                          # the waveforms' µs, in cycles


def frame_runs(data, sof=200, short=64, long=128, sym=None, eod=200, nb=64, ifr=ECU):
    """(level, µs) runs for one frame, the bus's level (1 active): SOF, the bytes' symbols, then
    with `ifr` the EOD, NB and the IFR's byte. `sym` maps a symbol's index to its own length."""
    lens = [long if x == 128 else short for x in symbols(data)]
    for k, v in (sym or {}).items():
        lens[k] = v
    runs = [(1, sof)] + [(0 if i % 2 == 0 else 1, n) for i, n in enumerate(lens)]
    if ifr is not None:
        runs += [(0, eod), (1, nb)]
        runs += [(0 if i % 2 == 0 else 1, long if x == 128 else short) for i, x in enumerate(symbols([ifr]))]
    return runs


def wave(frames, gap=400):
    """Forced lows (the bus's active) for `frames`, `gap` µs apart; returns (glitches, end)."""
    seg, t = [], 0
    for runs in frames:
        t += gap * WU * TPC
        for level, n in runs:
            ticks = round(n * WU * TPC)
            if level:
                seg.append(Glitch(VPW, t, ticks, 0))
            t += ticks
    return seg, t + 1500 * WU * TPC                # room for an ECU's IFR after the last frame


def receive(frames, role=Role.MON, clock=(1, TPC), phase=0, cut=0, gap=400, **params):
    """One receiver on the waveform, started `cut` ticks into it. Returns (engine trace, trace)."""
    gl, end = wave(frames, gap)
    gl = [Glitch(VPW, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in gl if g.start + g.length > cut]
    img = compile_desc(get("j1850").build(unit=WU, **params))
    t = System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - cut + 1000)
    return t.engines[0], t


DATA = [[0x68, 0x6A, 0xF1], [0xAA, 0x55, 0x0F], [0x00, 0xFF, 0x3C]]
WORDS = [[*d, crc8(d), ECU] for d in DATA]


def clean_frames(**kw):
    return [frame_runs(d + [crc8(d)], **kw) for d in DATA]


CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("clock,phase", CLOCKS, ids=["nominal", "2pct-slow", "2pct-fast"])
def test_frames_built_apart(clock, phase):
    """Three frames with IFRs at J1850's nominal times: a monitor pushes every byte, nothing
    logged, on its own clock 2% off too."""
    et, _ = receive(clean_frames(), clock=clock, phase=phase)
    assert not et.events
    assert et.rx == [w for f in WORDS for w in f]


EDGES = {
    "short 34 us": dict(short=34), "short 96 us": dict(short=96),
    "long 96.25 us": dict(long=96.25), "long 163 us": dict(long=163),
    "SOF 163 us": dict(sof=163), "SOF 239 us": dict(sof=239),
    "EOD 163.5 us": dict(eod=163.5), "EOD 239 us": dict(eod=239),
    "NB 34 us": dict(nb=34), "NB 96 us": dict(nb=96),
    "J1850 transmit corners": dict(short=62, long=130, sof=198, eod=202, nb=66),
}


@pytest.mark.parametrize("shape", EDGES, ids=list(EDGES))
def test_the_edges_of_j1850s_receive_windows(shape):
    """J1850's receive windows: a short symbol 34-96 µs, a long one over 96 (96.25 µs is a cycle
    over at unit 4) to 163, the SOF 163-239, the EOD over 163 to 239, and J1850's transmit
    corners: decoded with nothing logged."""
    et, _ = receive(clean_frames(**EDGES[shape]))
    assert not et.events
    assert et.rx == [w for f in WORDS for w in f]


def flagged(words, k):
    """WORDS with word k of each frame flagged ERR."""
    return [w | ERR if j == k else w for f in words for j, w in enumerate(f)]


PAST = {
    # (runs, events expected, which bytes get ERR: those with a short or a long symbol, or the IFR)
    "short 30 us": (dict(short=30), {"EARLY"}, 64),
    "long 170 us": (dict(long=170), set(), 128),
    "EOD 150 us": (dict(eod=150), {"EARLY"}, "ifr"),
    "EOD 250 us": (dict(eod=250), set(), "ifr"),
    "NB 128 us": (dict(nb=128), set(), "ifr"),
    "NB 96.25 us": (dict(nb=96.25), set(), "ifr"),          # a cycle over 96: a long NB
    "EOD 163 us": (dict(eod=163), set(), "ifr"),            # J1850: over 163
}


@pytest.mark.parametrize("shape", PAST, ids=list(PAST))
def test_past_j1850s_receive_windows(shape):
    """Past the windows the frame still decodes (each symbol is measured from the edge before), but
    each byte with a symbol out of window comes with ERR: every byte with a short symbol of 30 µs
    (EARLY logged below 34 µs) or a long of 170, the IFR's for an EOD out of window or a long NB
    (an IFR with a CRC). (0xAA's symbols are all long, 0x55's all short.)"""
    kw, kinds, which = PAST[shape]
    et, _ = receive(clean_frames(**kw))
    assert {e.kind for e in et.events} == kinds
    if which == "ifr":
        assert et.rx == flagged(WORDS, 4)
    else:
        assert et.rx == [w | ERR if which in symbols([w & 0xFF]) else w for f in WORDS for w in f]


def test_one_symbol_out_of_window_flags_its_byte_only():
    """A long of 180 µs as the 11th symbol (byte 1, bit 2, a passive 1) of the first frame: that
    byte alone; the bit is still read as long, so the CRC checks."""
    frames = clean_frames()
    frames[0] = frame_runs(DATA[0] + [crc8(DATA[0])], sym={10: 180})
    et, _ = receive(frames)
    want = [w for f in WORDS for w in f]
    want[1] |= ERR
    assert not et.events and et.rx == want


@pytest.mark.parametrize("sof,kind", [(150, "LEVEL"), (159, "LEVEL"), (250, "TIMEOUT")])
def test_a_sof_out_of_window_drops_the_frame(sof, kind):
    """A SOF too short (passive at 160 µs, a HOLD sample: LEVEL) or too long (not over by 239 µs:
    TIMEOUT) aborts: nothing is pushed for that frame, and the receiver takes the next."""
    frames = clean_frames()
    frames[1] = frame_runs(DATA[1] + [crc8(DATA[1])], sof=sof)
    et, _ = receive(frames)
    assert et.events[0].kind == kind
    assert {e.kind for e in et.events} <= {kind, "ABORT", "LEVEL", "TIMEOUT"}
    assert et.rx == WORDS[0] + WORDS[2]


def test_a_sof_of_161_us_is_taken():
    """Limit: J1850's shortest SOF is 163 µs, but a receiver takes one still active at its 160 µs
    sample (it waits for the end from there, though the step's timeline runs to 168 µs), so a SOF
    of 161 µs decodes, as would an active long of 161-163 µs, which J1850 still counts as a bit."""
    et, _ = receive(clean_frames(sof=161))
    assert not et.events and et.rx == [w for f in WORDS for w in f]


def test_a_bad_crc_comes_with_crc():
    d = DATA[0]
    et, _ = receive([frame_runs(d + [crc8(d) ^ 0x01])])
    assert not et.events
    assert et.rx == [*d, crc8(d) ^ 0x01 | CRC, ECU]


def test_the_ecu_answers_a_waveform_tester():
    """An ECU on frames built here with no IFR: it answers each with its NB (active 64 µs) after
    200 µs of EOD and its address byte, and pushes the frame."""
    frames = [frame_runs(d + [crc8(d)], ifr=None) for d in DATA]
    et, t = receive(frames, role=Role.P1, gap=1600)
    assert not et.events
    assert et.rx == [w for f in WORDS for w in f]
    e = t.wire_edges[VPW]
    per = 2 + 32 + 2 + 8
    assert len(e) == per * 3
    for m in range(3):
        w = [x / (WU * TPC) for x in widths(e[m * per:(m + 1) * per])]
        assert w[33:35] == pytest.approx([200, 64], abs=0.5)
        assert w[35:] == pytest.approx(symbols([ECU]), abs=0.3)      # a long one may be a cycle (0.25 µs) short


def test_the_tester_reads_a_waveform_ecus_ifr():
    """A tester alone waits for the NB after each frame; with an ECU built here (NB 64 µs after
    200 µs of EOD, then the address 0x6A) it pushes the IFR's byte and its next frame goes out
    300 µs after the IFR's last edge."""
    img = compile_desc(get("j1850").build(unit=WU))
    sent = WORDS[0][:4] + WORDS[1][:4]
    alone = System([EngineSpec(img, Role.P0, clock=(1, TPC))])
    alone.host_push(0, sent)
    t = alone.run(400_000)
    assert t.engines[0].rx == sent[:4]
    end = t.wire_edges[VPW][-1]                     # the CRC byte's last edge
    us = WU * TPC
    gl, at = [], end + 200 * us
    for i, n in enumerate([64] + symbols([0x6A])):
        if i % 2 == 0:
            gl.append(Glitch(VPW, at, n * us, 0))
        at += n * us
    held = System([EngineSpec(img, Role.P0, clock=(1, TPC))], glitches=gl)
    held.host_push(0, sent)
    t2 = held.run(800_000)
    assert not t2.engines[0].events
    assert t2.engines[0].rx[:9] == sent[:4] + [0x6A] + sent[4:8]
    e = t2.wire_edges[VPW]
    k = e.index(at)                                 # the IFR's last edge, then the next SOF
    assert e[k + 1] - at == 300 * us


SHAPES = {"nominal": {}, "fast": dict(short=60, long=124, sof=192), "slow": dict(short=68, long=132, sof=208)}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("cut_us", sweep([5, 150, 300, 700, 1500, 2900, 3600, 4300], 2))
def test_a_receiver_started_mid_frame_never_pushes_a_fake_word(cut_us, shape):
    """Started anywhere in the first frame (in its SOF, its bytes, the CRC, the IFR), a monitor
    aborts on every edge until a real SOF (still active at 160 µs, which no data symbol is) and
    pushes the later frames only, whole."""
    et, _ = receive(clean_frames(**SHAPES[shape]), cut=round((400 + cut_us) * WU * TPC))
    assert et.rx == [w for f in WORDS[1:] for w in f]


def test_bad_parameters_are_refused():
    j = get("j1850")
    for kw in (dict(unit=3), dict(unit=65), dict(nbytes=0), dict(nbytes=12), dict(addr=-1), dict(addr=256)):
        with pytest.raises(ValueError):
            j.build(**kw)
    j.build(unit=64)


def fr(data, **kw):
    return frame_runs(data + [crc8(data)], **kw)


@pytest.mark.parametrize("first,want", [
    # a 2-byte frame: its bytes and CRC (0xFB) as sent, then the 4th word takes in its EOD (CRC
    # and ERR), the IFR word the gap (ERR); the receiver is back in step at the next SOF
    ([0x11, 0x22], [0x11, 0x22, 0xFB, 0x3C4, 0x19A] + WORDS[1] + WORDS[2]),
    # a 4-byte frame: its 4th byte read as the CRC (CRC), the IFR word takes in its CRC and EOD
    ([0x11, 0x22, 0x33, 0x44], [0x11, 0x22, 0x33, 0x244, 0x183] + [w for f in WORDS for w in f]),
    # no IFR: the next frame's header comes out as the IFR word (ERR: the gap before its SOF was
    # measured as the EOD), the rest of that frame is lost, and the receiver resyncs at the SOF after
    (None, WORDS[0][:4] + [0x168] + WORDS[1] + WORDS[2]),
])
def test_a_frame_of_another_shape(first, want):
    """Limit (fixed shape): a frame of another length, or one with no IFR, before the three clean
    frames. A monitor counts symbols, so it pushes its words anyway: those made only of the odd
    frame's own symbols as sent, then at least one with ERR or CRC, then it aborts (LEVEL) on an
    edge it takes for a SOF and is back in step at the SOF after."""
    odd = fr(DATA[0], ifr=None) if first is None else fr(first)
    et, _ = receive([odd] + [fr(d) for d in DATA])
    assert et.rx == want, [hex(w) for w in et.rx]
    assert "LEVEL" in {e.kind for e in et.events}
    assert crc8([0x11, 0x22]) == 0xFB


# ------------------------------------------------- limits
@pytest.mark.xfail(strict=True, reason="fixed shape: the frame length is set in the image (R2-branch)")
def test_limit_a_shorter_frame_decodes():
    """A real receiver finds a frame's end at its EOD: a 2-byte frame among 3-byte ones would decode."""
    short = [0x11, 0x22]
    et, _ = receive([frame_runs(short + [crc8(short)])] + clean_frames()[:1])
    assert et.rx[:4] == [0x11, 0x22, crc8(short), ECU]


@pytest.mark.xfail(strict=True, reason="the ECU answers every frame, whatever its address and CRC")
def test_limit_the_ecu_ignores_a_bad_frame():
    """A real ECU sends no IFR for a frame with a bad CRC."""
    d = DATA[0]
    _, t = receive([frame_runs(d + [crc8(d) ^ 1], ifr=None)], role=Role.P1)
    assert len(t.wire_edges[VPW]) == 2 + 32


@pytest.mark.xfail(strict=True, reason="no arbitration: the tester doesn't watch the bus")
def test_limit_the_tester_loses_arbitration():
    """Another node sending 0x28 against the tester's 0x68: its second symbol is an active long (a
    0) against the tester's active short (a 1), so the bus stays active past the tester's 64 µs. A
    real tester sees the bus active where it sent passive, stops, and receives the other frame.
    The library's tester measures its own edges, so it pushes its own byte as sent."""
    img = compile_desc(get("j1850").build(unit=WU, ifr=False))
    s = System([EngineSpec(img, Role.P0, clock=(1, TPC))])
    s.host_push(0, WORDS[0][:4])
    sof_end = s.run(100_000).wire_edges[VPW][1]
    other = [Glitch(VPW, sof_end + 64 * WU * TPC, 128 * WU * TPC, 0)]
    s2 = System([EngineSpec(img, Role.P0, clock=(1, TPC))], glitches=other)
    s2.host_push(0, WORDS[0][:4])
    assert s2.run(100_000).engines[0].rx[:1] != [0x68]
