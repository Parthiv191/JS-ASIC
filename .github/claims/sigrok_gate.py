"""pytest plugin for toolchain/tests/test_sigrok.py on CI: `-p sigrok_gate`, with this folder on PYTHONPATH.

Fails the run if any test is skipped (test_sigrok.py skips quietly without sigrok-cli, or with
decoders too old for three of its tests), or if README.md's "sigrok: N of M protocols" says too much:
fewer than N pass, or more than M - N of the library don't. A protocol counts when a test that builds it passes. i2c_reg is I2C again, with a register
map, so it isn't counted.
"""
import re
from pathlib import Path

import emu.protocols

README = Path(__file__).resolve().parents[2] / "README.md"
CLAIM = re.compile(r"sigrok: (\d+) of (\d+) protocols")
LIBRARY = set(emu.protocols.PROTOCOLS) - {"i2c_reg"}

_get = emu.protocols.get
running = None               # the test now running
decoded: set[str] = set()    # the protocols of every test that passed
skipped: list[str] = []


def _recording_get(name):
    running.user_properties.append(("protocol", name))   # goes with the report from an xdist worker
    return _get(name)


emu.protocols.get = _recording_get   # before test_sigrok.py imports it


def pytest_runtest_setup(item):
    global running
    running = item


def pytest_runtest_logreport(report):
    if report.skipped and not hasattr(report, "wasxfail"):
        skipped.append(report.nodeid)
    elif report.when == "call" and report.passed:
        decoded.update({v for k, v in report.user_properties if k == "protocol"} & LIBRARY)


def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):   # an xdist worker sees only its own tests
        return
    problems = [f"skipped: {t}" for t in skipped]
    claim = CLAIM.search(README.read_text(encoding="utf-8"))
    if claim is None:
        problems.append(f"README.md has no '{CLAIM.pattern}' to check")
    elif len(decoded) < int(claim[1]) or len(LIBRARY - decoded) > int(claim[2]) - int(claim[1]):
        problems.append(f"README.md says '{claim[0]}', but {len(decoded)} of {len(LIBRARY)} pass")
    print(f"\nsigrok decodes {len(decoded)} of the library's {len(LIBRARY)} protocols; "
          f"not {', '.join(sorted(LIBRARY - decoded))}")
    for p in problems:
        print(f"::error::{p}")
    if problems:
        session.exitstatus = 1
