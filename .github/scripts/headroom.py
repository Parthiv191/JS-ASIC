#!/usr/bin/env python3
"""Sign-off margins for a finished gds run: a report, and gates that fail the job.

usage: headroom.py <run dir> [<markdown out>]   (run dir: runs/wokwi)
Prints markdown and appends it to <markdown out>, then exits 1 if a gate fails or a gated metric is
missing. The flow fails only at 0 slack. The gates keep part of the margin main has (run
48702042590: fast hold +0.104 ns, slow setup +3.866 ns), so a margin
that thins goes red before it flips, as the hold and slew rows in .github/ci-failures.md did.
"""
import glob
import json
import os
import re
import subprocess
import sys

# ns, every corner. Below main (fast +0.104) and #135 (fast +0.065 with its 0.10 ns hold uncertainty,
# which already covers jitter), with margin for both
HOLD_MIN = 0.02
SETUP_MIN = 1.0  # ns, every corner
# detailed-route iterations, of DRT_OPT_ITERS (64): reported, not gated. The count is not a property
# of the design: one src/ took 13 locally and 53 on CI (#136, run 48831791290), from threaded routing
DRT_ITERS_WARN = 40
UTIL_WARN = 0.60  # architecture §9's target: reported, not gated
WARN = 0.85  # of an SRAM pin's slew or cap limit: reported, not gated


def sram_nets(run, resolved):
    here = os.path.dirname(os.path.abspath(__file__))
    pdk = os.path.join(resolved["PDK_ROOT"], resolved["PDK"])
    libs = [p for p in glob.glob(f"{pdk}/libs.ref/*/lib/*slow_1p08V_125C*.lib") if "_io" not in p]
    image = f"ghcr.io/librelane/librelane:{resolved['meta']['librelane_version']}"
    out = subprocess.run(
        ["docker", "run", "--rm", "-v", f"{os.path.abspath(run)}:/run:ro",
         "-v", f"{resolved['PDK_ROOT']}:{resolved['PDK_ROOT']}:ro", "-v", f"{here}:/scripts:ro",
         "-e", "LIBS=" + " ".join(libs), image,
         "openroad", "-no_splash", "-exit", "/scripts/headroom.tcl"],
        capture_output=True, text=True, check=True).stdout
    rows, kind, net = [], None, "(design worst)"
    for line in out.splitlines():
        if line.startswith("@@ net "):
            net = line[7:]
        elif line.startswith("max slew"):
            kind = "slew"
        elif line.startswith("max capacitance"):
            kind = "cap"
        else:
            m = re.match(r"(\S+)\s+([\d.]+)\s+([\d.]+)\s+(-?[\d.]+) \((MET|VIOLATED)\)", line)
            if m and kind:
                limit, value = float(m.group(2)), float(m.group(3))
                rows.append((value / limit, kind, m.group(1), value, limit, net))
    best = {}
    for r in sorted(rows, key=lambda r: r[5] == "(design worst)"):  # a named net wins over the summary line
        best.setdefault((r[1], r[2]), r)
    return sorted(best.values(), reverse=True)


def metal3_usage(run):
    """The highest Metal3 usage in any global-route congestion report of the run, and its step.
    Metal3 is the only horizontal routing layer, where every GRT-0116 overflow in ci-failures.md was."""
    best = None
    for log in glob.glob(f"{run}/*-openroad-*/openroad-*.log"):
        text = open(log, errors="replace").read()
        for u in re.findall(r"Final congestion report:.*?^Metal3\s+\d+\s+\d+\s+([\d.]+)%", text, re.S | re.M):
            step = os.path.basename(os.path.dirname(log)).split("-", 2)[-1]
            if best is None or float(u) > best[0]:
                best = (float(u), step)
    return best


def main():
    run = sys.argv[1]
    resolved = json.load(open(f"{run}/resolved.json"))
    resolved["PDK_ROOT"] = os.environ.get("HEADROOM_PDK_ROOT", resolved["PDK_ROOT"])  # a local run
    m = json.load(open(f"{run}/final/metrics.json"))
    md = ["## Sign-off headroom", "", "| Check | Value | Gate | Note |", "|---|---|---|---|"]
    failed = []

    def row(name, value, gate="", note=""):
        md.append(f"| {name} | {value} | {gate} | {note} |")

    def gate(name, value, ok, fmt, limit):
        """A gated row; a value the flow did not report fails too."""
        shown = "not reported" if value is None else fmt(value)
        bad = value is None or not ok(value)
        if bad:
            failed.append(f"{name}: {shown}, gate {limit}")
        row(name, shown, limit, "**FAIL**" if bad else "")

    util = m["design__instance__utilization"]
    row("utilisation", f"{util:.1%}", "", "**thin**" if util > UTIL_WARN else "")
    for c in resolved["STA_CORNERS"]:
        gate(f"hold, {c}", m.get(f"timing__hold__ws__corner:{c}"), lambda v: v >= HOLD_MIN,
             lambda v: f"{v:+.3f} ns", f">= {HOLD_MIN:+.2f} ns")
        gate(f"setup, {c}", m.get(f"timing__setup__ws__corner:{c}"), lambda v: v >= SETUP_MIN,
             lambda v: f"{v:+.3f} ns", f">= {SETUP_MIN:+.2f} ns")
    iters = [int(k.split(":")[1]) for k in m if k.startswith("route__drc_errors__iter:")]
    if iters:
        row("detailed-route iterations", f"{max(iters)} of {resolved['DRT_OPT_ITERS']}", "",
            "**thin**" if max(iters) > DRT_ITERS_WARN else "")
    else:
        row("detailed-route iterations", "not reported")
    m3 = metal3_usage(run)
    row("Metal3 global-route usage, highest", f"{m3[0]:.1f}% ({m3[1]})" if m3 else "not found in the step logs")
    for k, name in (("design__max_slew_violation__count", "slew violations"),
                    ("design__max_cap_violation__count", "cap violations"),
                    ("design__max_fanout_violation__count", "fanout violations (not gated)")):
        if k in m:
            row(name, m[k])

    md += ["", "### Nets on SRAM pins, slow corner (nearest their limit first)", "",
           "| Used | Check | Pin | Value | Limit | Net |", "|---|---|---|---|---|---|"]
    try:
        nets = sram_nets(run, resolved)
        for ratio, kind, pin, value, limit, net in nets[:20]:
            flag = " **thin**" if ratio > WARN else ""
            md.append(f"| {ratio:.0%}{flag} | {kind} | `{pin}` | {value:.4f} | {limit:.4f} | `{net}` |")
    except subprocess.CalledProcessError as e:  # a report only: the table says why it is empty
        why = ((e.stderr or "").strip().splitlines() or [f"exit {e.returncode}"])[-1]
        md.append(f"| n/a | | could not run the timing query: {why} | | | |")
        print(f"::warning title=Sign-off headroom::SRAM-pin timing query failed: {why}")
    text = "\n".join(md) + "\n"
    print(text)
    if len(sys.argv) > 2:
        open(sys.argv[2], "a").write(text)
    for f in failed:
        print(f"::error title=Sign-off headroom::{f}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
