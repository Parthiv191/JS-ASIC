"""The library UART's parity and stop-bit options (emu/protocols/uart.py): 8E1, 8O1, 8N2 and the
rest, in every role assignment, at 2% drift, and with a flipped bit or a low stop bit.

With parity the transmitter computes the parity bit, and the receiver and a monitor push the
data bits with the parity bit above them; `parity_ok` checks such a word."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.uart import parity_bit, parity_ok, wire_word

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
FORMATS = [("even", 1), ("odd", 1), ("none", 2), ("even", 2), ("odd", 2)]
P = 24


def fmt_id(f):
    return f"8{f[0][0].upper()}{f[1]}"


def words(n=8, seed=1, data_bits=8):
    return [0x00, (1 << data_bits) - 1] + get("uart").payload(random.Random(seed), n, data_bits=data_bits)["tx"]


def assert_clean(t, perm, data, **fmt):
    want = [wire_word(w, **fmt) for w in data]
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert [r.value for r in et.records if r.op == "XFER"] == want, f"engine {i}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name})"
    assert all(parity_ok(w, fmt.get("data_bits", 8), fmt["parity"]) for w in want)


def test_parity_helpers():
    assert parity_bit(0x00, "even") == 0 and parity_bit(0x00, "odd") == 1
    assert parity_bit(0x07, "even") == 1 and parity_bit(0x07, "odd") == 0
    assert wire_word(0x07, parity="even") == 0x107 and wire_word(0x07, parity="odd") == 0x007
    assert parity_ok(0x107, 8, "even") and not parity_ok(0x007, 8, "even") and parity_ok(0x007, 8, "odd")
    assert wire_word(0x1FF, data_bits=8) == 0xFF and parity_ok(0x1FF, 8, "none")


@pytest.mark.parametrize("fmt", FORMATS, ids=fmt_id)
@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_all_role_permutations(perm, fmt):
    parity, stop = fmt
    data = words()
    t = run_roles(get("uart").build(bit_cycles=P, parity=parity, stop_bits=stop), perm, {"tx": data})
    assert t.quiescent
    assert_clean(t, perm, data, parity=parity)


@pytest.mark.parametrize("data_bits", [5, 7, 9])
@pytest.mark.parametrize("parity", ["even", "odd"])
def test_other_widths(parity, data_bits):
    """The fold covers 5 to 9 data bits; at 9 the parity bit is bit 9 of a 10-bit XFER."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = words(data_bits=data_bits)
    t = run_roles(get("uart").build(bit_cycles=P, parity=parity, data_bits=data_bits), perm, {"tx": data})
    assert_clean(t, perm, data, parity=parity, data_bits=data_bits)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
@pytest.mark.parametrize("fmt", FORMATS, ids=fmt_id)
def test_drift_within_tolerance(fmt, tx_fast, phase):
    parity, stop = fmt
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = words(seed=phase)
    t = run_roles(get("uart").build(bit_cycles=P, parity=parity, stop_bits=stop), perm, {"tx": data},
                  clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, perm, data, parity=parity)


def shortest_bit(**fmt):
    for p in range(2, 64):
        try:
            compile_desc(get("uart").build(bit_cycles=p, **fmt))
            return p
        except CompileError:
            pass
    raise AssertionError("no bit period compiles")


SHORTEST = {("even", 1): 16, ("odd", 1): 16, ("none", 2): 14, ("even", 2): 16, ("odd", 2): 16}


@pytest.mark.parametrize("fmt", FORMATS, ids=fmt_id)
@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_shortest_bit_runs_clean_at_2pct(perm, fmt):
    """Rule cross-check: the shortest bit the compiler accepts at 2% for each format (T5-watch:
    the receivers' branch back before the next start edge, which the transmitter's parity
    computation, or its second stop bit, delays) runs clean with the full drift at every sub-cycle phase, in every role."""
    parity, stop = fmt
    p = shortest_bit(parity=parity, stop_bits=stop)
    assert p == SHORTEST[fmt]
    tx = perm.index(Role.P0)
    for tx_fast, phase in itertools.product((True, False), range(4)):
        fast, slow = (BASE, SLOW) if tx_fast else (SLOW, BASE)
        clocks = {i: fast if i == tx else slow for i in range(3)}
        data = words(n=6, seed=phase)
        t = run_roles(get("uart").build(bit_cycles=p, parity=parity, stop_bits=stop), perm, {"tx": data},
                      clocks=clocks, phases={i: phase for i in range(3) if i != tx})
        assert_clean(t, perm, data, parity=parity)


def start_edge(t, k):
    """Frame k's start edge on the wire: the transmitter's COND drives it, on the wire a cycle later."""
    return [r.cycle for r in t.engines[0].records if r.op == "COND"][k] + 1


def test_a_flipped_bit_fails_the_parity_check():
    """A data bit pulled low on the wire: the receivers push the word as it arrived, and its parity
    is wrong. The frame after it is clean."""
    data = [0x11, 0xFF, 0x5A]
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("uart").build(bit_cycles=P, parity="even")
    clean = run_roles(desc, perm, {"tx": data})
    bit3 = start_edge(clean, 1) + (1 + 3) * P   # data bit 3 of frame 1
    t = run_roles(desc, perm, {"tx": data}, glitches=[Glitch(0, bit3 + 4, P - 8, 0)])
    for i in (1, 2):
        got = t.engines[i].rx
        assert got == [wire_word(0x11, parity="even"), 0x0F7, wire_word(0x5A, parity="even")]   # 0xFF: parity 0
        assert [parity_ok(w, 8, "even") for w in got] == [True, False, True]


def test_two_stop_bits_framing_error():
    """With two stop bits the receivers check the first in its middle, as real UARTs do: pulled
    low there it is a framing error, and they abort and resync on the next start edge. The
    second isn't checked: a glitch early in it looks like a start edge, which they reject at the
    start bit's middle (LEVEL, ABORT), as a real UART rejects a false start, in time for the
    next frame's start edge. (Until 12-04 the transmitter sent one stop bit, so this glitch fell
    in the next start bit and the test passed without testing anything.)"""
    data = [0x11, 0x22, 0x33]
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("uart").build(bit_cycles=P, stop_bits=2)
    clean = run_roles(desc, perm, {"tx": data})
    stop1 = start_edge(clean, 1) + (1 + 8) * P + P // 2   # frame 1, the first stop bit's middle
    t = run_roles(desc, perm, {"tx": data}, glitches=[Glitch(0, stop1 - 4, 8, 0)])
    assert not t.engines[0].events
    for i in (1, 2):
        assert [e.kind for e in t.engines[i].events] == ["LEVEL", "ABORT"]
        assert t.engines[i].rx == data
    assert start_edge(clean, 2) - start_edge(clean, 1) == 11 * P   # 1 + 8 + 2 bits
    stop2 = stop1 + 3 * P // 4                             # a quarter into the second stop bit
    t = run_roles(desc, perm, {"tx": data}, glitches=[Glitch(0, stop2 - 4, 8, 0)])
    assert not t.engines[0].events
    for i in (1, 2):
        assert [e.kind for e in t.engines[i].events] == ["LEVEL", "ABORT"]
        assert t.engines[i].rx == data


@pytest.mark.parametrize("parity", ["none", "even"])
def test_a_two_stop_bit_receiver_takes_one_stop_bit_frames_back_to_back(parity):
    """A transmitter with one stop bit, sending back to back, into a receiver and a monitor built
    for two (separate images): they check the first stop bit only and take every frame, as a
    real UART set to two stop bits does. The transmitter is 2% fast or slow."""
    data = words(n=8, seed=3)
    one = compile_desc(get("uart").build(bit_cycles=P, parity=parity, stop_bits=1))
    two = compile_desc(get("uart").build(bit_cycles=P, parity=parity, stop_bits=2))
    for tx_clock in (BASE, SLOW, (2549, 10000)):
        s = System([EngineSpec(one, Role.P0, clock=tx_clock), EngineSpec(two, Role.P1, clock=BASE),
                    EngineSpec(two, Role.MON, clock=BASE)])
        s.host_push(0, data)
        t = s.run(400_000)
        for i in (1, 2):
            assert not t.engines[i].events, (tx_clock, t.engines[i].events)
            assert t.engines[i].rx == [wire_word(w, parity=parity) for w in data], tx_clock


def test_the_default_is_still_8n1():
    """No parity and one stop bit build the same 7-word image as before the options."""
    assert len(compile_desc(get("uart").build()).words) == 7
    assert get("uart").defaults["parity"] == "none" and get("uart").defaults["stop_bits"] == 1
