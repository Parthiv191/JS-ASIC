"""The HD44780 library protocol (emu/protocols/hd44780.py): a controller writing commands and
characters to a character LCD over the 4-bit bus, in every role assignment, at 2% drift, and
against what the wire shows at each fall of E.

The controller's host pushes (RS << 8) | byte words; each goes as two nibbles. The LCD and a
monitor push the same word."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.protocols import get, run_roles
from emu.protocols.hd44780 import RS

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
LINE = {"rs": 0, "e": 1, "d4": 2, "d5": 3, "d6": 4, "d7": 5}
GAP = 200                                   # a short gap between bytes keeps the runs fast
# the 4-bit start-up as two commands, function set (2 lines), display on, clear, then "Hi~", 0xFF
INIT = [0x33, 0x32, 0x28, 0x0C, 0x01, RS | 0x48, RS | 0x69, RS | 0x7E, RS | 0xFF]


def words(n=6, seed=1):
    return get("hd44780").payload(random.Random(seed), n)["ctl"]


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


def level(edges, t):
    """A line's level just before tick t: the pull-up (1) until its first edge, the controller's
    start-up drive to idle 0, then each edge toggles it."""
    return 1 ^ (sum(1 for x in edges if x < t) & 1)


def latched(trace):
    """What an LCD latches: RS and D7-D4 at each fall of E, read off the wire, two nibbles a word."""
    e = trace.wire_edges[LINE["e"]]
    falls = e[2::2]                 # e[0] is E's start-up fall, then rise, fall, ...
    nibbles = [(level(trace.wire_edges[LINE["rs"]], f),
                sum(level(trace.wire_edges[LINE[f"d{4 + k}"]], f) << k for k in range(4))) for f in falls]
    assert len(nibbles) % 2 == 0
    return [rs_h << 8 | hi << 4 | lo for (rs_h, hi), (rs_l, lo) in zip(nibbles[0::2], nibbles[1::2])
            if rs_h == rs_l]


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_hd44780_all_role_permutations(perm):
    t = run_roles(get("hd44780").build(gap=GAP), perm, {"ctl": INIT})
    assert t.quiescent
    assert_clean(t, perm, INIT)


def test_hd44780_the_wire_carries_each_word_at_the_falls_of_e():
    """An oracle apart from the engines: read RS and D4-D7 off the wire at each fall of E. Every
    word arrives as its high nibble, then its low one, with RS steady across both, and E is high
    for at least 450 ns and cycles in at least 1000 ns at 40 MHz."""
    data = INIT + words()
    t = run_roles(get("hd44780").build(), (Role.P0,), {"ctl": data}, max_ticks=200_000)
    assert latched(t) == data
    e = t.wire_edges[LINE["e"]][1:]
    highs = [b - a for a, b in zip(e[0::2], e[1::2])]
    periods = [b - a for a, b in zip(e[0::2], e[2::2])]
    assert min(highs) * 25 >= 450 and min(periods) * 25 >= 1000


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_hd44780_drift_within_tolerance(ctl_fast, phase):
    """The controller 2% faster or slower than the LCD and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = words(seed=phase)
    t = run_roles(get("hd44780").build(gap=GAP), perm, {"ctl": data}, clocks=clocks,
                  phases={1: phase, 2: phase})
    assert_clean(t, perm, data)


def shortest_pulse(ppm):
    for p in range(1, 60):
        try:
            compile_desc(get("hd44780").build(pulse=p, gap=GAP, tolerance_ppm=ppm))
            return p
        except CompileError:
            pass
    raise AssertionError("no pulse compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_hd44780_shortest_pulse_runs_clean_at_2pct(ctl_fast, perm):
    """Rule cross-check: at 2% the shortest E pulse the compiler accepts is 15 cycles (T5-watch:
    the LCD's five RAW GETs must end before it watches for E's fall), and it runs clean with the
    full 2% drift at every sub-cycle phase, in every role assignment. The lows have no rule: the
    COND RISEs have no maximum, so a controller late with its RAW SETs makes no OVERRUN."""
    p = shortest_pulse(20000)
    assert p == 15
    ctl = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
    clocks = {i: fast if i == ctl else slow for i in range(3)}
    for phase in range(4):
        data = words(n=3, seed=phase)
        t = run_roles(get("hd44780").build(pulse=p, gap=GAP), perm, {"ctl": data}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != ctl})
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_hd44780_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    t = run_roles(get("hd44780").build(pulse=15, gap=GAP), perm, {"ctl": INIT}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, INIT)


def test_hd44780_at_40mhz_with_drift():
    """The sign-off clock's defaults (500 ns pulses, 40 µs between bytes), the LCD and the
    monitor 2% slow."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("hd44780").build(), perm, {"ctl": INIT}, clocks={1: (49, 50), 2: (49, 50)},
                  phases={1: 1, 2: 1}, max_ticks=200_000)
    assert_clean(t, perm, INIT)


def test_hd44780_only_the_low_nine_bits_of_a_host_word_reach_the_wire():
    """A host word above 0x1FF: the controller sends RS and the byte, and drops the rest."""
    perm = (Role.P0, Role.P1)
    t = run_roles(get("hd44780").build(gap=GAP), perm, {"ctl": [0xFF41, 0x0242]})
    assert_clean(t, perm, [RS | 0x41, 0x42])


def test_every_hd44780_space_point_compiles():
    spec = get("hd44780")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
