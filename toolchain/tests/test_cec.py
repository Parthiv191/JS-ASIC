"""The HDMI-CEC library protocol (emu/protocols/cec.py): an initiator's messages and a follower's
acknowledgements on one open-drain line, in every role assignment, at 2% drift, the wire to the
cycle, and the receivers against waveforms built here from the CEC timings (HDMI 1.4 Supplement
1, CEC), not by the library: nominal, at the edges of CEC's receive windows and past them, a
bad EOM, a follower's ACK seen from the initiator's side, and receivers started mid-message.

Words: one per block. The initiator's host pushes the header (`initiator << 4 | destination`)
and the data bytes, BAD (0x100) to send a block's EOM inverted; every role pushes each block as
heard, with ERR (0x100, EOM wrong) and NAK (0x200, not acknowledged). The expected words below are
written out by hand from the CEC rules, not computed with the library's code."""
import itertools

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles

from descs import BASE, diags, perm_id, PERMS, shortest, SLOW
from simutil import sweep

CEC = 0
U = 20                                       # a short unit (50 µs) keeps the runs fast
BAD, NAK = 0x100, 0x200                      # ERR, 0x100 on a pushed word, is written out below


def build(**kw):
    return get("cec").build(**{"unit": U, "blocks": 2, "gap_bits": 1, **kw})


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == want, f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


# (sent, heard) with the follower at address 4 and 2 data blocks a message
MESSAGES = [
    ([0x04, 0x44, 0x41], [0x04, 0x44, 0x41]),                       # TV to playback 1: acknowledged
    ([0x4F, 0x82, 0x10], [0x4F, 0x82, 0x10]),                       # a broadcast nobody refuses
    ([0x03, 0xFF, 0x00], [0x203, 0x2FF, 0x200]),                    # to address 3: nobody answers
    ([0x14, 0x00, 0xFF], [0x14, 0x00, 0xFF]),                       # all 0s, all 1s
    ([0x04 | BAD, 0x55, 0xAA | BAD], [0x104, 0x55, 0x1AA]),        # EOM inverted on purpose
    ([0xE4, 0x80, 0x01], [0xE4, 0x80, 0x01]),
]
SENT = [w for s, _ in MESSAGES for w in s]
HEARD = [w for _, h in MESSAGES for w in h]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_cec_all_role_permutations(perm):
    """Direct messages acknowledged and not, a broadcast, all-0 and all-1 bytes and bad EOMs:
    every role pushes each block as heard."""
    t = run_roles(build(), perm, {"init": SENT})
    assert t.quiescent
    assert_clean(t, perm, HEARD)


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_a_refused_broadcast(perm):
    """With bcast_nak the follower pulls a broadcast's ACK low, which is a NAK; a message to its
    own address is still acknowledged."""
    sent = [0x0F, 0x36, 0x00, 0x04, 0x36, 0x00]
    t = run_roles(build(bcast_nak=True), perm, {"init": sent})
    assert_clean(t, perm, [0x20F, 0x236, 0x200, 0x04, 0x36, 0x00])


@pytest.mark.parametrize("blocks", [0, 15])
def test_polling_and_longest_messages(blocks):
    """A polling message (a header alone, EOM 1 on it) and the longest, 15 data blocks."""
    perm = (Role.P0, Role.P1, Role.MON)
    msg = [0x04] + [(0x11 * k) & 0xFF for k in range(blocks)]
    sent = msg + [0x05] + msg[1:]                  # then one to address 5, unacknowledged
    t = run_roles(build(blocks=blocks), perm, {"init": sent}, max_ticks=2_000_000)
    assert_clean(t, perm, msg + [0x205] + [w | NAK for w in msg[1:]])


@pytest.mark.parametrize("addr", [0, 14])
def test_follower_addresses(addr):
    perm = (Role.P0, Role.P1, Role.MON)
    sent = [addr, 0x9F, 0xA5, 0x0F, 0x00, 0x00, 0x04 if addr else 0x01, 0x01, 0x02]
    other = 0x204 if addr else 0x201
    t = run_roles(build(addr=addr), perm, {"init": sent})
    assert_clean(t, perm, [addr, 0x9F, 0xA5, 0x0F, 0x00, 0x00, other, 0x201, 0x202])


def drift_clocks(perm, who, x):
    """Engine clocks: the role `who` off by `x`, the others at BASE."""
    return {i: ((round(2500 * (1 + x)), 10000) if r == who else BASE) for i, r in enumerate(perm)}


@pytest.mark.parametrize("phase", sweep(range(4), 2))
@pytest.mark.parametrize("fast", [True, False], ids=["init-fast", "init-slow"])
def test_cec_drift_2pct(fast, phase):
    """The initiator 2% faster or slower than the follower and the monitor, at sub-cycle phases:
    the ACK's hand-over and every bit still decode."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run_roles(build(), perm, {"init": SENT[:9]}, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, perm, HEARD[:9])


@pytest.mark.parametrize("who,x", [(Role.P0, -0.05), (Role.P1, -0.05), (Role.P0, 0.05), (Role.P1, 0.05)],
                         ids=["init-slow5", "follower-slow5", "init-fast5", "follower-fast5"])
def test_cec_drift_5pct_at_50000_ppm(who, x):
    """At tolerance_ppm 50000, the most the compiler takes (the start bit's rise window, 3.5-3.9
    ms, is ±5.4%), one party 5% off still decodes."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = drift_clocks(perm, who, x)
    t = run_roles(build(tolerance_ppm=50000), perm, {"init": SENT[:9]}, clocks=clocks)
    assert_clean(t, perm, HEARD[:9])


def test_tolerance_limit():
    """Rule cross-check: 50000 ppm compiles and 55000 doesn't, as the start bit's rise window
    (16-24 units from its last HOLD, ±0.2 ms) can't hold the drift."""
    assert not diags(build(tolerance_ppm=50000))
    assert [r for r, _ in diags(build(tolerance_ppm=55000))][:1] == ["T2-window"]


def test_shortest_unit_runs_clean_at_2pct():
    """Rule cross-check: the shortest unit the compiler accepts at 2% is 7 cycles, and at 7 every
    role assignment runs clean with the full 2% drift at every sub-cycle phase, either way."""
    u = shortest(lambda n: get("cec").build(unit=n, blocks=1, gap_bits=1), 1, 200, "unit")
    assert u == 7
    sent, heard = [0x04, 0x44, 0x4F, 0x82, 0x03, 0xFF], [0x04, 0x44, 0x4F, 0x82, 0x203, 0x2FF]
    for perm in PERMS:
        for (f, s), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), sweep(range(4), 4)):
            clocks = {i: (f if r == Role.P0 else s) for i, r in enumerate(perm)}
            phases = {i: phase for i, r in enumerate(perm) if r != Role.P0}
            t = run_roles(get("cec").build(unit=u, blocks=1, gap_bits=1), perm, {"init": sent},
                          clocks=clocks, phases=phases)
            assert_clean(t, perm, heard)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_cec_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. Without a
    follower nobody acknowledges: the direct messages come with NAK."""
    t = run_roles(build(), perm, {"init": SENT[:9]}, phases={1: 1})
    assert t.quiescent
    want = HEARD[:9] if Role.P1 in perm else [w | NAK if k < 3 else w for k, w in enumerate(HEARD[:9])]
    assert_clean(t, perm, want)


def test_host_running_dry_waits_with_the_line_idle():
    """With no word waiting, before a message or before a data block, the initiator waits in its
    POP with the line released and the receivers wait for the next fall with no limit."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"init": SENT[:5]})
    assert t.quiescent
    assert_clean(t, perm, HEARD[:5])
    assert len(t.wire_edges[CEC]) % 2 == 0 and t.engines[0].tx_left == 0


def test_only_the_ack_has_both_parties_low():
    """The follower pulls the line only in ACK bits, and only where the initiator's low is still
    on or the follower's ACK low is (from 6 units in): the two overlap, so the line never rises
    between them."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(), perm, {"init": SENT})
    init, fol = t.engines[0].drives, t.engines[1].drives
    both = [k for k, (a, b) in enumerate(zip(init, fol)) if a[CEC] == 0 and b[CEC] == 0]
    assert both and any(b[CEC] == 0 for b in fol)
    assert all(m[CEC] is None for m in t.engines[2].drives)
    # each run of the follower's low lies within one low of the wire
    lows, prev = [], 1
    for k, b in enumerate(fol):
        if b[CEC] == 0 and prev != 0:
            lows.append(k)
        prev = b[CEC]
    falls = t.wire_edges[CEC][0::2]
    rises = t.wire_edges[CEC][1::2]
    for k in lows:
        i = max(j for j, f in enumerate(falls) if f <= k)
        assert rises[i] > k


def widths(e):
    return [b - a for a, b in zip(e, e[1:])]


def bit_widths(block, eom, ack):
    """(low, high) units per bit of a block, from the CEC timings: a 0 is low 1.5 ms (30 units)
    and a 1 low 0.6 ms (12), each 2.4 ms (48); the ACK reads 0 when someone holds it."""
    bits = [block >> (7 - i) & 1 for i in range(8)] + [eom, ack]
    return [w for b in bits for w in ((12, 36) if b else (30, 18))]


def test_the_wire_to_the_cycle():
    """Every message on the wire to the cycle: the start bit low 3.7 ms then high to 4.5 ms, each
    bit as CEC times it, the ACK held by the follower for a message to it, and at least
    `gap_bits` bit times idle between messages."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(build(gap_bits=5), perm, {"init": SENT})
    assert_clean(t, perm, HEARD)
    e = t.wire_edges[CEC]
    per = 2 + 2 * 10 * 3                           # edges a message: start bit, 3 blocks of 10 bits
    assert len(e) == per * len(MESSAGES)
    for m, (sent, heard) in enumerate(MESSAGES):
        me = e[m * per:(m + 1) * per]
        want = [74, 16]
        for k, w in enumerate(sent):
            eom = (k == 2) ^ bool(w & BAD)
            want += bit_widths(w & 0xFF, eom, ack=1 if heard[k] & NAK or (sent[0] & 0xF) == 15 else 0)
        assert widths(me) == [x * U for x in want[:-1]], m
        if m:                                    # from the last ACK's fall: its 2.4 ms, then the idle
            assert me[0] - e[m * per - 2] >= (48 + 5 * 48) * U


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                         # ticks per cycle: an engine at (1, 4)
WU = 20                                         # the waveforms' unit (50 µs), in cycles


def msg_levels(blocks, start=(74, 16), one=(12, 36), zero=(30, 18), acks=None):
    """(level, units) runs for one message: the start bit, then each block's 8 bits MSB first,
    EOM (1 on the last block) and ACK (from `acks`, default 1: no follower holding it)."""
    runs = [(0, start[0]), (1, start[1])]
    for k, b in enumerate(blocks):
        eom = int(k == len(blocks) - 1)
        ack = 1 if acks is None else acks[k]
        for bit in [b >> (7 - i) & 1 for i in range(8)] + [eom, ack]:
            lo, hi = one if bit else zero
            runs += [(0, lo), (1, hi)]
    return runs


def wave(messages, idle=10, scale=1.0, unit=WU):
    """Forced lows for `messages` (each a run list), `idle` units apart; returns (glitches, end)."""
    seg, t = [], 0
    for runs in messages:
        t += round(idle * unit * TPC)
        for level, n in runs:
            ticks = round(n * scale * unit * TPC)
            if level == 0:
                seg.append(Glitch(CEC, t, ticks, 0))
            t += ticks
    return seg, t + 120 * unit * TPC


def receive(messages, role=Role.MON, clock=(1, TPC), phase=0, cut=0, extra=(), **kw):
    """One receiver on the waveform, started `cut` ticks into it. Returns (engine trace, trace)."""
    gl, end = wave(messages, **{k: v for k, v in kw.items() if k in ("idle", "scale")})
    gl = [Glitch(CEC, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in list(gl) + list(extra) if g.start + g.length > cut]
    params = {k: v for k, v in kw.items() if k not in ("idle", "scale")}
    img = compile_desc(get("cec").build(unit=WU, blocks=2, gap_bits=1, **params))
    t = System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end - cut + 1000)
    return t.engines[0], t


BLOCKS = [[0x04, 0x44, 0x41], [0x4F, 0x82, 0x10], [0x40, 0x00, 0xFF]]
ACKED = [[0, 0, 0], [1, 1, 1], [0, 0, 0]]       # direct messages held low by a follower; the broadcast not
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("clock,phase", CLOCKS, ids=["nominal", "2pct-slow", "2pct-fast"])
def test_messages_built_apart(clock, phase):
    """Three messages at CEC's nominal times: a monitor pushes every block, nothing logged."""
    msgs = [msg_levels(b, acks=a) for b, a in zip(BLOCKS, ACKED)]
    et, _ = receive(msgs, clock=clock, phase=phase)
    assert not et.events
    assert et.rx == [w for b in BLOCKS for w in b]


EDGES = {
    "1 low 0.4 ms": dict(one=(8, 40)), "1 low 0.8 ms": dict(one=(16, 32)),
    "0 low 1.3 ms": dict(zero=(26, 22)), "0 low 1.7 ms": dict(zero=(34, 14)),
    "bits 2.05 ms": dict(one=(10, 31), zero=(26, 15)), "bits 2.75 ms": dict(one=(14, 41), zero=(32, 23)),
    "start 3.5 of 4.3 ms": dict(start=(70, 16)), "start 3.9 of 4.7 ms": dict(start=(78, 16)),
    "start 3.5 of 4.7 ms": dict(start=(70, 24)), "start 3.9 of 4.3 ms": dict(start=(78, 8)),
}


@pytest.mark.parametrize("shape", EDGES, ids=list(EDGES))
def test_the_edges_of_cecs_receive_windows(shape):
    """CEC's receive limits: a 1 low 0.4-0.8 ms, a 0 low 1.3-1.7 ms, a bit 2.05-2.75 ms,
    a start bit low 3.5-3.9 ms and 4.3-4.7 ms long: decoded with nothing logged."""
    msgs = [msg_levels(b, acks=a, **EDGES[shape]) for b, a in zip(BLOCKS, ACKED)]
    et, _ = receive(msgs)
    assert not et.events
    assert et.rx == [w for b in BLOCKS for w in b]


PAST = {
    "start low 3.3 ms": (dict(start=(66, 24)), "EARLY", True),          # logged, still decoded
    "start high 0.3 ms": (dict(start=(74, 6)), "EARLY", True),
    "start low 4.1 ms": (dict(start=(82, 8)), "TIMEOUT", False),
    "start high 1.3 ms": (dict(start=(74, 26)), "TIMEOUT", False),
    "bits 2.9 ms": (dict(one=(12, 46), zero=(30, 28)), "TIMEOUT", False),
    "0 low 1.9 ms": (dict(zero=(38, 10)), "LEVEL", False),
    "1 low 0.25 ms": (dict(one=(5, 43)), "LEVEL", False),
}


@pytest.mark.parametrize("shape", PAST, ids=list(PAST))
def test_past_cecs_receive_windows(shape):
    """Past the receive limits: a start bit's low or high too short is logged EARLY (and decoded);
    a start bit's low or high too long, a bit too long, a 0 low too long or a 1 low too short
    aborts (the receiver then takes the message's later falls, and aborts on them, LEVEL or
    TIMEOUT, until a start bit): nothing at all is pushed for the messages hit."""
    kw, first, decoded = PAST[shape]
    msgs = [msg_levels(b, acks=a, **kw) for b, a in zip(BLOCKS, ACKED)]
    et, _ = receive(msgs)
    kinds = {e.kind for e in et.events}
    assert et.events[0].kind == first
    if decoded:
        assert kinds == {first}
        assert et.rx == [w for b in BLOCKS for w in b]
    else:
        assert kinds <= {"TIMEOUT", "LEVEL", "ABORT"}
        assert et.rx == []


def test_a_bad_eom_comes_with_err():
    """EOM 1 on a first block and 0 on a last one: those blocks come with ERR."""
    runs = msg_levels([0x04, 0x44, 0x41], acks=[0, 0, 0])
    # bit 8 of block 0 (EOM) is run 2 + 2 * 8: make it a 1; block 2's EOM (run 2 + 2 * 28) a 0
    runs[2 + 2 * 8:2 + 2 * 8 + 2] = [(0, 12), (1, 36)]
    runs[2 + 2 * 28:2 + 2 * 28 + 2] = [(0, 30), (1, 18)]
    et, _ = receive([runs])
    assert not et.events
    assert et.rx == [0x104, 0x44, 0x141]


def test_naks_as_cec_reads_them():
    """An ACK of 1 is a NAK to one address, an ACK of 0 a NAK on a broadcast."""
    msgs = [msg_levels([0x04, 0x01, 0x02], acks=[1, 0, 1]), msg_levels([0x0F, 0x01, 0x02], acks=[0, 1, 0])]
    et, _ = receive(msgs)
    assert not et.events
    assert et.rx == [0x204, 0x01, 0x202, 0x20F, 0x01, 0x202]


def ack_lows(t):
    """The wire's low runs, in units, as (fall, length)."""
    e = t.wire_edges[CEC]
    return [((a // TPC), (b - a) / (WU * TPC)) for a, b in zip(e[0::2], e[1::2])]


def test_the_follower_acknowledges_a_waveform_initiator():
    """A follower on an initiator built here (every ACK sent as a 1, 0.6 ms low): it holds the ACK
    of a message to its address low to 1.5 ms (a 0), leaves the others' ACK alone, and leaves a
    broadcast's alone unless bcast_nak."""
    msgs = [msg_levels(b) for b in BLOCKS] + [msg_levels([0x05, 0x00, 0x00])]   # to 4, 15, 0, 5
    et, t = receive(msgs, role=Role.P1)
    assert not et.events
    assert et.rx == [0x04, 0x44, 0x41, 0x4F, 0x82, 0x10, 0x240, 0x200, 0x2FF, 0x205, 0x200, 0x200]
    lows = [n for _, n in ack_lows(t)]
    per = 1 + 30                                 # lows a message: start bit, 30 bits
    acks = [lows[m * per + 1 + 10 * k + 9] for m in range(4) for k in range(3)]
    assert [round(a) for a in acks] == [30] * 3 + [12] * 9
    _, t2 = receive(msgs, role=Role.P1, bcast_nak=True)
    lows2 = [n for _, n in ack_lows(t2)]
    acks2 = [lows2[m * per + 1 + 10 * k + 9] for m in range(4) for k in range(3)]
    assert [round(a) for a in acks2] == [30] * 6 + [12] * 6


def test_the_initiator_reads_a_waveform_followers_ack():
    """An initiator alone, then with a follower built here holding each ACK low from 0.3 to 1.5
    ms after its fall: NAK on every block without it, none with it."""
    img = compile_desc(get("cec").build(unit=WU, blocks=2, gap_bits=1))
    sent = [0x04, 0x44, 0x41, 0x04, 0x00, 0xFF]
    alone = System([EngineSpec(img, Role.P0, clock=(1, TPC))], glitches=[])
    alone.host_push(0, sent)
    t = alone.run(2_000_000)
    assert t.engines[0].rx == [w | NAK for w in sent]
    falls = t.wire_edges[CEC][0::2]
    acks = [falls[m * 31 + 1 + 10 * k + 9] for m in range(2) for k in range(3)]
    gl = [Glitch(CEC, f + 6 * WU * TPC, 24 * WU * TPC, 0) for f in acks]
    held = System([EngineSpec(img, Role.P0, clock=(1, TPC))], glitches=gl)
    held.host_push(0, sent)
    t2 = held.run(2_000_000)
    assert not t2.engines[0].events
    assert t2.engines[0].rx == sent


SHAPES = {"nominal": {}, "fast": dict(one=(8, 33), zero=(34, 7)), "slow": dict(one=(16, 39), zero=(26, 29))}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("cut_units", sweep([5, 40, 80, 100, 300, 700, 1300], 3))
def test_a_receiver_started_mid_message_never_pushes_a_fake_word(cut_units, shape):
    """Started anywhere in the first message (in its start bit, its bits, its ACKs), a monitor
    finds the next start bit (checked low at 1.95 ms, where no data bit in CEC's limits is) and
    pushes the later messages only: never a word made of a message's middle. Bits nominal, and
    at CEC's limits: 2.05 ms with the 0s' low longest and the 1s' shortest, and 2.75 ms."""
    msgs = [msg_levels(b, acks=a, **SHAPES[shape]) for b, a in zip(BLOCKS, ACKED)]
    et, _ = receive(msgs, cut=round((10 + cut_units) * WU * TPC))
    assert et.rx == [w for b in BLOCKS[1:] for w in b]


def test_bad_parameters_are_refused():
    cec = get("cec")
    for kw in (dict(unit=0), dict(unit=3641), dict(blocks=-1), dict(blocks=16), dict(addr=15),
               dict(addr=-1), dict(gap_bits=-1)):
        with pytest.raises(ValueError):
            cec.build(**kw)
    cec.build(unit=3640)


# ------------------------------------------------- limits
@pytest.mark.xfail(strict=True, reason="fixed shape: EOM is checked, not followed (R2-branch)")
def test_limit_a_message_shorter_than_blocks_ends_at_its_eom():
    """A real CEC message ends at its EOM: a 1-block message among 2-block ones would decode."""
    msgs = [msg_levels([0x04, 0x44], acks=[0, 0]), msg_levels([0x04, 0x44, 0x41], acks=[0, 0, 0])]
    et, _ = receive(msgs)
    assert et.rx == [0x04, 0x44, 0x04, 0x44, 0x41]


@pytest.mark.xfail(strict=True, reason="the initiator sends every block whatever the ACKs")
def test_limit_the_initiator_stops_at_a_nak():
    """A real initiator stops a message at a NAK: here it sends all its blocks."""
    perm = (Role.P0, Role.MON)
    t = run_roles(build(), perm, {"init": [0x03, 0x01, 0x02]})
    assert len(t.wire_edges[CEC]) == 2 + 2 * 10



@pytest.mark.xfail(strict=True, reason="the receivers re-anchor on the start bit's rise: its total isn't checked")
def test_limit_a_start_bit_of_3_9_ms_in_all_is_flagged():
    """Low 3.5 ms and high 0.4 ms, each part within CEC's limits, 3.9 ms in all (CEC: 4.3-4.7)."""
    et, _ = receive([msg_levels(b, acks=a, start=(70, 8)) for b, a in zip(BLOCKS, ACKED)])
    assert et.events


def test_bits_of_2_ms_are_taken():
    """Limit: bits 2.0 ms long (CEC's shortest is 2.05 ms) decode with nothing logged: the next
    bit's fall is taken from 1.8 ms on."""
    et, _ = receive([msg_levels(b, acks=a, one=(12, 28), zero=(30, 10)) for b, a in zip(BLOCKS, ACKED)])
    assert not et.events and et.rx == [w for b in BLOCKS for w in b]


@pytest.mark.xfail(strict=True, reason="after the abort two short bits pass for a start bit")
def test_limit_bits_of_1_9_ms_never_make_a_wrong_word():
    """Bits 1.9 ms long are caught (LEVEL, at an ACK's last check), but the receiver then takes
    two of them for a start bit and pushes words made of the message's middle."""
    et, _ = receive([msg_levels(b, acks=a, one=(12, 26), zero=(30, 8)) for b, a in zip(BLOCKS, ACKED)])
    assert et.events[0].kind == "LEVEL"
    assert all(w in [x for b in BLOCKS for x in b] for w in et.rx)
