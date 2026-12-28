"""The blind trial's harness (plan §7 A3): grade an attempt at a pool task, hash the pool, draw.

A **task** is a directory: `card.md`, what a trial session is given, and `task.py`, which only
the grader reads. `task.py` defines `TASK`, a `Task`, and usually imports an independent oracle
(senders and a decoder with the held-out interface, tests/heldout/README.md) kept next to it.
An **attempt** is one Python file a session writes from the card, the public docs and the
toolchain alone, defining `build() -> Description`.

`grade` runs the attempt through five checks, each pass, fail or not run, and a grade:

| Check | Passes when |
|---|---|
| `compile` | `compile_desc(build())` accepts it, with the card's parties and line names and no other line, and with the card's open-drain lines open drain where the task gives them (`od`) |
| `roles` | every role at once on the model (the sender's host pushes the task's words, the other party's its `reply`): each role pushes what the task expects and logs no violation (a MARK or a bus exit is none, isa §7), at nominal clocks and with the sender, the receiver or the monitor off by the card's tolerance (the total difference between two parties, chip-spec §5) |
| `to_oracle` | the attempt's wire, from that nominal run, decodes in the task's oracle to the task's frames, with no violation the task doesn't allow |
| `from_oracle` | each of the oracle's named senders, forced onto the lines, into the attempt's receivers and monitor alone: they push what the task expects and log no violation; and the task's own `probe`, if any, finds nothing wrong. Where the receiver clocks or answers (`replay_oracle` False) a recorded sender can't play against it, so only the monitor is replayed. **n/a** for a task with neither a sender nor a probe |
| `rtl` | the attempt runs on the frozen RTL against the model in every role (test/cosim's `test_trial`, with as many whole frames of host words as fit the TX FIFO, written before RUN, and whose pushes fit the RX FIFO, read after it, or the start of one where none fits: `rtl_words`), and none of tb.v's invariants fires; `grade --rtl` runs it (Icarus and cocotb on the PATH) |

**full**: every check passes or is n/a, `rtl` included. **partial**: it compiles, and at least
one of `roles`, `to_oracle` and `from_oracle` passes; `rtl` alone doesn't count, as a program that
does nothing matches the model too. **failed**: anything less. The report keeps every check's detail, whatever the
grade, as the rules ask that every attempt is reported.

Commands (`python -m emu.trial ...`): `grade TASK_DIR ATTEMPT.py [--rtl] [--out report.json]`,
`hash POOL_DIR` (the SHA-256 published before the draw), `draw POOL_DIR RANDOMNESS K` (the K
tasks a drand round's randomness picks, in order), `check TASK_DIR` (refuses a task that would
grade wrongly: `check_task`), and `card TASK_DIR` (what a session gets).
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
import tempfile
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Callable

from . import analysis  # noqa: F401  (loaded before any attempt, so `_toolchain` sees it)
from .compiler import compile_desc
from .desc import Description
from .image import Image
from .isa import RX_DEPTH, TX_DEPTH, Role
from .model.system import EngineSpec, Glitch, System, Trace

CLK = 40_000_000
OFFSET = 400        # ticks before an oracle's tick 0, so the receivers start up first
ALL = (Role.P0, Role.P1, Role.MON)
CHECKS = ("compile", "roles", "to_oracle", "from_oracle", "rtl")


@dataclass
class Task:
    """One pool task, as the grader sees it. The card fixes `parties` (the Description's, in
    order: P0's then P1's) and the line names in `lines` (the oracle's line -> the attempt's).
    Where both hosts supply data, `reply` is the other party's host words (not empty), and
    `frames`, `expect`, `expect_mon` and `expect_back` take (words, reply) instead of words."""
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
    reply: list[int] = field(default_factory=list)    # the other party's host words
    expect_back: Callable[..., list[int]] | None = None   # words -> what the sender pushes; None: nothing
    expect_mon: Callable[..., list[int]] | None = None    # words -> what the monitor pushes; None: `expect`
    replay_oracle: bool = True                    # False: the receiver clocks or answers, so from_oracle replays into the monitor alone
    frame_words: tuple[int, int] = (1, 1)         # host words a frame takes: the sender's, the reply's
    od: set[str] | None = None                    # the card's open-drain lines (the oracle's names), every other one push-pull; None: not checked
    probe: Callable[[Image], list[str]] | None = None   # the task's own checks (a bad frame, an answering oracle): what is wrong

    @property
    def send_role(self) -> Role:
        return Role(self.parties.index(self.sender))

    @property
    def receivers(self) -> tuple[Role, Role]:
        """The roles `expect` (the other party) and `expect_mon` (the monitor) are for."""
        return (Role(1 - self.send_role), Role.MON)

    @property
    def reply_role(self) -> Role:
        return Role(1 - self.send_role)

    def oracle_frames(self, words: list[int] | None = None, reply: list[int] | None = None) -> list:
        words = self.words if words is None else words
        reply = self.reply if reply is None else reply
        return self._call(self.frames, words, reply)

    def _call(self, fn, words, reply):
        return fn(words, reply) if self.reply else fn(words)

    def want(self, role: Role, words: list[int] | None = None, reply: list[int] | None = None) -> list[int]:
        """What `role` must push for these host words (the task's by default)."""
        words = self.words if words is None else words
        reply = self.reply if reply is None else reply
        if role == self.send_role:
            return [] if self.expect_back is None else self._call(self.expect_back, words, reply)
        if role == Role.MON and self.expect_mon is not None:
            return self._call(self.expect_mon, words, reply)
        return self._call(self.expect, words, reply)

    def hosts(self, words: list[int] | None = None, reply: list[int] | None = None) -> dict[Role, list[int]]:
        words = self.words if words is None else words
        reply = self.reply if reply is None else reply
        return {self.send_role: list(words), self.reply_role: list(reply)}


def rtl_words(task: Task) -> tuple[list[int], list[int], bool]:
    """The host words the rtl check runs: the most whole frames (`frame_words`) whose host words
    fit the TX FIFO (the harness writes them before RUN) and whose pushes, in every role, fit the
    RX FIFO (the harness reads RX after the run), and True. Where not even one frame fits, what fits
    of its host words, and False: the RTL must still match the model cycle for cycle, a full RX
    FIFO's OVERFLOW included, but what is pushed is only checked on the model (`roles`)."""
    a, b = task.frame_words
    if a < 0 or b < 0 or not (a or b):
        raise ValueError(f"task {task.id}: frame_words {task.frame_words}: a frame takes host words")
    n = min((len(w) // k for w, k in ((task.words, a), (task.reply, b)) if w and k), default=0)   # a side with no words doesn't limit
    for k in range(n, 0, -1):
        w, r = task.words[:k * a], task.reply[:k * b]
        if len(w) <= TX_DEPTH and len(r) <= TX_DEPTH and all(len(task.want(x, w, r)) <= RX_DEPTH for x in ALL):
            return w, r, True
    return task.words[:TX_DEPTH], task.reply[:TX_DEPTH], False


@dataclass
class Check:
    name: str
    status: str = "not run"     # "pass", "fail", "not run" or "n/a"
    detail: str = ""


@dataclass
class Report:
    task: str
    attempt: str
    checks: dict[str, Check]
    image: Image | None = None  # what the model checks graded, for the co-sim to run

    @property
    def grade(self) -> str:
        st = {k: c.status for k, c in self.checks.items()}
        if all(s in ("pass", "n/a") for s in st.values()):
            return "full"
        if st["compile"] == "pass" and any(st[k] == "pass" for k in ("roles", "to_oracle", "from_oracle")):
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


class TaskError(Exception):
    """The task's own fault: it stops the grading, rather than cost the attempt."""


def check_task(task: Task) -> None:
    """Refuse a task whose grades would mean nothing, or that would charge its own fault to the
    attempt. `grade` and `check` (the commands) run it; run `check` on every task before the hash."""
    def need(ok, what):
        if not ok:
            raise TaskError(f"task {task.id}: {what}")
    (a, b), w, r = task.frame_words, task.words, task.reply
    need(w and all(isinstance(x, int) and 0 <= x <= 0xFFFF for x in list(w) + list(r)), "words: at least one, 16 bits each")
    need(a > 0 and len(w) % a == 0, f"{len(w)} words aren't whole frames of {a} (frame_words)")
    need(not r or b > 0 and len(r) % b == 0 and len(r) // b == len(w) // a,
         f"{len(r)} reply words aren't {len(w) // a} frames of {b} (frame_words)")
    need(task.lines and (task.od is None or task.od <= set(task.lines)), "lines: at least one, and `od` among them")
    need(task.max_ticks >= 10_000, "max_ticks under 10000: the co-sim stops a run that polls 1000 before the end")
    need(task.profiles or task.probe is not None, "no oracle sender (profiles) and no probe: nothing apart from the attempt checks its receivers")
    need(task.replay_oracle or task.probe is not None, "replay_oracle is False and there is no probe: the party that "
         "clocks or answers would only ever meet the attempt's own other half")
    for role in ALL:
        got = task.want(role)
        need(isinstance(got, list) and all(isinstance(x, int) for x in got), f"what {role.name} pushes is {got!r}, not a list of words")
    w, r, whole = rtl_words(task)       # the rtl check runs fewer words: they must give the first of the same frames and pushes
    if whole:
        for what, got, full in [("frames", task.oracle_frames(w, r), task.oracle_frames())] + [
                (f"what {x.name} pushes", task.want(x, w, r), task.want(x)) for x in ALL]:
            need(got == full[:len(got)], f"{what} for the first {len(w)} + {len(r)} host words: {got}, not the start of {full} (frame_words?)")
    for prof in task.profiles:
        waves = task.oracle.waveform(task.oracle_frames(), prof, CLK, rng_seed=7)
        need(set(waves) <= set(task.lines), f"{prof}: the oracle's lines {sorted(waves)}, the task's {sorted(task.lines)}")
        got, _ = task.oracle.decode({n: [(0, 1)] for n in task.lines} | waves, CLK, **task.decode_opts)   # a line it leaves reads 1
        need(got == task.oracle_frames(), f"{prof}: the oracle reads its own sender as {got}, not {task.oracle_frames()}")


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


def violations(et) -> list[str]:
    """The kinds a role logged that are faults: a MARK and a bus exit are not (isa §4.7, §7)."""
    return sorted({ev.kind for ev in et.violations})


def off_by(ppm: int) -> tuple[int, int]:
    """A clock slow by `ppm`: a card's tolerance, like chip-spec §5's and the compiler's
    `tolerance_ppm`, is the total difference between two parties, so one side off by all of it."""
    num, den = 1_000_000 - ppm, 1_000_000
    g = math.gcd(num, den)
    return num // g, den // g


def run_all(desc: Description, task: Task, slow: int | None = None) -> Trace:
    """Every role at once; engine `slow` (if any) runs off by the task's tolerance."""
    img = compile_desc(desc)
    specs = [EngineSpec(img, r, clock=off_by(task.tolerance_ppm) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    for r, words in task.hosts().items():
        if words:
            s.host_push(r, words)
    return s.run(task.max_ticks)


def check_roles(desc: Description, task: Task) -> tuple[Check, Trace | None]:
    c = Check("roles")
    bad, nominal = [], None
    for slow, what in ((None, "nominal"), (task.send_role, "sender slow"), (task.receivers[0], "receiver slow"),
                       (Role.MON, "monitor slow")):
        t = run_all(desc, task, slow)
        if slow is None:
            nominal = t
        for i in ALL:
            et, want = t.engines[i], task.want(i)
            who = "the sender" if i == task.send_role else ALL[i].name
            if et.rx != want:
                bad.append(f"{what}: {who} pushed {et.rx}, want {want}")
            if violations(et):
                bad.append(f"{what}: {who} logged {violations(et)}")
        for r in task.hosts():
            if t.engines[r].tx_left:
                who = "the sender" if r == task.send_role else ALL[r].name
                bad.append(f"{what}: {who} left {t.engines[r].tx_left} words unsent")
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", "nominal, sender slow, receiver slow, monitor slow")
    return c, nominal


def check_to_oracle(desc: Description, task: Task, trace: Trace) -> Check:
    c = Check("to_oracle")
    frames, viol = task.oracle.decode(wire(trace, compile_desc(desc), task.lines), CLK, **task.decode_opts)
    want = task.oracle_frames()
    extra = kinds(viol) - task.allowed
    bad = ([f"decoded {frames}, want {want}"] if frames != want else []) + \
          ([f"violations {sorted(extra)}"] if extra else [])
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", f"{len(frames)} frames, no violation")
    return c


def check_from_oracle(desc: Description, task: Task) -> Check:
    c = Check("from_oracle")
    if not task.profiles and task.probe is None:
        c.status, c.detail = "n/a", "the task names no sender to replay and no probe"
        return c
    img = compile_desc(desc)
    # a receiver that clocks or answers can't follow a recorded sender; a monitor drives nothing, so it can
    roles = list(task.receivers) if task.replay_oracle else [Role.MON]
    bad = []
    for prof in task.profiles:
        waves = task.oracle.waveform(task.oracle_frames(), prof, CLK, rng_seed=7)
        end = max(ch[-1][0] for ch in waves.values()) + OFFSET
        s = System([EngineSpec(img, r) for r in roles], glitches=glitches(waves, img, task.lines, 10 * end + task.tail))
        if task.reply and task.replay_oracle:   # the receiving party's host supplies its words here too
            s.host_push(0, list(task.reply))
        t = s.run(end + task.tail)
        for i, r in enumerate(roles):
            et, want = t.engines[i], task.want(r)
            if et.rx != want:
                bad.append(f"{prof}: {r.name} pushed {et.rx}, want {want}")
            if violations(et):
                bad.append(f"{prof}: {r.name} logged {violations(et)}")
    if task.probe is not None:
        wrong = task.probe(img)
        if not isinstance(wrong, list):
            raise TaskError(f"task {task.id}: its probe returned {wrong!r}, not a list of what is wrong")
        bad += wrong
    what = f"{len(task.profiles)} senders" + ("" if task.replay_oracle else ", into the monitor alone") + (", the task's probe" if task.probe else "")
    c.status, c.detail = ("fail", "; ".join(bad)) if bad else ("pass", what)
    return c


def _toolchain() -> dict[tuple[str, str], int]:
    """Every name in every loaded emu module, by identity: an attempt that rebinds one (a limit, a
    check) would be graded by its own rules."""
    return {(m, k): id(v) for m, mod in list(sys.modules.items()) if mod and m.split(".")[0] == "emu"
            for k, v in list(vars(mod).items())}


def grade(task: Task, attempt: Path | ModuleType) -> Report:
    """The model-side checks; `rtl` stays "not run" (the co-sim fills it in)."""
    name = attempt.__name__ if isinstance(attempt, ModuleType) else str(attempt)
    rep = Report(task.id, name, {k: Check(k) for k in CHECKS})

    def guard(key, fn):
        try:
            return fn()
        except TaskError:
            raise
        except (Exception, SystemExit) as e:      # an attempt's crash is its result, not the harness's
            rep.checks[key] = Check(key, "fail", f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
            return None

    def build():
        before = _toolchain()
        mod = attempt if isinstance(attempt, ModuleType) else load(Path(attempt), "trial_attempt")
        desc = mod.build()
        after = _toolchain()
        changed = sorted(".".join(k) for k, v in before.items() if after.get(k) != v)
        if changed:
            raise ValueError(f"the attempt changes the toolchain: {', '.join(changed)}")
        if tuple(desc.parties) != tuple(task.parties):
            raise ValueError(f"parties {desc.parties}, the card asks {task.parties}")
        img = compile_desc(desc)
        names, card = {ln.name for ln in img.lines}, set(task.lines.values())
        if card - names:
            raise ValueError(f"no line named {sorted(card - names)}; the card names {sorted(card)}")
        if names - card:        # the two parties could talk past the wires another maker's part has
            raise ValueError(f"lines {sorted(names - card)} aren't on the card, which names {sorted(card)}")
        od = None if task.od is None else {task.lines[n] for n in task.od}
        bad = [ln.name for ln in img.lines if od is not None and (ln.kind == "od") != (ln.name in od)]
        if bad:
            raise ValueError(f"lines {bad}: the wrong kind; the card's open-drain lines are {sorted(od)}")
        rep.image = img
        rep.checks["compile"] = Check("compile", "pass", f"{len(img.words)} words, lines "
                                      + ", ".join(f"{ln.name} ({ln.kind})" for ln in img.lines))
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


def check_rtl(task_dir: Path, image: Image, cosim: Path) -> Check:
    """Run test/cosim's `test_trial` on the graded image, and read its results. The co-sim is
    another process: it gets the image, not the attempt, so the RTL runs what the model checks graded."""
    c = Check("rtl")
    words, reply, whole = rtl_words(load_task(task_dir))
    ran = f"{len(words)} + {len(reply)} host words, " + (
        "whole frames" if whole else "the start of a frame longer than the FIFOs: its end, and what is pushed, only on the model")
    results = cosim / "results.xml"
    results.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "image.json"
        img.write_text(image.to_json(), encoding="utf-8")
        env = dict(os.environ, COSIM_TRIAL_TASK=str(Path(task_dir).resolve()), COSIM_TRIAL_IMAGE=str(img),
                   PWD=str(cosim.resolve()))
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
        c.status, c.detail = "pass", f"{len(ALL)} roles on the RTL ({ran}), no invariant fired"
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
    k = sub.add_parser("check")
    k.add_argument("task_dir", type=Path)
    c = sub.add_parser("card")
    c.add_argument("task_dir", type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "grade":
        task = load_task(a.task_dir)
        check_task(task)
        report = grade(task, a.attempt)
        if a.rtl and report.checks["compile"].status == "pass":
            report.checks["rtl"] = check_rtl(a.task_dir, report.image, a.cosim)
        rep = report.to_json()
        text = json.dumps(rep, indent=2)
        if a.out:
            a.out.write_text(text + "\n", encoding="utf-8", newline="\n")
        print(text)
        return 0 if rep["grade"] != "failed" else 1
    if a.cmd == "hash":
        print(pool_hash(a.pool))
    elif a.cmd == "check":
        check_task(load_task(a.task_dir))
    elif a.cmd == "draw":
        print("\n".join(draw(a.pool, a.randomness, a.k)))
    else:
        print((a.task_dir / "card.md").read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    # run as emu.trial, not __main__, so a task's `from emu.trial import Task` is this Task
    from emu.trial import main as _main
    sys.exit(_main())
