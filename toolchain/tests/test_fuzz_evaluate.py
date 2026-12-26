"""The pre-registered evaluation (emu/fuzz/evaluate.py, bus-fuzzer.md §8): its statistics on data
with known answers, the blind random arm against its exact expectation, the pairing, the fixture
loader and the decision rule. The family-wise error rate runs with FUZZ_LONG=1 (~15 s)."""
import csv
import hashlib
import itertools
import json
import math
import os
import random
from dataclasses import replace
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest

from emu.fuzz import evaluate as ev
from emu.fuzz.campaign import Report
from emu.fuzz.devices import DEVICES, TableDevice, Target, key
from emu.isa import PROG_DEPTH

N = 30_000
# RDY's latency bucket depends on which of the 8 bytes matched: the cache must tell them apart
LATE = TableDevice("late", 2, {0: {b: 1 for b in range(1, 9)}}, delay={1: 90}, planted=1)


def times(rng, mean, n=ev.PAIRS):
    """n geometric times to a find, censored at N."""
    t = [math.ceil(rng.expovariate(1 / mean)) for _ in range(n)]
    return [x if x <= N else None for x in t]


def reports(found, arm=ev.LEARN, seeds=range(1, ev.PAIRS + 1), hits=0):
    return [Report("d", s, arm == ev.LEARN, N, f, 1, hits=hits) for s, f in zip(seeds, found)]


# ---- the paired test ---------------------------------------------------------------------
def test_signflip_known_answers():
    p, score = ev.signflip(list(range(1, 21)), [None] * 20)
    assert p == 2 / 2 ** 20 and score > 0
    assert ev.signflip([1, 2, 3], [4, 5, 6])[0] == 2 / 8
    assert ev.signflip([None] * 20, [None] * 20) == (1.0, 0)
    assert ev.signflip([7] * 20, [7] * 20) == (1.0, 0)


def test_signflip_equals_every_sign_pattern_enumerated():
    """Against a direct enumeration with textbook midranks, on short samples with ties and
    censored times."""
    rng = random.Random(1)
    for _ in range(40):
        a, b = ([rng.choice([1, 2, 2, 5, 9, 14, None]) for _ in range(7)] for _ in range(2))
        pool = [N + 1 if t is None else t for t in a + b]
        mid = [Fraction(sum(v < t for v in pool)) + Fraction(sum(v == t for v in pool) + 1, 2) for t in pool]
        d = [y - x for x, y in zip(mid[:7], mid[7:])]
        sums = [sum(s * v for s, v in zip(sign, d)) for sign in itertools.product((1, -1), repeat=7)]
        p, score = ev.signflip(a, b)
        assert p == sum(abs(s) >= abs(sum(d)) for s in sums) / len(sums) or sum(d) == 0 and p == 1
        assert (score > 0, score < 0) == (sum(d) > 0, sum(d) < 0)
        assert ev.signflip(b, a) == (p, -score)


def test_a_censored_time_is_later_than_any_find_and_no_more():
    a, b = [10, 200, None, 4000, None], [None, 100, 29_000, None, None]
    late = [N + 1 if t is None else t for t in a], [N + 1 if t is None else t for t in b]
    assert ev.signflip(a, b) == ev.signflip(*late)


@pytest.mark.parametrize("mean", [500, 40_000])   # nothing censored; about half censored
def test_false_positive_rate_without_an_effect(mean):
    rng = random.Random(mean)
    hits = sum(ev.signflip(times(rng, mean), times(rng, mean))[0] <= 0.05 for _ in range(400))
    assert 0.02 <= hits / 400 <= 0.083   # 0.05, and 3 standard errors above it


def test_a_large_effect_is_found_in_the_right_direction():
    rng = random.Random(2)
    for _ in range(20):
        fast, slow = times(rng, 2000), times(rng, 60_000)
        p, score = ev.signflip(fast, slow)
        assert p < 0.05 / 24 and score > 0


def test_holm_known_answer():
    assert ev.holm([0.01, 0.04, 0.03, 0.005]) == pytest.approx([0.03, 0.06, 0.06, 0.02])
    assert ev.holm([0.9, 0.8]) == [1.0, 1.0]


# ---- the effect size and the binomial ----------------------------------------------------
def test_speedup_known_answers():
    a = list(range(100, 2100, 100))
    assert ev.speedup(a, [2 * t for t in a], N) == pytest.approx((2, 2, 2))
    r, lo, hi = ev.speedup([N // 2] * 10 + [N] * 10, [None] * 20, N)   # censored: the budget, no more
    assert r == pytest.approx(4 / 3) and lo < r < hi


@pytest.mark.parametrize("fast,slow", [(2000, 20_000), (6000, 10 ** 7)])
def test_speedup_interval_covers_the_truth(fast, slow):
    def restricted(mean):
        return mean * (1 - math.exp(-N / mean))
    rng, true, inside = random.Random(3), restricted(slow) / restricted(fast), 0
    for _ in range(500):
        _, lo, hi = ev.speedup(times(rng, fast), times(rng, slow), N)
        inside += lo <= true <= hi
    assert 0.91 <= inside / 500 <= 0.98


def test_binomial_p_is_twice_the_smaller_tail():
    for n, p in ((20, 0.5), (30, 0.07)):
        pmf = [comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(n + 1)]
        for k in range(n + 1):
            assert ev.binomial_p(k, n, p) == pytest.approx(min(1, 2 * min(sum(pmf[:k + 1]), sum(pmf[k:]))))
    # 600K messages at 1e-6: close to Poisson(0.6)
    poisson = [math.exp(-0.6) * 0.6 ** k / math.factorial(k) for k in range(40)]
    assert ev.binomial_p(0, 600_000, 1e-6) == 1
    assert ev.binomial_p(9, 600_000, 1e-6) == pytest.approx(2 * sum(poisson[9:]), rel=1e-3)


# ---- the blind random arm ----------------------------------------------------------------
def test_hit_probability_equals_every_message_tried():
    rng = random.Random(4)
    for _ in range(4):
        rules = {s: {rng.randrange(256): rng.randrange(4) for _ in range(3)} for s in range(3)}
        d = TableDevice("r", 2, rules, default={1: 1, 2: 3}, halt=frozenset({2}), planted=3)
        brute = sum(d.reached(bytes(m)) for m in itertools.product(range(256), repeat=2))
        assert ev.hit_probability(d) == Fraction(brute, 65536)
    # hang: 5A C3 at one of 3 places in 4 bytes, or at both ends
    assert ev.hit_probability(DEVICES["hang"]()) == Fraction(3, 2 ** 16) - Fraction(1, 2 ** 32)


def test_random_arm_meets_its_exact_expectation_and_the_mutating_baseline_does_not():
    """6 bytes and one planted byte value at any place: p is about 6/256."""
    d = TableDevice("r", 6, {0: {0x9C: 1}}, default={1: 1}, reply={1: 1}, planted=1)
    iters, p = 500, ev.hit_probability(d)
    arms = ev.campaigns(Target(d), ev.paired_seeds(), iters)
    assert ev.binomial_p(sum(r.hits for r in arms[ev.RAND]), 20 * iters, float(p)) > 0.01
    mean = sum(r.found for r in arms[ev.RAND]) / 20
    assert abs(mean * p - 1) < 3 / math.sqrt(20)          # a geometric time: mean and deviation 1/p
    assert ev.binomial_p(sum(r.hits for r in arms[ev.OFF]), 20 * iters, float(p)) < 1e-6


def test_random_messages_depend_on_seed_and_device_and_nothing_is_learned():
    d = DEVICES["unlock"]()

    def sent(dev, seed):
        u = ev.random_unit(dev, seed, 50)
        out = []
        for _ in range(50):
            u.next()
            out.append(bytes(u.read_byte() for _ in range(dev.length)))
            u.tok(out[-1][0])
            u.end()
        assert u.corpus() == []
        return out
    a = sent(d, 1)
    assert a == sent(d, 1) and len(set(a)) == 50
    assert not set(a) & set(sent(d, 2)) and not set(a) & set(sent(replace(d, name="other"), 1))


# ---- pairing, fixtures and seeds ---------------------------------------------------------
def test_arms_share_seeds_in_order_and_do_not_affect_each_other():
    seeds = ev.paired_seeds()
    arms = ev.campaigns(Target(LATE), seeds, 60)
    assert [[r.seed for r in arms[a]] for a in ev.ARMS] == [seeds] * 3
    alone = ev.campaigns(Target(LATE), seeds[::-1], 60)      # another order fills the cache otherwise
    assert {a: rs[::-1] for a, rs in alone.items()} == arms


def test_unpaired_runs_are_refused():
    ok = {a: reports([5] * 20, a) for a in ev.ARMS}
    ev.compare({"d": ok})
    with pytest.raises(AssertionError):
        ev.compare({"d": {**ok, ev.OFF: reports([5] * 20, ev.OFF, seeds=range(20, 0, -1))}})


@pytest.mark.parametrize("length", ev.LENGTHS)
def test_every_length_compiles_and_the_cache_is_exact(length):
    target = ev.prepare(replace(LATE, length=length))
    rng = random.Random(length)
    seen = {}
    for m in [bytes([b]) + bytes(length - 1) for b in (1, 8)] + [
            bytes(rng.choice([0, 1, 8, rng.randrange(256)]) for _ in range(length)) for _ in range(4)]:
        assert target.observe(m) == target.simulate(m)
        seen[key(target.dev, m)] = target.observe(m)
    assert len({o.tokens for o in seen.values()}) > 1


def test_fixtures_load_from_python_and_json(tmp_path):
    from emu.fuzz import devices
    want = [f() for f in DEVICES.values()]
    fields = ("name", "length", "rules", "default", "reply", "halt", "delay", "planted", "doc")
    shown = [[getattr(d, k) for k in fields] for d in ev.load_fixtures(ev.Path(devices.__file__))]
    assert shown == [[getattr(d, k) for k in fields] for d in want]
    py = tmp_path / "a.py"
    py.write_text("from .devices import TableDevice\nDEVICES = [TableDevice('a', 3, {0: {7: 1}}, planted=1)]\n")
    assert ev.load_fixtures(py) == [TableDevice("a", 3, {0: {7: 1}}, planted=1)]
    js = tmp_path / "a.json"
    js.write_text(json.dumps([{k: sorted(v) if k == "halt" else v for k, v in vars(d).items()} for d in want]))
    assert ev.load_fixtures(js) == want
    py.write_text(py.read_text().replace("[T", "2 * [T"))
    with pytest.raises(ValueError, match="own name"):
        ev.load_fixtures(py)


@pytest.mark.parametrize("dev,why", [
    (replace(DEVICES["unlock"](), length=2), "no message reaches"),
    (replace(DEVICES["unlock"](), length=7), "outside 2 to 6"),
    (TableDevice("z", 2, {0: {0: 1}}, planted=1), "all-zero"),
    (TableDevice("b", 2, {0: {256: 1}}, planted=1), "outside 0 to 255"),
    (TableDevice("big", 6, {0: {b: 1 for b in range(1, 256)}}, planted=1), "role block longer than 511"),
])
def test_a_fixture_that_cannot_test_anything_is_excluded_with_its_reason(dev, why):
    with pytest.raises(ValueError, match=why):
        ev.prepare(dev)


def test_a_device_longer_than_the_chips_program_memory_answers_as_its_table_says():
    dev = TableDevice("big", 6, {0: {b: 1 for b in range(1, 90)}, 1: {0xA5: 2}}, default={1: 1, 2: 2},
                      reply={1: 0x11, 2: 0x22}, planted=2)
    target = ev.prepare(dev)
    assert len(target.image.words) > PROG_DEPTH
    for m in (bytes(6), bytes([0, 0, 89, 0, 0xA5, 0]), bytes([0, 0, 0, 0, 1, 0xA5])):
        obs = target.simulate(m)
        assert not obs.hang and list(obs.tokens[1:12:2]) == [dev.reply.get(s, 0) for s in dev.path(m)]


def test_no_held_out_device_is_excluded_and_the_file_is_the_registered_one():
    path = Path(ev.__file__).with_name("heldout") / "devices.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "bc4cd9449a8d86ea0535a7c24e106e6af44066460d0433a5f8a7c6eeeb34805b")   # bus-fuzzer.md §8.2
    devs = ev.load_fixtures(path)
    assert len(devs) == 12
    for dev in devs:
        ev.prepare(dev)


def test_the_seeds_are_the_20_that_8_2_lists():
    """§8.2's list, which `printf 'JS-ASIC B3 seed:%s' $i | sha256sum` gives for i = 0, 1, 2, ..."""
    s = ev.paired_seeds()
    assert [f"{x:04x}" for x in s] == """
        60ea 606c f9af ff4a 9c46 fb29 9a63 fc25 e97b b455
        67d1 0e20 1280 e8e4 f746 2de9 0235 51ae 1a28 bd22
        """.split()
    assert len(set(s)) == 20 and not {0, 0xACE1, 0x5EED, 0x1D2C, 0xBEEF, 0x7A3B, 0xB7EC} & set(s)


# ---- the decision rule -------------------------------------------------------------------
def test_verdicts_need_both_baselines_for_a_win_and_one_for_a_loss():
    assert ev.verdict([ev.WIN, ev.WIN]) == ev.WIN
    assert ev.verdict([ev.WIN, ev.NONE]) == ev.NONE
    assert ev.verdict([ev.WIN, ev.LOSS]) == ev.LOSS


@pytest.mark.parametrize("won,lost,holds", [(7, 0, True), (6, 0, False), (7, 1, False), (8, 1, True), (9, 2, False),
                                            (10, 2, True), (12, 0, True), (0, 12, False)])
def test_the_claim_over_12_fixtures(won, lost, holds):
    assert ev.claim_holds([ev.WIN] * won + [ev.LOSS] * lost + [ev.NONE] * (12 - won - lost), 12) == holds
    assert ev.claim_holds([ev.WIN] * won + [ev.LOSS] * lost, 12) == holds      # the rest were excluded


def test_the_report_names_wins_nulls_losses_and_a_broken_random_arm():
    fast, never, slow = list(range(500, 2500, 100)), [None] * 20, list(range(9000, 11000, 100))
    hang = DEVICES["hang"]()                    # p = 3/65536: 27.5 hits expected in 600K messages
    data = {"w": (fast, never, slow), "n": (fast, never, fast), "l": (slow, never, fast), "m": (never,) * 3}
    results = {n: {a: reports(f, a, hits=1 if a == ev.RAND else 0) for a, f in zip(ev.ARMS, fs)}
               for n, fs in data.items()}
    targets = {n: Target(hang) for n in data}
    text = ev.report(results, targets, {"x": "too long"})
    for line in ("- **learning wins: 1 of 5.** w\n", "- **no difference: 2 of 5.** n, m\n",
                 "- **learning loses: 1 of 5.** l\n", "- **excluded: 1 of 5.** x: too long\n",
                 "| m | **no difference** | no difference | – | 0/0/20 | 1 |",
                 "both baselines (the claim): DOES NOT HOLD"):
        assert line in text
    for r in results["w"][ev.RAND]:
        r.hits = 10
    text = ev.report(results, targets, {})
    assert "VOID" in text and "HOLD" not in text


def test_the_command_runs_every_arm_and_writes_every_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ev, "BUDGET", 40)
    f = tmp_path / "f.py"
    f.write_text("from .devices import TableDevice\n"
                 "DEVICES = {n: TableDevice(n, k, {0: {7: 1}}, planted=1) for n, k in (('a', 2), ('b', 9))}\n")
    assert ev.main([str(f), "--csv", str(tmp_path / "o.csv")]) == 0
    rows = list(csv.DictReader((tmp_path / "o.csv").open()))
    assert len(rows) == 60 and {r["arm"] for r in rows} == set(ev.ARMS) and {r["budget"] for r in rows} == {"40"}
    assert "excluded: 1 of 2.** b: length 9" in capsys.readouterr().out


@pytest.mark.skipif(not os.environ.get("FUZZ_LONG"), reason="400 synthetic experiments: set FUZZ_LONG=1")
def test_family_wise_error_rate_without_an_effect():
    """12 devices with no effect, half of them often censored: some device gets a verdict other
    than "no difference" in at most 5% of experiments, and the claim never holds."""
    rng, wrong = random.Random(6), 0
    for _ in range(400):
        res = {str(d): {a: reports(times(rng, 3000 if d % 2 else 40_000), a) for a in ev.ARMS} for d in range(12)}
        comps = ev.compare(res)
        vs = [ev.verdict([comps[d, b].outcome for b in ev.BASELINES]) for d in res]
        wrong += any(v != ev.NONE for v in vs)
        assert not ev.claim_holds(vs, 12)
    assert wrong / 400 <= 0.083   # 0.05, and 3 standard errors above it
