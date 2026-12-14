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


# bus-fuzzer.md §7.3's learning rows: per seed, (iteration the planted behaviour is first reached,
# coverage at 30K)
TABLE_7_3 = {
    "unlock": {0x1D2C: (16005, 29), 0x5EED: (17016, 28), 0x7A3B: (7063, 28), 0xACE1: (9246, 30), 0xBEEF: (26858, 31)},
    "hang": {0x1D2C: (631, 16), 0x5EED: (2014, 15), 0x7A3B: (5947, 15), 0xACE1: (3174, 15), 0xBEEF: (5187, 14)},
    "magic": {s: (None, 1) for s in SEEDS},
}
TABLE_7_3["leak"] = TABLE_7_3["unlock"]


@pytest.mark.skipif(not os.environ.get("FUZZ_LONG"), reason="~2 min: FUZZ_LONG=1")
def test_on_the_chips_loop_learning_gives_the_7_3_table_and_the_baseline_finds_nothing():
    """bus-fuzzer.md §7.3's gate condition on the image the chip runs: 30K iterations, stage 1's
    seeds. Learning gives §7.3's learning rows cell for cell; the baseline the chip can run (the
    seed in all 32 slots, pinned) reaches no planted behaviour."""
    for name in DEVICES:
        dev = DEVICES[name]()
        oracle = onchip.Oracle(dev)
        for baseline in (False, True):
            for s in SEEDS:
                found = []
                u = onchip.run(oracle, 30_000, onchip.config(dev, s), onchip.zero_seeds(dev, pinned=baseline),
                               on_iter=lambda it, u, m, seen: found or not dev.reached(m) or found.append(it))
                got = (found[0] if found else None, u.coverage)
                if baseline:
                    assert got[0] is None, (name, hex(s), got)
                else:
                    assert got == TABLE_7_3[name][s], (name, hex(s), got)


def test_the_oracle_refuses_what_it_does_not_model():
    """It runs the loop's fixed-length messages: wire mode (src = FZ sends the length first) or
    another FZ_LEN would change what the device sees."""
    dev = DEVICES["unlock"]()
    orc = onchip.Oracle(dev)
    for cfg in (onchip.config(dev, 1, length_mode="wire"), onchip.FuzzConfig(seed=1, length=8)):
        with pytest.raises(ValueError):
            onchip.run(orc, 1, cfg, onchip.zero_seeds(dev))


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


@pytest.mark.parametrize("name", list(DEVICES))
def test_the_external_image_compiles_with_every_rule_and_times_out_at_1_ms(name):
    """campaign-external: engine 0 alone, the device outside the chip (fpga/arduino/fuzz_target):
    SCK 1 MHz and a 1 ms RDY timeout, every T rule on (the dev party is a stub that replies 0)."""
    img = onchip.compile_loop(DEVICES[name](), 10, external=True)
    prof = {p.name: p for p in img.profiles}
    assert prof["HALF"].nom == onchip.EXT_HALF == 20 and prof["RDY"].max == onchip.EXT_RDY_MAX == 40_000
    assert [ln.name for ln in img.lines] == ["sck", "mosi", "miso", "cs", "rdy"]   # IO0-IO4: JB 1-4, 7


def test_the_external_image_refuses_an_odd_length_device():
    """An odd-length frame ends with RDY high, and ctrl's wait for its fall (after fz.end) has no
    bound: a device outside the chip that never lowers RDY would stall the campaign."""
    import dataclasses
    with pytest.raises(ValueError, match="even"):
        onchip.compile_loop(dataclasses.replace(DEVICES["unlock"](), length=3), 10, external=True)


def test_the_external_image_fuzzes_a_device_that_answers_slower_than_the_chips():
    """The external ctrl against the on-chip loop's device on engine 1 (another SCK, its own RDY
    times) on the model: every iteration completes, nothing is logged on engine 0, and the unit
    learns: new fingerprints are saved, among them a message two bytes into unlock's key."""
    from emu.fuzz.unit import FuzzUnit
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    dev, n = DEVICES["unlock"](), 120
    unit = onchip.load(FuzzUnit(onchip.config(dev, 0x1234)), near_seeds("unlock"))
    s = System([EngineSpec(onchip.compile_loop(dev, n, external=True), Role.P0, fuzz=unit),
                EngineSpec(onchip.compile_loop(dev, n), Role.P1, engine=1)])
    tr = s.run(5_000 * n)
    assert tr.quiescent and tr.engines[0].halted and unit.stats.iterations == n
    assert not tr.engines[0].events and unit.stats.saves >= 3, (tr.engines[0].events, unit.stats)
    assert any(2 in dev.path(m) for _, m, _, _ in unit.corpus())


def test_the_external_image_with_no_device_times_out_each_iteration_at_1_ms_and_pins_it():
    """campaign-external with nothing on the pins (engine 0 alone, RDY idle low): each iteration's
    first RDY wait times out at EXT_RDY_MAX, a fatal abort while armed, so the unit saves it as a
    hang pinned at energy 1; ctrl recovers (EXT_RECOVER, then CS high) and goes on, and halts after
    the 5. The timeouts come one RDY bound, one recovery and one frame's start apart. Without the
    bound, the image would stall on the board until the host gave up."""
    from emu.fuzz.unit import FuzzUnit
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    dev, n = DEVICES["unlock"](), 5
    unit = onchip.load(FuzzUnit(onchip.config(dev, 0x1234)), onchip.zero_seeds(dev))
    tr = System([EngineSpec(onchip.compile_loop(dev, n, external=True), Role.P0, fuzz=unit)]).run(60_000 * n)
    e0 = tr.engines[0]
    assert e0.halted and unit.stats.iterations == n and unit.stats.hangs == n
    assert [f.kind for f in unit.history] == ["hang"] * n
    assert sorted(e for _, _, e, pinned in unit.corpus() if pinned) == [1] * n
    tos = [e for e in e0.events if e.kind == "TIMEOUT"]
    assert len(tos) == n and all(e.hi == onchip.EXT_RDY_MAX < e.measured for e in tos), tos
    gaps = {b.cycle - a.cycle for a, b in zip(tos, tos[1:])}
    assert len(gaps) == 1 and 0 < gaps.pop() - onchip.EXT_RDY_MAX - onchip.EXT_RECOVER < 1000, gaps
