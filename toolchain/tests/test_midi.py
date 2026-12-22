"""The MIDI library protocol (emu/protocols/midi.py): a sender's messages to a receiver on MIDI's
31250-baud serial line, in every role assignment, at 2% drift, with the message layer on the
chip: running status left out by the sender and put back by the receivers, real-time bytes
between a message's bytes pushed on their own first, SysEx as a byte stream, and the errors
flagged (ORPHAN, CUT, FERR). The receiver and a monitor are also run against waveforms built
here from MIDI's own description, not by the library: nominal, at MIDI's baud-rate limits and
past them, gaps inside a message, a low stop bit, a BREAK, a glitch, messages cut short, and a
receiver started mid-byte.

Host words are MIDI's bytes, one a word: the sender's host pushes whole messages; the receivers
push each message whole when its last byte arrives."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.midi import CUT, FERR, NOM_BIT, ORPHAN, wire_bytes

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

LINE = 0
FAST = 200                                  # a short bit keeps the runs fast
SHORT = 165                                 # the shortest bit the compiler accepts at 2%
ALL = (Role.P0, Role.P1, Role.MON)


def build(bit_cycles=FAST, **kw):
    return get("midi").build(bit_cycles=bit_cycles, **kw)


def host_words(n=6, seed=1):
    return get("midi").payload(random.Random(seed), n)["out"]


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


def sent(t, perm):
    """The bytes the sender put on the wire: its XFERs' values."""
    return [r.value for r in t.engines[perm.index(Role.P0)].records if r.op == "XFER"]


# Whole messages: all-zero, all-one and alternating data, every channel message kind on channels
# 1 and 16, the system common ones, SysEx, and real time between messages
MIXED = [0x80, 0x00, 0x00, 0x9F, 0x7F, 0x7F, 0xAA, 0x55, 0x2A, 0xB5, 0x2A, 0x55, 0xC0, 0x00, 0xDF, 0x7F,
         0xE0, 0x00, 0x40, 0xFF, 0xF1, 0x55, 0xF2, 0x7F, 0x00, 0xF3, 0x2A, 0xF6, 0xF8,
         0xF0, 0x7D, 0x00, 0x7F, 0x55, 0xF7, 0xFE]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_all_role_permutations(perm):
    words = MIXED + host_words()
    t = run_roles(build(), perm, {"out": words})
    assert t.quiescent
    assert_clean(t, perm, words)


def test_running_status_on_the_wire():
    """The sender leaves out a channel status equal to the last it sent, across real-time bytes,
    and sends it again after a system common message; the receivers put every one back."""
    words = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x40, 0xF8, 0x90, 0x40, 0x40, 0xF6, 0x90, 0x41, 0x40,
             0x80, 0x3C, 0x00, 0x80, 0x3E, 0x00, 0xC3, 0x01, 0xC3, 0x02, 0xF0, 0x01, 0xF7, 0xC3, 0x03]
    wire = [0x90, 0x3C, 0x40, 0x3E, 0x40, 0xF8, 0x40, 0x40, 0xF6, 0x90, 0x41, 0x40,
            0x80, 0x3C, 0x00, 0x3E, 0x00, 0xC3, 0x01, 0x02, 0xF0, 0x01, 0xF7, 0xC3, 0x03]
    t = run_roles(build(), ALL, {"out": words})
    assert sent(t, ALL) == wire == wire_bytes(words)
    assert_clean(t, ALL, words)


def test_bits_above_7_are_ignored():
    t = run_roles(build(), ALL, {"out": [0x1C90, 0xFF3C, 0x8040]})
    assert_clean(t, ALL, [0x90, 0x3C, 0x40])


@pytest.mark.parametrize("perm", [(Role.P0, Role.P1, Role.MON), (Role.MON, Role.P1, Role.P0)], ids=perm_id)
def test_real_time_between_a_messages_bytes_comes_out_first(perm):
    """A real-time byte the host puts between a message's bytes goes out there, and the receivers
    push it at once, before the message it came in: two in a row, one right after a status,
    one in SysEx (pushed between the SysEx bytes, which stream), and one that leaves running
    status as it was."""
    words = [0x90, 0xF8, 0x3C, 0xFA, 0x40, 0xF0, 0x01, 0xFE, 0x02, 0xF7, 0xB1, 0x07, 0xF8, 0xFC, 0x64,
             0xB1, 0x0A, 0xFE, 0x40]
    want = [0xF8, 0xFA, 0x90, 0x3C, 0x40, 0xF0, 0x01, 0xFE, 0x02, 0xF7, 0xF8, 0xFC, 0xB1, 0x07, 0x64,
            0xFE, 0xB1, 0x0A, 0x40]
    t = run_roles(build(), perm, {"out": words})
    assert sent(t, perm) == words[:15] + words[16:]                 # the second 0xB1 left out
    assert_clean(t, perm, want)


# What the host sends that a receiver flags, and every path of the receivers' parse: a status cut
# short (with and without its first data byte, and by a system common one), real time not cutting
# anything, a data byte after a system common message (which cancels running status), a
# running-status message cut after one byte, SysEx cutting a message (a no-data system common
# cutting one: the longest parse) with a data byte in it, a one-data-byte channel message, and a
# tune request cutting a message
WORST = [0x90, 0x3C, 0x91, 0x3D, 0x40, 0xF8, 0x0A, 0xB3, 0xF2, 0x01, 0x02, 0x03, 0xE5, 0x7F, 0x7F,
         0x90, 0x3C, 0xF0, 0x01, 0xF7, 0xC3, 0x05, 0x91, 0x01, 0xF6]
WORST_RX = [CUT | 0x90, 0x91, 0x3D, 0x40, 0xF8, CUT | 0x91, CUT | 0xB3, 0xF2, 0x01, 0x02, ORPHAN | 0x03,
            0xE5, 0x7F, 0x7F, CUT | 0x90, 0xF0, 0x01, 0xF7, 0xC3, 0x05, CUT | 0x91, 0xF6]


def test_what_the_receivers_flag():
    """The sender sends what its host gives, and the receivers flag what doesn't make a message:
    every path of their parse, the longest (a no-data system common, F0 or F4-F7, cutting a
    message short) back to back."""
    t = run_roles(build(), ALL, {"out": WORST})
    assert sent(t, ALL) == WORST
    assert_clean(t, ALL, WORST_RX)


# Host streams with a message short of data bytes or a stray data byte, then the same status: the
# sender sends that status in full, so the receivers flag the bad message and take the next whole.
# (Until the review of 12-22 it left the status out, and the receivers rebuilt a note never sent.)
SHORT_HOST = {
    "short-note": ([0x90, 0x3C, 0x90, 0x3E, 0x40, 0x80, 0x3E, 0x00],
                   [0x90, 0x3C, 0x90, 0x3E, 0x40, 0x80, 0x3E, 0x00],
                   [CUT | 0x90, 0x90, 0x3E, 0x40, 0x80, 0x3E, 0x00]),
    "stray-data": ([0x90, 0x3C, 0x40, 0x05, 0x90, 0x3E, 0x40],
                   [0x90, 0x3C, 0x40, 0x05, 0x90, 0x3E, 0x40],
                   [0x90, 0x3C, 0x40, CUT | 0x90, 0x90, 0x3E, 0x40]),
    "no-data": ([0xC0, 0xC0, 0x05, 0xC0, 0x06],
                [0xC0, 0xC0, 0x05, 0x06],
                [CUT | 0xC0, 0xC0, 0x05, 0xC0, 0x06]),
}


@pytest.mark.parametrize("name", list(SHORT_HOST))
def test_a_short_message_from_the_host_isnt_merged_with_the_next(name):
    words, wire, want = SHORT_HOST[name]
    t = run_roles(build(), ALL, {"out": words})
    assert sent(t, ALL) == wire
    assert_clean(t, ALL, want)


def test_running_status_off_sends_every_status():
    """`running_status=False`: every status goes out in full, and the receivers push the same."""
    words = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x40, 0xC1, 0x05, 0xC1, 0x06]
    t = run_roles(build(running_status=False), ALL, {"out": words})
    assert sent(t, ALL) == words
    assert_clean(t, ALL, words)


@pytest.mark.parametrize("running_status", [True, False])
def test_after_a_framing_error(running_status):
    """A low stop bit under a note on's first data byte: FERR, and the receivers drop running status.
    With running status the sender never sends 0x90 again, so the notes after it come out as
    ORPHANs (midi.py's Limits) until the host changes status; without it, the next note is whole."""
    words = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x40, 0x90, 0x01, 0x02, 0x80, 0x01, 0x00]
    desc = build(running_status=running_status)
    clean = run_roles(desc, ALL, {"out": words})
    starts = [r.cycle + 1 for r in clean.engines[0].records if r.op == "COND"]
    stop = starts[3 if running_status else 4] + 9 * FAST              # the 0x3E's stop bit
    t = run_roles(desc, ALL, {"out": words}, glitches=[Glitch(LINE, stop + 4, FAST - 8, 0)])
    assert not t.engines[0].events
    want = [0x90, 0x3C, 0x40, FERR, ORPHAN | 0x40] + (
        [ORPHAN | 0x01, ORPHAN | 0x02] if running_status else [0x90, 0x01, 0x02]) + [0x80, 0x01, 0x00]
    for et in t.engines[1:]:
        assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
        assert et.rx == want


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("out_fast", [True, False], ids=["out-fast", "out-slow"])
def test_drift_within_tolerance(out_fast, phase):
    """The sender 2% faster or slower than the receiver and the monitor, at sub-cycle phases."""
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if out_fast else {0: SLOW, 1: BASE, 2: BASE}
    words = MIXED[:20] + host_words(n=3, seed=phase)
    t = run_roles(build(), ALL, {"out": words}, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, ALL, words)


def test_the_shortest_bit():
    """The receivers' longest parse (WORST's) must end before the next start edge can come, half a
    bit after the stop bit's middle less 2% drift over a byte (isa §6 T5-watch)."""
    assert shortest(lambda p: build(bit_cycles=p), 20, 400, "bit") == SHORT


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_shortest_bit_runs_clean_at_2pct(perm):
    """Rule cross-check: the shortest bit the compiler accepts at 2% runs clean with the full drift
    at every sub-cycle phase, either way, in every role, with every parse path back to back."""
    out = perm.index(Role.P0)
    for out_fast, phase in sweep(itertools.product((True, False), range(4)), 4):
        fast, slow = (BASE, SLOW) if out_fast else (SLOW, BASE)
        clocks = {i: fast if i == out else slow for i in range(3)}
        t = run_roles(build(bit_cycles=SHORT), perm, {"out": WORST}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != out})
        assert_clean(t, perm, WORST_RX)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    t = run_roles(build(bit_cycles=SHORT), perm, {"out": WORST}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, WORST_RX)


def test_back_to_back_bytes():
    """With words waiting, each start edge comes right at the end of the last stop bit: a byte every
    10 bits, the sender's pops hidden in the stop bit (at the shortest bit too)."""
    for p in (SHORT, FAST):
        t = run_roles(build(bit_cycles=p), ALL, {"out": WORST})
        starts = [r.cycle for r in t.engines[0].records if r.op == "COND"]
        assert [b - a for a, b in zip(starts, starts[1:])] == [10 * p] * (len(WORST) - 1), p


def test_a_framing_error_at_the_shortest_bit():
    """The library sender at the shortest bit with a stop bit pulled low in its middle (the line high
    again before the next start edge): the receivers log LEVEL and ABORT, and their abort path
    (FERR pushed, the state cleared) still ends before the next start edge, back to back. The note
    on that byte was in is dropped, and running status with it."""
    words = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x40, 0x91, 0x01, 0x02]
    desc = build(bit_cycles=SHORT)
    phases = {1: 1, 2: 3}
    clean = run_roles(desc, ALL, {"out": words}, phases=phases)
    starts = [r.cycle + 1 for r in clean.engines[0].records if r.op == "COND"]   # on the wire
    stop = starts[3] + 9 * SHORT                     # the 0x3E's stop bit
    t = run_roles(desc, ALL, {"out": words}, phases=phases, glitches=[Glitch(LINE, stop + 4, SHORT - 8, 0)])
    assert not t.engines[0].events
    for et in t.engines[1:]:
        assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
        assert et.rx == [0x90, 0x3C, 0x40, FERR, ORPHAN | 0x40, 0x91, 0x01, 0x02]


def test_host_running_dry():
    """A host that stops partway into a message: the sender waits in its POP with the line high, the
    receivers keep the message open, nothing is logged; the last byte, 2.5 ms later, completes it."""
    img = compile_desc(build())
    s = System([EngineSpec(img, r) for r in ALL])
    s.host_push(0, [0x93, 0x3C])
    t = s.run(200_000)
    assert t.quiescent and all(not et.rx and not et.events for et in t.engines)
    assert len(t.wire_edges[LINE]) % 2 == 0                         # the line ends high
    s = System([EngineSpec(img, r) for r in ALL])
    s.host_push(0, [0x93, 0x3C])
    s.host_push(0, [0x40], at_tick=100_000)
    t = s.run(200_000)
    assert_clean(t, ALL, [0x93, 0x3C, 0x40])
    assert t.wire_edges[LINE][-1] > 100_000


def test_bad_builds_are_refused():
    for p in (7, 63100, 65534):
        with pytest.raises(ValueError, match="bit_cycles"):
            get("midi").build(bit_cycles=p)
    with pytest.raises(CompileError):
        compile_desc(build(bit_cycles=SHORT - 1))


def test_the_default_build_compiles_at_midis_rate():
    compile_desc(get("midi").build())
    compile_desc(get("midi").build(tolerance_ppm=0))
    assert 40e6 / NOM_BIT == 31250


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WB = FAST                                   # the receivers' bit: 32 µs is 200 cycles
BIT_US = 1e6 / 31250                        # MIDI: 31.25 kbaud, 32 µs a bit
US = WB * TPC / BIT_US                      # ticks per µs


def frame(b):
    """A byte's 10 bits on the line: a start bit (low), 8 data bits LSB first, a stop bit (high)."""
    return [0] + [b >> k & 1 for k in range(8)] + [1]


def segments(wire, scale=1.0, gaps=None, edit=None, lead_us=200.0):
    """(level, µs) for the bytes, each bit `scale` × 32 µs, the line high `lead_us` before and after
    and gaps[i] µs after byte i; `edit(i, bits)` may change byte i's 10 levels."""
    seg = [(1, lead_us)]
    for i, b in enumerate(wire):
        bits = frame(b)
        if edit:
            edit(i, bits)
        seg += [(lv, BIT_US * scale) for lv in bits]
        if gaps and i in gaps:
            seg.append((1, gaps[i]))
    seg.append((1, lead_us))
    return seg


def to_glitches(seg):
    """Forced lows (an undriven line reads 1), each edge at its time rounded to a tick, and the end."""
    gl, t = [], 0.0
    for level, us in seg:
        a, b = round(t * US), round((t + us) * US)
        if level == 0 and b > a:
            if gl and gl[-1].start + gl[-1].length == a:
                gl[-1] = Glitch(LINE, gl[-1].start, gl[-1].length + b - a, 0)
            else:
                gl.append(Glitch(LINE, a, b - a, 0))
        t += us
    return gl, round(t * US)


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, start=0):
    """One receiver alone on the waveform, started `start` ticks into it."""
    gl, end = to_glitches(seg)
    gl = [Glitch(LINE, max(0, g.start - start), g.length - max(0, start - g.start), 0)
          for g in gl if g.start + g.length > start]
    img = compile_desc(build(bit_cycles=WB))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - start + 2000).engines[0]


# Bytes on a MIDI line and what a receiver pushes for them, by hand: running status (a note on, a
# note off by note on with velocity 0, a program change), real time alone, between a control
# change's data bytes and in SysEx, a pitch bend, a song position pointer, a data byte after it
# (no running status: ORPHAN), a tune request, a System Reset, and data and statuses of all
# zeros, all ones and alternating bits
WIRE = [0x90, 0x3C, 0x40, 0x3E, 0x00, 0xF8, 0xB0, 0x07, 0xF8, 0x64, 0xC5, 0x07, 0x09,
        0xF0, 0x7D, 0xFE, 0x01, 0xF7, 0xE1, 0x00, 0x40, 0xF2, 0x55, 0x2A, 0x00, 0xF6,
        0xAA, 0x7F, 0x55, 0x2A, 0x00, 0xFF]
WANT = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x00, 0xF8, 0xF8, 0xB0, 0x07, 0x64, 0xC5, 0x07, 0xC5, 0x09,
        0xF0, 0x7D, 0xFE, 0x01, 0xF7, 0xE1, 0x00, 0x40, 0xF2, 0x55, 0x2A, ORPHAN | 0x00, 0xF6,
        0xAA, 0x7F, 0x55, 0xAA, 0x2A, 0x00, 0xFF]
CLOCKS = [((1, TPC), 0), ((99, 100 * TPC), TPC // 2), ((101, 100 * TPC), 1)]   # nominal, 1% slow, 1% fast


@pytest.mark.parametrize("scale", [1.0, 0.99, 1.01], ids=["nominal", "1pct-fast", "1pct-slow"])
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_waveform_built_apart(scale, role):
    """MIDI's bytes at 31250 baud and at its ±1% limits, against a receiver whose clock is nominal
    or 1% off either way: every message as it should be, nothing logged."""
    seg = segments(WIRE, scale)
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(seg, role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == WANT, (clock, [hex(w) for w in et.rx])


def test_gaps_anywhere():
    """MIDI has no gap limit: 2 ms after a status, 5 ms between data bytes, a bit before a
    running-status message's second byte and inside SysEx: every message whole."""
    wire = [0x92, 0x01, 0x02, 0x04, 0x05, 0xF0, 0x03, 0xF7]
    seg = segments(wire, gaps={0: 2000.0, 1: 5000.0, 3: BIT_US, 5: 300.0, 6: BIT_US})
    et = receive(seg)
    assert not et.events and et.rx == [0x92, 0x01, 0x02, 0x92, 0x04, 0x05, 0xF0, 0x03, 0xF7]


def test_the_pace_window():
    """At this bit (200 cycles), a sender from 3% fast to 4.5% slow decodes; 4% fast or 5.5% slow
    doesn't. Fast: the next start edge comes before the receiver's parse after the stop bit's
    middle ends (about 45 cycles, a fifth of a bit here; at 1280 it is the windows again), so it
    takes a later fall and logs LEVEL. Slow: a data bit's edge leaves its window (the receivers'
    slack, 2% each way per bit for two clocks each 2% off), and they log EDGE. Either way they
    abort and push FERR."""
    wire = [0x90, 0x55, 0x2A, 0x00, 0x7F, 0xF8, 0xC1, 0x55]
    want = [0x90, 0x55, 0x2A, 0x90, 0x00, 0x7F, 0xF8, 0xC1, 0x55]
    for scale, ok, kind in ((0.97, True, None), (1.045, True, None), (0.96, False, "LEVEL"), (1.055, False, "EDGE")):
        et = receive(segments(wire, scale))
        assert (et.rx == want) == ok, (scale, [hex(w) for w in et.rx])
        assert [e.kind for e in et.events][:2] == ([] if ok else [kind, "ABORT"]), (scale, et.events)
        assert ok or FERR in et.rx


def test_a_low_stop_bit_is_a_framing_error():
    """A byte whose stop bit is low, then a bit of idle line: LEVEL, ABORT, FERR pushed. That byte and
    the open message are dropped, and running status with them: the next two data bytes are
    orphans until a status. (With no idle the next start bit makes no fall, and the receiver takes
    a later one: midi.py's Limits.)"""
    wire = [0x90, 0x3C, 0x40, 0x3E, 0x40, 0x3F, 0x40, 0x91, 0x01, 0x02]

    def low_stop(i, bits):
        if i == 4:
            bits[9] = 0
    for role in (Role.P1, Role.MON):
        et = receive(segments(wire, gaps={4: BIT_US}, edit=low_stop), role)
        assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
        assert et.rx == [0x90, 0x3C, 0x40, FERR, ORPHAN | 0x3F, ORPHAN | 0x40, 0x91, 0x01, 0x02]


def test_a_break_is_one_framing_error():
    """The line held low for 2 ms (a cable pulled, say): one FERR, then the next byte is taken whole."""
    seg = segments([0x92, 0x05], gaps={1: 0.0}) + [(0, 2000.0)] + segments([0x93, 0x06, 0x07])
    et = receive(seg)
    assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
    assert et.rx == [FERR, 0x93, 0x06, 0x07]


def test_a_glitch_in_a_byte_is_a_framing_error():
    """A low pulse of a quarter bit in a 0xFF's data bits: its fall is out of the bit's window
    (EDGE), the byte is dropped with FERR, and the receiver is back in step at the next start bit."""
    wire = [0x90, 0x3C, 0x40, 0xFF, 0x3E, 0x40, 0x92, 0x05, 0x06]
    seg = segments(wire)
    t4 = sum(us for _, us in seg[:1 + 3 * 10 + 5]) + 0.4 * BIT_US      # byte 3's data bit 4, 40% in
    pre = []
    t = 0.0
    for lv, us in seg:                     # split the high run there for a pulse
        if lv == 1 and t <= t4 < t + us:
            pre += [(1, t4 - t), (0, BIT_US / 4), (1, t + us - t4 - BIT_US / 4)]
        else:
            pre.append((lv, us))
        t += us
    et = receive(pre)
    assert [e.kind for e in et.events] == ["EDGE", "ABORT"]
    assert et.rx == [0x90, 0x3C, 0x40, FERR, ORPHAN | 0x3E, ORPHAN | 0x40, 0x92, 0x05, 0x06]


def test_messages_cut_short():
    """A note on cut after its first data byte, a status with no data at all, a song position
    pointer cut by a channel status: each pushed as CUT | its status, its data dropped, and the
    status after it goes on. Real time cuts nothing."""
    wire = [0x90, 0x3C, 0xC0, 0x05, 0x91, 0x80, 0x3C, 0x00, 0xF2, 0x10, 0xF8, 0x9F, 0x01, 0x02]
    want = [CUT | 0x90, 0xC0, 0x05, CUT | 0x91, 0x80, 0x3C, 0x00, 0xF8, CUT | 0xF2, 0x9F, 0x01, 0x02]
    et = receive(segments(wire))
    assert not et.events and et.rx == want


def test_a_data_byte_with_no_status_after_run_is_an_orphan():
    et = receive(segments([0x00, 0x7F, 0xF8, 0xC2, 0x01]))
    assert not et.events and et.rx == [ORPHAN, ORPHAN | 0x7F, 0xF8, 0xC2, 0x01]


def test_a_receiver_started_mid_byte_is_back_in_step_after_a_gap():
    """A receiver started at a sample of points through a burst of bytes (each bit boundary and
    mid-bit) may push FERR, ORPHAN, CUT or wrong bytes, but after a byte's time of idle line it
    takes the next messages whole."""
    burst = [0x90, 0x3C, 0x40, 0x3E, 0x55, 0x00, 0xAA, 0xF8]
    tail = [0x93, 0x01, 0x02, 0xC4, 0x7F]
    seg = segments(burst, gaps={len(burst) - 1: 10 * BIT_US}) + segments(tail, lead_us=0.0)
    lead = round(200.0 * US)
    for k in sweep(range(1, 2 * 10 * len(burst)), 15):
        et = receive(seg, start=lead + round(k * BIT_US / 2 * US) - 3)
        assert et.rx[-len(tail):] == tail, (k, [hex(w) for w in et.rx])
        assert {e.kind for e in et.events} <= {"EDGE", "LEVEL", "ABORT"}, k


@pytest.mark.xfail(strict=True, reason="documented limit (midi.py): a SysEx ended by a status other than "
                                       "0xF7, which MIDI allows, isn't flagged")
def test_a_sysex_ended_by_another_status_is_flagged():
    et = receive(segments([0xF0, 0x01, 0x02, 0x93, 0x3C, 0x40]))
    assert CUT | 0xF0 in et.rx


@pytest.mark.xfail(strict=True, reason="documented limit (midi.py): the receivers push a System Reset "
                                       "(0xFF) but don't obey it: running status stays")
def test_a_system_reset_clears_running_status():
    et = receive(segments([0x90, 0x3C, 0x40, 0xFF, 0x3E, 0x40]))
    assert et.rx == [0x90, 0x3C, 0x40, 0xFF, ORPHAN | 0x3E, ORPHAN | 0x40]


def test_the_wire_at_40mhz():
    """The library's sender at MIDI's rate (1280 cycles a bit at 40 MHz): every edge of five bytes
    back to back to the cycle, from the bytes' own frames, running status left out, and a monitor
    decoding it."""
    words = [0x90, 0x3C, 0x40, 0x90, 0x3E, 0x00]
    wire = [0x90, 0x3C, 0x40, 0x3E, 0x00]
    t = run_roles(get("midi").build(), (Role.P0, Role.MON), {"out": words}, max_ticks=1_000_000)
    assert_clean(t, (Role.P0, Role.MON), words)
    e = t.wire_edges[LINE]
    levels = [1] + [lv for b in wire for lv in frame(b)]
    want = [e[0] + (i - 1) * NOM_BIT for i in range(1, len(levels)) if levels[i] != levels[i - 1]]
    assert e == want
