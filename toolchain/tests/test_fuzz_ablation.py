"""The timing ablation's tools (emu/fuzz/ablation.py), and the claims of bus-fuzzer.md §10 that its report doesn't
print. Nothing here runs a planned seed."""
from collections import Counter
from dataclasses import replace

import pytest

from emu.compiler import compile_desc
from emu.desc import LineRef, Step
from emu.fuzz import ablation as ab
from emu.fuzz import devices, onchip
from emu.fuzz.campaign import run
from emu.fuzz.devices import MODEL_DEPTH, TableDevice, Target, leak, unlock
from emu.isa import Role
from emu.model.system import EngineSpec, System

SEED = 0x4000   # a development seed (bus-fuzzer.md §9), outside the plan's
TESTED = {n: d for n, d in ab.devices().items() if ab.kind(d) == "time" and n != "leak"}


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


def test_the_report_is_what_the_committed_runs_give():
    want = (ab.HELDOUT.parent / "ablation_output.txt").read_text().rstrip("\n")
    assert ab.report(ab.HELDOUT / "runs_timing.csv") == want


def test_jitter_is_seeded_and_bounded(slow):
    a, b = (ab.View(slow, lambda m: m, 0, 64, SEED).observe(bytes(4)).tokens for _ in range(2))
    assert a == b
    exact = [m for t, m in slow.observe(bytes(4)).steps if t]
    assert all(0 <= x - m <= 64 for x, m in zip(a[::2], exact, strict=True))


def timing_attack(dev: TableDevice) -> int | None:
    """The message at which a plain timing attack reaches the planted state: byte by byte, zeros behind, it tries
    the 256 values and keeps the one whose tokens, the fuzzer's own, differ from the usual ones."""
    view, sent, prefix = ab.View(ab.ExactTarget(dev), ab.stock), 0, b""
    for _ in range(dev.length):
        seen = {}
        for b in range(256):
            msg = (prefix + bytes([b])).ljust(dev.length, b"\0")
            sent += 1
            if dev.reached(msg):
                return sent
            seen[b] = view.observe(msg).tokens
        usual = Counter(seen.values()).most_common(1)[0][0]
        prefix += bytes([next((b for b in seen if seen[b] != usual), 0)])
    return None


def test_a_plain_timing_attack_needs_few_messages():
    assert {n: timing_attack(d) for n, d in TESTED.items()} == {
        "pin_early_exit_compare": 915, "modem_escape_plus_plus_plus": 556, "temperature_sensor_busy_window": 305,
        "eeprom_locked_page_write": 641, "bootloader_password_compare": 778, "secure_element_retry_backoff": 650}


def one_message_per_state_sequence(dev: TableDevice) -> list[bytes]:
    msgs = [b""]
    for _ in range(dev.length):
        msgs = [m + bytes([b]) for m in msgs for b in {dev.path(m + bytes([b])): b for b in range(256)}.values()]
    assert len({dev.path(m) for m in msgs}) == len(msgs)
    return msgs


def loop_image(dev: TableDevice, aim: int = 0):
    """onchip.py's loop, with a followed HOLD of `aim` cycles on RDY before each wait for it."""
    d = onchip.build(dev, 1)
    if aim:
        rdy = LineRef("rdy", next(i for i, line in enumerate(d.lines) if line.name == "rdy"))
        prof, steps, level = d.profile("AIM", nom=aim), [], 0
        for s in d.steps:
            steps.append(s)
            if s.kind == "xfer" and s.args["src"] == "fz":
                steps.append(Step("hold", {"line": rdy, "level": level, "prof": prof, "abort": True}, "dev", None, s.loc, 0))
                level ^= 1
        for i, s in enumerate(steps):
            s.index = i
        d.steps = steps
    return compile_desc(d, check_timing=False, prog_depth=MODEL_DEPTH)


def real_hold(dev: TableDevice, base: int, msgs: list[bytes]) -> list[onchip.Seen]:
    """What the fuzz unit gets from `dev` made `base` cycles slower, with a real HOLD aimed as a host would aim it:
    to just before the all-zero message's quickest answer."""
    slow = replace(dev, delay={s: dev.delay.get(s, 0) + base for s in dev.states()})
    waits = [m for timed, m in ab.ExactTarget(dev).observe(bytes(dev.length)).steps[:2 * dev.length] if timed]
    ctrl, device, seen = loop_image(slow, min(waits) + base - ab.AIM_MARGIN), loop_image(slow), []
    for msg in msgs:
        unit = onchip._Probe(onchip.config(slow, SEED), msg)
        tr = System([EngineSpec(ctrl, Role.P0, fuzz=unit), EngineSpec(device, Role.P1, engine=1)]).run(
            onchip.MAX_TICKS_PER_ITER)
        assert tr.quiescent and unit.hung != unit.ended
        seen.append(onchip.Seen(unit.reads, tuple(unit.tokens), tuple(unit.kinds), unit.hung))
    return seen


@pytest.mark.parametrize("name", TESTED)
def test_a_real_hold_shows_progress_on_a_slow_device(name, monkeypatch):
    """10 and 52 us slower: messages that take the device through different states give different tokens. At 52 us
    the image without the HOLD hides some of them on every device."""
    monkeypatch.setattr(devices, "LEAK_RDY_MAX", 3900)   # a longer wait than the image's own limit
    msgs = one_message_per_state_sequence(TESTED[name])
    for base in (400, 2100):
        seen = real_hold(TESTED[name], base, msgs)
        assert len({s.tokens for s in seen}) == len(msgs) and not any(s.hang for s in seen)
    stock = ab.View(ab.ExactTarget(TESTED[name]), ab.stock, 2100)
    assert len({stock.observe(m).tokens for m in msgs}) < len(msgs)


def test_an_answer_before_half_the_hold_is_a_false_hang():
    """5 us slower, a right byte is answered after 228 cycles, and a wrong one after 548."""
    seen = real_hold(TESTED["secure_element_retry_backoff"], 200, [bytes(4), bytes.fromhex("bf000000")])
    assert [s.hang for s in seen] == [False, True]
