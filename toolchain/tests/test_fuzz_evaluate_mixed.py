"""The pre-registered test of the mixed fuzzer (emu/fuzz/evaluate_mixed.py, bus-fuzzer.md §9)."""
import csv
import hashlib
import math
import random

import pytest

from emu.fuzz import evaluate as ev
from emu.fuzz import evaluate_mixed as em
from emu.fuzz.campaign import Report
from emu.fuzz.devices import DEVICES

FAST, SLOW, NEVER = list(range(500, 2500, 50)), list(range(9000, 13000, 100)), [None] * 40


def times(mixed, today, off, rand):
    return dict(zip(em.ARMS, (mixed, today, off, rand)))


def decided(t):
    return em.decide(t, em.compare(t))


def test_seeds_are_new_and_the_ones_9_2_lists():
    s = em.paired_seeds()
    assert len(set(s)) == 40 and not set(s) & ({0} | ev.USED | set(ev.paired_seeds()) | set(em.DEVELOPMENT_SEEDS))
    drawn = [int(hashlib.sha256(f"JS-ASIC mixed seed:{i}".encode()).hexdigest()[:4], 16) for i in range(100)]
    assert s == [x for x in drawn if x in s]
    doc = (em.Path(__file__).parents[2] / "docs/design/bus-fuzzer.md").read_text(encoding="utf-8")
    assert " ".join(f"{x:04x}" for x in s) in doc


def test_build_needs_every_condition():
    good = {str(i): times(FAST, SLOW, NEVER, SLOW) for i in range(9)}
    assert decided(good) == ([(w, True) for w, _ in decided(good)[0]], True)
    slower = {**good, "silent": times(SLOW, NEVER, NEVER, FAST)}         # today's learning was worse still
    lost = {**good, "lost": times(SLOW, FAST, NEVER, NEVER)}
    same = {str(i): times(FAST, FAST, NEVER, SLOW) for i in range(9)}    # no better than today's
    for t, unmet in ((slower, ["blind random"]), (lost, ["loses to today's"]), (same, ["beats today's"])):
        rules, build = decided(t)
        assert not build and [w for w, met in rules if not met and any(u in w for u in unmet)]
        assert sum(not met for _, met in rules) == 1


def test_a_slowdown_within_the_margin_is_not_flagged_and_one_past_it_is():
    rng = random.Random(1)

    def geometric(mean):
        return [x if (x := math.ceil(rng.expovariate(1 / mean))) <= em.BUDGET else None for _ in range(40)]
    flagged = {k: sum(bool(em.too_slow({"d": times(geometric(2000 * k), NEVER, NEVER, geometric(2000))}))
                      for _ in range(100)) for k in (1, 2, 5)}
    assert flagged[1] == 0 and flagged[2] <= 9 and flagged[5] >= 90


def test_pooled_is_an_exact_one_sided_test_over_devices():
    assert em.pooled([]) == (1.0, 1.0)
    mean, p = em.pooled([1.6] * 5)
    assert mean == pytest.approx(1.6) and p == 1 / 32
    assert em.pooled([em.KEEP / 2] * 5)[1] == 1
    unseen = times(NEVER, NEVER, NEVER, FAST)
    assert em.pooled_speeds({"a": times(FAST, SLOW, NEVER, NEVER), "b": unseen}) == [em.speed(FAST, SLOW)]


@pytest.mark.parametrize("won,lost,holds", [(7, 0, True), (6, 0, False), (8, 1, True), (7, 1, False)])
def test_the_claim_uses_8_4s_rule(won, lost, holds):
    assert em.claim([em.WIN] * won + [em.LOSS] * lost + [em.NONE] * (12 - won - lost), 12) == holds


def test_a_broken_random_arm_voids_the_report():
    hang = DEVICES["hang"]()
    results = {"d": {a: [Report("d", s, False, em.BUDGET, 5, 1, hits=9) for s in range(40)] for a in em.ARMS}}
    text = em.report(results, {"d": hang}, {})
    assert "VOID" in text and "Build it" not in text


def test_the_command_refuses_an_unregistered_file_and_labels_a_development_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(em, "BUDGET", 40)
    f = tmp_path / "f.py"
    f.write_text("from .devices import TableDevice\n"
                 "DEVICES = {n: TableDevice(n, k, {0: {7: 1}}, planted=1) for n, k in (('a', 2), ('b', 9))}\n")
    args = [str(f), "--csv", str(tmp_path / "o.csv")]
    with pytest.raises(SystemExit):
        em.main(args)
    assert not (tmp_path / "o.csv").exists()
    assert em.main([*args, "--development"]) == 0
    rows = list(csv.DictReader((tmp_path / "o.csv").open()))
    assert len(rows) == 160 and {r["arm"] for r in rows} == set(em.ARMS) and {r["budget"] for r in rows} == {"40"}
    out = capsys.readouterr().out
    assert not {int(r["seed"], 0) for r in rows} & set(em.paired_seeds())
    assert "DEVELOPMENT RUN" in out and "Excluded: 1 of 2. b: length 9" in out and "Build it: NO" in out


def test_the_committed_runs_give_the_report_in_9_7():
    held = em.Path(em.__file__).with_name("heldout")
    assert hashlib.sha256((held / "devices_mixed.json").read_bytes()).hexdigest() == em.FIXTURES_SHA256
    results = {}
    for r in csv.DictReader((held / "runs_mixed.csv").open()):
        results.setdefault(r["device"], {}).setdefault(r["arm"], []).append(
            Report(r["device"], int(r["seed"], 0), r["arm"] == em.TODAY, int(r["budget"]),
                   int(r["found"]) if r["found"] else None, int(r["coverage"]), hits=int(r["hits"])))
    devices = {d.name: d for d in ev.load_fixtures(held / "devices_mixed.json")}
    assert list(results) == list(devices)
    assert all([r.seed for r in rs] == em.paired_seeds() for arms in results.values() for rs in arms.values())
    doc = (em.Path(__file__).parents[2] / "docs/design/bus-fuzzer.md").read_text(encoding="utf-8")
    assert em.report(results, devices, {}) in doc
