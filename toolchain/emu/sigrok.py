"""An outside decoder for the library: a model run's wire as a VCD, decoded by sigrok-cli.

sigrok (sigrok.org) is the open-source logic-analyser suite; its protocol decoders are written and
used by people who never saw this chip. It is GPL-3, so it is only ever run as a separate program:
none of its code is in this repository. Point `SIGROK_CLI` at `sigrok-cli` if it isn't on PATH.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .model.bus import resolve
from .model.system import Trace

TICK_NS = 25    # one model tick at 40 MHz


def find() -> str | None:
    """sigrok-cli's path: $SIGROK_CLI, else PATH; None if neither has it."""
    env = os.environ.get("SIGROK_CLI")
    if env:
        return env if Path(env).is_file() else None
    return shutil.which("sigrok-cli")


def levels(trace: Trace) -> dict[str, list[tuple[int, int]]]:
    """Per line name, (tick, level) changes from tick 0: the wire at tick 0 (every engine's drives
    then, resolved, and any glitch covering tick 0), then a toggle at each of the trace's wire
    edges (the model records one whenever a line differs from the tick before)."""
    start, _ = resolve(trace.lines, [e.drives[0] for e in trace.engines])
    for g in trace.glitches:
        if g.start <= 0 < g.start + g.length:
            start[g.wire] = g.value
    out = {}
    for ln, lv, edges in zip(trace.lines, start, trace.wire_edges):
        ch = [(0, lv)]
        for t in edges:
            lv ^= 1
            ch.append((t, lv))
        out[ln.name] = ch
    return out


def vcd(changes: dict[str, list[tuple[int, int]]], end: int) -> str:
    """A VCD with one 1-bit wire per name, one timestep per model tick, ending at `end`. sigrok takes
    the 25 ns timescale as 40 MHz; IEEE 1364 allows only 1, 10 or 100, which would make sigrok
    sample 25 times as often."""
    names = list(changes)
    ids = {n: chr(33 + i) for i, n in enumerate(names)}
    out = [f"$timescale {TICK_NS} ns $end"]    # no $scope: newer sigrok prefixes names with it
    out += [f"$var wire 1 {ids[n]} {n} $end" for n in names]
    out.append("$enddefinitions $end")
    events: dict[int, list[str]] = {}
    for n in names:
        for t, lv in changes[n]:
            events.setdefault(t, []).append(f"{lv}{ids[n]}")
    for t in sorted(events):
        out.append(f"#{t}")
        out += events[t]
    out.append(f"#{max(end, max(events) + 1)}")
    return "\n".join(out) + "\n"


_BAD = re.compile(r"srd: |No channel with name|No matching in-/output|Unknown option|failed")
_LINE = re.compile(r"^(\d+)-(\d+) (\S+?)-\d+: (.*)$")


def decode(changes: dict[str, list[tuple[int, int]]], end: int, decoders: list[str],
           annotations: str, exe: str | None = None) -> list[tuple[int, str]]:
    """Run sigrok-cli on the wire: `decoders` are its -P stack (e.g. ["uart:rx=line:baudrate=115200"]),
    `annotations` its -A filter (e.g. "uart=rx-data"). Returns (start tick, text) per annotation."""
    exe = exe or find()
    if exe is None:
        raise FileNotFoundError("sigrok-cli not found: install it or set SIGROK_CLI")
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "wire.vcd"
        f.write_text(vcd(changes, end), encoding="ascii", newline="\n")
        p = subprocess.run([exe, "-I", "vcd", "-i", str(f), "-P", ",".join(decoders), "-A", annotations,
                            "--protocol-decoder-samplenum"], capture_output=True, text=True, timeout=600)
    # a decoder that raises, or a channel or stack that doesn't match, can still exit 0 with no
    # annotations: an empty decode must mean an empty wire, so fail on those
    bad = [ln for ln in p.stderr.splitlines() if _BAD.search(ln)]
    if p.returncode or bad:
        raise RuntimeError(f"sigrok-cli failed ({p.returncode}): {p.stderr.strip()}")
    out = []
    for line in p.stdout.splitlines():
        m = _LINE.match(line.strip())
        if m:
            out.append((int(m.group(1)), m.group(4)))
    return out
