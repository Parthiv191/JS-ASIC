"""The HD44780 library protocol (emu/protocols/hd44780.py): a controller writing commands and
characters to a character LCD over the 4-bit bus, in every role assignment, at 2% drift, against
what the wire shows at each fall of E, and the LCD and monitor against waveforms built from other
drivers' timings, not by the library.

The controller's host pushes (RS << 8) | byte words, NIBBLE for a single high nibble. The LCD and
a monitor keep the LCD's 8-bit/4-bit mode and push the same words."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.hd44780 import NIBBLE, RS, start_up

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
LINE = {"rs": 0, "e": 1, "d4": 2, "d5": 3, "d6": 4, "d7": 5}
GAP = 200                                   # a short gap between words keeps the runs fast
# the 4-bit start-up from power-on, clear, "Hi~" and 0xFF, back to 8 bits (0x33) and into 4 again
INIT = start_up() + [0x01, RS | 0x48, RS | 0x69, RS | 0x7E, RS | 0xFF, 0x33, NIBBLE | 0x30, NIBBLE | 0x20, 0x28]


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


def lcd(nibbles):
    """What a real HD44780 makes of (RS, nibble) pairs latched at E's falls, from the datasheet:
    from power-on each is an 8-bit instruction (a function set 0x2X with DL = 0 switches to 4-bit
    mode); in 4-bit mode they pair, high first (a function set 0x3X with DL = 1 switches back).
    As the library's words: NIBBLE | RS << 8 | nibble << 4, or RS << 8 | byte (RS at the low
    nibble)."""
    out, four, high = [], False, None
    for rs, nib in nibbles:
        if not four:
            out.append(NIBBLE | rs << 8 | nib << 4)
            four = rs == 0 and nib == 0x2
        elif high is None:
            high = nib
        else:
            byte, high = high << 4 | nib, None
            out.append(rs << 8 | byte)
            four = not (rs == 0 and byte >> 4 == 0x3)
    return out


def latched(trace):
    """RS and D7-D4 off the wire at each fall of E."""
    e = trace.wire_edges[LINE["e"]]
    falls = e[2::2]                 # e[0] is E's start-up fall, then rise, fall, ...
    return [(level(trace.wire_edges[LINE["rs"]], f),
             sum(level(trace.wire_edges[LINE[f"d{4 + k}"]], f) << k for k in range(4))) for f in falls]


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_hd44780_all_role_permutations(perm):
    t = run_roles(get("hd44780").build(gap=GAP), perm, {"ctl": INIT}, max_ticks=200_000)
    assert t.quiescent
    assert_clean(t, perm, INIT)


def test_hd44780_the_wire_carries_each_word_at_the_falls_of_e():
    """An oracle apart from the engines: RS and D4-D7 off the wire at each fall of E, through a
    real LCD's modes, give the host's words. E is high for at least 450 ns, cycles in at least
    1000 ns, and a word starts at least 52.6 µs after the last (the slowest LCD's 37 µs command)
    at 40 MHz; no line moves while E is high. (The payload's own start-up is left out: in 4-bit
    mode a real LCD pairs its single nibbles.)"""
    data = INIT + words()[len(start_up()) - 3:]
    t = run_roles(get("hd44780").build(), (Role.P0,), {"ctl": data}, max_ticks=2_000_000)
    assert lcd(latched(t)) == data
    e = t.wire_edges[LINE["e"]][1:]
    rises, falls = e[0::2], e[1::2]
    assert min(f - r for r, f in zip(rises, falls)) * 25 >= 450
    assert min(b - a for a, b in zip(rises, rises[1:])) * 25 >= 1000
    pulses_per_word = [1 if w & NIBBLE else 2 for w in data]
    last = list(itertools.accumulate(pulses_per_word))
    for k in last[:-1]:
        assert (rises[k] - falls[k - 1]) * 25 >= 52_600
    others = [x for name in ("rs", "d4", "d5", "d6", "d7") for x in t.wire_edges[LINE[name]][1:]]
    assert not [x for x in others if any(r <= x <= f for r, f in zip(rises, falls))]


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_hd44780_drift_within_tolerance(ctl_fast, phase):
    """The controller 2% faster or slower than the LCD and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = words(seed=phase)
    t = run_roles(get("hd44780").build(gap=GAP), perm, {"ctl": data}, clocks=clocks,
                  phases={1: phase, 2: phase}, max_ticks=200_000)
    assert_clean(t, perm, data)


def shortest(param, ppm, lo):
    for p in range(lo, 200):
        try:
            compile_desc(get("hd44780").build(gap=GAP, tolerance_ppm=ppm, **{param: p}))
            return p
        except CompileError:
            pass
    raise AssertionError(f"no {param} compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_hd44780_shortest_times_run_clean_at_2pct(ctl_fast, perm):
    """Rule cross-check: at 2% the compiler accepts an E pulse from 3 cycles (T5-watch: the LCD
    only has to see E high, as it reads after the fall) and a low between nibbles from 64 (T5-watch:
    its longest work after a fall, the low nibble's), and they run clean with the full 2% drift at
    every sub-cycle phase, in every role assignment. The lows have no rule beyond that: the COND
    RISEs have no maximum, so a controller late with its RAW SETs makes no OVERRUN."""
    p, n = shortest("pulse", 20000, 1), shortest("nibble", 20000, 20)
    assert (p, n) == (3, 64)
    ctl = perm.index(Role.P0)
    fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
    clocks = {i: fast if i == ctl else slow for i in range(3)}
    for phase in range(4):
        data = words(n=3, seed=phase)
        t = run_roles(get("hd44780").build(pulse=p, nibble=n, gap=GAP), perm, {"ctl": data},
                      clocks=clocks, phases={i: phase for i in range(3) if i != ctl}, max_ticks=200_000)
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=lambda p: "-".join(r.name for r in p))
def test_hd44780_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    t = run_roles(get("hd44780").build(pulse=3, nibble=64, gap=GAP), perm, {"ctl": INIT}, phases={1: 1},
                  max_ticks=200_000)
    assert t.quiescent
    assert_clean(t, perm, INIT)


def test_hd44780_at_40mhz_with_drift():
    """The sign-off clock's defaults (500 ns pulses, 60 µs between words), the LCD and the
    monitor 2% slow."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("hd44780").build(), perm, {"ctl": INIT}, clocks={1: (49, 50), 2: (49, 50)},
                  phases={1: 1, 2: 1}, max_ticks=2_000_000)
    assert_clean(t, perm, INIT)


def test_hd44780_an_lcd_set_up_before_the_receivers_start():
    """`four_bit`: the LCD and a monitor start in 4-bit mode, for a display set up before them, and
    take bytes from the first pulse. Only the low ten bits of a host word reach the wire: RS, the
    byte and NIBBLE."""
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("hd44780").build(gap=GAP, four_bit=True), perm, {"ctl": [0xFD41, 0x0442, 0x0C]})
    assert_clean(t, perm, [RS | 0x41, 0x42, 0x0C])


# ------------------------------------------------- the receivers against other drivers' waveforms
TPC = 4                                     # ticks per cycle: a 40 MHz engine at (1, 4)
NS = 25 / TPC                               # ns per tick


def waveform(data, tas=60, pweh=450, pwel=1500, gap=40_000, th=None, data_after_rise=None):
    """RS, E and D4-D7 as Glitch runs for host words `data`, from a driver's times in ns: the
    lines set `tas` before E rises (or `data_after_rise` after it), E high `pweh`, low `pwel` to a
    word's next nibble and `gap` to the next word. With `th`, D4-D7 move to the next nibble's `th`
    after each fall, as a fast driver moves them (RS still `tas` before the rise: it only changes
    between words). Built from the times alone, apart from the library."""
    nibbles = []
    for w in data:
        rs = w >> 8 & 1
        nibbles += [(rs, w >> 4 & 0xF, True)] if w & NIBBLE else [(rs, w >> 4 & 0xF, False), (rs, w & 0xF, True)]
    events, t = [], 2000
    for i, (rs, nib, last) in enumerate(nibbles):
        rise, fall = t, t + pweh
        when = rise - tas if data_after_rise is None else rise + data_after_rise
        events.append((when, LINE["rs"], rs))
        if th is None or i == 0:
            events += [(when, LINE[f"d{4 + k}"], nib >> k & 1) for k in range(4)]
        if th is not None and i + 1 < len(nibbles):
            nnib = nibbles[i + 1][1]
            events += [(fall + th, LINE[f"d{4 + k}"], nnib >> k & 1) for k in range(4)]
        events += [(rise, LINE["e"], 1), (fall, LINE["e"], 0)]
        t = fall + (gap if last else pwel)
    end = round((t + 2000) / NS)
    gl = []
    for line in LINE.values():
        lev, start = 0, 0
        for when, ln, v in sorted(events):
            if ln == line and v != lev:
                gl.append(Glitch(line, start, round(when / NS) - start, lev))
                lev, start = v, round(when / NS)
        gl.append(Glitch(line, start, end - start, lev))
    return [g for g in gl if g.length > 0], end


def receives(data, role=Role.MON, **times):
    """Whether the LCD (or a monitor) takes `data` from this waveform, nominal and 2% off either
    way, at two phases, with nothing logged."""
    gl, end = waveform(data, **times)
    img = compile_desc(get("hd44780").build())
    for clock, phase in itertools.product(((1, TPC), (49, 50 * TPC), (51, 50 * TPC)), (0, TPC // 2)):
        et = System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 2000).engines[0]
        if et.rx != data or et.events:
            return False
    return True


DRIVERS = {   # times in ns
    "arduino-liquidcrystal": dict(tas=4000, pweh=1000, pwel=100_000, gap=100_000),
    "1us-e-cycle": dict(tas=100, pweh=1000, pwel=1000, gap=50_000),   # data held 900 ns: not a fast MCU
    "short-e": dict(tas=40, pweh=50, pwel=1500),
    "data-after-e-rises": dict(pweh=1000, pwel=1000, data_after_rise=100),
    "hold-300": dict(pweh=450, pwel=1500, th=300),
}


@pytest.mark.parametrize("name", list(DRIVERS))
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_take_other_drivers(name, role):
    """The start-up from power-on, then commands and characters, from a driver's times: the LCD and
    a monitor latch on E's fall, so E may be short and the data may change while E is high."""
    assert receives(INIT, role, **DRIVERS[name])


def test_the_receivers_need_800_ns_between_a_bytes_nibbles():
    """Their work after a high nibble: E low 800 ns between a byte's nibbles is enough, 700 isn't,
    so the datasheet's shortest cycles (500 ns at 5 V, 1000 ns with 450 high at 3 V) are too quick."""
    assert receives(INIT, pweh=450, pwel=800)
    assert not receives(INIT, pweh=450, pwel=700)
    assert not receives(INIT, tas=60, pweh=450, pwel=550)


@pytest.mark.parametrize("th", [100, 200, 250])
def test_data_moved_soon_after_e_falls_is_misread(th):
    """The limit their Limits give: D7-D4 must hold 300 ns after E falls. A driver that sets the
    next nibble 100-250 ns after the fall (Peter Fleury's AVR lcd.c, bare-metal code) is misread,
    and nothing is logged; 500 ns is fine."""
    assert not receives(INIT, pweh=450, pwel=1500, th=th)
    assert receives(INIT, pweh=450, pwel=1500, th=500)


def test_a_controller_that_skips_the_start_up_is_read_as_a_real_lcd_reads_it():
    """From power-on, 0x28 alone: its 0x2 is an 8-bit function set to 4 bits, and its 0x8 the high
    nibble of the next byte, as on a real LCD (whose line count then comes from the unwired DB3).
    The lows are 2 µs here: the receivers need 1.7 µs after a pulse that ends an instruction, and
    the controller's word boundaries aren't the LCD's."""
    gl, end = waveform([0x28, 0x0C, RS | 0x41], pwel=2000)
    img = compile_desc(get("hd44780").build())
    et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=gl).run(end + 2000).engines[0]
    assert et.rx == lcd([(0, 0x2), (0, 0x8), (0, 0x0), (0, 0xC), (1, 0x4), (1, 0x1)]) == [NIBBLE | 0x20, 0x80, 0x1C4]


def test_every_hd44780_space_point_compiles():
    spec = get("hd44780")
    keys = sorted(spec.space)
    for values in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, values))))
