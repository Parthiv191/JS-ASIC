#!/usr/bin/env python3
"""Sign-off margins for a finished gds run: a report, and gates that fail the job.

usage: headroom.py <run dir> [<markdown out>]   (run dir: runs/wokwi)
Prints markdown and appends it to <markdown out>, then exits 1 if a gate fails or a gated metric is
missing. The flow fails only at 0 slack. The gates keep part of the margin main has (run
48702042590: fast hold +0.104 ns, slow setup +3.866 ns), so a margin
that thins goes red before it flips, as the hold and slew rows in .github/ci-failures.md did.

It also fails unless LVS matches, both supply nets are connected through to the SRAMs' pins, and
routing left no violation. LibreLane only warns when a check's number is missing; here a missing
report or number fails.

It also lists nets whose final route runs over DETOUR µm beyond their pins' half-perimeter, without
failing the job: LibreLane's last global route runs after its last slew and cap repair, so a detour
there reaches sign-off unrepaired (the 12-14 #148 gds row in .github/ci-failures.md).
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
# metrics that must be reported and 0
ZERO = {"LVS errors": "design__lvs_error__count",
        "LVS unmatched devices": "design__lvs_unmatched_device__count",
        "LVS unmatched nets": "design__lvs_unmatched_net__count",
        "LVS unmatched pins": "design__lvs_unmatched_pin__count",
        "power-grid violations": "design__power_grid_violation__count",
        "critical disconnected pins": "design__critical_disconnected_pin__count",
        "router DRC errors": "route__drc_errors",
        "nets with antenna violations": "antenna__violating__nets",
        "pins with antenna violations": "antenna__violating__pins"}
# named here, not read from the run's config: a connection dropped from PDN_MACRO_CONNECTIONS must fail
SRAMS = ("u_col1.u_pm.u_sram", "u_col2.u_pm.u_sram")
SRAM_SUPPLY = {"VPWR": ("VDD!", "VDDARRAY!"), "VGND": ("VSS!",)}
DETOUR = 500  # µm of routed wire beyond a net's pin half-perimeter: reported, not gated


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


def lef_pins(paths):
    """{cell: (width, height, {pin: (direction, x, y)})}, the pin at the centre of its shapes' box."""
    cells = {}
    for path in paths:
        for m in re.finditer(r"^\s*MACRO (\S+)\n(.*?)^\s*END \1$", open(path).read(), re.S | re.M):
            size = re.search(r"SIZE ([\d.]+) BY ([\d.]+)", m.group(2))
            pins = {}
            for p in re.finditer(r"^\s*PIN (\S+)\n(.*?)^\s*END \1$", m.group(2), re.S | re.M):
                d = re.search(r"DIRECTION (\w+)", p.group(2))
                r = [list(map(float, b)) for b in re.findall(r"RECT ([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)", p.group(2))]
                if r:
                    pins[p.group(1)] = (d.group(1) if d else "", (min(b[0] for b in r) + max(b[2] for b in r)) / 2,
                                        (min(b[1] for b in r) + max(b[3] for b in r)) / 2)
            cells[m.group(1)] = (float(size.group(1)), float(size.group(2)), pins)
    return cells


def detours(run, resolved, pdk_from):
    """Signal and clock nets whose routed wire in the final DEF runs over DETOUR µm beyond their pins'
    half-perimeter (HPWL), longest excess first: (excess, net, driver cell, routed, hpwl, clock)."""
    cells = lef_pins(p.replace(pdk_from, resolved["PDK_ROOT"]) for p in resolved["CELL_LEFS"] +
                     [f for mac in (resolved["MACROS"] or {}).values() for f in mac["lef"]])
    text = open(glob.glob(f"{run}/final/def/*.def")[0]).read()
    dbu = int(re.search(r"UNITS DISTANCE MICRONS (\d+)", text).group(1))
    section = lambda name: text[text.index(f"\n{name} "):text.index(f"\nEND {name}")]
    flip = {"N": lambda w, h, x, y: (x, y), "S": lambda w, h, x, y: (w - x, h - y),
            "FN": lambda w, h, x, y: (w - x, y), "FS": lambda w, h, x, y: (x, h - y)}
    comps = {m.group(1): (m.group(2), int(m.group(3)) / dbu, int(m.group(4)) / dbu, m.group(5))
             for m in re.finditer(r"^ +- (\S+) (\S+) [^;]*?(?:PLACED|FIXED) \( (-?\d+) (-?\d+) \) (\w+)",
                                  section("COMPONENTS"), re.M)}
    ports = {m.group(1): (int(m.group(3)) / dbu, int(m.group(4)) / dbu, m.group(2))
             for m in re.finditer(r"^ +- (\S+) \+ NET \S+.*?DIRECTION (\w+).*?(?:PLACED|FIXED) \( (-?\d+) (-?\d+) \)",
                                  section("PINS"), re.S | re.M)}

    def pin(inst, name):
        """(x, y, driver cell or None); a cell missing from the LEFs counts at its origin."""
        if inst == "PIN":
            x, y, d = ports[name]
            return x, y, f"PIN {name}" if d == "INPUT" else None
        cell, x, y, orient = comps[inst]
        if orient not in flip:
            raise ValueError(f"{inst} is placed {orient}: only N, S, FN and FS are read")
        w, h, pins = cells.get(cell, (0, 0, {}))
        d, px, py = pins.get(name, ("", 0, 0))
        px, py = flip[orient](w, h, px, py)
        return x + px, y + py, cell if d == "OUTPUT" else None

    rows = []
    for block in (section("NETS") + "\n").split(";\n")[:-1]:
        head, _, wires = block.partition("+ ROUTED")
        conns = re.findall(r"\( (\S+) (\S+) \)", head.split("+", 1)[0])
        if len(conns) < 2 or not wires:
            continue
        routed = 0
        for seg in re.split(r"\bNEW\b", wires):
            x = y = None
            for a, b in re.findall(r"\( (\*|-?\d+) (\*|-?\d+)(?: -?\d+)? \)", seg):
                nx, ny = (x if a == "*" else int(a)), (y if b == "*" else int(b))
                if x is not None:
                    routed += abs(nx - x) + abs(ny - y)
                x, y = nx, ny
        routed /= dbu
        try:
            at = [pin(*c) for c in conns]
        except KeyError:  # a connection to an unplaced component: skip the net, not the table
            continue
        hpwl = max(p[0] for p in at) - min(p[0] for p in at) + max(p[1] for p in at) - min(p[1] for p in at)
        if routed - hpwl > DETOUR:
            drivers = [p[2] for p in at if p[2]]
            rows.append((routed - hpwl, head.split()[1], drivers[0] if drivers else "?", routed, hpwl,
                         "+ USE CLOCK" in head))
    return sorted(rows, reverse=True)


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
    for name, why in (("resolved.json", "the flow failed before it started"),
                      ("final/metrics.json", "the flow stopped before its end")):
        if not os.path.exists(f"{run}/{name}"):
            if len(sys.argv) > 2:
                open(sys.argv[2], "a").write(f"## Sign-off headroom\n\nn/a: no {name}, {why}; see the steps above\n")
            sys.exit(f"::error title=Sign-off headroom::{run}/{name} is missing: {why}")
    resolved = json.load(open(f"{run}/resolved.json"))
    pdk_from = resolved["PDK_ROOT"]
    resolved["PDK_ROOT"] = os.environ.get("HEADROOM_PDK_ROOT", pdk_from)  # a local run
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

    def report(pattern):
        """The text of the one report that matches; none, or more than one, fails."""
        found = glob.glob(f"{run}/{pattern}")
        if len(found) != 1:
            failed.append(f"{len(found)} reports match {pattern}, expected 1")
            return ""
        return open(found[0], errors="replace").read()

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

    lvs = re.search(r"^Final result: (.*)", report("*-netgen-lvs*/reports/lvs.netgen.rpt"), re.M)
    gate("LVS result", lvs and lvs.group(1).strip(), lambda v: v == "Circuits match uniquely.", str,
         "Circuits match uniquely.")
    for name, key in ZERO.items():
        gate(name, m.get(key), lambda v: v == 0, str, "0")
    psm = report("*-openroad-irdropreport*/irdrop.rpt")
    for net, pins in SRAM_SUPPLY.items():
        gate(f"all {net} shapes connected", f"All shapes on net {net} are connected." in psm, bool,
             lambda v: "yes" if v else "no", "yes")
        grid = report(f"*-openroad-irdropreport*/net-{net}.csv")
        gate(f"SRAM supply pins missing from {net}",
             [f"{s} {p}" for s in SRAMS for p in pins if f"\n{s},{p}," not in grid],
             lambda v: not v, lambda v: ", ".join(v) or "none", "none")
        drop = m.get(f"design_powergrid__drop__worst__net:{net}__corner:{resolved['DEFAULT_CORNER']}")
        row(f"worst IR drop, {net}, {resolved['DEFAULT_CORNER']}",
            "not reported" if drop is None else f"{drop * 1000:.2f} mV")
    off = [f"`{k}`" for k, v in sorted(resolved.items()) if k.startswith(("RUN_", "ERROR_ON_")) and v is False]
    md += ["", "- LVS treats the SRAMs and the standard cells as black boxes: it compares their pins and the "
           "wiring between them, not what is inside.",
           "- The IR drop is static and at the typical corner only: the fast and slow corners and switching "
           "peaks are not covered.",
           f"- Steps and checks this flow has switched off: {', '.join(off) or 'none'}. "
           "The precheck job runs the KLayout DRC."]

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

    md += ["", f"### Nets routed over {DETOUR} µm beyond their pins' half-perimeter (final DEF)", "",
           "| Excess | Net | Driver | Routed | HPWL | Clock |", "|---|---|---|---|---|---|"]
    try:
        for excess, net, driver, routed, hpwl, clock in detours(run, resolved, pdk_from):
            md.append(f"| {excess:.0f} µm | `{net}` | `{driver}` | {routed:.0f} µm | {hpwl:.0f} µm |"
                      f" {'yes' if clock else ''} |")
        if md[-1].startswith("|---"):
            md.append("| none | | | | | |")
    except Exception as e:  # a report only: the table says why it is empty
        why = f"{type(e).__name__}: {e}"  # an OSError's str keeps the file name
        md.append(f"| n/a | could not read the routes: {why} | | | | |")
        print(f"::warning title=Sign-off headroom::detour census failed: {why}")
    text = "\n".join(md) + "\n"
    print(text)
    if len(sys.argv) > 2:
        open(sys.argv[2], "a").write(text)
    for f in failed:
        print(f"::error title=Sign-off headroom::{f}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
