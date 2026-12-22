"""headroom.py on a small gds run (in the format of a real one, #171's), whole and with one thing broken.
toolchain.yaml runs it. docker is a stub that fails, so the SRAM-pin timing table stays empty."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# every count that must be 0, and the name its error gives it
ZERO = {"design__lvs_error__count": "LVS errors", "design__lvs_unmatched_device__count": "LVS unmatched devices",
        "design__lvs_unmatched_net__count": "LVS unmatched nets", "design__lvs_unmatched_pin__count": "LVS unmatched pins",
        "design__power_grid_violation__count": "power-grid violations",
        "design__critical_disconnected_pin__count": "critical disconnected pins",
        "route__drc_errors": "router DRC errors", "antenna__violating__nets": "nets with antenna violations",
        "antenna__violating__pins": "pins with antenna violations"}
SUPPLY = [(net, f"u_col{c}.u_pm.u_sram", pin) for c in (1, 2)
          for net, pin in (("VPWR", "VDD!"), ("VPWR", "VDDARRAY!"), ("VGND", "VSS!"))]
RESOLVED = {"PDK_ROOT": "/none", "PDK": "ihp-sg13cmos5l", "meta": {"librelane_version": "3.1.0rc1"},
            "STA_CORNERS": ["typ"], "DEFAULT_CORNER": "typ", "DRT_OPT_ITERS": 64, "CELL_LEFS": [],
            "MACROS": None, "RUN_LVS": True, "RUN_MAGIC_DRC": False}
LVS, IR = "66-netgen-lvs/reports/lvs.netgen.rpt", "58-openroad-irdropreport"
FILES = {
    "resolved.json": json.dumps(RESOLVED),
    "final/metrics.json": json.dumps(dict.fromkeys(ZERO, 0) | {
        "design__instance__utilization": 0.57, "timing__hold__ws__corner:typ": 0.095,
        "timing__setup__ws__corner:typ": 3.684, "design_powergrid__drop__worst__net:VPWR__corner:typ": 0.00973128}),
    LVS: "Cell pin lists are equivalent.\n\nFinal result: Circuits match uniquely.\n.\n",
    f"{IR}/irdrop.rpt": "[INFO PSM-0040] All shapes on net VPWR are connected.\n"
                        "[INFO PSM-0040] All shapes on net VGND are connected.\n",
    f"{IR}/net-VPWR.csv": """Instance,Terminal,Layer,X location,Y location,Voltage
u_col1.u_pm.u_sram,VDD!,Metal1,1.0,1.0,1.19
u_col1.u_pm.u_sram,VDDARRAY!,Metal1,1.0,1.0,1.19
u_col1.u_pm.u_sram_13576,VDD,Metal1,1.0,1.0,1.19
u_col2.u_pm.u_sram,VDD!,Metal1,1.0,1.0,1.19
u_col2.u_pm.u_sram,VDDARRAY!,Metal1,1.0,1.0,1.19
""",
    f"{IR}/net-VGND.csv": """Instance,Terminal,Layer,X location,Y location,Voltage
u_col1.u_pm.u_sram,VSS!,Metal1,1.0,1.0,0.008
u_col2.u_pm.u_sram,VSS!,Metal1,1.0,1.0,0.008
""",
}


def drop(path, text):
    """Break a run: delete the lines of a file that hold `text`."""
    def edit(run):
        f = run / path
        kept = [line for line in f.read_text().splitlines(True) if text not in line]
        f.write_text("".join(kept))
    return edit


def metric(key, value):
    """Break a run: set a metric, or remove it (None)."""
    def edit(run):
        f = run / "final/metrics.json"
        m = {k: v for k, v in json.loads(f.read_text()).items() if k != key}
        f.write_text(json.dumps(m if value is None else m | {key: value}))
    return edit


def remove(path):
    return lambda run: (run / path).unlink()


def second_lvs(run):
    (run / "70-netgen-lvs-1/reports").mkdir(parents=True)
    (run / "70-netgen-lvs-1/reports/lvs.netgen.rpt").write_text(FILES[LVS])


# what is broken, and the start of every error it must give
BROKEN = {
    "LVS result": (lambda run: (run / LVS).write_text("Final result: Netlists do not match.\n"),
                   ["LVS result: Netlists do not match."]),
    "LVS port errors": (lambda run: (run / LVS).write_text("Final result: Circuits match uniquely with port errors.\n"),
                        ["LVS result: Circuits match uniquely with port errors."]),
    "two LVS reports": (second_lvs, ["2 reports match *-netgen-lvs*/", "LVS result: not reported"]),
    "no LVS report": (remove(LVS), ["0 reports match *-netgen-lvs*/", "LVS result: not reported"]),
    "no VPWR line": (drop(f"{IR}/irdrop.rpt", "net VPWR"), ["all VPWR shapes connected: no"]),
    "no VGND line": (drop(f"{IR}/irdrop.rpt", "net VGND"), ["all VGND shapes connected: no"]),
    "no net file": (remove(f"{IR}/net-VGND.csv"),
                    ["0 reports match *-openroad-irdropreport*/net-VGND.csv", "SRAM supply pins missing from VGND: "]),
    "no run": (lambda run: run.rename(run.with_name("gone")), ["{run}/resolved.json is missing"]),
    "partial run": (remove("final/metrics.json"), ["{run}/final/metrics.json is missing"]),
}
BROKEN |= {f"{name} is {value}": (metric(key, value), [f"{name}: {'not reported' if value is None else value},"])
           for key, name in ZERO.items() for value in (1, None)}
# the only check that sees an SRAM supply pin off its net: the flow still reports every shape connected
BROKEN |= {f"{sram} {pin} off {net}": (drop(f"{IR}/net-{net}.csv", f"{sram},{pin},"),
                                       [f"SRAM supply pins missing from {net}: {sram} {pin},"])
           for net, sram, pin in SUPPLY}


def headroom(run, tmp):
    """(exit code, error messages, the step summary)"""
    docker = tmp / "bin/docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o755)
    summary = tmp / "summary.md"
    r = subprocess.run([sys.executable, Path(__file__).with_name("headroom.py"), run, summary],
                       capture_output=True, text=True, env=os.environ | {"PATH": f"{docker.parent}:{os.environ['PATH']}"})
    title = "::error title=Sign-off headroom::"
    errors = [line.removeprefix(title) for line in (r.stdout + r.stderr).splitlines() if line.startswith(title)]
    return r.returncode, errors, summary.read_text()


@pytest.fixture
def run(tmp_path):
    for name, text in FILES.items():
        f = tmp_path / "wokwi" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    return tmp_path / "wokwi"


def test_a_whole_run_passes(run, tmp_path):
    code, errors, summary = headroom(run, tmp_path)
    assert (code, errors) == (0, [])
    assert "| worst IR drop, VPWR, typ | 9.73 mV |" in summary
    assert "switched off: `RUN_MAGIC_DRC`." in summary


@pytest.mark.parametrize("name", BROKEN)
def test_a_broken_run_fails_and_says_why(run, tmp_path, name):
    edit, expected = BROKEN[name]
    edit(run)
    code, errors, summary = headroom(run, tmp_path)
    assert code == 1
    assert len(errors) == len(expected), errors
    for error, start in zip(errors, expected):
        assert error.startswith(start.format(run=run)), errors
    assert "**FAIL**" in summary or "n/a: no " in summary
