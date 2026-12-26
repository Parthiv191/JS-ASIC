"""The mixed fuzzer (emu/fuzz/mixed.py, bus-fuzzer.md §9)."""

import pytest

from emu.fuzz.mixed import MixedUnit
from emu.fuzz.unit import SLOTS, FuzzConfig, FuzzUnit


def drive(unit, n=3000):
    """n iterations against a made-up device: replies that depend on the message, and some hangs."""
    unit.load(0, bytes(unit.cfg.length))
    out = []
    for _ in range(n):
        size = unit.next()
        msg = bytes(unit.read_byte() for _ in range(size))
        unit.tok(msg[0] & 0x1F)
        unit.tok(msg[-1] >> 5)
        if msg[0] == 0x5A:
            unit.abort()
        else:
            unit.end()
        out.append((msg, unit.lfsr))
    return out, unit.corpus(), unit.ring, bytes(unit.bitmap)


@pytest.mark.parametrize("cfg", [dict(length=4), dict(length=9, length_mode="wire"), dict(length=6, mask=0b110101)])
def test_with_no_random_messages_it_is_the_golden_unit_draw_for_draw(cfg):
    cfg = FuzzConfig(seed=0x1234, **cfg)
    assert drive(MixedUnit(cfg, share=0)) == drive(FuzzUnit(cfg))
    assert drive(MixedUnit(cfg)) != drive(FuzzUnit(cfg))


def picks(unit, parent, n=4000):
    """n messages from a corpus that holds `parent` in every slot, or nothing if it is None."""
    for s in range(SLOTS if parent else 0):
        unit.load(s, parent)
    for _ in range(n):
        unit.next()
        yield unit.staged()


def test_a_pick_of_an_empty_slot_sends_uniform_random_bytes():
    n, msgs = 4000, list(picks(MixedUnit(FuzzConfig(seed=7, length=6)), None))
    assert len(set(msgs)) > n - 3
    for i in range(6):
        for bit in range(8):
            assert abs(sum(m[i] >> bit & 1 for m in msgs) - n / 2) < 5 * (n / 4) ** 0.5


def test_a_random_message_keeps_the_parents_bytes_below_the_cut():
    parent = bytes(range(0x11, 0x19))
    kept = [next((i for i in range(8) if m[i] != parent[i]), 8)
            for m in picks(MixedUnit(FuzzConfig(seed=9, length=8), share=16), parent)]
    for cut in range(8):                       # the cut is uniform over the 8 positions
        assert abs(kept.count(cut) - 500) < 130


def test_a_random_message_never_changes_a_masked_byte():
    parent, mask = bytes(range(1, 9)), 0b10110010
    for m in picks(MixedUnit(FuzzConfig(seed=11, length=8, mask=mask)), parent):
        assert all(m[i] == parent[i] for i in range(8) if not mask >> i & 1)


def test_a_random_message_costs_its_parent_no_energy():
    def energy(share):
        u = MixedUnit(FuzzConfig(seed=5, length=4), share=share)
        for _ in picks(u, b"\1\2\3\4", 300):
            u.tok(1)
            u.end()
        return sum(u.energy[1:])               # slot 0 holds the first message, which was new
    assert energy(16) == 15 * (SLOTS - 1) > energy(0)
