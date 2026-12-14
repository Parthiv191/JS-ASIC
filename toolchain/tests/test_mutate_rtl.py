"""emu/mutate_rtl.py: which Verilog it mutates, and that each mutant changes only its own span."""
import shutil
import subprocess
from pathlib import Path

import pytest

from emu import mutate_rtl as mr

REPO = Path(__file__).resolve().parents[2]

SNIPPET = """`default_nettype none
module m #(parameter W = 4) (
    input  wire       clk,
    input  wire [3:0] a, b,
    output reg  [3:0] q
);
  localparam [1:0] K = 2'd1;
  reg  [7:0] r;   // a <= b in a comment
  wire       lt = a <= b;
  assign r[3:0] = a + b;
  always @(posedge clk) begin : named
    q <= a;
    if (a == b) q <= {b[1 +: 2], 2'b0};
    else q <= ~b;
  end
  always @*
    case (a[1:0])
      2'd0: r = 8'hFF;
      default: r = 8'h0;
    endcase
  function [3:0] inc;
    input [3:0] x;
    inc = x + 4'd1;
  endfunction
  initial q = 4'd0;
`ifdef MY_FORMAL
  always @* assert (q != 4'd15);
`endif
endmodule
"""


def _descs(text: str) -> list[tuple[int, str, str]]:
    return [(m.line, m.op, m.desc) for m in mr.sites(text)]


def test_the_snippets_sites_exactly():
    assert _descs(SNIPPET) == [
        (7, "int", "2'd1 -> 2'd0"), (7, "int", "2'd1 -> 2'd2"),
        (9, "cmp", "<= -> <"),                       # after the declaration's '=': a compare
        (10, "bin", "+ -> -"),
        (12, "del", "del: q <= a;"),                 # after `begin : named`, the statement is `q <= a`
        (13, "cmp", "== -> !="),
        (13, "if", "if (c) -> if (1'b0)"), (13, "if", "if (c) -> if (1'b1)"),
        (13, "del", "del: q <= {b[1 +: 2], 2'b0};"),
        (13, "int", "2'b0 -> 2'b1"), (13, "int", "2'b0 -> 2'b11"),
        (14, "del", "del: q <= ~b;"),
        (14, "not", "~x -> x"),
        (18, "int", "2'd0 -> 2'd1"), (18, "int", "2'd0 -> 2'd3"),
        (18, "del", "del: r = 8'hFF;"),
        (18, "int", "8'hFF -> 8'h0"), (18, "int", "8'hFF -> 8'hFE"),
        (19, "del", "del: r = 8'h0;"),
        (19, "int", "8'h0 -> 8'h1"), (19, "int", "8'h0 -> 8'hff"),
        (23, "del", "del: inc = x + 4'd1;"),
        (23, "bin", "+ -> -"),
        (23, "int", "4'd1 -> 4'd0"), (23, "int", "4'd1 -> 4'd2"),
    ]


def test_a_ternarys_condition_runs_back_to_the_expressions_start():
    text = ("module t;\n"
            "  wire [3:0] y = a ? b : c ? d : e;\n"
            "  always @* z <= (p & q) ? 1'b1 : {r ? s : u, v};\n"
            "  always @* w = m <= n ? 1 : 0;\n"
            "endmodule\n")
    got = [text[m.start:m.end] for m in mr.sites(text) if m.op == "tern" and m.new == "1'b1"]
    assert got == ["a", "c", "(p & q)", "r", "m <= n"]


def test_left_alone():
    # the header, widths, part selects ([1 +: 2] keeps its 1 and 2), the initial block, the
    # FORMAL block and the comment have no mutants
    lines = {m.line for m in mr.sites(SNIPPET)}
    assert not lines & {1, 2, 3, 4, 5, 6, 8, 11, 15, 16, 17, 20, 21, 22, 24, 25, 26, 27, 28, 29}


def test_each_mutant_changes_only_its_span():
    ms = mr.sites(SNIPPET)
    for m in ms:
        out = mr.apply(SNIPPET, m.index)
        assert out[:m.start] == SNIPPET[:m.start]
        assert out[m.start + len(m.new):] == SNIPPET[m.end:]
        assert out != SNIPPET


def test_review_keys_are_unique():
    ms = mr.sites((REPO / "src" / "engine.v").read_text(encoding="utf-8"))
    keys = [m.key("src/engine.v") for m in ms]
    assert len(set(keys)) == len(keys)


def test_the_cosim_stages_split_the_cosim_module():
    """directed .. both run every co-sim test, each in one stage (the global invariant check in all)."""
    import re
    names = re.findall(r"^async def (test_\w+)\(", (REPO / "test" / "cosim" / "test_cosim.py")
                       .read_text(encoding="utf-8"), re.M)
    assert len(names) > 40
    split = ("directed", "protocols", "library", "fz", "both")
    for name in names:
        hits = [s for s in split if re.search(mr.STAGES[s][1], f"test_cosim.{name}")]
        want = len(split) if name == "test_no_invariant_fired" else 1
        assert len(hits) == want, (name, hits)
    for s in split:
        assert "'" not in mr.STAGES[s][1] and "$" not in mr.STAGES[s][1]


def test_resume_keeps_the_outcomes_and_runs_the_rest(tmp_path):
    import json
    from dataclasses import asdict
    ms = mr.sites(SNIPPET)
    outs = [mr.Outcome(ms[0], "killed", "directed", 10.0, "test_x"), mr.Outcome(ms[2], "survived", "both", 99.0, "")]
    f = tmp_path / "run.json"
    f.write_text(json.dumps({"file": "src/m.v", "stages": ["directed", "both"], "clean": {"directed": 5.0},
                             "outcomes": [asdict(o) for o in outs]}), encoding="utf-8")
    done, rest, clean = mr.resume(f, "src/m.v", ["directed", "both"], ms)
    assert [o.mutant.index for o in done] == [ms[0].index, ms[2].index] and done[1].status == "survived"
    assert [m.index for m in rest] == [m.index for m in ms if m.index not in (ms[0].index, ms[2].index)]
    assert clean == {"directed": 5.0}
    with pytest.raises(SystemExit):
        mr.resume(f, "src/m.v", ["directed"], ms)


def test_resume_runs_crashes_again_and_needs_the_same_selection(tmp_path):
    """A crash (no results: the machine, as a rule) is no outcome, nor is an older run's kill with
    that reason; and a run that saved how it chose its mutants resumes only with the same choice."""
    import json
    from dataclasses import asdict
    ms = mr.sites(SNIPPET)
    outs = [mr.Outcome(ms[0], "crash", "fz", 10.0, "the simulator stopped with no results: x"),
            mr.Outcome(ms[1], "killed", "fz", 10.0, "the simulator stopped with no results"),
            mr.Outcome(ms[2], "killed", "fz", 10.0, "test_random_fz_program/k=1")]
    sel = {"op": None, "only": "1,2", "sample": None, "seed": 0, "survivors": None}
    f = tmp_path / "run.json"
    f.write_text(json.dumps({"file": "src/m.v", "stages": ["fz"], "select": sel, "clean": {},
                             "outcomes": [asdict(o) for o in outs]}), encoding="utf-8")
    done, rest, _ = mr.resume(f, "src/m.v", ["fz"], ms, sel)
    assert [o.mutant.index for o in done] == [ms[2].index]
    assert ms[0] in rest and ms[1] in rest and ms[2] not in rest
    with pytest.raises(SystemExit):
        mr.resume(f, "src/m.v", ["fz"], ms, {**sel, "only": "1"})
    assert "1 crashed" in mr.summary(outs[:1] + outs[2:], "src/m.v")


def _tree(root):
    for part in mr.PARTS:
        (root / part).mkdir(parents=True)
    (root / "src" / "m.v").write_text("module m; endmodule\n", encoding="utf-8")
    (root / "test" / "test_m.py").write_text("def test_m(): pass\n", encoding="utf-8")


def test_the_tree_hash_covers_the_code_and_tests_and_not_build_output(tmp_path):
    """tree() changes with any file a worker copies (src/, test/, the model) and with nothing it skips."""
    _tree(tmp_path)
    h = mr.tree(tmp_path)
    for junk in ("test/sim_build/m/sim.vvp", "test/results.xml", "test/__pycache__/x.pyc", "test/run.log"):
        (tmp_path / junk).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / junk).write_text("x", encoding="utf-8")
    assert mr.tree(tmp_path) == h
    for f in ("test/test_m.py", "src/m.v"):
        before = (tmp_path / f).read_text(encoding="utf-8")
        (tmp_path / f).write_text(before + "# changed\n", encoding="utf-8")
        assert mr.tree(tmp_path) != h, f
        (tmp_path / f).write_text(before, encoding="utf-8")
    (tmp_path / "toolchain/emu/new.py").write_text("", encoding="utf-8")
    assert mr.tree(tmp_path) != h


def test_the_formal_stage_runs_the_proofs_that_read_the_target():
    """Each FORMAL task is in its sby file's tasks and asserts (a proof or a bounded check, not a
    reach or cover task); each file picks the folders whose sby reads it."""
    import re
    for folder, (sby, tasks) in mr.FORMAL.items():
        text = (REPO / "formal" / folder / sby).read_text(encoding="utf-8")
        listed = re.search(r"\[tasks\]\n(.*?)\n\[", text, re.S).group(1).split()
        for task in tasks:
            assert task in listed and "reach" not in task and "cover" not in task, (folder, task)
    def picked(target):
        return {f for f, _, _ in mr.formal_runs(REPO, target)}
    assert picked("src/engine.v") == {"bus", "fetch", "letgo_halt"}
    assert picked("src/host_spi.v") == {"fetch", "host_spi"}
    assert picked("src/fuzz.v") == {"fetch", "fuzz_budget"}
    assert picked("src/nothing.v") == set()
    assert "formal" in mr.STAGES and "formal" in mr.PARTS


def test_formal_status_reads_sbys_result():
    assert mr.formal_status(0, "SBY [fetch_prove] DONE (PASS, rc=0)") == ("survived", "")
    log = "SBY 1:00 [bus_prove] summary: ...\nSBY 1:00 [bus_prove] DONE (FAIL, rc=2)\nSBY 1:00 DONE (FAIL)"
    assert mr.formal_status(2, log) == ("killed", "bus_prove")
    assert mr.formal_status(1, "ERROR: Module `x' not found!\n")[0] == "error"
    # an induction step that fails, then the engine dies (seen on Windows): still a kill
    log = ("SBY 1:00 [bus_prove] engine_0.induction: ##   0:00:02  Temporal induction failed!\n"
           "SBY 1:00 [bus_prove] engine_0.induction: BrokenPipeError: [Errno 32] Broken pipe\n"
           "SBY 1:00 [bus_prove] ERROR: engine_0: Engine terminated without status.\n"
           "SBY 1:00 [bus_prove] summary: engine_0 (smtbmc yices) returned pass for basecase\n"
           "SBY 1:00 [bus_prove] summary:   failed assertion bus_formal._witness_.assert_1 at bus_formal.sv:122.7-122.33\n"
           "SBY 1:00 [bus_prove] DONE (ERROR, rc=16)\n")
    assert mr.formal_status(16, log) == ("killed", "bus_prove bus_formal.sv:122.7-122.33 (induction step)")


def test_the_copy_leaves_out_sbys_work_folders(tmp_path):
    """A proof's folder keeps its own files; sby's work folders in it (from a run in the repo) are
    neither copied nor hashed."""
    _tree(tmp_path)
    (tmp_path / "formal" / "bus").mkdir()
    (tmp_path / "formal" / "bus" / "bus.sby").write_text("[files]\n../../src/m.v\n", encoding="utf-8")
    h = mr.tree(tmp_path)
    work = tmp_path / "formal" / "bus" / "bus_prove" / "model"
    work.mkdir(parents=True)
    (work / "design.il").write_text("x", encoding="utf-8")
    assert mr.tree(tmp_path) == h
    mr._copy(tmp_path, tmp_path / "w")
    assert (tmp_path / "w" / "formal" / "bus" / "bus.sby").exists()
    assert not (tmp_path / "w" / "formal" / "bus" / "bus_prove").exists()


def test_resume_needs_the_tree_the_run_ran_on(tmp_path):
    """Outcomes hold for the code and tests they ran on: a run that saved its tree resumes only on
    the same one, so it can't keep a survivor a newer test kills. A run saved before trees resumes."""
    import json
    from dataclasses import asdict
    ms = mr.sites(SNIPPET)
    outs = [mr.Outcome(ms[0], "survived", "directed", 10.0, "")]
    f = tmp_path / "run.json"
    f.write_text(json.dumps({"file": "src/m.v", "stages": ["directed"], "tree": "aaaa", "clean": {},
                             "outcomes": [asdict(o) for o in outs]}), encoding="utf-8")
    done, rest, _ = mr.resume(f, "src/m.v", ["directed"], ms, None, "aaaa")
    assert [o.mutant.index for o in done] == [ms[0].index] and ms[0] not in rest
    with pytest.raises(SystemExit, match="other code or tests"):
        mr.resume(f, "src/m.v", ["directed"], ms, None, "bbbb")
    f.write_text(json.dumps({"file": "src/m.v", "stages": ["directed"], "clean": {},
                             "outcomes": [asdict(o) for o in outs]}), encoding="utf-8")
    done, _, _ = mr.resume(f, "src/m.v", ["directed"], ms, None, "bbbb")
    assert len(done) == 1


def test_survivors_leave_out_the_reviewed_equivalents(tmp_path, capsys):
    """--survivors reruns the open survivors only; --with-equivalents adds the reviewed ones."""
    import json
    from dataclasses import asdict
    target = "src/engine.v"
    eq = mr.load_equivalents()
    ms = mr.sites((REPO / target).read_text(encoding="utf-8"))
    equiv = next(m for m in ms if m.key(target) in eq)
    open_ = next(m for m in ms if m.key(target) not in eq)
    f = tmp_path / "run.json"
    f.write_text(json.dumps({"file": target, "stages": ["directed"], "clean": {},
                             "outcomes": [asdict(mr.Outcome(m, "survived", "directed", 1.0, ""))
                                          for m in (equiv, open_)]}), encoding="utf-8")
    assert mr.main([target, "--survivors", str(f), "--list"]) == 0
    out = capsys.readouterr().out
    assert f"#{open_.index} " in out and f"#{equiv.index} " not in out and "1 of them are reviewed" in out
    assert mr.main([target, "--survivors", str(f), "--with-equivalents", "--list"]) == 0
    out = capsys.readouterr().out
    assert f"#{open_.index} " in out and f"#{equiv.index} " in out


def test_the_reviewed_equivalents_are_still_in_the_code():
    """Each entry names a mutant the runner still makes, with its reason, so none goes stale."""
    eq = mr.load_equivalents()
    files = {k[0] for k in eq}
    keys = {m.key(f) for f in files for m in mr.sites((REPO / f).read_text(encoding="utf-8"))}
    assert set(eq) <= keys, sorted(set(eq) - keys)
    assert all(len(why) > 20 for why in eq.values())


def test_int_mutants():
    assert mr._int_mutants("1'b0") == ["1'b1"]
    assert mr._int_mutants("4'hF") == ["4'h0", "4'hE"]
    assert mr._int_mutants("24'sd3") == ["24'sd2", "24'sd4"]
    assert mr._int_mutants("4'bx01") == []
    assert mr._int_mutants("0") == ["1"]
    assert mr._int_mutants("1_0") == ["11", "9"]


def test_engine_v_has_no_mutant_under_formal():
    text = (REPO / "src" / "engine.v").read_text(encoding="utf-8")
    lines = text.splitlines()
    formal = [k + 1 for k, ln in enumerate(lines) if ln.startswith("`ifdef") and "FORMAL" in ln]
    assert formal, "engine.v's formal block moved: update this test"
    end = next(k + 1 for k in range(formal[0], len(lines)) if lines[k].startswith("`endif"))
    ms = mr.sites(text)
    assert ms and not [m for m in ms if formal[0] <= m.line <= end]
    assert {m.op for m in ms} >= {"cmp", "bool", "bin", "not", "if", "int", "del"}


@pytest.mark.skipif(shutil.which("iverilog") is None, reason="needs Icarus Verilog")
def test_a_sample_of_engine_v_mutants_elaborates(tmp_path):
    src = REPO / "src"
    text = (src / "engine.v").read_text(encoding="utf-8")
    ms = mr.sites(text)
    files = [str(REPO / "test" / "sram" / f) for f in ("RM_IHPSG13_1P_512x32_c2_bm_bist.v",
                                                       "RM_IHPSG13_1P_core_behavioral_bm_bist.v")]
    files += [str(src / f) for f in ("project.v", "host_spi.v", "prog_mem.v", "capture.v", "fuzz.v")]
    for m in ms[::len(ms) // 12]:
        f = tmp_path / "engine.v"
        f.write_text(text[:m.start] + m.new + text[m.end:], encoding="utf-8", newline="\n")
        p = subprocess.run(["iverilog", "-g2012", "-DFUNCTIONAL", "-t", "null", "-I", str(src), "-s", "tb",
                            *files, str(f), str(REPO / "test" / "tb.v")], capture_output=True, text=True)
        assert p.returncode == 0, (m, p.stdout + p.stderr)
