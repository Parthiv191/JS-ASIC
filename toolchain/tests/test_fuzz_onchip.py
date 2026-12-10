"""emu/fuzz/onchip.py: the fuzz campaign as the chip runs it, a looping image with no host in the
loop (bus-fuzzer.md §4, demo step 13), and the oracle that runs it at stage 1's speed."""
import os

import pytest

from emu.compiler import compile_desc
from emu.fuzz import onchip
from emu.fuzz.campaign import SEEDS
from emu.fuzz.devices import DEVICES

# per device, a seed slot one mutation from the planted behaviour (magic, which gives no partial
# feedback: at it), so a short run has new findings
NEAR = {"unlock": bytes([0xA5, 0x3C, 0, 0]), "leak": bytes([0xA5, 0x3C, 0, 0]),
        "hang": bytes([0x5A, 0xC3, 0, 0]), "magic": bytes([0x4B, 0x1D, 0, 0])}


def near_seeds(name):
    return {0: (bytes(4), 15, False), 1: (NEAR[name], 15, False)}


def unit_state(u):
    return (u.lfsr, bytes(u.bitmap), u.log, u.findings_count, [bytes(d) for d in u.data], u.length, u.energy,
            u.pinned, u.stats, u.armed, u.staged())


@pytest.mark.parametrize("name", list(DEVICES))
def test_each_devices_loop_compiles_with_the_timing_rules_unless_it_is_late_by_design(name):
    dev = DEVICES[name]()
    img = onchip.compile_loop(dev, 10)
    assert len(img.instrs()) < 256
    if not (dev.delay or dev.halt):     # unlock, magic: the T rules hold on every path
        compile_desc(onchip.build(dev, 10), check_timing=True)


@pytest.mark.parametrize("name", list(DEVICES))
def test_the_oracle_drives_the_unit_as_the_whole_loop_does_on_the_model(name):
    """The oracle runs one iteration per distinct key; the whole looping image, run on the model
    with the real unit attached, must leave the unit in the same state: findings, corpus, bitmap,
    energies, LFSR, the staged message. The seeds put the planted behaviour one mutation away, so
    the run has new findings (and, on the hang device, hangs that end in bus exits)."""
    dev = DEVICES[name]()
    cfg, seeds, n = onchip.config(dev, 0x1234), near_seeds(name), 150
    whole, tr = onchip.run_model(dev, n, cfg, seeds)
    fast = onchip.run(onchip.Oracle(dev), n, cfg, seeds)
    assert unit_state(fast) == unit_state(whole)
    assert whole.stats.iterations == n and whole.stats.new >= 2, whole.stats
    if name == "hang":
        assert whole.stats.hangs >= 2, whole.stats
        assert any(e.kind == "BUS" for e in tr.engines[1].events)      # the device's bus exits
        assert {e.kind for e in tr.engines[0].events} == {"ABORT", "TIMEOUT"}
    else:
        assert whole.stats.hangs == 0 and not tr.engines[0].events, tr.engines[0].events


def test_the_loop_halts_engine_0_after_its_iterations_and_leaves_the_device_waiting():
    dev = DEVICES["unlock"]()
    unit, tr = onchip.run_model(dev, 3, onchip.config(dev, 7), onchip.zero_seeds(dev))
    assert unit.stats.iterations == 3 and not unit.armed
    assert tr.engines[0].halted and not tr.engines[1].halted and tr.quiescent


def test_the_key_tells_matched_rule_bytes_from_the_default():
    """A late device's RDY moves with its compare chain (onchip.key): which rule byte matched, or
    none, is part of the key; bytes that take the default share one."""
    dev = DEVICES["leak"]()
    assert onchip.key(dev, bytes([0xA5, 0x3C, 0x7E, 9])) == ((0, 0xA5), (1, 0x3C), (2, 0x7E), (3, None))
    assert onchip.key(dev, bytes([1, 2, 3, 4])) == onchip.key(dev, bytes([5, 6, 7, 8]))
    hang = DEVICES["hang"]()
    assert onchip.key(hang, bytes([0x5A, 0xC3, 1, 2])) == ((0, 0x5A), (1, 0xC3))   # ends at the stall


def test_the_baseline_pins_the_seed_in_every_slot_so_nothing_is_saved():
    dev = DEVICES["hang"]()
    seeds = {k: (NEAR["hang"], 15, True) for k in range(32)}    # most messages hang
    unit = onchip.run(onchip.Oracle(dev), 300, onchip.config(dev, 0x1234), seeds)
    assert unit.stats.saves == 0 and unit.stats.hangs > 0 and unit.stats.new > 0, unit.stats
    assert {f.kind for f in unit.history} == {"new", "hang not saved"}


@pytest.mark.skipif(not os.environ.get("FUZZ_LONG"), reason="~2 min: FUZZ_LONG=1")
def test_on_the_chips_loop_learning_finds_what_the_baseline_does_not():
    """bus-fuzzer.md §7.3's gate condition on the image the chip runs: 30K iterations, stage 1's
    seeds. Learning reaches the planted behaviour of each device with partial feedback in every
    seed; the baseline (the seed in all 32 slots, pinned) in none; neither finds magic."""
    for name in DEVICES:
        dev = DEVICES[name]()
        oracle = onchip.Oracle(dev)
        for baseline in (False, True):
            hits = 0
            for s in SEEDS:
                found = []
                onchip.run(oracle, 30_000, onchip.config(dev, s), onchip.zero_seeds(dev, pinned=baseline),
                           on_iter=lambda it, u, m, seen: found or not dev.reached(m) or found.append(it))
                hits += bool(found)
            want = 0 if baseline or name == "magic" else len(SEEDS)
            assert hits == want, (name, baseline, hits)


def test_a_campaign_in_chunks_is_the_campaign_whole():
    """bringup.py campaign --every reruns the image chunk by chunk without resetting the unit: the
    oracle carried on from one chunk to the next must give the unit the one long run gives."""
    dev = DEVICES["hang"]()
    cfg, seeds, orc = onchip.config(dev, 0x1234), near_seeds("hang"), onchip.Oracle(dev)
    whole = onchip.run(orc, 250, cfg, seeds)
    its, u = [], None
    for n in (100, 100, 50):
        u = onchip.run(orc, n, cfg, seeds, unit=u, on_iter=lambda it, *_: its.append(it))
    assert unit_state(u) == unit_state(whole) and its == list(range(1, 251))
