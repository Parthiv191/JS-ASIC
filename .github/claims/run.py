"""Run every command README.md's "check our claims" section gives a reviewer, as written there.

    python3 .github/claims/run.py [--readme README.md] [--only name,...]

The commands come out of the README, so the two can't drift. CLAIMS says how each is recognised, how
a long one is cut short, and how to tell that it ran something. It fails when a command exits non-zero,
runs no test or leaves the shell in another folder (the next line of the block would break), when a
command in CLAIMS is no longer in the README, when the README has one CLAIMS doesn't know, and when a
file the section names doesn't exist. The README's own lines install what they need, the apt one with
sudo: name the others in --only to leave it out.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "test"))
from check_results import count  # noqa: E402

HEADING = "## For reviewers: check our claims"
MOVED = 90   # our own exit code: the command passed but left the shell in another folder


def printed(pattern: str) -> Callable[[str], str]:
    """The output says at least one `pattern`."""
    def check(out: str) -> str:
        found = re.findall(pattern, out)
        return "" if found and int(found[-1]) else f"ran no test: nothing or 0 for {pattern!r}"
    return check


def cocotb(folder: str) -> Callable[[str], str]:
    def check(_out: str) -> str:
        ran, skipped, failed = count(ROOT / folder / "results.xml")
        return "" if ran and not failed else f"ran no test or failed: {ran} ran, {skipped} skipped, {failed} failed"
    return check


def mutants(out: str) -> str:
    """At least one planted bug met a whole test run, and the run without a bug ran tests: mutate_rtl
    counts a run that skipped every test as passed, and that takes seconds, not minutes."""
    done = re.search(r"of \d+ built, (\d+) killed, \d+ timed out, (\d+) survived", out)
    clean = re.search(r"clean run: \{'\w+': ([\d.]+)\}", out)
    if not done or not int(done[1]) + int(done[2]):
        return "no planted bug was killed or survived"
    return "" if clean and float(clean[1]) > 60 else "ran no test: the run without a bug took under a minute"


def same_file(new: str, committed: str) -> Callable[[str], str]:
    def check(_out: str) -> str:
        same = (ROOT / new).read_bytes() == (ROOT / committed).read_bytes()
        return "" if same else f"{new} differs from {committed}, the results the docs quote"
    return check


@dataclass(frozen=True)
class Claim:
    name: str
    match: str                                 # a regex only this README command matches
    check: Callable[[str], str] | None = None  # its output -> what is wrong with a run that exits 0
    short: tuple[str, str] | None = None       # (text in the command, its short form)
    workflow: str | None = None                # not run here: the workflow that runs it, word for word


CLAIMS = (
    Claim("packages", r"apt-get install"),
    Claim("setup", r"-m venv \.venv"),
    Claim("toolchain", r"-m pytest", printed(r"(\d+) passed"),
          # -v: pyproject.toml has a -q already, and with a second pytest prints no count
          short=("-m pytest", "-m pytest -v tests/test_protocols.py")),
    Claim("rtl", r"cd test &&", cocotb("test"),
          short=(" make ", " make COCOTB_TEST_MODULES=test,test_inv ")),
    Claim("cosim", r"cd test/cosim &&(?!.*COCOTB_TEST_FILTER)", cocotb("test/cosim"),
          short=(" make ", " make COCOTB_TEST_FILTER=test_untimed ")),
    Claim("cosim-one", r"cd test/cosim &&.*COCOTB_TEST_FILTER", cocotb("test/cosim")),
    # four planted bugs, one a worker, on the quickest group of tests only (the first group takes 33 min here, 12-28).
    # The run without a bug stays in: if a test fails there, the command fails. How many are killed isn't checked:
    # four drawn from an edited engine.v may all survive one group
    Claim("mutation", r"-m emu\.mutate_rtl", mutants,
          short=("--sample 50 ", "--sample 4 --stages codec ")),
    Claim("fuzzer", r"-m emu\.fuzz\.evaluate", same_file("toolchain/runs.csv", "toolchain/emu/fuzz/heldout/runs.csv")),
    Claim("formal", r"formal/check\.sh", workflow="formal.yaml"),
)


def section(readme: str) -> str:
    if HEADING not in readme:
        raise SystemExit(f"::error::the README has no '{HEADING}' section")
    return readme.split(HEADING, 1)[1].split("\n## ", 1)[0]


def commands(text: str) -> list[str]:
    """The sh block's lines, and each code span outside it that is a command: it has a space, or
    names a shell script."""
    fence = re.compile(r"^```sh\n(.*?)^```$", re.M | re.S)
    lines = [ln for block in fence.findall(text) for ln in block.splitlines()]
    spans = re.findall(r"`([^`]+)`", fence.sub("", text))
    return ([s for s in spans if " " in s or s.endswith(".sh")]
            + [ln for ln in lines if ln.strip() and not ln.startswith("#")])


def missing_files(text: str) -> list[str]:
    links = [p for p in re.findall(r"\]\(([^)#]+)", text) if "://" not in p]
    spans = [s for s in re.findall(r"`([^`\s]+)`", text) if re.fullmatch(r"[\w./-]+/[\w.-]+\.(py|sh|md)", s)]
    return [p for p in links + spans if not (ROOT / p).exists()]


def in_workflow(command: str, workflow: str) -> bool:
    """`command` as a command of its own (after `run: ` or TMPDIR=x), not `VAR=x command` or a comment."""
    text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
    return any(re.search(rf"(?:^|run: |TMPDIR=\S* ){re.escape(command)}(?: |$)", ln.strip())
               for ln in text.splitlines() if not ln.strip().startswith("#"))


def run(claim: Claim, command: str) -> str:
    """Runs `command` from the repo root; returns what is wrong with it, or ''."""
    if claim.workflow:
        return "" if in_workflow(command, claim.workflow) else f"{claim.workflow} doesn't run it as written"
    if claim.short:
        if command.count(claim.short[0]) != 1:
            return f"can't be shortened: no single {claim.short[0]!r} in it (update CLAIMS)"
        command = command.replace(*claim.short)
    for old in ("test/results.xml", "test/cosim/results.xml"):   # an earlier command's results must not pass this one
        (ROOT / old).unlink(missing_ok=True)
    print(f"$ {command}", flush=True)
    script = f'root=$PWD\n{command}\nrc=$?\n[ $rc = 0 ] || exit $rc\n[ "$PWD" = "$root" ] || exit {MOVED}'
    p = subprocess.Popen(["bash", "-c", script], cwd=ROOT, text=True, errors="replace",
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = []
    for line in p.stdout:
        print(line, end="", flush=True)
        out.append(line)
    rc = p.wait()
    if rc == MOVED:
        return "leaves the shell in another folder, so the next line of the block fails"
    if rc:
        return f"exits {rc}"
    return claim.check("".join(out)) if claim.check else ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--readme", type=Path, default=ROOT / "README.md")
    ap.add_argument("--only", help="comma-separated names from CLAIMS")
    args = ap.parse_args()
    text = section(args.readme.read_text(encoding="utf-8"))
    found = commands(text)
    problems = [f"names a file that doesn't exist: {p}" for p in missing_files(text)]
    problems += [f"a command CLAIMS doesn't know: {c}" for c in found if not any(re.search(k.match, c) for k in CLAIMS)]
    # a comment with a command or a test filter in it: nothing runs it, and that is how the test filter broke
    problems += [f"a command in a comment: {ln}" for ln in re.findall(r"^# .*(?:&&|COCOTB_).*$", text, re.M)]
    todo = []
    for claim in CLAIMS:
        hits = [c for c in found if re.search(claim.match, c)]
        if len(hits) != 1:
            problems.append(f"{claim.name}: {len(hits)} commands in the README match {claim.match!r}, not 1")
        elif not args.only or claim.name in args.only.split(","):
            todo.append((claim, hits[0]))
    for claim, command in todo:
        print(f"::group::{claim.name}", flush=True)
        t0 = time.monotonic()
        bad = run(claim, command)
        print(f"::endgroup::\n{claim.name}: {bad or 'ok'} ({time.monotonic() - t0:.0f} s)", flush=True)
        if bad:
            problems.append(f"{claim.name}: {bad}: {command}")
    for p in problems:
        print(f"::error file=README.md::{p}")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
