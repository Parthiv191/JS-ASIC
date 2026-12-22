"""The SWD library protocol (emu/protocols/swd.py): ADIv5 SW-DP reads and writes in every role
assignment, at 2% drift, with malformed requests and corrupted data, and decoded off the wire as
ADIv5 has a target and a host sample it: on SWCLK's rises.

The host's host pushes a request byte, then for a write the data as two words. Every party
pushes each packet as it was on the wire: the request, the data's two halves and a status word
(the ACK as read, | 8 for a bad data parity)."""
import bisect
import itertools
import random

import pytest

from emu.compiler import compile_desc
from emu.isa import EDGE_LAT, Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.swd import ACK_NONE, ACK_OK, DEFAULT_IDCODE, SWITCH, build, parity, request

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

SWCLK, SWDIO = 0, 1                        # line indices
H = 15                                     # the shortest half period the compiler accepts at 2%
LDELAY = 2                                 # the library's default
PERR = 8                                   # status: the parity bit isn't the data's parity
ALL = (Role.P0, Role.P1, Role.MON)


def accesses(op, n=4, seed=1):
    """`n` well-formed (request, low, high) for `op`, over the DP and AP and every address."""
    rng = random.Random(seed)
    return [(request(rng.randrange(2), int(op == "read"), rng.choice((0, 4, 8, 12))),
             rng.randrange(1 << 16), rng.randrange(1 << 16)) for _ in range(n)]


def host_words(op, acc):
    return [w for req, lo, hi in acc for w in [req] + ([lo, hi] if op == "write" else [])]


def well_formed(op, req):
    """ADIv5's request, from the spec: Start 1, Stop 0, Park 1, even parity over APnDP, RnW, A2,
    A3 and the parity bit; and RnW as this target's op."""
    bit = lambda k: req >> k & 1
    return (bit(0) == 1 and bit(6) == 0 and bit(7) == 1 and bit(2) == int(op == "read")
            and (bit(1) ^ bit(2) ^ bit(3) ^ bit(4) ^ bit(5)) == 0)


def records(op, acc, value=DEFAULT_IDCODE, target=True):
    """What every party pushes: each packet as the wire carried it."""
    out = []
    for req, lo, hi in acc:
        answered = target and well_formed(op, req)
        if op == "read":
            out += [req, value & 0xFFFF, value >> 16, ACK_OK] if answered else [req, 0xFFFF, 0xFFFF, ACK_NONE | PERR]
        else:
            out += [req, lo, hi, ACK_OK if answered else ACK_NONE]
    return out


def assert_clean(t, perm, op, acc, value=DEFAULT_IDCODE, target=True):
    assert not t.contention
    want = records(op, acc, value, target)
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == want, f"engine {i} ({role.name})"


def run(op, perm, acc, h=H, **kw):
    params = {k: kw.pop(k) for k in ("value", "idle", "ldelay", "switch") if k in kw}
    return run_roles(build(op=op, half_cycles=h, **params), perm, {"host": host_words(op, acc)}, **kw)


# ---------------------------------------------------------------- the wire, as ADIv5 samples it
def level(t, line, tick):
    return 1 ^ (bisect.bisect_right(t.wire_edges[line], tick) & 1)   # undriven: 1


def rises(t):
    return [e for e in t.wire_edges[SWCLK] if level(t, SWCLK, e) == 1]


def lsb(bs):
    return sum(b << k for k, b in enumerate(bs))


def swd_bits(t, ldelay=LDELAY, tpc=1):
    """SWDIO sampled at each SWCLK rise, as ADIv5 has a target read the host's bits and a host
    read the target's: element k is the bit driven after rise k + 1 (the first rise samples the
    idle line). Each SWDIO edge must come just after a rise: the host's `ldelay` cycles after it,
    the target's once it has seen it (EDGE_LAT), never near a fall. `tpc` is ticks per engine
    cycle; the bound has a cycle's slack for drift and phase."""
    rs = rises(t)
    late = (max(EDGE_LAT, ldelay) + 2) * tpc
    for e in t.wire_edges[SWDIO]:
        r = rs[bisect.bisect_left(rs, e) - 1]
        assert 1 <= e - r <= late, f"SWDIO moves at {e}, {e - r} ticks after the SWCLK rise at {r}"
    return [level(t, SWDIO, r) for r in rs[1:]] + [level(t, SWDIO, t.ticks)]


def start_up(switch=True, idle=2):
    """Line reset, the JTAG-to-SWD switch and a second line reset, then idle cycles."""
    return [1] * 64 + ([SWITCH >> k & 1 for k in range(16)] + [1] * 64 if switch else []) + [0] * max(2, idle)


def packets(bits, op, switch=True, idle=2):
    """ADIv5 packets, decoded from the spec and not from the library: (request, turnaround, ACK,
    data, parity, turnaround) each, after the start-up. Also each bit's driver: 'host', 'target'
    or None (a turnaround), for the drive checks."""
    pre = start_up(switch, idle)
    assert bits[:len(pre)] == pre, "no line reset, switch and idle cycles first"
    out, who, i = [], ["host"] * len(pre), len(pre)
    while i < len(bits):
        f = bits[i:i + 46 + idle]
        assert len(f) == 46 + idle, f"a packet cut short at bit {i}"
        if op == "read":
            out.append((lsb(f[:8]), f[8], lsb(f[9:12]), lsb(f[12:44]), f[44], f[45]))
            who += ["host"] * 8 + [None] + ["target"] * 36 + [None]
        else:
            out.append((lsb(f[:8]), f[8], lsb(f[9:12]), lsb(f[13:45]), f[45], f[12]))
            who += ["host"] * 8 + [None] + ["target"] * 3 + [None] + ["host"] * 33
        assert f[46:] == [0] * idle, f"no idle cycles after the packet at bit {i}"
        who += ["host"] * idle
        i += 46 + idle
    return out, who


def expected_packets(op, acc, value=DEFAULT_IDCODE, target=True):
    want = []
    for req, lo, hi in acc:
        answered = target and well_formed(op, req)
        if op == "read":
            data = value if answered else 0xFFFFFFFF
            want.append((req, 1, ACK_OK if answered else ACK_NONE, data, parity(data) if answered else 1, 1))
        else:
            data = hi << 16 | lo
            want.append((req, 1, ACK_OK if answered else ACK_NONE, data, parity(data), 1))
    return want


def assert_drivers(t, perm, who, ldelay=LDELAY, tpc=1):
    """Who pulls SWDIO low, bit by bit, away from the rise that launched the bit (where the last
    bit's driver may still be letting go): only that bit's sender. In a turnaround nobody; a
    monitor never."""
    rs = rises(t)
    settle = (max(EDGE_LAT, ldelay) + 2) * tpc
    party = {Role.P0: "host", Role.P1: "target", Role.MON: "mon"}
    for i, role in enumerate(perm):
        for tick, drive in enumerate(t.engines[i].drives[:t.ticks]):
            if drive[SWDIO] != 0:
                continue
            k = bisect.bisect_left(rs, tick) - 1       # the last rise before `tick`
            if k < 0 or tick - rs[k] <= settle:
                continue
            assert who[k] == party[role], f"{role.name} pulls SWDIO low at {tick}, in bit {k} ({who[k]}'s)"


@pytest.mark.parametrize("op", ["read", "write"])
def test_on_the_wire_packets_are_adiv5_sampled_on_swclk_rises(op):
    """Request, ACK, data and parity, LSB first, as a real target or host samples them on SWCLK's
    rises, after the line reset and the JTAG-to-SWD switch; and in each turnaround nobody drives
    SWDIO, as ADIv5 asks: the host lets go before the target's ACK, and the target after its ACK
    (write) or its parity bit (read)."""
    acc = accesses(op)
    t = run(op, ALL, acc, h=20)
    assert_clean(t, ALL, op, acc)
    got, who = packets(swd_bits(t), op)
    assert got == expected_packets(op, acc)
    assert_drivers(t, ALL, who)
    assert len(rises(t)) == len(start_up()) + 48 * len(acc)


def test_requests_are_adiv5s():
    """The request bytes ADIv5 debuggers send: IDCODE read 0xA5, ABORT write 0x81, SELECT write
    0xB1, RDBUFF read 0xBD."""
    assert [request(0, 1, 0), request(0, 0, 0), request(0, 0, 8), request(0, 1, 12)] == [0xA5, 0x81, 0xB1, 0xBD]
    assert all(well_formed("read", request(a, 1, r)) for a in (0, 1) for r in (0, 4, 8, 12))


@pytest.mark.parametrize("switch,idle", [(True, 1), (False, 2), (False, 16)])
def test_start_up_and_idle_cycles(switch, idle):
    """Without the JTAG-to-SWD switch only the line reset comes first; `idle` cycles follow each
    packet (at least 2 after the start-up, as ADIv5 asks after a line reset)."""
    acc = accesses("write", n=2)
    t = run("write", ALL, acc, h=20, switch=switch, idle=idle)
    assert_clean(t, ALL, "write", acc)
    got, who = packets(swd_bits(t), "write", switch, idle)
    assert got == expected_packets("write", acc)
    assert_drivers(t, ALL, who)


@pytest.mark.parametrize("ldelay", [1, 2, 8])
def test_the_host_changes_swdio_ldelay_after_the_rise(ldelay):
    """The host's bits go out `ldelay` cycles after the rise that launches them (the hold a target
    sampling on the next rise gets); the target's when it has seen the rise (EDGE_LAT), or
    `ldelay` after it if that's later."""
    acc = accesses("write", n=1)
    t = run("write", ALL, acc, h=20, ldelay=ldelay)
    rs = rises(t)
    bits = swd_bits(t, ldelay)
    _, who = packets(bits, "write")
    for e in t.wire_edges[SWDIO]:
        k = bisect.bisect_left(rs, e) - 1
        if who[k] == "host":
            assert e - rs[k] == ldelay, f"edge at {e}"
        elif who[k] == "target":
            assert e - rs[k] == max(EDGE_LAT, ldelay), f"edge at {e}"


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_swd_all_role_permutations(perm, op):
    acc = accesses(op)
    t = run(op, perm, acc)
    assert t.quiescent
    assert_clean(t, perm, op, acc)


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("host_fast", [True, False], ids=["host-fast", "host-slow"])
def test_swd_drift_within_tolerance(host_fast, phase, op):
    """The host 2% faster or slower than the target and the monitor, at sub-cycle phases."""
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if host_fast else {0: SLOW, 1: BASE, 2: BASE}
    acc = accesses(op, seed=phase)
    t = run(op, ALL, acc, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, ALL, op, acc)
    got, who = packets(swd_bits(t, tpc=4), op)
    assert got == expected_packets(op, acc)
    assert_drivers(t, ALL, who, tpc=4)


def shortest_half(op, ppm):
    return shortest(lambda h: build(op=op, half_cycles=h, tolerance_ppm=ppm), 2, 80, "half period")


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_swd_at_tolerance_edge_min_half_period(perm, op):
    """Rule cross-check: at 2% the compiler accepts SWCLK half periods from 15 cycles (T5-watch:
    the target's request check and the parity fold and pushes, up to six instructions between
    two of the host's XFERs), and they run clean with the full 2% drift at every sub-cycle phase,
    in every role assignment, with a malformed request among them."""
    assert shortest_half(op, 20000) == H
    host = perm.index(Role.P0)
    for host_fast, phase in itertools.product((True, False), sweep(range(4), 2)):
        fast, slow = (BASE, SLOW) if host_fast else (SLOW, BASE)
        clocks = {i: fast if i == host else slow for i in range(3)}
        acc = accesses(op, n=2, seed=phase)
        acc.insert(1, (acc[0][0] ^ 0x20, 0x0F0F, 0xF0F0))   # a bad parity: no answer
        t = run(op, perm, acc, clocks=clocks, phases={i: phase for i in range(3) if i != host})
        assert_clean(t, perm, op, acc)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P1)]


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_swd_on_chip_engine_1_one_clk_behind(perm, op):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. With no target
    SWDIO stays released, so the ACK reads 0b111 and a read's data all 1s with a parity error;
    with no host nothing moves."""
    acc = accesses(op)
    t = run(op, perm, acc, phases={1: 1})
    assert t.quiescent
    if Role.P0 not in perm:
        assert all(not et.rx and not et.events for et in t.engines)
    else:
        assert_clean(t, perm, op, acc, target=Role.P1 in perm)


BAD = {"parity": 0x20, "start": 0x01, "stop": 0x40, "park": 0x80, "rnw": 0x24}   # bits flipped (RnW: and parity)


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("flip", BAD, ids=str)
def test_a_malformed_request_gets_no_answer(flip, op):
    """A request with a bad parity, Start, Stop or Park bit, or the other op's RnW (parity kept
    even), is a protocol error: the target leaves SWDIO released for the packet, so every party
    reads ACK 0b111 (and a read's data all 1s, which fail their parity), and it answers the next
    request."""
    acc = accesses(op, n=3)
    acc[1] = (acc[1][0] ^ BAD[flip], *acc[1][1:])
    assert not well_formed(op, acc[1][0])
    t = run(op, ALL, acc, h=20)
    assert_clean(t, ALL, op, acc)
    got, who = packets(swd_bits(t), op)
    assert [p[2] for p in got] == [ACK_OK, ACK_NONE, ACK_OK]
    assert got == expected_packets(op, acc)
    assert_drivers(t, ALL, who)


def data_bit_tick(t, op, k, n_packet=0, idle=2):
    """The tick of the middle of data bit `k` of packet `n_packet`: where everyone samples it."""
    first = len(start_up(idle=idle)) + n_packet * (46 + idle) + (12 if op == "read" else 13) + k
    rs = rises(t)
    return (rs[first] + rs[first + 1]) // 2


@pytest.mark.parametrize("op", ["read", "write"])
def test_a_corrupted_data_bit_is_flagged_by_its_parity(op):
    """Something else pulls SWDIO low across a 1 of the data (bit 2 of the low half): every party
    reads the 0, and every one flags the parity, the receiver (the host for a read, the target
    for a write) and a monitor alike."""
    value = 0x2BA01477
    acc = [(request(0, int(op == "read"), 0), 0x000F, 0x1234), (request(1, int(op == "read"), 4), 0x5555, 0xAAAA)]
    clean = run(op, ALL, acc, h=20, value=value)
    tick = data_bit_tick(clean, op, 2)
    t = run(op, ALL, acc, h=20, value=value, glitches=[Glitch(SWDIO, tick - 8, 16, 0)])
    want = records(op, acc, value)
    want[1] &= ~0x4
    want[3] |= PERR
    for i, role in enumerate(ALL):
        assert not t.engines[i].events, role.name
        assert t.engines[i].rx == want, role.name


@pytest.mark.parametrize("value", [0, 0xFFFFFFFF])
def test_all_zero_and_all_one_reads(value):
    """No data edges at all: the target's 0s run on from its ACK, its 1s are SWDIO released."""
    acc = accesses("read", n=2)
    t = run("read", ALL, acc, h=20, value=value)
    assert_clean(t, ALL, "read", acc, value=value)
    assert packets(swd_bits(t), "read")[0] == expected_packets("read", acc, value=value)


def test_all_zero_and_all_one_writes():
    acc = [(request(0, 0, 8), 0, 0), (request(1, 0, 12), 0xFFFF, 0xFFFF), (request(0, 0, 4), 0xFFFF, 0)]
    t = run("write", ALL, acc, h=20)
    assert_clean(t, ALL, "write", acc)
    assert packets(swd_bits(t), "write")[0] == expected_packets("write", acc)


@pytest.mark.parametrize("op", ["read", "write"])
def test_at_a_real_clock_rate(op):
    """1 MHz SWCLK (the default, H = 20), the target and the monitor 2% slow."""
    acc = accesses(op, n=3)
    t = run(op, ALL, acc, h=20, clocks={1: (49, 50), 2: (49, 50)}, phases={1: 1, 2: 1})
    assert_clean(t, ALL, op, acc)
    assert packets(swd_bits(t, tpc=2), op)[0] == expected_packets(op, acc)


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="documented limit (swd.py): the host clocks every packet whole; after no answer a real "
                          "host stops at the ACK and resets the line")
def test_the_host_stops_after_no_answer():
    acc = [(request(0, 1, 0) ^ 0x20, 0, 0)]
    t = run("read", ALL, acc, h=20)
    assert len(rises(t)) <= len(start_up()) + 12


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="documented limit (swd.py): the target counts SWCLK rises, so it needs the host's "
                          "number of idle cycles between packets")
def test_a_target_takes_any_number_of_idle_cycles():
    acc = accesses("read", n=2)
    host, target = compile_desc(build(op="read", half_cycles=20, idle=2)), compile_desc(build(op="read", half_cycles=20, idle=3))
    s = System([EngineSpec(host, Role.P0), EngineSpec(target, Role.P1)])
    s.host_push(0, host_words("read", acc))
    t = s.run(500_000)
    assert t.engines[0].rx == records("read", acc)


def test_payload_is_well_formed():
    for op in ("read", "write"):
        words = get("swd").payload(random.Random(3), 5, op=op)["host"]
        reqs = words if op == "read" else words[::3]
        assert len(reqs) == 5 and all(well_formed(op, r) for r in reqs)


def test_bad_parameters():
    with pytest.raises(ValueError, match="op"):
        build(op="modify")
    with pytest.raises(ValueError, match="32 bits"):
        build(value=1 << 32)
    with pytest.raises(ValueError, match="idle"):
        build(idle=0)
    with pytest.raises(ValueError, match="ldelay"):
        build(ldelay=0)
    with pytest.raises(ValueError, match="address"):
        request(0, 1, 2)
