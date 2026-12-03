"""The MDIO library protocol (emu/protocols/mdio.py): Clause 22 register reads and writes, in every
role assignment, at 2% drift, to absent and other PHYs, and checked on the wire as a real device
samples it (on MDC's rise).

A read: the STA's host pushes the 14 header bits; the PHY answers with the turnaround and its
register value. A write: the header with its turnaround, then the data. The STA pushes what it
read, the PHY (when addressed) the register number and any written data, a monitor the header
and the data."""
import bisect
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.protocols import get, run_roles
from emu.protocols.mdio import build, read_header, write_header

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
MDC, MDIO = 0, 1                           # line indices
H = 21                                     # the shortest half period the compiler accepts at 2%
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
    return [w for phy, reg, v in fr
            for w in ([read_header(phy, reg)] if op == "read" else [write_header(phy, reg), v])]


def rx_of(role, op, fr, present=True):
    out = []
    for phy, reg, v in fr:
        mine = present and phy == PHY
        if op == "read":
            data = VALUE if mine else 0xFFFF
            out += {Role.P0: [data], Role.P1: [reg] if mine else [], Role.MON: [read_header(phy, reg), data]}[role]
        else:
            out += {Role.P0: [], Role.P1: [reg, v] if mine else [], Role.MON: [write_header(phy, reg), v]}[role]
    return out


def assert_clean(t, perm, op, fr, present=True):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == rx_of(role, op, fr, present), f"engine {i} ({role.name})"


def run(op, perm, fr, h=H, **kw):
    return run_roles(get("mdio").build(op=op, half_cycles=h), perm, {"sta": host_words(op, fr)}, **kw)


# ---------------------------------------------------------------- the wire, as a device samples it
def wire_frames(t, hold=1):
    """MDIO decoded from the wire: each bit as it reads at MDC's fall. Every MDIO edge must come
    at least `hold` ticks after a rise and before the fall that follows it, so MDIO holds each bit
    from that fall through the next rise, where a real device samples it. Returns the frames,
    split at idle gaps longer than a bit, as bit lists."""
    lv = lambda line, tick: 1 ^ (bisect.bisect_right(t.wire_edges[line], tick) & 1)  # undriven: 1
    rises = [e for e in t.wire_edges[MDC] if lv(MDC, e) == 1]
    # MDC's falls after its first rise: before RUN the pin reads 1 (undriven), and its first edge
    # is the start-up drive to idle (isa §2), not a bit
    falls = [e for e in t.wire_edges[MDC] if lv(MDC, e) == 0 and e > rises[0]]
    for e in t.wire_edges[MDIO]:
        k = bisect.bisect_right(rises, e) - 1
        assert k >= 0, f"an MDIO edge at {e} before the first MDC rise"
        nxt = falls[bisect.bisect_right(falls, rises[k])] if bisect.bisect_right(falls, rises[k]) < len(falls) else None
        assert e >= rises[k] + hold and (nxt is None or e < nxt), \
            f"MDIO moves at {e}: not between {hold} tick(s) after the rise at {rises[k]} and the next fall"
    out, last = [], None
    for f in falls:
        if last is None or f - last > 4 * max(1, (falls[1] - falls[0]) if len(falls) > 1 else 1):
            out.append([])
        out[-1].append(lv(MDIO, f))
        last = f
    return out


def bits(v, n):
    return [(v >> (n - 1 - k)) & 1 for k in range(n)]


def test_on_the_wire_a_read_and_a_write_look_as_clause_22_says():
    """Preamble, ST, OP, addresses, turnaround and data, MSB first, bit by bit on the wire."""
    for op, v in (("read", VALUE), ("write", 0xBEEF)):
        fr = [(PHY, 3, v)]
        t = run(op, (Role.P0, Role.P1, Role.MON), fr, h=25)
        (got,) = wire_frames(t)
        op_bits = [1, 0] if op == "read" else [0, 1]
        want = [1] * 32 + [0, 1] + op_bits + bits(PHY, 5) + bits(3, 5)
        want += ([1, 0] if op == "read" else [1, 0]) + bits(v, 16)   # the turnaround: Z 0, or 1 0
        assert got == want, op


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
    """Rule cross-check: at 2% the compiler accepts MDC half periods from 21 cycles for a read and
    a write (T5-watch: the PHY decodes the header between two XFERs, and pushes at the frame's
    end, before the next preamble's first edge), and they run clean with the full 2% drift at
    every sub-cycle phase, in every role assignment."""
    h = shortest_half(op, 20000)
    assert h == H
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
