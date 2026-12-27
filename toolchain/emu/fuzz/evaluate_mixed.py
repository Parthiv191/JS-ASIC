"""The pre-registered test of the mixed fuzzer (bus-fuzzer.md §9): `mixed.MixedUnit` against today's
learning, feedback off and blind random, on fixtures from a file, 40 paired seeds each.

    python -m emu.fuzz.evaluate_mixed FIXTURES --csv runs.csv

The seeds, the budget, the arms and the rules are constants: §9 fixed them before any result. The
command refuses a file whose SHA-256 is not `FIXTURES_SHA256`, which is filled in when the devices
arrive; `--development` runs any file, on seeds used before, and labels the output as no evidence. The exact paired test, Holm
and the fixture checks are §8's (evaluate.py).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import math
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import evaluate as ev
from .campaign import Report, run
from .devices import TableDevice, Target
from .mixed import MixedUnit
from .unit import FuzzConfig

FIXTURES_SHA256 = "e33d2fb7cea28eedef2896651cce3ebfea6722bad6144dc34c753427a11ad438"   # §9.2, filled in before the run
MIXED, TODAY, OFF, RAND = ARMS = ("mixed", "today's learning", "feedback off", "blind random")
BASELINES = (TODAY, OFF, RAND)
WIN, NONE, LOSS = OUTCOMES = ("wins", "no difference", "loses")
PAIRS = 40
BUDGET = 30_000
ALPHA = 0.05
KEEP = 0.8             # the pooled speed against today's learning that the mixed fuzzer must show it exceeds
SEEN = 0.1             # a device enters the pooled speed if either arm found it in this share of runs
SLOWER = 2             # and how many times slower than blind random no device may show it to be
DEVELOPMENT_SEEDS = range(0x4000, 0x10000, 257)


def paired_seeds() -> list[int]:
    """The seeds §9.2 lists: 16 bits of SHA-256 over a fixed string and a counter, skipping 0, repeats
    and every seed used before."""
    used = {0, *ev.USED, *ev.paired_seeds(), *DEVELOPMENT_SEEDS}
    drawn = (int.from_bytes(hashlib.sha256(f"JS-ASIC mixed seed:{i}".encode()).digest()[:2], "big")
             for i in itertools.count())
    return list(itertools.islice(dict.fromkeys(s for s in itertools.islice(drawn, 4 * PAIRS) if s not in used), PAIRS))


def campaign(target: Target, arm: str, seed: int) -> Report:
    dev = target.dev
    unit = {MIXED: lambda: MixedUnit(FuzzConfig(seed=seed, length=dev.length)),
            RAND: lambda: ev.random_unit(dev, seed, BUDGET)}.get(arm, lambda: None)()
    return run(dev, BUDGET, seed, arm == TODAY, target, unit=unit)


# ---- statistics --------------------------------------------------------------------------
def speed(a: list[int | None], b: list[int | None]) -> float:
    """b's mean iterations over a's, each run counted up to its find or the budget; above 1, a is faster."""
    return math.prod(statistics.mean(BUDGET if t is None else t for t in v) ** s for v, s in ((a, -1), (b, 1)))


def pooled(speeds: list[float]) -> tuple[float, float]:
    """The geometric mean of the devices' speeds against today's learning, and the exact one-sided
    sign-flip p-value for "it is KEEP or less": every sign pattern of the devices' log distances from
    KEEP is counted. The devices are the sample here, not the seeds."""
    d = [math.log(s / KEEP) for s in speeds]
    if not d:
        return 1.0, 1.0
    at_least = sum(sum(x if up else -x for x, up in zip(d, signs)) >= sum(d) - 1e-9
                   for signs in itertools.product((True, False), repeat=len(d)))
    return math.exp(statistics.mean(map(math.log, speeds))), at_least / 2 ** len(d)


# ---- the rules (§9.4) --------------------------------------------------------------------
@dataclass(frozen=True)
class Comparison:
    """The mixed fuzzer against one baseline on one device."""
    p: float               # Holm-adjusted over every device and baseline
    speed: float
    outcome: str


Times = dict[str, dict[str, list[int | None]]]   # device -> arm -> each pair's iterations to the find


def compare(times: Times) -> dict[tuple[str, str], Comparison]:
    keys = [(n, b) for n in times for b in BASELINES]
    tests = [ev.signflip(times[n][MIXED], times[n][b]) for n, b in keys]
    out = {}
    for (n, b), p, (_, score) in zip(keys, ev.holm([p for p, _ in tests]), tests):
        s = speed(times[n][MIXED], times[n][b])
        out[n, b] = Comparison(p, s, NONE if p > ALPHA else LOSS if score < 0 else WIN if s > 1 else NONE)
    return out


def pooled_speeds(times: Times) -> list[float]:
    """The speed against today's learning on each device that either of the two arms found in at least
    SEEN of its runs. The others have no speed to compare."""
    return [speed(t[MIXED], t[TODAY]) for t in times.values()
            if max(sum(x is not None for x in t[a]) for a in (MIXED, TODAY)) >= SEEN * PAIRS]


def ahead(outcomes: list[str]) -> bool:
    """More wins than losses, by an exact two-sided sign test at 5%."""
    won, lost = outcomes.count(WIN), outcomes.count(LOSS)
    return won > lost and ev.binomial_p(won, won + lost, 0.5) <= ALPHA


def too_slow(times: Times) -> list[str]:
    """The devices on which mixed is more than SLOWER times slower than blind random: the paired test
    against the random arm's times times SLOWER, each at 5% with no correction, which can only stop a build."""
    out = []
    for n, t in times.items():
        slowed = [None if x is None or x * SLOWER > BUDGET else x * SLOWER for x in t[RAND]]
        p, score = ev.signflip(t[MIXED], slowed)
        if p <= ALPHA and score < 0:
            out.append(n)
    return out


def decide(times: Times, comps: dict[tuple[str, str], Comparison]) -> tuple[list[tuple[str, bool]], bool]:
    """§9.4: each condition with whether it is met, and the answer to "build it?": all of them."""
    today, off = ([comps[n, b].outcome for n in times] for b in (TODAY, OFF))
    mean, p = pooled(pooled_speeds(times))
    slow = too_slow(times)
    rules = [("beats today's learning on more devices than it loses to, by the sign test", ahead(today)),
             ("loses to today's learning on no device", LOSS not in today),
             (f"keeps more than {KEEP} of today's speed (pooled {mean:.2f}, p = {p:.2g})", p <= ALPHA),
             ("beats feedback off on more devices than it loses to, by the sign test", ahead(off)),
             (f"is more than {SLOWER} times slower than blind random on no device"
              + (f" ({', '.join(slow)})" if slow else ""), not slow)]
    return rules, all(met for _, met in rules)


def claim(outcomes: list[str], fixtures: int) -> bool:
    """§8.4's rule: wins on more than half of all fixtures, and more wins than losses."""
    return outcomes.count(WIN) > fixtures / 2 and ahead(outcomes)


# ---- the report --------------------------------------------------------------------------
def report(results: dict[str, dict[str, list[Report]]], devices: dict[str, TableDevice], excluded: dict[str, str]) -> str:
    for arms in results.values():
        assert len({tuple(r.seed for r in rs) for rs in arms.values()}) == 1, "the arms' runs are not paired"
    times = {n: {a: [r.found for r in rs] for a, rs in arms.items()} for n, arms in results.items()}
    comps = compare(times)
    fixtures = len(results) + len(excluded)

    def median(v: list[int | None]) -> str:
        m = statistics.median(t or math.inf for t in v)
        return f">{BUDGET}" if m == math.inf else f"{m:g}"

    out = [f"Speed: the baseline's mean iterations to the find over mixed's, each run counted up to the budget. "
           f"The outcome rests on p, Holm-adjusted over all {len(comps)} tests.", "",
           "| Device | " + " | ".join(f"vs {b} | speed | p" for b in BASELINES) + " |",
           "|---|" + "---|" * 3 * len(BASELINES)]
    for n in results:
        cells = [comps[n, b] for b in BASELINES]
        out.append(f"| {n} | " + " | ".join(f"{c.outcome} | {c.speed:.2f} | {c.p:.2g}" for c in cells) + " |")
    out += ["", f"Runs that found the planted state (of {PAIRS}) and the median iterations to it, as "
            f"{' / '.join(ARMS)}. The last column checks the blind random arm against its exact expectation.", "",
            "| Device | Found | Median iterations | Random: hits, expected (p) |", "|---|---|---|---|"]
    broken = []
    for n, arms in results.items():
        p = float(ev.hit_probability(devices[n]))
        hits, sent = sum(r.hits for r in arms[RAND]), PAIRS * BUDGET
        check = ev.binomial_p(hits, sent, p)
        if check <= ev.CHECK_ALPHA / len(results):
            broken.append(n)
        out.append(f"| {n} | {' / '.join(str(PAIRS - times[n][a].count(None)) for a in ARMS)} | "
                   f"{' / '.join(median(times[n][a]) for a in ARMS)} | {hits}, {sent * p:.4g} ({check:.2g}) |")
    out += ["", f"Excluded: {len(excluded)} of {fixtures}. " + "; ".join(f"{n}: {e}" for n, e in excluded.items()), ""]
    if broken:
        return "\n".join(out + [f"**VOID: the blind random arm misses its exact expectation on {', '.join(broken)}. "
                                "Fix the harness; no result above counts.**"])
    rules, build = decide(times, comps)
    out += [f"- {'met' if met else 'NOT MET'}: {what}" for what, met in rules]
    out += ["", f"**Build it: {'YES' if build else 'NO'}.**", ""]
    pair = {n: {comps[n, b].outcome for b in (OFF, RAND)} for n in results}
    both = [WIN if o == {WIN} else LOSS if LOSS in o else NONE for o in pair.values()]
    for what, vs in [("both feedback off and blind random (the claim)", both)] + [
            (f"{b} alone", [comps[n, b].outcome for n in results]) for b in BASELINES]:
        out.append(f"- **Mixed beats {what}: {'HOLDS' if claim(vs, fixtures) else 'DOES NOT HOLD'}** ("
                   + ", ".join(f"{vs.count(o)} {o}" for o in OUTCOMES) + f", {len(excluded)} excluded).")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m emu.fuzz.evaluate_mixed", description=__doc__.splitlines()[0])
    ap.add_argument("fixtures", type=Path)
    ap.add_argument("--csv", type=Path, required=True, help="one row per run")
    ap.add_argument("--development", action="store_true", help="any file, on used seeds; the output is labelled as no evidence")
    a = ap.parse_args(argv)
    digest = hashlib.sha256(a.fixtures.read_bytes()).hexdigest()
    if not a.development and digest != FIXTURES_SHA256:
        ap.error(f"{a.fixtures} has SHA-256 {digest}; §9.2 registers {FIXTURES_SHA256 or 'no file yet'}")
    if a.development:
        print("**DEVELOPMENT RUN: not evidence.**\n")
    seeds = list(DEVELOPMENT_SEEDS[:PAIRS]) if a.development else paired_seeds()
    t0 = time.time()
    targets: dict[str, Target] = {}
    excluded: dict[str, str] = {}
    for dev in ev.load_fixtures(a.fixtures):
        try:
            targets[dev.name] = ev.prepare(dev)
        except ValueError as e:
            excluded[dev.name] = str(e)
    print(f"Fixtures: {a.fixtures.name}, SHA-256 {digest}. Budget: {BUDGET} iterations a run.\n"
          f"Seeds: {' '.join(f'{s:04x}' for s in seeds)}\n", flush=True)
    results: dict[str, dict[str, list[Report]]] = {}
    with a.csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(("device", "length", "arm", "seed", "budget", "found", "hits", "coverage"))
        for name, target in targets.items():
            results[name] = {arm: [campaign(target, arm, s) for s in seeds] for arm in ARMS}
            w.writerows((name, target.dev.length, arm, f"{r.seed:#06x}", r.iters, r.found, r.hits, r.coverage)
                        for arm, rs in results[name].items() for r in rs)
            f.flush()
            print(f"{name}: {time.time() - t0:.0f} s", file=sys.stderr, flush=True)
    print(report(results, {n: t.dev for n, t in targets.items()}, excluded))
    print(f"\n({time.time() - t0:.0f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
