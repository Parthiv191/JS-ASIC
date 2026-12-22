"""The pre-registered test of the learning claim (bus-fuzzer.md §8): learning against the
no-feedback baseline and a blind random one, on fixtures from a file, 20 paired seeds each.

    python -m emu.fuzz.evaluate FIXTURES --csv runs.csv

FIXTURES holds `TableDevice`s (devices.py) under the name `DEVICES`: a .py with a dict or list of
devices or of functions that return one, as devices.py itself has, or a .json list of objects with
TableDevice's fields. The seeds, the budget and the rule are constants: §8 fixed them before any
result, so there is no option to change them.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import random
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from ..compiler import CompileError, CompileWarning
from .campaign import SEEDS, Report, run
from .devices import TableDevice, Target
from .unit import FuzzConfig, FuzzUnit

LEARN, OFF, RAND = ARMS = ("learning", "feedback off", "blind random")
BASELINES = (OFF, RAND)
WIN, NONE, LOSS = OUTCOMES = ("learning wins", "no difference", "learning loses")
PAIRS = 20
BUDGET = 30_000        # iterations a run
ALPHA = 0.05
T_975 = 2.093          # Student's t, 97.5%, PAIRS - 1 = 19 degrees of freedom
CHECK_ALPHA = 0.001    # the random arm's harness check, over all devices
LENGTHS = range(2, 7)

# Every LFSR seed that fuzzer work has used and recorded: §7.3's five, 0xB7EC (it prompted the
# 4-entry ring), the ones the RTL and co-sim tests were tuned on, and #139's 200 held-out ones.
USED = {*SEEDS, 0xB7EC, 0x1234, 0x1246, 2311, 215, 2, *random.Random(0xC0FFEE139).sample(range(1, 65536), 220)}


# ---- fixtures and seeds ------------------------------------------------------------------
def load_fixtures(path: Path) -> list[TableDevice]:
    if path.suffix == ".json":
        def num(v):
            return int(v, 0) if isinstance(v, str) else v

        def table(d):
            return {num(k): num(v) for k, v in d.items()}

        devs = [TableDevice(**{**o, "rules": {num(s): table(r) for s, r in o["rules"].items()},
                               **{k: table(o[k]) for k in ("default", "reply", "delay") if k in o},
                               "halt": frozenset(map(num, o.get("halt", ()))), "planted": num(o["planted"])})
                for o in json.loads(path.read_text())]
    else:
        # a name inside this package, so the file's relative imports work as devices.py's do
        spec = importlib.util.spec_from_file_location(f"{__package__}._fixtures", path)
        mod = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        items = mod.DEVICES.values() if isinstance(mod.DEVICES, dict) else mod.DEVICES
        devs = [d() if callable(d) else d for d in items]
    if not devs or len({d.name for d in devs}) != len(devs):
        raise ValueError(f"{path}: needs at least one device, each with its own name")
    return devs


def seeds_for(digest: str) -> list[int]:
    """The LFSR seeds: 16 bits of SHA-256 over the fixture file's own SHA-256 and a counter, minus
    0, repeats and USED. They follow from a file the harness's author had not seen."""
    out: list[int] = []
    i = 0
    while len(out) < PAIRS:
        s = int.from_bytes(hashlib.sha256(f"JS-ASIC B3 seed:{digest}:{i}".encode()).digest()[:2], "big")
        if s and s not in USED and s not in out:
            out.append(s)
        i += 1
    return out


def hit_probability(dev: TableDevice) -> Fraction:
    """P(one uniform random message reaches the planted state), exact: the distribution over
    states, byte by byte."""
    live, hit = {0: Fraction(1)}, Fraction(0)
    for _ in range(dev.length):
        after: dict[int, Fraction] = defaultdict(Fraction)
        for s, p in live.items():
            rules = dev.rules.get(s, {})
            for t in rules.values():
                after[t] += p / 256
            after[dev.default.get(s, 0)] += p * (256 - len(rules)) / 256
        hit += after.pop(dev.planted, 0)
        live = {s: p for s, p in after.items() if s not in dev.halt}
    return hit


def prepare(dev: TableDevice) -> Target:
    """The compiled device, or ValueError with the reason §8 excludes it."""
    if dev.length not in LENGTHS:
        raise ValueError(f"length {dev.length} is outside 2 to 6")
    if any(not 0 <= b <= 255 for r in dev.rules.values() for b in r):
        raise ValueError("a rule's byte is outside 0 to 255")
    if not hit_probability(dev):
        raise ValueError("no message reaches the planted state")
    if dev.reached(bytes(dev.length)):
        raise ValueError("the all-zero start message already reaches the planted state")
    try:
        target = Target(dev)
        target.observe(bytes(dev.length))
    except (CompileError, CompileWarning, RuntimeError) as e:
        raise ValueError(f"does not run on the model: {e}") from e
    return target


# ---- the arms ----------------------------------------------------------------------------
class RandomUnit(FuzzUnit):
    """The blind random arm: iteration i sends the i-th `length` bytes of `stream`. No corpus, no
    mutator, no LFSR. The fingerprint and bitmap stay, so coverage means the same in every arm."""

    def __init__(self, cfg: FuzzConfig, stream: bytes):
        super().__init__(cfg)
        self.stream = stream

    def next(self) -> int:
        n = self.cfg.length
        at = self.stats.iterations * n
        self.stats.iterations += 1
        self.staging[:n] = self.stream[at:at + n]
        self._arm()
        return n


def random_unit(dev: TableDevice, seed: int, iters: int) -> RandomUnit:
    """SHAKE-256 is a cryptographic stream: its bytes are uniform and independent for any test we
    could run, and it shares no structure with the fuzzer's LFSR. The LFSR would not do: it is
    linear, so its draws are related, and both arms would inherit the same flaw."""
    key = f"JS-ASIC B3 random:{dev.name}:{seed}".encode()
    return RandomUnit(FuzzConfig(seed=seed, length=dev.length, feedback=False),
                      hashlib.shake_256(key).digest(iters * dev.length))


def campaigns(target: Target, seeds: list[int], iters: int) -> dict[str, list[Report]]:
    """Every arm's runs, in seed order: run i of each arm is pair i."""
    dev = target.dev
    return {LEARN: [run(dev, iters, s, True, target) for s in seeds],
            OFF: [run(dev, iters, s, False, target) for s in seeds],
            RAND: [run(dev, iters, s, False, target, unit=random_unit(dev, s, iters)) for s in seeds]}


# ---- statistics --------------------------------------------------------------------------
def signflip(a: list[int | None], b: list[int | None]) -> tuple[float, int]:
    """The exact paired Prentice-Wilcoxon test on iterations to the first find (None: censored at
    the budget). Every run is censored at the same budget, so a censored time ranks above every
    find and ties with other censored ones. Scores are midranks in the pooled sample; under no
    effect each pair's score difference is as likely with either sign, and all sign patterns are
    counted. Returns (two-sided p, score): a score above 0 means `a` finds sooner."""
    x, y = ([math.inf if t is None else t for t in v] for v in (a, b))
    pool = sorted(x + y)
    rank = {t: 2 * pool.index(t) + pool.count(t) for t in pool}   # twice the midrank, less a constant
    d = [rank[v] - rank[u] for u, v in zip(x, y, strict=True)]
    total = sum(map(abs, d))
    ways = [1] + [0] * total                                      # sign patterns by sum of positive |d|
    for k in map(abs, d):
        ways = [w + (ways[s - k] if s >= k else 0) for s, w in enumerate(ways)]
    up = sum(k for k in d if k > 0)
    tail = sum(ways[max(up, total - up):])
    return min(1.0, 2 * tail / 2 ** len(d)), sum(d)


def holm(ps: list[float]) -> list[float]:
    """Holm's step-down adjusted p-values; valid whatever the dependence between the tests."""
    out, worst = [0.0] * len(ps), 0.0
    for i, k in enumerate(sorted(range(len(ps)), key=ps.__getitem__)):
        worst = max(worst, min(1.0, (len(ps) - i) * ps[k]))
        out[k] = worst
    return out


def speedup(a: list[int | None], b: list[int | None], budget: int) -> tuple[float, float, float]:
    """b's mean iterations over a's, each run counted up to its find or the budget (restricted
    means, which censoring at one budget does not bias), and a 95% interval: Student's t on the
    log ratio's paired linearisation. For PAIRS pairs."""
    x, y = ([budget if t is None else t for t in v] for v in (a, b))
    mx, my = statistics.mean(x), statistics.mean(y)
    se = statistics.stdev(v / my - u / mx for u, v in zip(x, y, strict=True)) / math.sqrt(PAIRS)
    r = my / mx
    return r, r * math.exp(-T_975 * se), r * math.exp(T_975 * se)


def binomial_p(k: int, n: int, p: float) -> float:
    """Two-sided exact binomial p-value: twice the smaller tail."""
    step = -1 if k <= n * p else 1
    log = (math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
           + k * math.log(p) + (n - k) * math.log1p(-p))
    term = tail = math.exp(log)
    while 0 <= k + step <= n and term > tail * 1e-17:
        term *= (k / (n - k + 1) * (1 - p) / p) if step < 0 else ((n - k) / (k + 1) * p / (1 - p))
        k += step
        tail += term
    return min(1.0, 2 * tail)


# ---- the decision rule (§8.4) ------------------------------------------------------------
@dataclass(frozen=True)
class Comparison:
    """Learning against one baseline on one device."""
    p: float               # Holm-adjusted
    ratio: float
    lo: float
    hi: float
    pairs: tuple[int, int, int]   # learning found first, the baseline did, tied
    outcome: str


def compare(results: dict[str, dict[str, list[Report]]]) -> dict[tuple[str, str], Comparison]:
    """Every device against both baselines; one Holm family."""
    times = {k: {arm: [r.found for r in rs] for arm, rs in v.items()} for k, v in results.items()}
    for v in results.values():
        assert len({tuple(r.seed for r in rs) for rs in v.values()}) == 1, "the arms' runs are not paired"
    keys = [(name, base) for name in results for base in BASELINES]
    tests = [signflip(times[n][LEARN], times[n][b]) for n, b in keys]
    out = {}
    for (n, b), p, (_, score) in zip(keys, holm([p for p, _ in tests]), tests):
        x, y = ([t or math.inf for t in times[n][arm]] for arm in (LEARN, b))
        first, later = sum(u < v for u, v in zip(x, y)), sum(u > v for u, v in zip(x, y))
        ratio = speedup(times[n][LEARN], times[n][b], results[n][LEARN][0].iters)
        outcome = NONE if p > ALPHA else LOSS if score < 0 else WIN if ratio[0] > 1 else NONE
        out[n, b] = Comparison(p, *ratio, (first, later, len(x) - first - later), outcome)
    return out


def verdict(outcomes: list[str]) -> str:
    """A device's verdict: a win needs both baselines beaten; one loss is a loss."""
    return WIN if set(outcomes) == {WIN} else LOSS if LOSS in outcomes else NONE


def claim_holds(verdicts: list[str], fixtures: int) -> bool:
    """Wins on more than half of all fixtures in the file (an excluded one is not a win), and
    more wins than losses by an exact two-sided sign test at 5%."""
    won, lost = verdicts.count(WIN), verdicts.count(LOSS)
    return won > fixtures / 2 and won > lost and binomial_p(won, won + lost, 0.5) <= ALPHA


# ---- the report --------------------------------------------------------------------------
def report(results: dict[str, dict[str, list[Report]]], targets: dict[str, Target], excluded: dict[str, str]) -> str:
    comps = compare(results)
    verdicts = {n: verdict([comps[n, b].outcome for b in BASELINES]) for n in results}
    fixtures = len(results) + len(excluded)

    def side(n: str, b: str) -> str:
        c = comps[n, b]
        found = any(r.found for a in (LEARN, b) for r in results[n][a])
        ratio = f"{c.ratio:.2f} [{c.lo:.2f}, {c.hi:.2f}]" if found else "–"
        return f"{c.outcome} | {ratio} | {'/'.join(map(str, c.pairs))} | {c.p:.2g}"

    def median(rs: list[Report]) -> str:
        m = statistics.median(r.found or math.inf for r in rs)
        return f">{rs[0].iters}" if m == math.inf else f"{m:g}"

    out = ["Speed-up: the baseline's mean iterations to the find over learning's, each run counted up to the "
           "budget; above 1, learning is faster. Its 95% interval is not adjusted for multiple tests; the "
           "outcome rests on p, which is (Holm). Pairs: learning first/baseline first/tied.", "",
           "| Device | Verdict | vs feedback off | speed-up | pairs | p | vs blind random | speed-up | pairs | p |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    out += [f"| {n} | **{verdicts[n]}** | {side(n, OFF)} | {side(n, RAND)} |" for n in results]
    out += ["", f"Runs that found the planted state (of {PAIRS}), the median iterations to it, and the median "
            f"distinct fingerprints, each as {' / '.join(ARMS)}. The last three columns check the harness: the "
            "blind random arm against its exact expectation.", "",
            "| Device | Length | Found | Median iterations | Fingerprints | Random: 1 message in | "
            "Random: found, expected | Random: hits, expected (p) |", "|---|---|---|---|---|---|---|---|"]
    broken = []
    for n, arms in results.items():
        p = hit_probability(targets[n].dev)
        iters, hits = arms[RAND][0].iters, sum(r.hits for r in arms[RAND])
        found = {a: sum(r.found is not None for r in rs) for a, rs in arms.items()}
        check = binomial_p(hits, PAIRS * iters, float(p))
        if check <= CHECK_ALPHA / len(results):
            broken.append(n)
        want = -PAIRS * math.expm1(iters * math.log1p(-float(p)))
        out.append(f"| {n} | {targets[n].dev.length} | {' / '.join(str(found[a]) for a in ARMS)} | "
                   f"{' / '.join(median(arms[a]) for a in ARMS)} | "
                   f"{' / '.join(f'{statistics.median(r.coverage for r in arms[a]):g}' for a in ARMS)} | "
                   f"{float(1 / p):.0f} | {found[RAND]}, {want:.2f} | "
                   f"{hits}, {PAIRS * iters * float(p):.4g} ({check:.2g}) |")
    out.append("")
    for o in OUTCOMES:
        names = [n for n in results if verdicts[n] == o]
        out.append(f"- **{o}: {len(names)} of {fixtures}.** {', '.join(names)}")
    out.append(f"- **excluded: {len(excluded)} of {fixtures}.** " + "; ".join(f"{n}: {e}" for n, e in excluded.items()))
    out.append("")
    if broken:
        out.append(f"**VOID: the blind random arm misses its exact expectation on {', '.join(broken)}. "
                   "Fix the harness; no verdict above counts.**")
        return "\n".join(out)
    for what, vs in [("both baselines (the claim)", list(verdicts.values()))] + [
            (f"{b} alone", [comps[n, b].outcome for n in results]) for b in BASELINES]:
        out.append(f"**Learning beats {what}: {'HOLDS' if claim_holds(vs, fixtures) else 'DOES NOT HOLD'}** "
                   f"({vs.count(WIN)} wins, {vs.count(NONE)} no difference, {vs.count(LOSS)} losses, "
                   f"{len(excluded)} excluded).")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m emu.fuzz.evaluate", description=__doc__.splitlines()[0])
    ap.add_argument("fixtures", type=Path)
    ap.add_argument("--csv", type=Path, required=True, help="one row per run")
    a = ap.parse_args(argv)
    t0 = time.time()
    digest = hashlib.sha256(a.fixtures.read_bytes()).hexdigest()
    seeds = seeds_for(digest)
    targets, results, excluded = {}, {}, {}
    for dev in load_fixtures(a.fixtures):
        try:
            targets[dev.name] = prepare(dev)
        except ValueError as e:
            excluded[dev.name] = str(e)
    print(f"Fixtures: {a.fixtures.name}, SHA-256 {digest}. Budget: {BUDGET} iterations a run.\n"
          f"Seeds: {' '.join(f'{s:#06x}' for s in seeds)}\n", flush=True)
    with a.csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(("device", "length", "arm", "seed", "budget", "found", "hits", "coverage"))
        for name, target in targets.items():
            t = time.time()
            try:
                results[name] = campaigns(target, seeds, BUDGET)
            except RuntimeError as e:
                excluded[name] = f"does not run on the model: {e}"
                continue
            for arm, rs in results[name].items():
                w.writerows((name, target.dev.length, arm, f"{r.seed:#06x}", r.iters, r.found, r.hits, r.coverage)
                            for r in rs)
            f.flush()
            print(f"{name}: {time.time() - t:.0f} s", file=sys.stderr, flush=True)
    print(report(results, targets, excluded))
    print(f"\n({time.time() - t0:.0f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
