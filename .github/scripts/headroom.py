#!/usr/bin/env python3
"""Margin report for a finished gds run: how close each sign-off check is to its limit.

usage: headroom.py <run dir> [<markdown out>]   (run dir: runs/wokwi)
Prints markdown. Warns, never fails: a thin margin is a prompt to look, not a red run.
"""
import glob
import json
import os
import re
import subprocess
import sys

WARN = 0.85  # of a slew or cap limit
HOLD_WARN = 0.10  # ns
SETUP_WARN = 1.0  # ns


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


def main():
    run = sys.argv[1]
    resolved = json.load(open(f"{run}/resolved.json"))
    resolved["PDK_ROOT"] = os.environ.get("HEADROOM_PDK_ROOT", resolved["PDK_ROOT"])  # a local run
    m = json.load(open(f"{run}/final/metrics.json"))
    md = ["## Sign-off headroom", "", "| Check | Value | Note |", "|---|---|---|"]

    def row(name, value, warn):
        md.append(f"| {name} | {value} | {'**thin**' if warn else ''} |")

    util = m["design__instance__utilization"]
    row("utilisation", f"{util:.1%}", util > 0.60)
    for c in resolved["STA_CORNERS"]:
        h, s = m[f"timing__hold__ws__corner:{c}"], m[f"timing__setup__ws__corner:{c}"]
        row(f"hold, {c}", f"{h:+.3f} ns", h < HOLD_WARN)
        row(f"setup, {c}", f"{s:+.3f} ns", s < SETUP_WARN)
    iters = [int(k.split(":")[1]) for k in m if k.startswith("route__drc_errors__iter:")]
    if iters:
        row("detailed-route iterations", f"{max(iters)} of 64", max(iters) > 40)
    for k, name in (("design__max_slew_violation__count", "slew violations"),
                    ("design__max_cap_violation__count", "cap violations"),
                    ("design__max_fanout_violation__count", "fanout violations (not gated)")):
        if k in m:
            row(name, m[k], False)

    md += ["", "### Nets on SRAM pins, slow corner (nearest their limit first)", "",
           "| Used | Check | Pin | Value | Limit | Net |", "|---|---|---|---|---|---|"]
    try:
        nets = sram_nets(run, resolved)
        for ratio, kind, pin, value, limit, net in nets[:20]:
            flag = " **thin**" if ratio > WARN else ""
            md.append(f"| {ratio:.0%}{flag} | {kind} | `{pin}` | {value:.4f} | {limit:.4f} | `{net}` |")
    except Exception as e:  # the report must not fail the job
        md.append(f"| n/a | | could not run the timing query: {e} | | | |")
    text = "\n".join(md) + "\n"
    print(text)
    if len(sys.argv) > 2:
        open(sys.argv[2], "a").write(text)


if __name__ == "__main__":
    main()
