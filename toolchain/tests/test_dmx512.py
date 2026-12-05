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


def test_a_low_stop_bit_drops_the_rest_of_the_packet():
    """A stop bit pulled low for 8 cycles (a framing error): the receivers log LEVEL and ABORT and
    wait for the line to rise. It rises at once, too soon for a BREAK, so they push nothing from
    there to the next BREAK, and packet 2 arrives clean."""
    vals = values(packets=2)
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("dmx512").build(bit_cycles=P, **WIN)
    clean = run_roles(desc, perm, {"ctl": vals})
    starts = [r.cycle for r in clean.engines[0].records if r.op == "COND"]  # break, rise, code, 8 slots
    stop3 = starts[2 + 3] + 1 + 9 * P + P            # slot 3's stop time, its middle
    t = run_roles(desc, perm, {"ctl": vals}, glitches=[Glitch(0, stop3 - 4, 8, 0)])
    for i in (1, 2):
        kinds = [e.kind for e in t.engines[i].events]
        assert kinds[:2] == ["LEVEL", "ABORT"] and set(kinds) <= {"LEVEL", "ABORT", "EARLY"}, kinds
        assert t.engines[i].rx == window(vals[8:], **WIN)


# ---------------------------------------------------------------- resynchronizing on a BREAK
@pytest.mark.parametrize("ctl_slots", [3, 5, 12])
def test_packets_of_another_length(ctl_slots):
    """A console sending `ctl_slots` slots to receivers built for 8 (E1.11 allows packets shorter
    than 512; RDM's differ). A shorter packet's BREAK lands in a slot the receivers wait for: its
    stop bit is low, they abort and resynchronize on that BREAK. A longer one leaves them waiting
    for a BREAK while slots go by: they take a slot's start bit for one, find it too short, and
    push nothing until the real BREAK lands in a stop bit. Either way each packet's window comes
    through, and nothing else."""
    vals = values(packets=3, slots=ctl_slots)
    win = dict(first=1, count=3)
    t = mixed(get("dmx512").build(bit_cycles=P, slots=ctl_slots, **win), get("dmx512").build(bit_cycles=P, slots=8, **win), vals)
    want = window(vals, slots=ctl_slots, **win)
    for i in (1, 2):
        assert t.engines[i].rx == want, f"engine {i}: {t.engines[i].rx} != {want}"
        assert {e.kind for e in t.engines[i].events} <= {"LEVEL", "ABORT", "EARLY"}


@pytest.mark.parametrize("late", [0.1, 0.4, 0.7, 0.95])
def test_a_fixture_started_mid_packet_resynchronizes(late):
    """The fixture and the monitor start partway into packet 0: they push nothing until the BREAK
    after it, and every packet after that arrives clean."""
    vals = values(packets=3)
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("dmx512").build(bit_cycles=P, **WIN)
    clean = run_roles(desc, perm, {"ctl": vals})
    conds = [r.cycle for r in clean.engines[0].records if r.op == "COND"]
    at = int(conds[0] + late * (conds[11] - conds[0]))        # within packet 0 (its 11 CONDs)
    t = run_roles(desc, perm, {"ctl": vals}, phases={1: at, 2: at})
    for i in (1, 2):
        assert t.engines[i].rx == window(vals[8:], **WIN), f"engine {i}: {t.engines[i].rx}"
        assert {e.kind for e in t.engines[i].events} <= {"LEVEL", "ABORT", "EARLY"}


def test_every_dmx512_space_point_compiles():
    spec = get("dmx512")
    keys = sorted(spec.space)
    for v in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, v))))


def test_a_slot_taken_for_a_break_pushes_nothing_after_it():
    """Packets longer than the receivers count, of dimmer data that is mostly 0 (all channels off
    but the first three): once a receiver has counted its 8 slots it waits for a BREAK, takes slot
    9's start bit for one, and slot 10, a 0, for the start code. That BREAK was too short (slot 9's
    low is 9 bits at most), so it pushes nothing from that false packet, not slots 11 and 12 as
    channels 1 and 2."""
    pkt = [10, 20, 30] + [0] * 9
    vals = pkt * 3
    win = dict(first=1, count=3)
    t = mixed(get("dmx512").build(bit_cycles=P, slots=12, **win), get("dmx512").build(bit_cycles=P, slots=8, **win), vals)
    for i in (1, 2):
        assert t.engines[i].rx == [10, 20, 30] * 3, f"engine {i}: {t.engines[i].rx}"


@pytest.mark.parametrize("slots", [1, 8, 30])
def test_break_to_break_is_at_least_1204_us(slots):
    """E1.11's transmitter keeps BREAK to BREAK at least 1204 µs (301 bits): a packet shorter than
    that gets a MARK BEFORE BREAK. One of 30 slots (431 bits) needs none."""
    vals = values(packets=3, slots=slots)
    t = run_roles(get("dmx512").build(bit_cycles=P, slots=slots, first=1, count=1), (Role.P0, Role.P1), {"ctl": vals})
    breaks = [r.cycle for r in t.engines[0].records if r.op == "COND"][0::slots + 3]   # each packet's BREAK fall
    assert len(breaks) == 3 and min(b - a for a, b in zip(breaks, breaks[1:])) >= 301 * P
    assert t.engines[1].rx == window(vals, slots=slots, first=1, count=1)
