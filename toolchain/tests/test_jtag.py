"""The JTAG library protocol (emu/protocols/jtag.py): an IDCODE read through the TAP, in every
role assignment, at 2% drift, with no target, and checked on the wire against a reference TAP.

The controller's host pushes 32 TDI bits as two words; the controller walks the TAP to Shift-DR,
shifts 32 bits and returns to Run-Test/Idle. The controller and a monitor push the IDCODE, the
target the TDI bits, each as two 16-bit words, low first."""
import bisect
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.protocols import get, run_roles
from emu.protocols.jtag import DEFAULT_IDCODE, build

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
TCK, TMS, TDI, TDO = 0, 1, 2, 3            # line indices
H = 23                                     # the shortest half period the compiler accepts at 2%
ALL_ONES = [0xFFFF, 0xFFFF]                # what real tools shift in while they read a DR


def words(v):
    return [v & 0xFFFF, v >> 16]


def tdi_words(n=2, seed=1):
    return get("jtag").payload(random.Random(seed), n)["ctl"]


def rx_of(role, tdi, idcode=DEFAULT_IDCODE):
    n = len(tdi) // 2
    return tdi if role == Role.P1 else words(idcode) * n


def assert_clean(t, perm, tdi, idcode=DEFAULT_IDCODE):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == rx_of(role, tdi, idcode), f"engine {i} ({role.name})"


# ---------------------------------------------------------------- a reference TAP on the wire
NEXT = {  # IEEE 1149.1 TAP controller: state -> (next on TMS 0, next on TMS 1)
    "TLR": ("RTI", "TLR"), "RTI": ("RTI", "SelDR"),
    "SelDR": ("CapDR", "SelIR"), "CapDR": ("ShiftDR", "Exit1DR"), "ShiftDR": ("ShiftDR", "Exit1DR"),
    "Exit1DR": ("PauseDR", "UpdDR"), "PauseDR": ("PauseDR", "Exit2DR"), "Exit2DR": ("ShiftDR", "UpdDR"),
    "UpdDR": ("RTI", "SelDR"),
    "SelIR": ("CapIR", "TLR"), "CapIR": ("ShiftIR", "Exit1IR"), "ShiftIR": ("ShiftIR", "Exit1IR"),
    "Exit1IR": ("PauseIR", "UpdIR"), "PauseIR": ("PauseIR", "Exit2IR"), "Exit2IR": ("ShiftIR", "UpdIR"),
    "UpdIR": ("RTI", "SelDR"),
}
SCAN = ["RTI", "SelDR", "CapDR"] + ["ShiftDR"] * 32 + ["Exit1DR", "UpdDR", "RTI"]


def reads(n):
    """The TAP's state after each rise for n reads: the first from power-up (Test-Logic-Reset),
    the others from Run-Test/Idle, where five TMS 1s go through Select-DR and Select-IR first."""
    return (["TLR"] * 5 + SCAN) + (["SelDR", "SelIR", "TLR", "TLR", "TLR"] + SCAN) * (n - 1)


def tap_walk(t, idcode=DEFAULT_IDCODE, setup=2, hold=2):
    """Replay the wire into a reference TAP whose DR is `idcode` after Capture-DR. At each TCK rise
    it takes TMS, TDI and TDO as they were just before it (each stable for `setup` ticks before
    the rise and `hold` after). In Shift-DR it checks that TDO is the DR's bit 0, then shifts TDI
    in. Returns the state after each rise, and the TDO and TDI bits of each DR scan."""
    lv = lambda line, tick: 1 ^ (bisect.bisect_right(t.wire_edges[line], tick) & 1)  # undriven: 1
    rises = [e for e in t.wire_edges[TCK] if lv(TCK, e) == 1]
    state, dr, states, scans = "TLR", 0, [], []
    for r in rises:
        tms, tdi, tdo = (lv(x, r - 1) for x in (TMS, TDI, TDO))
        for x in (TMS, TDI, TDO):
            near = [e for e in t.wire_edges[x] if r - setup <= e < r + hold]
            assert not near, f"line {x} changes at {near}, within setup/hold of the TCK rise at {r}"
        if state == "CapDR":
            dr = idcode
            scans.append(([], []))
        if state == "ShiftDR":
            assert tdo == dr & 1, f"TDO at the rise at {r} isn't the DR's bit 0"
            scans[-1][0].append(tdo)
            scans[-1][1].append(tdi)
            dr = (dr >> 1) | (tdi << 31)
        state = NEXT[state][tms]
        states.append(state)
    assert lv(TCK, t.ticks) == 0, "TCK ends low, its idle level"
    return states, [(sum(b << k for k, b in enumerate(o)), sum(b << k for k, b in enumerate(i))) for o, i in scans]


def test_tap_reference_sees_the_controllers_sequence_and_the_targets_idcode():
    """Two reads with different TDI bits: a real TAP on these wires goes to Test-Logic-Reset, then
    RTI, Shift-DR (32 rises), Exit1-DR, Update-DR, RTI each time; it reads the IDCODE out of TDO and the host's bits
    in on TDI; and no data line moves near a TCK rise."""
    tdi = ALL_ONES + [0x1234, 0xABCD]
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("jtag").build(half_cycles=H), perm, {"ctl": tdi})
    states, scans = tap_walk(t)
    assert states == reads(2)
    assert scans == [(DEFAULT_IDCODE, 0xFFFFFFFF), (DEFAULT_IDCODE, 0xABCD1234)]
    assert_clean(t, perm, tdi)


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_jtag_all_role_permutations(perm):
    tdi = ALL_ONES + tdi_words()
    t = run_roles(get("jtag").build(half_cycles=H), perm, {"ctl": tdi})
    assert t.quiescent
    assert_clean(t, perm, tdi)
    assert tap_walk(t)[0] == reads(len(tdi) // 2)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_jtag_drift_within_tolerance(ctl_fast, phase):
    """The controller 2% faster or slower than the target and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    tdi = tdi_words(n=3, seed=phase)
    t = run_roles(get("jtag").build(half_cycles=H), perm, {"ctl": tdi}, clocks=clocks,
                  phases={1: phase, 2: phase})
    assert_clean(t, perm, tdi)
    states, scans = tap_walk(t, setup=4, hold=4)   # 4 ticks: one engine cycle here
    assert states == reads(3) and [s[0] for s in scans] == [DEFAULT_IDCODE] * 3


def shortest_half(ppm):
    for h in range(2, 80):
        try:
            compile_desc(build(half_cycles=h, tolerance_ppm=ppm))
            return h
        except CompileError:
            pass
    raise AssertionError("no half period compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_jtag_at_tolerance_edge_min_half_period(ctl_fast, perm):
    """Rule cross-check: the shortest half period the compiler accepts at 2% is 23 (T3-latency:
    the target's TDO bit 0 for the last bit must be out before its rise, after the untimed work
    between the XFERs) and runs clean with the full 2% drift at every sub-cycle phase, in every
    role assignment."""
    h = shortest_half(20000)
    assert h == H
    ctl = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
    clocks = {i: fast if i == ctl else slow for i in range(3)}
    for phase in range(4):
        tdi = tdi_words(n=2, seed=phase)
        t = run_roles(get("jtag").build(half_cycles=h), perm, {"ctl": tdi}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != ctl})
        assert_clean(t, perm, tdi)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P1)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_jtag_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0. With no target TDO
    floats high, so the controller and a monitor read all 1s, as real tools do on an empty chain;
    with no controller nothing moves."""
    tdi = tdi_words(n=2)
    t = run_roles(get("jtag").build(half_cycles=H), perm, {"ctl": tdi}, phases={1: 1})
    assert t.quiescent
    if Role.P0 not in perm:
        assert all(not et.rx and not et.events for et in t.engines)
    elif Role.P1 not in perm:
        assert_clean(t, perm, tdi, idcode=0xFFFFFFFF)
    else:
        assert_clean(t, perm, tdi)


def test_jtag_at_a_real_clock_rate():
    """500 kHz TCK at 40 MHz (H = 40, the default), with 2% drift, and an IDCODE with every byte
    different."""
    perm = (Role.P0, Role.P1, Role.MON)
    idcode = 0x12345679
    tdi = ALL_ONES
    t = run_roles(get("jtag").build(idcode=idcode), perm, {"ctl": tdi}, clocks={1: (49, 50), 2: (49, 50)},
                  phases={1: 1, 2: 1})
    assert_clean(t, perm, tdi, idcode)
    assert tap_walk(t, idcode)[1] == [(idcode, 0xFFFFFFFF)]


def test_an_idcode_needs_bit_0_set():
    with pytest.raises(ValueError, match="bit 0"):
        build(idcode=0x4BA00476)


def test_every_jtag_space_point_compiles():
    spec = get("jtag")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
