"""emu/sigrok.py's own parts, which need no sigrok-cli: the wire levels from a trace, the VCD, the
lookup."""
from emu import sigrok
from emu.isa import Role
from emu.protocols import get, run_roles


def test_levels_start_released_then_toggle_at_each_wire_edge():
    desc = get("uart").build(bit_cycles=20)
    t = run_roles(desc, (Role.P0, Role.P1), {"tx": [0x55]})
    lv = sigrok.levels(t)["line"]
    assert lv[0] == (0, 1) and [x[0] for x in lv[1:]] == t.wire_edges[0]
    assert [x[1] for x in lv] == [(i + 1) % 2 for i in range(len(lv))]
    assert lv[-1][1] == 1       # back at idle


def test_vcd_has_one_wire_per_name_and_ends_at_end():
    text = sigrok.vcd({"a": [(0, 1), (5, 0)], "b": [(0, 0), (5, 1), (9, 0)]}, end=20)
    lines = text.splitlines()
    assert lines[:4] == ["$timescale 25 ns $end", "$var wire 1 ! a $end", "$var wire 1 \" b $end",
                         "$enddefinitions $end"]
    assert lines[4:] == ["#0", "1!", "0\"", "#5", "0!", "1\"", "#9", "0\"", "#20"]
    assert "$scope" not in text     # newer sigrok would name the channels top.a, top.b


def test_vcd_ends_after_its_last_change():
    assert sigrok.vcd({"a": [(0, 1), (30, 0)]}, end=10).splitlines()[-1] == "#31"


def test_find_takes_sigrok_cli_from_the_environment(monkeypatch, tmp_path):
    exe = tmp_path / "sigrok-cli.exe"
    exe.write_bytes(b"")
    monkeypatch.setenv("SIGROK_CLI", str(exe))
    assert sigrok.find() == str(exe)
    monkeypatch.setenv("SIGROK_CLI", str(tmp_path / "missing"))
    assert sigrok.find() is None
