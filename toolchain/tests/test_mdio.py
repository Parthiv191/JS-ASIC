"""The MDIO library protocol (emu/protocols/mdio.py): Clause 22 register reads and writes, in every
role assignment, at 2% drift, to absent and other PHYs, and decoded off the wire as Clause 22
says a device samples it: on MDC's rise.

A read: the STA's host pushes the 14-bit header; the PHY answers with the turnaround and its
register value. A write: the header, then the data. The STA pushes what it read, the PHY (when
addressed) the header and any written data, a monitor the header and the data."""
import bisect
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import EDGE_LAT, Role
from emu.protocols import get, run_roles
from emu.protocols.mdio import build, header

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
TICKS = 4                                  # ticks per engine cycle at BASE
MDC, MDIO = 0, 1                           # line indices
SHORTEST = {"read": 19, "write": 17}       # the shortest half periods the compiler accepts at 2%
H = SHORTEST["read"]
PHY, VALUE = 1, 0x1622                     # the library PHY's defaults


def frames(op, n=4, seed=1):
    """`n` frames, every other one to another PHY (2), which nobody answers."""
    rng = random.Random(seed)
    out = []
    for k in range(n):
        phy, reg = (PHY if k % 2 == 0 else 2), rng.randrange(32)
        out.append((phy, reg, rng.randrange(1 << 16)))
    return out


def host_words(op, fr):
    return [w for phy, reg, v in fr for w in [header(op, phy, reg)] + ([v] if op == "write" else [])]


def rx_of(role, op, fr, present=True):
    out = []
    for phy, reg, v in fr:
        mine, h = present and phy == PHY, header(op, phy, reg)
        if op == "read":
            data = VALUE if mine else 0xFFFF
            out += {Role.P0: [data], Role.P1: [h] if mine else [], Role.MON: [h, data]}[role]
        else:
            out += {Role.P0: [], Role.P1: [h, v] if mine else [], Role.MON: [h, v]}[role]
    return out


def assert_clean(t, perm, op, fr, present=True):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == rx_of(role, op, fr, present), f"engine {i} ({role.name})"


def run(op, perm, fr, h=H, **kw):
    return run_roles(get("mdio").build(op=op, half_cycles=h), perm, {"sta": host_words(op, fr)}, **kw)


# ---------------------------------------------------------------- the wire, as a device samples it
def level(t, line, tick):
    return 1 ^ (bisect.bisect_right(t.wire_edges[line], tick) & 1)   # undriven: 1


def clause22(t, guard=TICKS):
    """Clause 22 frames decoded off the wire, written from the standard and not from the library:
    MDIO sampled on each MDC rise, where it must not move for `guard` ticks either side (setup and
    hold: Clause 22 asks 10 ns, a quarter of a 40 MHz cycle); a frame is 32 or more 1s, then ST
    01. Returns (op bits, PHY address, register, turnaround bits, data) for each frame."""
    rises = [e for e in t.wire_edges[MDC] if level(t, MDC, e) == 1]
    for r in rises:
        near = [e for e in t.wire_edges[MDIO] if r - guard <= e <= r + guard]
        assert not near, f"MDIO moves at {near}, within {guard} ticks of the MDC rise at {r}"
    bits = [level(t, MDIO, r) for r in rises]
    num = lambda bs: sum(b << (len(bs) - 1 - k) for k, b in enumerate(bs))
    out, ones, i = [], 0, 0
    while i < len(bits):
        if bits[i]:
            ones, i = ones + 1, i + 1
            continue
        assert ones >= 32 and i + 32 <= len(bits) and bits[i + 1] == 1, f"no preamble and ST at rise {i}"
        f = bits[i:i + 32]
        out.append((f[2:4], num(f[4:9]), num(f[9:14]), f[14:16], num(f[16:32])))
        ones, i = 0, i + 32
    return out


def expected_frames(op, fr, present=True):
    want = []
    for phy, reg, v in fr:
        if op == "write":
            want.append(([0, 1], phy, reg, [1, 0], v))
        elif present and phy == PHY:
            want.append(([1, 0], phy, reg, [1, 0], VALUE))   # the turnaround: released, then 0
        else:
            want.append(([1, 0], phy, reg, [1, 1], 0xFFFF))  # nobody answers: MDIO stays released
    return want


@pytest.mark.parametrize("op", ["read", "write"])
def test_on_the_wire_frames_are_clause_22_sampled_on_mdc_rises(op):
    """Preamble, ST, OP, addresses, turnaround and data, MSB first, as a real PHY or STA reads
    them on MDC's rises: what the STA sends, the library PHY's answer, and a released MDIO for a
    PHY nobody answers."""
    fr = frames(op)
    t = run(op, (Role.P0, Role.P1, Role.MON), fr, h=25)
    assert clause22(t) == expected_frames(op, fr)
    assert len([e for e in t.wire_edges[MDC] if level(t, MDC, e) == 1]) == 64 * len(fr)


@pytest.mark.parametrize("ldelay", [0, 2, 12])
def test_the_phy_answers_after_the_fall(ldelay):
    """The library PHY's turnaround 0 goes out max(EDGE_LAT, ldelay) cycles after MDC falls, the
    delay its Limits give: in time for an STA that samples on the next rise, not within the
    300 ns of the rise Clause 22 asks of a PHY."""
    fr = [(PHY, 3, 0)]
    t = run_roles(get("mdio").build(op="read", half_cycles=25, ldelay=ldelay), (Role.P0, Role.P1),
                  {"sta": host_words("read", fr)}, clocks={0: BASE, 1: BASE})
    assert clause22(t) == expected_frames("read", fr)
    # MDC's falls, after its start-up drive to idle: falls[k] follows rise k + 1
    falls = [e for e in t.wire_edges[MDC] if level(t, MDC, e) == 0][1:]
    released = falls[46]                 # the 47th rise's fall: the turnaround's released bit
    ta0 = next(e for e in t.wire_edges[MDIO] if e > released and level(t, MDIO, e) == 0)
    assert ta0 - released == max(EDGE_LAT, ldelay) * TICKS


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_mdio_all_role_permutations(perm, op):
    fr = frames(op)
    t = run(op, perm, fr)
    assert t.quiescent
    assert_clean(t, perm, op, fr)


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("sta_fast", [True, False], ids=["sta-fast", "sta-slow"])
def test_mdio_drift_within_tolerance(sta_fast, phase, op):
    """The STA 2% faster or slower than the PHY and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if sta_fast else {0: SLOW, 1: BASE, 2: BASE}
    fr = frames(op, seed=phase)
    t = run(op, perm, fr, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, perm, op, fr)
    assert clause22(t) == expected_frames(op, fr)


def shortest_half(op, ppm):
    for h in range(2, 80):
        try:
            compile_desc(build(op=op, half_cycles=h, tolerance_ppm=ppm))
            return h
        except CompileError:
            pass
    raise AssertionError("no half period compiles")


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_mdio_at_tolerance_edge_min_half_period(perm, op):
    """Rule cross-check: at 2% the compiler accepts MDC half periods from 19 cycles for a read and
    17 for a write (T5-watch: the PHY and a monitor push at a frame's end, before the next
    preamble's first edge, which this library's STA makes a half period after the last frame's
    last one; a read has more to push there, as the gaps between the STA's XFERs hold only the
    PHY's own work, for a 2.5 MHz STA's sake, tests/test_heldout.py), and they run clean with the
    full 2% drift at every sub-cycle phase, in every role assignment."""
    h = shortest_half(op, 20000)
    assert h == SHORTEST[op]
    sta = perm.index(Role.P0)
    for sta_fast, phase in itertools.product((True, False), range(4)):
        fast, slow = (BASE, SLOW) if sta_fast else (SLOW, BASE)
        clocks = {i: fast if i == sta else slow for i in range(3)}
        fr = frames(op, n=2, seed=phase)
        t = run(op, perm, fr, h=h, clocks=clocks, phases={i: phase for i in range(3) if i != sta})
        assert_clean(t, perm, op, fr)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P1)]


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_mdio_on_chip_engine_1_one_clk_behind(perm, op):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. With no PHY on
    the bus MDIO stays released, so a read gets 0xFFFF; with no STA nothing moves."""
    fr = frames(op)
    t = run(op, perm, fr, phases={1: 1})
    assert t.quiescent
    if Role.P0 not in perm:
        assert all(not et.rx and not et.events for et in t.engines)
    else:
        assert_clean(t, perm, op, fr, present=Role.P1 in perm)


def test_mdio_at_a_real_clock_rate():
    """800 kHz MDC at 40 MHz (H = 25, the default), with 2% drift: a write, then a read."""
    perm = (Role.P0, Role.P1, Role.MON)
    for op in ("write", "read"):
        fr = frames(op, n=2)
        t = run(op, perm, fr, h=25, clocks={1: (49, 50), 2: (49, 50)}, phases={1: 1, 2: 1})
        assert_clean(t, perm, op, fr)
        assert clause22(t, guard=1) == expected_frames(op, fr)


def test_bad_parameters():
    with pytest.raises(ValueError, match="op"):
        build(op="modify")
    with pytest.raises(ValueError, match="5 bits"):
        build(phy=32)


def test_every_mdio_space_point_compiles():
    spec = get("mdio")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
