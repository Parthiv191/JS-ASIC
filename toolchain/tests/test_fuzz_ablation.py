"""The timing ablation's tools (emu/fuzz/ablation.py). Nothing here runs a planned seed."""
import pytest

from emu.fuzz import ablation as ab
from emu.fuzz.campaign import run
from emu.fuzz.devices import Target, leak, unlock

SEED = 0x4000   # a development seed (bus-fuzzer.md §9), outside the plan's


@pytest.fixture(scope="module")
def slow():
    return ab.ExactTarget(leak())


def test_the_plan_is_fixed():
    seeds = ab.paired_seeds()
    assert len(set(seeds)) == 40 and SEED not in seeds
    timed = [n for n, d in ab.devices().items() if ab.kind(d) == "time"]
    assert timed == ["leak", "pin_early_exit_compare", "modem_escape_plus_plus_plus", "temperature_sensor_busy_window",
                     "eeprom_locked_page_write", "bootloader_password_compare", "secure_element_retry_backoff"]


@pytest.mark.parametrize("msg", ["00000000", "a5000000", "a53c0000", "a53c7e00"])
def test_the_stock_view_is_the_chips_tokens(slow, msg):
    msg = bytes.fromhex(msg)
    assert ab.View(slow, ab.stock).observe(msg) == Target(leak()).observe(msg)


def test_timing_out_drops_latency_and_keeps_replies(slow):
    blind = ab.View(slow, lambda m: None)
    assert blind.observe(bytes.fromhex("a53c0000")) == blind.observe(bytes(4))
    assert blind.observe(bytes.fromhex("a53c7e00")).tokens == (0, 0, 0xE7, 0xE7)


def test_timing_out_changes_nothing_where_the_reply_shows_progress():
    dev = unlock()
    target = ab.ExactTarget(dev)
    a, b = (run(dev, 1500, SEED, True, ab.View(target, t)) for t in (ab.stock, lambda m: None))
    assert (a.found, a.coverage, a.hits) == (b.found, b.coverage, b.hits) and a.coverage > 5


def test_a_long_base_latency_hides_the_hint_and_aiming_shows_it_again(slow):
    hints = [bytes.fromhex(m) for m in ("00000000", "a5000000", "a53c0000")]

    def seen(token, base):
        v = ab.View(slow, token, base)
        return len({v.observe(m).tokens for m in hints})
    assert seen(ab.stock, 0) == 3
    assert seen(ab.stock, 5000) == 1
    assert seen(ab.aimed(slow, 5000), 5000) == 3


def test_every_seed_has_its_own_base():
    bases = [ab.base_of(400, s) for s in ab.paired_seeds()]
    assert all(400 <= b <= 800 for b in bases) and len(set(bases)) > 30


def test_jitter_is_seeded_and_bounded(slow):
    a, b = (ab.View(slow, lambda m: m, 0, 64, SEED).observe(bytes(4)).tokens for _ in range(2))
    assert a == b
    exact = [m for t, m in slow.observe(bytes(4)).steps if t]
    assert all(0 <= x - m <= 64 for x, m in zip(a[::2], exact, strict=True))
