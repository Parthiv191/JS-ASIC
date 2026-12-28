"""Does the fuzzer win on devices whose only hint is response time because it sees the time?
The plan, fixed before the first run, is ablation_plan.md beside this file.

    python -m emu.fuzz.ablation run DEVICE --csv runs.csv     # every arm on one device; appends
    python -m emu.fuzz.ablation report runs.csv

Each device runs once per distinct path on the model, which gives the exact latency of every reply. An arm
is a function of that latency: the token the fuzz unit gets for it, or None for no token. The rest of the
campaign is campaign.run, unchanged.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import math
import random
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import evaluate as ev
from .campaign import Report, run
from .devices import ARM_MARK, MAX_TICKS, Observation, TableDevice, Target, key, leak
from .evaluate_mixed import DEVELOPMENT_SEEDS, speed
from .evaluate_mixed import paired_seeds as mixed_seeds
from .unit import FuzzConfig, bucket
from ..isa import Op, Role
from ..model.system import EngineSpec, System

HELDOUT = Path(__file__).parent / "heldout"
PAIRS = 40
BUDGET = 30_000
ALPHA = 0.05
FZ_CYCLES = 48 + 40          # fz.next and fz.end (isa §4.6)
AIM_MARGIN = 8               # cycles the aimed wait ends before the quickest reply
MAX_M = 0xFFFF               # isa §4.6 clamps the latency there

FULL, BLIND, RAND = "timing in", "timing out", "blind random"
# part 2: (the base latency's octave starts here, jitter) in cycles at 40 MHz
CONDITIONS = tuple(itertools.product((400, 4000), (0, 64)))
NEED = 5                     # of the 6 timing-only devices, for either claim


# ---- devices and seeds -------------------------------------------------------------------
def kind(dev: TableDevice) -> str:
    """What a device shows before its planted state, from its state table alone: "time" (one reply value,
    more than one delay), "none" (one of each), "reply" or "both". States that can be reached without
    passing the planted one count; a hang state other than the planted one would be a reply."""
    seen, todo = set(), [0]
    after = set()
    while todo:
        s = todo.pop()
        if s in seen:
            continue
        seen.add(s)
        nxt = {*dev.rules.get(s, {}).values(), dev.default.get(s, 0)} - {dev.planted}
        after |= nxt
        todo += nxt
    replies = {"hang" if s in dev.halt else dev.reply.get(s, 0) for s in after}
    delays = {dev.delay.get(s, 0) for s in after}
    return {(False, True): "time", (False, False): "none", (True, False): "reply",
            (True, True): "both"}[len(replies) > 1, len(delays) > 1]


def devices() -> dict[str, TableDevice]:
    """`leak` (the fuzzer was tuned on it) and both held-out files, read only."""
    return {d.name: d for d in [leak(), *ev.load_fixtures(HELDOUT / "devices.json"),
                                *ev.load_fixtures(HELDOUT / "devices_mixed.json")]}


def paired_seeds() -> list[int]:
    """16 bits of SHA-256 over a fixed string and a counter, skipping 0, repeats and every seed used before."""
    used = {0, *ev.USED, *ev.paired_seeds(), *mixed_seeds(), *DEVELOPMENT_SEEDS}
    drawn = (int.from_bytes(hashlib.sha256(f"JS-ASIC timing seed:{i}".encode()).digest()[:2], "big")
             for i in range(4 * PAIRS))
    return list(dict.fromkeys(s for s in drawn if s not in used))[:PAIRS]


# ---- one device, seen with exact latencies -----------------------------------------------
@dataclass(frozen=True)
class Exact:
    steps: tuple[tuple[bool, int], ...]   # (True, latency in cycles) or (False, reply byte), in order
    events: tuple[str, ...]
    hang: bool
    cycles: int                           # from fz.next to the end of the frame


class ExactTarget(Target):
    """`Target`, keeping each reply's exact latency instead of its token."""

    def simulate(self, msg: bytes, clocks: tuple = ((1, 1), (1, 1)), phases: tuple = (0, 0)) -> Exact:
        self.runs += 1
        s = System([EngineSpec(self.image, r, clock=c, phase=p)
                    for r, c, p in zip((Role.P0, Role.P1), clocks, phases, strict=True)])
        s.host_push(0, list(msg))
        tr = s.run(MAX_TICKS)
        if not tr.quiescent:
            raise RuntimeError(f"{self.dev.name}: {msg.hex()} did not settle")
        et, instrs = tr.engines[0], self.image.instrs()
        arm = next(e.cycle for e in et.events if e.kind == "MARK" and e.measured == ARM_MARK)
        late = {(e.pc, e.cycle) for e in et.events if e.kind == "TIMEOUT"}
        steps, tb = [], 0
        for r in et.records:
            if r.mode == "follow" and r.cycle > arm:
                timed = instrs[r.pc].op == Op.COND
                steps.append((timed, (MAX_M if (r.pc, r.cycle) in late else r.tb - tb) if timed else r.value & 0xFF))
            tb = r.tb
        events = tuple(e.kind for e in et.events if e.kind != "MARK" and e.cycle >= arm)
        return Exact(tuple(steps), events, "ABORT" in events, et.records[-1].cycle - arm + FZ_CYCLES)


def base_of(lo: int, seed: int) -> int:
    """This seed's base latency: log-uniform in `lo` to 2·`lo`. A token bucket is one octave wide, so over the
    seeds the base sits everywhere in a bucket, and no result hangs on how close one base is to an edge."""
    return round(lo * 2 ** random.Random(f"JS-ASIC base:{lo}:{seed}").random())


Token = Callable[[int], int | None]


def stock(m: int) -> int:
    """The chip's own token for a followed COND (isa §4.6)."""
    return 0x40 + bucket(min(max(m, 0), MAX_M))


class View:
    """What one arm's fuzz unit gets from the device. `base` and `jitter` make every reply later by `base`
    plus a uniform 0..`jitter` cycles, drawn per reply. It also adds up the cycles to the first find."""

    def __init__(self, target: ExactTarget, token: Token, base: int = 0, jitter: int = 0, seed: int = 0):
        self.target, self.token, self.base, self.jitter = target, token, base, jitter
        self.rng = random.Random(f"JS-ASIC jitter:{target.dev.name}:{seed}")
        self.memo: dict[tuple, Observation] = {}
        self.cycles, self.found_cycles = 0, None

    def observe(self, msg: bytes) -> Observation:
        k = key(self.target.dev, msg)
        exact: Exact = self.target.observe(msg)
        self.cycles += exact.cycles + self.base * sum(t for t, _ in exact.steps)
        if self.found_cycles is None and self.target.dev.reached(msg):
            self.found_cycles = self.cycles
        if not self.jitter and k in self.memo:
            return self.memo[k]
        toks = []
        for timed, v in exact.steps:
            t = self.token(v + self.base + (self.rng.randint(0, self.jitter) if self.jitter else 0)) if timed else v
            if t is not None:
                toks.append(t)
        obs = self.memo[k] = Observation(tuple(toks), exact.events, exact.hang)
        return obs


def aimed(target: ExactTarget, base: int) -> Token:
    """The firmware fix: a followed HOLD of `aim` cycles before the wait. It adds no token and moves `tb`, so
    the latency counts from `aim` (isa §4.2). The host picks `aim` from the all-zero message's quickest reply."""
    quickest = min(m for t, m in target.observe(bytes(target.dev.length)).steps if t)
    aim = max(0, quickest + base - AIM_MARGIN)
    return lambda m: stock(m - aim)


def arms(target: ExactTarget, part2: bool) -> dict[str, Callable[[int], tuple[View, object]]]:
    """Arm name -> seed -> (what the unit sees, the unit or None for the chip's)."""
    dev = target.dev
    out = {FULL: lambda s: (View(target, stock), None),
           BLIND: lambda s: (View(target, lambda m: None), None),
           RAND: lambda s: (View(target, stock), ev.random_unit(dev, s, BUDGET))}
    if part2:
        for base, jit in CONDITIONS:
            out[f"stock, base {base}, jitter {jit}"] = \
                lambda s, b=base, j=jit: (View(target, stock, base_of(b, s), j, s), None)
            out[f"aimed, base {base}, jitter {jit}"] = \
                lambda s, b=base, j=jit: (View(target, aimed(target, base_of(b, s)), base_of(b, s), j, s), None)
    return out


# ---- running -----------------------------------------------------------------------------
FIELDS = ("device", "kind", "arm", "seed", "found", "cycles", "hits", "coverage")


def campaign(target: ExactTarget, arm: Callable, seed: int, budget: int = BUDGET) -> tuple[Report, int | None]:
    view, unit = arm(seed)
    return run(target.dev, budget, seed, True, view, unit=unit), view.found_cycles


def run_device(name: str, out: Path) -> None:
    dev = devices()[name]
    target = ExactTarget(dev)
    k = kind(dev)
    new = not out.exists()
    with out.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(FIELDS)
        for arm, make in arms(target, part2=k == "time").items():
            t = time.time()
            for s in paired_seeds():
                r, cyc = campaign(target, make, s)
                w.writerow((name, k, arm, f"{s:04x}", r.found or "", cyc or "", r.hits, r.coverage))
            f.flush()
            print(f"{name}, {arm}: {time.time() - t:.0f} s", file=sys.stderr, flush=True)


# ---- the report --------------------------------------------------------------------------
def median(v: list[int | None]) -> str:
    m = statistics.median(math.inf if t is None else t for t in v)
    return f">{BUDGET}" if m == math.inf else f"{m:g}"


def compare(times: dict[str, dict[str, list]], names: list[str], a: str, bs: tuple[str, ...]):
    """{(device, b): (Holm p, speed, outcome)} for arm `a` against each `b`, one family."""
    keys = [(n, b) for n in names for b in bs]
    tests = [ev.signflip(times[n][a], times[n][b]) for n, b in keys]
    out = {}
    for (n, b), p, (_, score) in zip(keys, ev.holm([p for p, _ in tests]), tests):
        s = speed(times[n][a], times[n][b])
        out[n, b] = (p, s, "no difference" if p > ALPHA else "loses" if score < 0 else "wins" if s > 1 else "no difference")
    return out


def holds(outcomes: list[str]) -> bool:
    return outcomes.count("wins") >= NEED and "loses" not in outcomes


def report(path: Path) -> str:
    rows = list(csv.DictReader(path.open()))
    times: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    secs: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    hits: dict[str, int] = defaultdict(int)
    kinds = {}
    seeds = defaultdict(list)
    for r in rows:
        n, arm = r["device"], r["arm"]
        kinds[n] = r["kind"]
        times[n][arm].append(int(r["found"]) if r["found"] else None)
        secs[n][arm].append(int(r["cycles"]) / 40e6 if r["cycles"] else math.inf)
        seeds[n, arm].append(int(r["seed"], 16))
        hits[n] += int(r["hits"]) if arm == RAND else 0
    if any(v != paired_seeds() for v in seeds.values()):
        raise SystemExit("some arm doesn't have the plan's seeds, in order")
    devs = devices()
    tested = [n for n in times if kinds[n] == "time" and n != "leak"]
    out = [f"Seeds: {' '.join(f'{s:04x}' for s in paired_seeds())}", "",
           "| Device | Hint | Found of 40: in / out / random | Median messages | Median chip time, in | "
           "Random: 1 message in | Random hits, expected (p) |", "|---|---|---|---|---|---|---|"]
    broken = []
    for n, t in times.items():
        p = float(ev.hit_probability(devs[n]))
        check = ev.binomial_p(hits[n], PAIRS * BUDGET, p)
        broken += [n] if check <= ev.CHECK_ALPHA / len(times) else []
        s = statistics.median(secs[n][FULL])
        out.append(f"| {n} | {kinds[n]} | {' / '.join(str(PAIRS - t[a].count(None)) for a in (FULL, BLIND, RAND))} | "
                   f"{' / '.join(median(t[a]) for a in (FULL, BLIND, RAND))} | "
                   f"{'not found' if s == math.inf else f'{s * 1000:.0f} ms'} | {1 / p:.0f} | "
                   f"{hits[n]}, {PAIRS * BUDGET * p:.4g} ({check:.2g}) |")
    if broken:
        return "\n".join(out + ["", f"**VOID: blind random misses its exact expectation on {', '.join(broken)}.**"])
    c = compare(times, tested, FULL, (BLIND, RAND))
    out += ["", f"Part 1, {len(c)} tests in one Holm family:", "",
            "| Device | vs timing out | speed | p | vs blind random | speed | p |", "|---|---|---|---|---|---|---|"]
    out += [f"| {n} | " + " | ".join(f"{o} | {s:.2f} | {p:.2g}" for p, s, o in (c[n, b] for b in (BLIND, RAND))) + " |"
            for n in tested]
    for b in (BLIND, RAND):
        os = [c[n, b][2] for n in tested]
        out += ["", f"**With timing beats {b}: {'HOLDS' if holds(os) else 'DOES NOT HOLD'}** ({os.count('wins')} wins, "
                f"{os.count('no difference')} no difference, {os.count('loses')} losses, of {len(os)})."]
    others = [n for n in times if n not in tested]
    if others:
        c = compare(times, others, FULL, (BLIND, RAND))
        out += ["", "Not tested, for reading only:", ""]
        out += [f"- {n} ({kinds[n]}): against timing out {c[n, BLIND][2]}, speed {c[n, BLIND][1]:.2f}; "
                f"against blind random {c[n, RAND][2]}, speed {c[n, RAND][1]:.2f}" for n in others]
    out += ["", "Part 2, against blind random, one Holm family of 6 per row. Cells: found of 40, and the outcome.", "",
            "| Token | Base | Jitter | " + " | ".join(tested) + " | Holds |", "|---|---|---|" + "---|" * (len(tested) + 1)]
    for (base, jit), token in itertools.product(CONDITIONS, ("stock", "aimed")):
        arm = f"{token}, base {base}, jitter {jit}"
        c = compare(times, tested, arm, (RAND,))
        cells = [f"{PAIRS - times[n][arm].count(None)}, {c[n, RAND][2]}" for n in tested]
        out.append(f"| {token} | {base} | {jit} | " + " | ".join(cells)
                   + f" | {'yes' if holds([c[n, RAND][2] for n in tested]) else 'no'} |")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m emu.fuzz.ablation", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("device")
    r.add_argument("--csv", type=Path, required=True)
    sub.add_parser("report").add_argument("csv", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        run_device(a.device, a.csv)
    else:
        print(report(a.csv))
    return 0


if __name__ == "__main__":
    sys.exit(main())
