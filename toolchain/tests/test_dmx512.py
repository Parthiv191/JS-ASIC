"""The DMX512 library protocol (emu/protocols/dmx512.py): a console's packets to a fixture, in
every role assignment, at 2% drift, with the fixture's channel window and start code, and
against consoles out of spec.

The console's host pushes each packet's slot values; a fixture and a monitor push the slots in
their window, channels `first` to `first + count - 1`, of packets with their start code."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.dmx512 import window

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
P = 40
WIN = dict(slots=8, first=3, count=4)


def values(packets=2, seed=1, slots=8):
    return get("dmx512").payload(random.Random(seed), packets, slots=slots)["ctl"]


def assert_clean(t, perm, vals, **win):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else window(vals, **win)), f"engine {i} ({role.name})"


def mixed(ctl_desc, rx_desc, vals, glitches=()):
    """A console built one way and a fixture and monitor built another (each its own image)."""
    ctl, rx = compile_desc(ctl_desc, check_timing=False), compile_desc(rx_desc)
    s = System([EngineSpec(ctl, Role.P0), EngineSpec(rx, Role.P1), EngineSpec(rx, Role.MON)], glitches=glitches)
    s.host_push(0, vals)
    return s.run(500_000)


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_all_role_permutations(perm):
    vals = values()
    t = run_roles(get("dmx512").build(bit_cycles=P, **WIN), perm, {"ctl": vals})
    assert t.quiescent
    assert_clean(t, perm, vals, **WIN)


@pytest.mark.parametrize("win", [dict(slots=1, first=1, count=1), dict(slots=8, first=1, count=8),
                                 dict(slots=8, first=8, count=1)], ids=["one-slot", "all", "last"])
def test_windows(win):
    perm = (Role.P0, Role.P1, Role.MON)
    vals = values(slots=win["slots"])
    t = run_roles(get("dmx512").build(bit_cycles=P, **win), perm, {"ctl": vals})
    assert_clean(t, perm, vals, **win)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_drift_within_tolerance(ctl_fast, phase):
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    vals = values(seed=phase)
    t = run_roles(get("dmx512").build(bit_cycles=P, **WIN), perm, {"ctl": vals}, clocks=clocks,
                  phases={1: phase, 2: phase})
    assert_clean(t, perm, vals, **WIN)


def shortest_bit(ppm=20000):
    for p in range(4, 100):
        try:
            compile_desc(get("dmx512").build(bit_cycles=p, tolerance_ppm=ppm, **WIN))
            return p
        except CompileError:
            pass
    raise AssertionError("no bit compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_shortest_bit_runs_clean_at_2pct(perm):
    """Rule cross-check: the shortest bit the compiler accepts at 2% (T5-watch: the receivers'
    window check before the next start edge) runs clean with the full drift at every sub-cycle
    phase, in every role."""
    p = shortest_bit()
    assert p == 39
    ctl = perm.index(Role.P0)
    for ctl_fast, phase in itertools.product((True, False), range(4)):
        fast, slow = (BASE, SLOW) if ctl_fast else (SLOW, BASE)
        clocks = {i: fast if i == ctl else slow for i in range(3)}
        vals = values(seed=phase)
        t = run_roles(get("dmx512").build(bit_cycles=p, **WIN), perm, {"ctl": vals}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != ctl})
        assert_clean(t, perm, vals, **WIN)


def test_250k_at_40mhz_a_full_universe():
    """The real rate (160 cycles: 4 µs at 40 MHz) and 512 slots, a fixture at channels 509-512,
    against a console 2% fast."""
    win = dict(slots=512, first=509, count=4)
    perm = (Role.P0, Role.P1, Role.MON)
    vals = values(packets=1, slots=512)
    t = run_roles(get("dmx512").build(**win), perm, {"ctl": vals}, clocks={0: (49, 50)},
                  max_ticks=2_000_000)
    assert_clean(t, perm, vals, **win)


def test_another_start_code_is_ignored():
    """A packet with start code 0xCC (RDM's, at the dimmer packets' length here: a real RDM
    packet's other length puts the receivers out of step, as their Limits say) carries no dimmer
    data: a fixture waiting for 0 pushes nothing from it, and one built for 0xCC takes it."""
    vals = values()
    t = mixed(get("dmx512").build(bit_cycles=P, start_code=0xCC, **WIN), get("dmx512").build(bit_cycles=P, **WIN), vals)
    assert t.quiescent and all(not et.rx and not et.events for et in t.engines)
    t = mixed(get("dmx512").build(bit_cycles=P, start_code=0xCC, **WIN),
              get("dmx512").build(bit_cycles=P, start_code=0xCC, **WIN), vals)
    assert [et.rx for et in t.engines[1:]] == [window(vals, **WIN)] * 2


@pytest.mark.parametrize("what, short", [("break", dict(break_bits=15)), ("mab", dict(mab_bits=1))])
def test_a_short_break_or_mark_after_break_is_early(what, short):
    """A console out of spec: a 60 µs BREAK (88 µs is the minimum) or a 4 µs MARK AFTER BREAK
    (8 µs). The fixture and the monitor log EARLY for it, once per packet, and still take the data."""
    vals = values()
    t = mixed(get("dmx512").build(bit_cycles=P, **WIN, **short), get("dmx512").build(bit_cycles=P, **WIN), vals)
    for et in t.engines[1:]:
        assert [e.kind for e in et.events] == ["EARLY", "EARLY"], what
        assert et.rx == window(vals, **WIN)


def test_a_low_stop_bit_is_logged():
    """A stop bit pulled low: the receivers log LEVEL (a framing error) and stay in step."""
    vals = values(packets=1)
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("dmx512").build(bit_cycles=P, **WIN)
    clean = run_roles(desc, perm, {"ctl": vals})
    starts = [r.cycle for r in clean.engines[0].records if r.op == "COND"]  # break, rise, code, 8 slots
    stop3 = starts[2 + 3] + 1 + 9 * P + P            # slot 3's stop time, its middle
    t = run_roles(desc, perm, {"ctl": vals}, glitches=[Glitch(0, stop3 - 4, 8, 0)])
    for i in (1, 2):
        assert [e.kind for e in t.engines[i].events] == ["LEVEL"]
        assert t.engines[i].rx == window(vals, **WIN)


def test_every_dmx512_space_point_compiles():
    spec = get("dmx512")
    keys = sorted(spec.space)
    for v in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, v))))
