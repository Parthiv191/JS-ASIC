"""The blind trial's harness (plan §7 A3): grade an attempt at a pool task, hash the pool, draw.

A **task** is a directory: `card.md`, what a trial session is given, and `task.py`, which only
the grader reads. `task.py` defines `TASK`, a `Task`, and usually imports an independent oracle
(senders and a decoder with the held-out interface, tests/heldout/README.md) kept next to it.
An **attempt** is one Python file a session writes from the card, the public docs and the
toolchain alone, defining `build() -> Description`.

`grade` runs the attempt through five checks, each pass, fail or not run, and a grade:

| Check | Passes when |
|---|---|
| `compile` | `compile_desc(build())` accepts it, with the card's parties and line names |
| `roles` | every role at once on the model (the sender's host pushes the task's words): each receiver and the monitor push what the task expects and log nothing, at nominal clocks and with the sender, the receiver or the monitor off by the card's tolerance |
| `to_oracle` | the attempt's wire, from that nominal run, decodes in the task's oracle to the task's frames, with no violation the task doesn't allow |
| `from_oracle` | each of the oracle's named senders, forced onto the lines, into the attempt's receivers and monitor alone: they push what the task expects and log nothing |
| `rtl` | the attempt runs on the frozen RTL against the model in every role (test/cosim's `test_trial`, with the task's first 4 words: the RTL's TX FIFO, written before RUN), and none of tb.v's invariants fires; `grade --rtl` runs it (Icarus and cocotb on the PATH) |

**full**: every check passes, `rtl` included. **partial**: it compiles, and at least one other
check passes. **failed**: anything less. The report keeps every check's detail, whatever the
grade, as the rules ask that every attempt is reported.

Commands (`python -m emu.trial ...`): `grade TASK_DIR ATTEMPT.py [--rtl] [--out report.json]`,
`hash POOL_DIR` (the SHA-256 published before the draw), `draw POOL_DIR RANDOMNESS K` (the K
tasks a drand round's randomness picks, in order), and `card TASK_DIR` (what a session gets).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Callable

from .compiler import compile_desc
from .desc import Description
from .isa import Role
from .model.system import EngineSpec, Glitch, System, Trace

CLK = 40_000_000
OFFSET = 400        # ticks before an oracle's tick 0, so the receivers start up first
ALL = (Role.P0, Role.P1, Role.MON)
CHECKS = ("compile", "roles", "to_oracle", "from_oracle", "rtl")


@dataclass
class Task:
    """One pool task, as the grader sees it. The card fixes `parties` (the Description's, in
    order: P0's then P1's) and the line names in `lines` (the oracle's line -> the attempt's)."""
    id: str
    parties: tuple[str, str]
    sender: str                                   # the party whose host pushes `words`
    lines: dict[str, str]
    words: list[int]
    oracle: ModuleType
    profiles: list[str]                           # the oracle's senders for `from_oracle`
    tolerance_ppm: int = 20000                    # the clock tolerance the card asks for
    frames: Callable[[list[int]], list] = list    # words -> the oracle's frames
    expect: Callable[[list[int]], list[int]] = list   # words -> what each receiver pushes
    decode_opts: dict = field(default_factory=dict)
    allowed: set[str] = field(default_factory=set)    # oracle violations allowed, digits removed
    max_ticks: int = 2_000_000
    tail: int = 200_000                           # ticks a receiver gets after an oracle's wire ends

    @property
    def send_role(self) -> Role:
        return Role(self.parties.index(self.sender))

    @property
    def receivers(self) -> tuple[Role, Role]:
        """The roles that must push `expect(words)`: the other party, and the monitor."""
        return (Role(1 - self.send_role), Role.MON)


@dataclass
class Check:
    name: str
    status: str = "not run"     # "pass", "fail" or "not run"
    detail: str = ""


@dataclass
class Report:
    task: str
    attempt: str
    checks: dict[str, Check]

    @property
    def grade(self) -> str:
        st = {k: c.status for k, c in self.checks.items()}
        if all(s == "pass" for s in st.values()):
            return "full"
        if st["compile"] == "pass" and any(st[k] == "pass" for k in CHECKS[1:]):
            return "partial"
        return "failed"

    def to_json(self) -> dict:
        return {"task": self.task, "attempt": self.attempt, "grade": self.grade,
                "checks": {k: {"status": c.status, "detail": c.detail} for k, c in self.checks.items()}}


def load(path: Path, name: str) -> ModuleType:
    """Import a file as module `name`, with its own directory first on the path while it runs
    (a task's oracle next to it). Whatever it imports from that directory is dropped from
    `sys.modules` afterwards, so the next task's `import oracle` finds its own, not this one's."""
    path = Path(path).resolve()
    here = str(path.parent)
    before = set(sys.modules)
    sys.path.insert(0, here)
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod     # dataclasses and pickling look a module up here
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(here)
        for k in set(sys.modules) - before:
            f = getattr(sys.modules[k], "__file__", None)
            if k == name or (f and Path(f).resolve().is_relative_to(path.parent)):
                del sys.modules[k]


def load_task(task_dir: Path) -> Task:
    task = load(Path(task_dir) / "task.py", f"trial_task_{Path(task_dir).name}").TASK
    if not isinstance(task, Task):
        raise TypeError(f"{task_dir}/task.py: TASK is not a Task")
    return task


def kinds(viol) -> set[str]:
    """An oracle's violations, without their numbers."""
    return {"".join(c for c in m if not c.isdigit() and c != ".").strip() for _, m in viol}


def glitches(waves, img, names, tail) -> list[Glitch]:
    """An oracle's levels as forced lows on the attempt's lines (an undriven line reads 1), from
    tick 0 at its idle level, shifted by OFFSET; a line that ends low stays low for `tail`."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    out = []
    for hname, changes in waves.items():
        if hname in names:
            segs = [(0, changes[0][1])] + [(t + OFFSET, lv) for t, lv in changes]
            for (t0, lv), nxt in zip(segs, segs[1:] + [None]):
                t1 = nxt[0] if nxt is not None else t0 + tail
                if lv == 0 and t1 > t0:
                    out.append(Glitch(idx[names[hname]], t0, t1 - t0, 0))
    return out


def wire(trace: Trace, img, names, start: int = 4) -> dict[str, list[tuple[int, int]]]:
    """The attempt's wire as an oracle takes it: per oracle line, (tick, level) changes from
    `start` (after the start-up drives), shifted to begin at 0."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    out = {}
    for hname, lname in names.items():
        edges = trace.wire_edges[idx[lname]]
        low = any(g.wire == idx[lname] and g.start == 0 and g.value == 0 for g in trace.glitches)
        level = (0 if low else 1) ^ (sum(1 for t in edges if t <= start) & 1)
        ch = [(0, level)]
        for t in edges:
            if t > start:
                level ^= 1
                ch.append((t - start, level))
        out[hname] = ch
    return out


def off_by(ppm: int) -> tuple[int, int]:
    """A clock slow by twice `ppm` (each side off by `ppm`, in opposite directions)."""
    num, den = 1_000_000 - 2 * ppm, 1_000_000
    g = math.gcd(num, den)
    return num // g, den // g


def run_all(desc: Description, task: Task, slow: int | None = None) -> Trace:
    """Every role at once; engine `slow` (if any) runs off by the task's tolerance."""
    img = compile_desc(desc)
    specs = [EngineSpec(img, r, clock=off_by(task.tolerance_ppm) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(task.send_role, list(task.words))
    return s.run(task.max_ticks)


def check_roles(desc: Description, task: Task) -> tuple[Check, Trace | None]:
    c = Check("roles")
    bad, nominal = [], None
    for slow, what in ((None, "nominal"), (task.send_role, "sender slow"), (task.receivers[0], "receiver slow"),
                       (Role.MON, "monitor slow")):
        t = run_all(desc, task, slow)
        if slow is None:
            nominal = t
        want = task.expect(task.words)
        for i in task.receivers:
            et = t.engines[i]
            if et.rx != want:
                bad.append(f"{what}: {ALL[i].name} pushed {et.rx}, want {want}")
            if et.events:
                bad.append(f"{what}: {ALL[i].name} logged {sorted({str(ev.kind) for ev in et.events})}")
        snd = t.engines[task.send_role]
        if snd.events:
            bad.append(f"{what}: the sender logged {sorted({str(ev.kind) for ev in snd.events})}")
        if snd.tx_left:
            bad.append(f"{what}: the sender left {snd.tx_left} words unsent")
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", "nominal, sender slow, receiver slow, monitor slow")
    return c, nominal


def check_to_oracle(desc: Description, task: Task, trace: Trace) -> Check:
    c = Check("to_oracle")
    frames, viol = task.oracle.decode(wire(trace, compile_desc(desc), task.lines), CLK, **task.decode_opts)
    want = task.frames(task.words)
    extra = kinds(viol) - task.allowed
    bad = ([f"decoded {frames}, want {want}"] if frames != want else []) + \
          ([f"violations {sorted(extra)}"] if extra else [])
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", f"{len(frames)} frames, no violation")
    return c


def check_from_oracle(desc: Description, task: Task) -> Check:
    c = Check("from_oracle")
    img = compile_desc(desc)
    roles = list(task.receivers)
    want = task.expect(task.words)
    bad = []
    for prof in task.profiles:
        waves = task.oracle.waveform(task.frames(task.words), prof, CLK, rng_seed=7)
        lead = min((ch[1][0] for ch in waves.values() if len(ch) > 1), default=0)
        cut = max(0, lead - 2000)
        waves = {k: [ch[0]] + [(t - cut, lv) for t, lv in ch[1:]] for k, ch in waves.items()}
        end = max(ch[-1][0] for ch in waves.values()) + OFFSET
        s = System([EngineSpec(img, r) for r in roles], glitches=glitches(waves, img, task.lines, 10 * end + task.tail))
        t = s.run(end + task.tail)
        for i, r in enumerate(roles):
            et = t.engines[i]
            if et.rx != want:
                bad.append(f"{prof}: {r.name} pushed {et.rx}, want {want}")
            if et.events:
                bad.append(f"{prof}: {r.name} logged {sorted({str(ev.kind) for ev in et.events})}")
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", f"{len(task.profiles)} senders")
    return c


def grade(task: Task, attempt: Path | ModuleType) -> Report:
    """The model-side checks; `rtl` stays "not run" (the co-sim fills it in)."""
    name = attempt.__name__ if isinstance(attempt, ModuleType) else str(attempt)
    rep = Report(task.id, name, {k: Check(k) for k in CHECKS})

    def guard(key, fn):
        try:
            return fn()
        except Exception as e:      # an attempt's crash is its result, not the harness's
            rep.checks[key] = Check(key, "fail", f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
            return None

    def build():
        mod = attempt if isinstance(attempt, ModuleType) else load(Path(attempt), "trial_attempt")
        desc = mod.build()
        if tuple(desc.parties) != tuple(task.parties):
            raise ValueError(f"parties {desc.parties}, the card asks {task.parties}")
        img = compile_desc(desc)
        names = {ln.name for ln in img.lines}
        missing = sorted(set(task.lines.values()) - names)
        if missing:
            raise ValueError(f"no line named {missing}; the card names {sorted(task.lines.values())}")
        rep.checks["compile"] = Check("compile", "pass", f"{len(img.words)} words")
        return desc

    desc = guard("compile", build)
    if desc is None:
        return rep
    res = guard("roles", lambda: check_roles(desc, task))
    if res is not None:
        rep.checks["roles"], nominal = res
        guard("to_oracle", lambda: rep.checks.__setitem__("to_oracle", check_to_oracle(desc, task, nominal)))
    guard("from_oracle", lambda: rep.checks.__setitem__("from_oracle", check_from_oracle(desc, task)))
    return rep


RTL_FILTER = r"test_cosim\.test_(trial|no_invariant_fired)\b"


def check_rtl(task_dir: Path, attempt: Path, cosim: Path) -> Check:
    """Run test/cosim's `test_trial` on the attempt, and read its results."""
    c = Check("rtl")
    env = dict(os.environ, COSIM_TRIAL_TASK=str(Path(task_dir).resolve()), COSIM_TRIAL_ATTEMPT=str(Path(attempt).resolve()),
               PWD=str(cosim.resolve()))
    results = cosim / "results.xml"
    results.unlink(missing_ok=True)
    # quoted: make hands the filter to a shell
    run = subprocess.run(["make", "WAVES=0", f"COCOTB_TEST_FILTER='{RTL_FILTER}'"], cwd=cosim, env=env,
                         capture_output=True, text=True)
    if not results.exists():
        c.status, c.detail = "fail", f"no results.xml (make exited {run.returncode}): {run.stderr[-800:]}"
        return c
    cases = ET.parse(results).getroot().iter("testcase")
    got = {tc.get("name"): [ch.tag for ch in tc if ch.tag in ("failure", "error", "skipped")] for tc in cases}
    mine = {n: v for n, v in got.items() if n.startswith("test_trial") or n == "test_no_invariant_fired"}
    bad = {n: v for n, v in mine.items() if v}       # every other test is skipped by the filter
    if len(mine) != len(ALL) + 1 or bad:
        c.status, c.detail = "fail", f"ran {sorted(mine)}; not passed: {bad}"
    else:
        c.status, c.detail = "pass", f"{len(ALL)} roles on the RTL, no invariant fired"
    return c


# ---- the pool: its hash and the draw ---------------------------------------------------------------
def pool_files(pool: Path) -> list[Path]:
    return sorted((p for p in Path(pool).rglob("*") if p.is_file() and p.suffix != ".pyc"),
                  key=lambda p: p.relative_to(pool).as_posix())


def pool_hash(pool: Path) -> str:
    """SHA-256 over every file's path and SHA-256, one `<sha256>  <path>` line each, sorted by
    path, line endings as LF, so a checkout on any OS gives the same hash."""
    pool = Path(pool)
    def digest(p: Path) -> str:
        return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    lines = [f"{digest(p)}  {p.relative_to(pool).as_posix()}\n" for p in pool_files(pool)]
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def tasks(pool: Path) -> list[str]:
    return sorted(p.parent.name for p in Path(pool).glob("*/task.py"))


def draw(pool: Path, randomness: str, k: int) -> list[str]:
    """The `k` tasks a drand round's `randomness` (hex) picks: tasks sorted by SHA-256 of the
    randomness's bytes followed by the task's id, first k."""
    seed = bytes.fromhex(randomness)
    ids = tasks(pool)
    if not 0 <= k <= len(ids):
        raise ValueError(f"asked for {k} tasks, the pool has {len(ids)}")
    return sorted(ids, key=lambda t: hashlib.sha256(seed + t.encode()).hexdigest())[:k]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m emu.trial", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grade")
    g.add_argument("task_dir", type=Path)
    g.add_argument("attempt", type=Path)
    g.add_argument("--out", type=Path)
    g.add_argument("--rtl", action="store_true", help="also run the co-sim (test/cosim)")
    g.add_argument("--cosim", type=Path, default=Path(__file__).resolve().parents[2] / "test" / "cosim")
    h = sub.add_parser("hash")
    h.add_argument("pool", type=Path)
    d = sub.add_parser("draw")
    d.add_argument("pool", type=Path)
    d.add_argument("randomness")
    d.add_argument("k", type=int)
    c = sub.add_parser("card")
    c.add_argument("task_dir", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "grade":
        report = grade(load_task(a.task_dir), a.attempt)
        if a.rtl and report.checks["compile"].status == "pass":
            report.checks["rtl"] = check_rtl(a.task_dir, a.attempt, a.cosim)
        rep = report.to_json()
        text = json.dumps(rep, indent=2)
        if a.out:
            a.out.write_text(text + "\n", encoding="utf-8", newline="\n")
        print(text)
        return 0 if rep["grade"] != "failed" else 1
    if a.cmd == "hash":
        print(pool_hash(a.pool))
    elif a.cmd == "draw":
        print("\n".join(draw(a.pool, a.randomness, a.k)))
    else:
        print((a.task_dir / "card.md").read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    # run as emu.trial, not __main__, so a task's `from emu.trial import Task` is this Task
    from emu.trial import main as _main
    sys.exit(_main())
