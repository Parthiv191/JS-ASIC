"""The random programs and the rule cross-check (emu/gen, verification.md layer 4).

A checker that can't fail is worse than none, so besides a clean campaign these check that the
generator isn't vacuous (most recipes compile, none breaks a structural rule) and that planted
model bugs fail it and shrink to a small case."""
from pathlib import Path

import pytest

import emu.model.engine as engine
from emu.compiler import compile_desc
from emu.gen.check import Case, Env, campaign, compile_recipe, run_case, shrink
from emu.gen.randdesc import random_recipe

CORPUS = Path(__file__).resolve().parent / "gen_corpus"


def test_recipes_are_deterministic_per_seed():
    assert random_recipe(12345) == random_recipe(12345)
    assert random_recipe(12345) != random_recipe(12346)


def test_a_case_round_trips_through_json():
    import random
    r = random_recipe(77)
    case = Case(r, Env.draw(random.Random(1), r.ppm))
    assert Case.from_json(case.to_json()) == case


def test_no_generated_program_breaks_a_structural_rule():
    """The generator keeps R1, R2-branch, R3 and S by construction; only the timing rules and
    R2-edge are left to the compiler."""
    bad = [(s, res.rules) for s in range(300) if (res := compile_recipe(random_recipe(s))[1]) is not None
           and res.verdict == "structural"]
    assert bad == []


def test_most_programs_are_accepted():
    accepted = sum(compile_recipe(random_recipe(s))[1] is None for s in range(300))
    assert accepted >= 90  # about 54% (72% before the drawn bit windows): enough to exercise the oracles


def test_accepted_programs_pass_the_oracles():
    rep = campaign(seed=3, iters=150)
    assert rep.accepted >= 40 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []


@pytest.fixture
def flipped_followers(monkeypatch):
    """A planted model bug: a follower stores its XFER value with bit 0 flipped."""
    orig = engine.Engine._record

    def bad(self, ins, mode, value=None):
        if mode == "follow" and ins.op.name == "XFER" and value is not None:
            value ^= 1
        return orig(self, ins, mode, value)
    monkeypatch.setattr(engine.Engine, "_record", bad)


def test_a_planted_bug_fails_the_campaign_and_shrinks(flipped_followers):
    rep = campaign(seed=5, iters=20)
    assert rep.failures, "the planted bug went unseen"
    case, res = rep.failures[0]
    assert "agreement" in res.rules
    small = shrink(case)
    assert len(small.recipe.frames) == 1 and small.recipe.frames[0].prep == ()
    assert run_case(small).rules == res.rules


CORPUS_EXPECT = {   # each case's verdict and rules after its fix
    "bus_oracle_start_in_the_issue_cycles": ("ok", set()),
    "halt_while_confirming_a_start": ("ok", set()),
    "halt_while_confirming_a_start_2": ("ok", set()),
    "r1_bus_scl_low_in_the_confirm_window": ("rejected", {"R1-bus"}),
    "r2_edge_clocked_then_start_bit": ("rejected", {"R2-edge"}),
    "r2_edge_od_xfer_held_low": ("rejected", {"R2-edge"}),
    "r2_edge_raw_pulse_before_a_cond": ("rejected", {"R2-edge"}),
    # a data owner that finished its stop bit early launches a cpha 0 bit 0 at the step start, not
    # its own: 360 cycles after the UART's start edge, P1 2 % slow put it after the first edge (12-15)
    "t3_latency_bit0_of_an_early_data_owner": ("rejected", {"T3-latency"}),
}


@pytest.mark.parametrize("path", sorted(CORPUS.glob("*.json")), ids=lambda p: p.stem)
def test_the_corpus_stays_fixed(path):
    """Every case a campaign found, after its fix, keeps its verdict and rules (`CORPUS_EXPECT`):
    a case the compiler rejected that now runs, or one that ran and is now rejected for another
    rule, fails (it used to pass on either verdict; review #133)."""
    res = run_case(Case.from_json(path.read_text(encoding="utf-8")))
    assert path.stem in CORPUS_EXPECT, f"{path.stem}: add its verdict and rules to CORPUS_EXPECT"
    assert (res.verdict, set(res.rules)) == CORPUS_EXPECT[path.stem], res.detail


def _alu_writes_0(monkeypatch):
    def bad(self, ins):
        self.regs[ins.rd] = 0
        self.pc += 1
        yield
    monkeypatch.setattr(engine.Engine, "_op_alu", bad)


def _pop_drops_a_word(monkeypatch):
    orig = engine.Engine._op_pop

    def bad(self, ins):
        if len(self.tx) > 1:
            self.tx.popleft()
        yield from orig(self, ins)
    monkeypatch.setattr(engine.Engine, "_op_pop", bad)


@pytest.mark.parametrize("plant", [_alu_writes_0, _pop_drops_a_word], ids=["alu writes 0", "pop drops a word"])
def test_the_value_oracle_catches_bugs_every_role_shares(monkeypatch, plant):
    """Every role runs the same wrong semantics, so agreement passes; the recipe's own values don't."""
    plant(monkeypatch)
    rep = campaign(seed=3, iters=60)
    assert any("value" in r.rules for _, r in rep.failures), "the shared bug went unseen"


def test_a_late_host_stalls_pops_and_every_oracle_holds():
    """The host writes one word at a time, late: POPs stall, and T5-stall must keep the others waiting."""
    import random
    from dataclasses import replace
    from emu.gen.check import underrun_free
    rng = random.Random(3)
    checked = 0
    for s in range(200):
        r = random_recipe(s)
        if compile_recipe(r)[1] is not None or not underrun_free(r):
            continue
        if not any(p[0] == "pop" for f in r.frames for p in f.prep):
            continue
        env = Env.draw(rng, r.ppm)
        assert run_case(Case(r, replace(env, late=(rng.randint(0, 1500), rng.randint(50, 300))))).verdict == "ok"
        checked += 1
    assert checked >= 20


def test_a_pop_that_doesnt_wait_fails_only_with_a_late_host(monkeypatch):
    """A planted bug: POP on an empty TX FIFO reads 0 instead of stalling. The early host never lets
    TX run dry, so only the late host shows it."""
    import emu.gen.check as check
    orig = engine.Engine._op_pop

    def bad(self, ins):
        if not self.tx:
            self.tx.append(0)
        yield from orig(self, ins)
    monkeypatch.setattr(engine.Engine, "_op_pop", bad)
    assert any("value" in r.rules for _, r in campaign(seed=5, iters=120, envs=3).failures)
    monkeypatch.setattr(check, "underrun_free", lambda r: False)  # no late host
    assert campaign(seed=5, iters=120, envs=3).failures == []


# ---- CHK, RESYNC and the bit window on UART-style frames (emu/gen/randdesc.py, uart_checks)
def test_uart_frames_draw_chk_resync_and_windows(monkeypatch):
    """About a third of UART-style frames have CHK, a third RESYNC, and half the recipes a bit
    window drawn from 0 to `slack` each side; no other frame has the flags. They come from a
    stream of their own: without it every recipe is the same, but for them."""
    import emu.gen.randdesc as rd
    from dataclasses import replace
    drawn = [random_recipe(s) for s in range(200)]
    uart = [f for r in drawn for f in r.frames if f.kind == "uart"]
    assert 0.25 < sum(f.check for f in uart) / len(uart) < 0.45
    assert 0.25 < sum(f.resync for f in uart) / len(uart) < 0.45
    assert not any(f.check or f.resync for r in drawn for f in r.frames if f.kind != "uart")
    wins = [r.win for r in drawn if r.win is not None]
    assert 70 < len(wins) < 130 and {0} <= {w[0] for w in wins} and any(w[0] != w[1] for w in wins)
    monkeypatch.setattr(rd, "uart_checks", lambda r: r)
    plain = [random_recipe(s) for s in range(200)]
    assert [replace(r, win=None, frames=tuple(replace(f, check=False, resync=False) for f in r.frames))
            for r in drawn] == plain


def test_a_compiler_without_chk_windows_fails_the_campaign(monkeypatch):
    """A planted compiler bug: T2-window's check of CHK's accumulated edge windows left out. The
    drawn windows straddle it, so the compiler accepts frames whose windows don't hold the drift,
    and near a tolerance corner their data edges fall outside: EDGE, and the violation oracle fails
    (about 2 runs in 200 recipes; two campaigns here). One shrinks to a single CHK frame. (A clean
    campaign of the same recipes is in the next test.)"""
    import emu.analysis as analysis
    orig = analysis._Diags.add

    def add(self, rule, pc, msg):
        if not (rule == "T2-window" and msg.startswith("edge window")):
            orig(self, rule, pc, msg)
    monkeypatch.setattr(analysis._Diags, "add", add)
    failures = [f for seed in (1, 7) for f in campaign(seed=seed, iters=200, envs=3).failures]
    assert len(failures) >= 4 and all("EDGE" in r.detail for _, r in failures)
    small = shrink(failures[0][0])
    assert [f.check for f in small.recipe.frames] == [True]


def test_chk_and_resync_programs_pass_the_oracles():
    """The same recipes with T2-window whole: every accepted one runs clean near a tolerance corner
    and carries its values, CHK and RESYNC frames among them."""
    for seed in (1, 7):
        rep = campaign(seed=seed, iters=200, envs=3)
        assert rep.structural == [] and [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
        assert rep.rejected.get("T2-window", 0) > 20


def test_drawn_windows_reach_t2_windows_boundary():
    """Accepted CHK recipes whose drawn window sits right at T2-window's boundary (a cycle less on
    one side is rejected), so the clean campaigns run programs the rule only just allows: 16 in
    seeds 0-399, about 4%."""
    from dataclasses import replace
    at_edge = 0
    for s in range(400):
        r = random_recipe(s)
        if r.win is None or not any(f.check for f in r.frames) or compile_recipe(r)[1] is not None:
            continue
        lo, hi = r.win
        tighter = [replace(r, win=w) for w in ((lo - 1, hi), (lo, hi - 1)) if min(w) >= 0]
        at_edge += any(compile_recipe(t)[1] is not None for t in tighter)
    assert at_edge >= 10


# ---- the fuzzer family: the lines family with FZ ops and src = FZ (emu/gen/randdesc.py)
def test_fz_programs_pass_the_oracles():
    """With no fuzz unit (isa §4.6) fz.next and fz.end write 0 and src = FZ reads 0, so the value
    oracle stays exact; either party fuzzes, on engine 0; the FZ ops' cycles are in the compiler's
    timing rules. Co-sim runs the family with the unit on."""
    from emu.gen.randdesc import random_fz_recipe
    rep = campaign(seed=3, iters=150, family="fz")
    assert rep.accepted >= 50 and rep.structural == []   # about 37%: drawn bit windows reject some CHK frames
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
    drawn = [random_fz_recipe(s) for s in range(60)]
    assert {r.fz for r in drawn} == {"a", "b"}
    ops = {p[0] for r in drawn for f in r.frames for p in f.prep + f.fzprep}
    assert {"fz_next", "fz_tok", "fz_end"} <= ops and any(f.src == "fz" for r in drawn for f in r.frames)


def test_a_planted_fz_cost_bug_fails_the_fz_campaign(monkeypatch):
    """fz.tok taking 14 cycles on the model, not 2 (isa §4.6): before a frame the fuzzing party
    only follows, it starts watching too late."""
    from emu.isa import FzOp
    monkeypatch.setitem(engine.FZ_COST, FzOp.TOK, engine.FZ_COST[FzOp.TOK] + 12)
    rep = campaign(seed=7, iters=200, family="fz")
    assert rep.failures, "the planted bug went unseen"


# ---- the SPI family: a SELECT bus on CS and a duplex lane (emu/gen/randdesc.py)
def test_spi_programs_pass_the_oracles():
    """Transactions as an SPI controller drives them, each party sending its own `src` on its data
    line (isa §4.3: dst = (v2 << n) | v1, and every role pushes it), MISO gated or not, every clock
    mode; the value oracle predicts both halves from the recipe."""
    from emu.gen.randdesc import random_spi_recipe
    rep = campaign(seed=3, iters=150, family="spi")
    assert rep.accepted >= 60 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
    drawn = [random_spi_recipe(s) for s in range(80)]
    assert {(r.lane.cpol, r.lane.cpha) for r in drawn} == {(0, 0), (0, 1), (1, 0), (1, 1)}
    assert {r.lines[3].gated for r in drawn} == {False, True} and {r.loops for r in drawn} == {1, 2}
    xfers = [f for r in drawn for f in r.frames if f.kind == "clocked"]
    assert {"fifo", "ones", "zero"} <= {f.src for f in xfers} and any(f.src.startswith("r") for f in xfers)
    assert {"fifo", "discard"} <= {f.dst for f in xfers} and any(f.prep2 for r in drawn for f in r.frames)
    assert {r.lane.data for r in drawn} == {2, 3} and {r.lane.ldelay for r in drawn} > {0}


def test_a_planted_select_detector_bug_fails_the_bus_oracle(monkeypatch):
    """The model's SELECT detector reporting no STOP (planted: the engines still act on it) is
    seen by the `bus` oracle alone, as it now runs on SELECT too."""
    from emu.isa import BusKind
    real = engine.Engine._confirm_candidate

    def no_stop_report(self):
        out = real(self)
        if self._bus_kind == BusKind.SELECT and self.bus_events and self.bus_events[-1][1] == "STOP":
            self.bus_events.pop()
        return out
    monkeypatch.setattr(engine.Engine, "_confirm_candidate", no_stop_report)
    rep = campaign(seed=3, iters=40, family="spi")
    assert rep.failures and all(r.rules == ("bus",) for _, r in rep.failures), rep.failures[:2]


# ---- the bus family: I2C programs with plain drives and HALTs (emu/gen/randdesc.py)
def test_bus_recipes_are_deterministic_and_round_trip():
    import random
    from emu.gen.randdesc import random_bus_recipe
    assert random_bus_recipe(12345) == random_bus_recipe(12345) != random_bus_recipe(12346)
    r = random_bus_recipe(77)
    case = Case(r, Env.draw(random.Random(1), r.ppm))
    assert Case.from_json(case.to_json()) == case


def test_no_generated_bus_program_breaks_a_structural_rule():
    """R1-bus's structural part (a bus COND by SCL's owner, SDA changed only by its lane), R1-owner,
    R3-raw-drive (RAW in a role block without MON) and S hold by construction."""
    from emu.gen.randdesc import random_bus_recipe
    bad = [(s, res.rules) for s in range(300) if (res := compile_recipe(random_bus_recipe(s))[1]) is not None
           and res.verdict == "structural"]
    assert bad == []


def test_bus_programs_draw_every_drive_and_a_fair_share_compiles():
    """Every kind of plain drive on every bus line, by both parties, HALTs and lead blocks of both
    parties are drawn; about one in seven without lead blocks compiles, enough to exercise the
    oracles, and some with (most of those break an R3-lead or T rule, as drawn)."""
    from emu.gen.randdesc import random_bus_recipe
    recipes = [random_bus_recipe(s) for s in range(500)]
    drawn = {(f.kind, f.line, f.owner) for r in recipes for f in r.frames}
    for kind in ("cond", "hold", "raw"):
        assert {(kind, 0, "a"), (kind, 0, "b"), (kind, 1, "a")} <= drawn   # SDA by both, SCL by a
    assert {("halt", 0, "a"), ("halt", 0, "b"), ("hold", 0, "shared"), ("lead", 0, "a"), ("lead", 0, "b")} <= drawn
    accepted = [r for r in recipes if compile_recipe(r)[1] is None]
    assert len([r for r in accepted if r.abort is None]) >= 40
    assert len([r for r in accepted if r.abort is not None]) >= 3
    assert any(f.kind == "halt" for r in accepted for f in r.frames)
    assert any(f.kind in ("hold", "raw") and f.line == 0 for r in accepted for f in r.frames)


def test_accepted_bus_programs_pass_the_oracles():
    rep = campaign(seed=3, iters=500, family="i2c")
    assert rep.accepted >= 40 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []


def test_without_the_level_walk_bus_programs_fail_and_some_only_the_bus_oracle(monkeypatch):
    """A planted compiler bug: no R2-edge or R1-bus walk. Accepted programs then hang, misread and
    make STARTs and STOPs no COND made; some of those stray edges fail no oracle but `bus` (the
    followers' detectors may not even confirm one), and a shrunk one stays small."""
    import emu.gen.check as check
    real = check.compile_desc
    monkeypatch.setattr(check, "compile_desc",
                        lambda d, **kw: real(d, **{**kw, "check_levels": False}) if kw.get("check_levels", True)
                        else real(d, **kw))
    rep = campaign(seed=1, iters=150, family="i2c")
    rules = [res.rules for _, res in rep.failures]
    assert len(rules) >= 10 and ("bus",) in rules
    case = next(c for c, res in rep.failures if res.rules == ("bus",))
    small = shrink(case)
    assert run_case(small).rules == ("bus",) and len(small.recipe.frames) <= len(case.recipe.frames)


def test_a_planted_follower_bug_fails_the_bus_campaign(flipped_followers):
    rep = campaign(seed=5, iters=60, family="i2c")
    assert any("agreement" in r.rules for _, r in rep.failures)


# ---- the review of the bus family
def nacked():
    """The target NACKs; the controller's lead block STOPs and branches to abort_pc, and the
    target and MON, in the block's successor with ABORT, take the STOP as a bus exit."""
    from emu.desc import Description
    from emu.isa import INF
    d = Description("nx", parties=("ctl", "tgt"))
    sda = d.line("sda", "od", owner="shared", idle=1)
    scl = d.line("scl", "od", owner="ctl", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, ldelay=2)
    half = d.profile("HALF", nom=20, min=0, max=INF)
    w = d.profile("W", nom=40, min=0, max=INF)
    d.abort_to("done")
    d.nop()
    d.cond("start", owner="ctl", prof=w)
    d.xfer(8, lane, owner="ctl", prof=half, src="zero", abort=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="ones", dst="r4", abort=True)   # a NACK
    with d.lead("ctl"):
        d.br("ok", cond="z", reg="r4")
        d.xfer(1, lane, owner="ctl", prof=half, src="zero", abort=True)
        d.cond("stop", owner="ctl", prof=w)
        d.br("done")
    d.label("ok")
    d.xfer(8, lane, owner="tgt", prof=half, src="ones", abort=True)
    d.xfer(1, lane, owner="ctl", prof=half, src="zero", abort=True)
    d.cond("stop", owner="ctl", prof=w)
    d.label("done")
    d.halt()
    return d


def bus_run(d):
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    img = compile_desc(d)
    return img, System([EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)]).run(100_000)


def test_the_bus_oracle_lets_a_bus_exit_take_its_flag():
    """Their detectors saw a STOP that no COND STOP of theirs took, which is right."""
    from emu.gen.check import bus_mismatches
    img, t = bus_run(nacked())
    assert [any(e.kind == "BUS" for e in et.events) for et in t.engines] == [False, True, True]
    assert bus_mismatches(img, t) == []


def test_a_detector_that_reports_twice_fails_the_bus_oracle(monkeypatch):
    """A planted model bug: each confirmed START or STOP is logged twice. The flags work as before,
    so every role completes and agrees; only the detector comparison sees it, also in an engine
    that took a bus exit (found by the re-review: such an engine wasn't compared at all)."""
    from emu.gen.check import bus_mismatches
    orig = engine.Engine._confirm_candidate

    def bad(self):
        ok = orig(self)
        self.bus_events.append(self.bus_events[-1])
        return ok
    monkeypatch.setattr(engine.Engine, "_confirm_candidate", bad)
    img, t = bus_run(nacked())
    assert {m.split(":")[0] for m in bus_mismatches(img, t)} == {"P1", "MON"}
    rep = campaign(seed=3, iters=150, family="i2c")
    assert rep.failures and all(r.rules == ("bus",) for _, r in rep.failures)


def test_a_halt_that_does_nothing_fails_the_bus_campaign(monkeypatch):
    """A planted model bug: HALT anywhere but the last word is a NOP. Every role still agrees and
    halts at the end, so only the recipe's own halts see it (found by the review)."""
    orig = engine.Engine._op_halt

    def bad(self, ins):
        if self.pc != len(self.instrs) - 1:
            self.pc += 1
            yield
        else:
            yield from orig(self, ins)
    monkeypatch.setattr(engine.Engine, "_op_halt", bad)
    rep = campaign(seed=3, iters=300, family="i2c")
    assert any("completion" in r.rules and "halt in its block" in r.detail for _, r in rep.failures)



def test_the_bus_oracle_gives_an_event_in_the_issue_cycles_to_the_next_step():
    """A STOP and then a START 2 cycles later on SELECT (the spi_lead family's first finding): a
    follower's COND STOP completes on the STOP, and the START is confirmed in the issue cycles
    before its COND START starts, which takes it. With lead blocks the oracle gave it to the COND
    STOP, as a START that step ignores, and failed a correct run."""
    from emu.gen.check import ROLES, MAX_TICKS, bus_mismatches
    from emu.model.system import EngineSpec, System
    case = Case.from_json((CORPUS / "bus_oracle_start_in_the_issue_cycles.json").read_text(encoding="utf-8"))
    img, _ = compile_recipe(case.recipe)
    t = System([EngineSpec(img, r, clock=case.env.clocks[i], phase=case.env.phases[i])
                for i, r in enumerate(ROLES)]).run(MAX_TICKS)
    p1 = t.engines[1]
    stop_done = [r.cycle for r in p1.records if r.op == "COND" and img.instrs()[r.pc].operand == 3]
    gap = [(c, k) for c, k in p1.bus_events if k == "START"
           and any(d < c and not any(d < s <= c for _, s in p1.starts) for d in stop_done)]
    assert gap, "the case no longer confirms a START between a COND STOP and the next step"
    assert case.recipe.abort is not None and bus_mismatches(img, t, ignores=True) == []


def test_spi_lead_programs_pass_the_oracles():
    """The spi family with lead blocks: the controller's block before an XFER, whose exit (now and
    then with fewer bits of its own on the lane) STOPs and branches to abort_pc, and b's block,
    which follows the STOP away from a transaction a finishes alone; abort_pc the transaction's
    START again or the next one's."""
    from emu.gen.randdesc import random_spi_lead_recipe
    rep = campaign(seed=2, iters=150, family="spi_lead")
    assert rep.accepted >= 50 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
    drawn = [random_spi_lead_recipe(s) for s in range(80)]
    leads = [f for r in drawn for f in r.frames if f.kind == "lead"]
    assert {f.owner for f in leads} == {"a", "b"} and any(g.kind == "clocked" for f in leads for g in f.body)
    first = [min(k for k, f in enumerate(r.frames) if f.kind == "lead") for r in drawn]
    assert any(r.abort < k for r, k in zip(drawn, first)) and any(r.abort > k for r, k in zip(drawn, first))
    regs = {p[2] if p[0] == "alu" else p[1] for r in drawn for f in r.frames for p in f.prep + f.prep2
            if p[0] in ("li", "pop", "alu")}
    assert all(r.loops == 1 for r in drawn) and "r7" not in regs | {f.src for r in drawn for f in r.frames}


def spi_lead_runs(n: int):
    """(recipe, image, trace) for the first `n` accepted spi_lead recipes from seed 0, each party
    with the host's words."""
    from emu.gen.check import ROLES, MAX_TICKS
    from emu.gen.randdesc import HOST_WORDS, random_spi_lead_recipe
    from emu.model.system import EngineSpec, System
    out, seed = [], 0
    while len(out) < n:
        r = random_spi_lead_recipe(seed)
        img, rejected = compile_recipe(r)
        seed += 1
        if rejected is None:
            s = System([EngineSpec(img, role) for role in ROLES])
            for i in (0, 1):
                s.host_push(i, [(37 * k + i) & 0xFFFF for k in range(HOST_WORDS)])
            out.append((r, img, s.run(MAX_TICKS)))
    return out


def test_a_controller_block_makes_b_and_mon_take_a_bus_exit():
    """Each run with a block of a's takes a bus exit in P1 and MON (from the XFER after the block,
    on a's STOP), some with MISO gated; P0, CS's owner, runs no detector and takes none; and b's
    blocks alone take none: b leaves by its own block, following the STOP itself (`ran_own_exit`,
    which co-sim picks P1's runs by on even k)."""
    from emu.gen.check import ran_own_exit
    exits = {}
    for r, img, t in spi_lead_runs(40):
        took = tuple(any(e.kind == "BUS" for e in et.events) for et in t.engines)
        led = {f.owner for f in r.frames if f.kind == "lead"}
        exits.setdefault((frozenset(led), r.lines[3].gated), set()).add(took)
        assert not took[0] and (took[2] if "a" in led else not any(took)), (r.seed, took)
        if led in ({"a"}, {"b"}):
            assert [ran_own_exit(img, et) for et in t.engines] == [led == {"a"}, led == {"b"}, False]
    assert (False, True, True) in exits.get((frozenset("a"), True), set())


def test_select_bus_exits_only_on_a_start_fail_the_spi_lead_campaign(monkeypatch):
    """A planted model bug: on SELECT a step with ABORT exits only on a START flag, so b and MON stay
    in the XFER after a's block when its STOP comes. The oracles see it."""
    from emu.isa import BusKind
    orig = engine.Engine._exit_due

    def bad(self, ins):
        if self._bus_kind == BusKind.SELECT and not self.evt & engine.START_BIT:
            return False
        return orig(self, ins)
    monkeypatch.setattr(engine.Engine, "_exit_due", bad)
    rep = campaign(seed=2, iters=60, family="spi_lead")
    assert len(rep.failures) >= 5

def lead_cases(seed: int, iters: int):
    """(recipe, verdict) for the bus family's recipes with lead blocks: each accepted one run once."""
    import random

    from emu.gen.randdesc import random_bus_recipe
    rng = random.Random(seed)
    out = []
    for _ in range(iters):
        r = random_bus_recipe(rng.randrange(1 << 30))
        if r.abort is None or compile_recipe(r)[1] is not None:
            continue
        out.append((r, run_case(Case(r, Env.draw(rng, r.ppm)))))
    return out


def test_accepted_lead_programs_pass_the_oracles():
    """Lead blocks (the library's pairing and blocks of either party at random), with their exits,
    bus exits and abort_pc. Their first campaigns found five holes, now rules: a followed exit
    COND's min and a bus exit's abort_pc START's min (EARLY), the leader away while the owner runs
    on (a stray START), a skipped block's drives, and the others' bus exit into abort_pc (a hang)."""
    cases = lead_cases(seed=5, iters=3000)
    assert len(cases) >= 20
    assert [(r.seed, res.detail) for r, res in cases if res.verdict == "fail"] == []


def test_with_r3_lead_planted_off_lead_programs_fail(monkeypatch):
    """A planted compiler bug: no R3-lead. Accepted lead programs then hang, misframe and misread,
    which the oracles see."""
    import emu.compiler as compiler
    monkeypatch.setattr(compiler, "_check_lead", lambda *a, **k: None)
    cases = lead_cases(seed=1, iters=1500)
    failed = [res.rules for _, res in cases if res.verdict == "fail"]
    assert len(failed) >= 3 and any("completion" in f for f in failed)


@pytest.mark.parametrize("plant", ["double", "droplast"])
def test_planted_detector_bugs_fail_lead_programs(monkeypatch, plant):
    """A detector that logs a bus exit's event twice (`bus` sees it: only the events a followed
    START or STOP ignores may go untaken), and P1's detector dropping its STOPs after the second
    (`completion`: only a lead block's leader may end waiting, and only with no such COND on the
    wire since). Both passed every lead run before the review tightened those oracles."""
    if plant == "double":
        orig = engine.Engine._bus_exit

        def bad(self):
            if self.bus_events:
                self.bus_events.append(self.bus_events[-1])
            return orig(self)
        monkeypatch.setattr(engine.Engine, "_bus_exit", bad)
    else:
        from emu.isa import Role
        orig = engine.Engine._confirm_candidate

        def bad(self):
            _, bit, _ = self._cand
            if bit != engine.START_BIT and self.role == Role.P1:
                self._nstop = getattr(self, "_nstop", 0) + 1
                if self._nstop >= 2:
                    self._cand = None
                    return False
            return orig(self)
        monkeypatch.setattr(engine.Engine, "_confirm_candidate", bad)
    failed = [res.rules for _, res in lead_cases(seed=1, iters=3000) if res.verdict == "fail"]
    assert len(failed) >= 3


@pytest.mark.parametrize("family", ["lines", "i2c", "spi", "spi_lead", "codec"])
def test_the_line_order_changes_neither_the_verdict_nor_the_run(family):
    """Co-sim declares each random program's lines in a drawn order (test/cosim random_case), so
    the RTL sees other line indices; the compiler and the model must not care: a program compiles
    in any order iff it does as listed, and every engine runs the same steps, values and cycles."""
    import random
    from dataclasses import replace

    from emu.gen.check import FAMILIES
    from emu.isa import Role
    from emu.model.system import EngineSpec, System

    def run(img):
        s = System([EngineSpec(img, q) for q in (Role.P0, Role.P1, Role.MON)])
        for i in (0, 1):
            s.host_push(i, [(31 * j + 7) & 0xFFFF for j in range(24)])
        t = s.run(400_000)
        return [([(r.pc, r.op, r.cycle, r.value) for r in et.records], et.halted) for et in t.engines]
    rng, accepted, moved = random.Random(5), 0, 0
    for seed in range(3000, 3500 if family == "i2c" else 3120):
        r = FAMILIES[family](seed)
        order = tuple(rng.sample(range(len(r.lines)), len(r.lines)))
        img, rej = compile_recipe(r)
        img2, rej2 = compile_recipe(replace(r, order=order))
        assert (rej is None) == (rej2 is None), (seed, order, rej, rej2)
        if rej is None:
            accepted += 1
            moved += [ln.name for ln in img.lines] != [ln.name for ln in img2.lines]
            assert run(img) == run(img2), (seed, order)
    assert accepted >= 10 and moved >= accepted // 2



# ---- the codec family: CODEC lanes on the lines family's data lines (emu/gen/randdesc.py)
def test_codec_programs_pass_the_oracles():
    """NRZI, stuffing and d2_comp lanes (isa §4.10) on UART-style frames: the value oracle predicts
    the data bits, and agreement checks that every follower decodes what the owner encoded, stuffs
    included, across XFERs, plain-lane XFERs on the same line and COND resets."""
    from emu.gen.randdesc import random_codec_recipe
    rep = campaign(seed=3, iters=150, family="codec")
    assert rep.accepted >= 40 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
    drawn = [random_codec_recipe(s) for s in range(80)]
    lanes = [c for r in drawn for c in r.codec]
    assert all(r.codec for r in drawn) and {c.nrzi for c in lanes} == {False, True}
    assert {0, 2, 5, 7} <= {c.stuff_n for c in lanes} and any(c.d2 is not None for c in lanes)
    frames = [(r, f) for r in drawn for f in r.frames if f.kind == "uart"]
    assert any(f.more for _, f in frames) and any(f.bare for _, f in frames)
    assert any(f.codec is None and f.line in {c.data for c in r.codec} for r, f in frames)   # a plain lane on it


def test_followers_that_keep_the_codec_state_at_a_cond_fail_the_codec_campaign(monkeypatch):
    """A planted bug: only P0 resets its CODEC lanes at a COND (isa §4.10). A frame of XFERs alone
    after a frame that left the line mid-run, with a COND on another line between, starts from
    that reset, so the others encode or decode from a stale level and run."""
    orig = engine.Engine._codec_reset

    def bad(self):
        if self.role == engine.Role.P0 or not hasattr(self, "start_e"):   # (RUN's reset stays)
            orig(self)
    monkeypatch.setattr(engine.Engine, "_codec_reset", bad)
    rep = campaign(seed=3, iters=300, family="codec")
    assert rep.failures, "the planted bug went unseen"
    assert "agreement" in {r for _, res in rep.failures for r in res.rules}


def test_a_monitor_that_stuffs_one_slot_early_fails_the_codec_campaign(monkeypatch):
    """A planted bug: MON decodes with each lane's stuff_n one less (from 3 up), so it drops a data
    slot as a stuff."""
    from dataclasses import replace
    orig = engine.Engine.__init__

    def init(self, image, role, *a, **kw):
        if role == engine.Role.MON:
            image = replace(image, lanes=[replace(la, stuff_n=la.stuff_n - 1) if la.stuff_n >= 3 else la
                                          for la in image.lanes])
        orig(self, image, role, *a, **kw)
    monkeypatch.setattr(engine.Engine, "__init__", init)
    rep = campaign(seed=3, iters=100, family="codec")
    assert rep.failures, "the planted bug went unseen"


# ---- the crc family: the CRC unit's ops in the lines family's prep blocks (emu/gen/randdesc.py)
def test_the_crc_oracle_gives_the_catalogue_check_values():
    """The value oracle's own CRC (`crc_fed`, not the model's code) against isa §4.4's check values
    for "123456789" and two more catalogue entries."""
    from emu.gen.randdesc import CRC_CATALOGUE, crc_fed, crc_reset_state
    got = []
    for cfg in CRC_CATALOGUE:
        s = crc_reset_state(cfg)
        for c in b"123456789":
            s = crc_fed(cfg, s, c, 8)
        got.append(s ^ cfg[3])
    assert got == [0x29B1, 0x4B37, 0x19, 0xF4, 0xBB3D]


def test_the_crc_oracle_is_polynomial_division():
    """The oracle against the textbook CRC, not a shift register: the register after feeding bits
    m_1 .. m_L from init is the remainder of init x^L + M(x) x^w over P(x) = x^w + poly, reflected
    with lsb_first. FEEDs of any n, in either bit order (isa §4.4: MSB first, or with lsb_first the
    low bit first), must be the bits fed one by one; the check values only use n = 8."""
    import random
    from emu.gen.randdesc import _reflect, crc_fed, crc_reset_state

    def division(cfg, bits):
        w, poly, init, _, lsb = cfg
        a = init << len(bits) ^ (int("".join(map(str, bits)), 2) if bits else 0) << w
        p = 1 << w | poly
        while a.bit_length() > w:
            a ^= p << (a.bit_length() - 1 - w)
        return _reflect(a, w) if lsb else a

    rng = random.Random(7)
    for _ in range(400):
        w = rng.randint(1, 16)
        cfg = (w, rng.randrange(1 << w), rng.randrange(1 << w), 0, rng.random() < 0.5)
        s, bits = crc_reset_state(cfg), []
        for _ in range(rng.randint(0, 6)):
            v, n = rng.randrange(1 << 16), rng.randint(1, 16)
            s = crc_fed(cfg, s, v, n)
            order = range(n) if cfg[4] else reversed(range(n))
            bits += [v >> i & 1 for i in order]
        assert s == division(cfg, bits), (cfg, bits)


def test_crc_programs_pass_the_oracles():
    """RESET, FEED and GET (isa §4.4) in the owners' prep, catalogue and random configurations in
    both bit orders: the value oracle follows each party's CRC state, so a GET's value sent on the
    wire is predicted from the recipe."""
    from emu.gen.randdesc import random_crc_recipe
    rep = campaign(seed=3, iters=150, family="crc")
    assert rep.accepted >= 50 and rep.structural == []
    assert [(c.recipe.seed, r.detail) for c, r in rep.failures] == []
    drawn = [random_crc_recipe(s) for s in range(60)]
    ops = {p[0] for r in drawn for f in r.frames for p in f.prep}
    assert {"crc_reset", "crc_feed", "crc_get"} <= ops
    assert {r.crc[4] for r in drawn} == {False, True} and len({r.crc[0] for r in drawn}) >= 10
    assert all(any(f.src in {p[1] for p in f.prep if p[0] == "crc_get"} for f in r.frames) for r in drawn)


@pytest.mark.parametrize("bug", ["no reflect", "feed 15 of 16", "get loses bits 11-15"])
def test_a_planted_crc_bug_fails_the_crc_campaign(monkeypatch, bug):
    """The model's FEED without the reflected register (lsb_first read as MSB first), or one bit
    short when n = 16; or its GET without the top 5 bits, which only the frames that send a GET
    shifted right can show (a frame sends 10 bits at most)."""
    from dataclasses import replace
    from emu.isa import CrcOp
    if bug == "no reflect":
        monkeypatch.setattr(engine, "_reflect", lambda v, w: v)
    elif bug == "feed 15 of 16":
        orig = engine.Engine._op_crc

        def bad(self, ins):
            if CrcOp(ins.sub) == CrcOp.FEED and ins.operand & 15 == 15:
                ins = replace(ins, operand=14)
            return orig(self, ins)
        monkeypatch.setattr(engine.Engine, "_op_crc", bad)
    else:
        orig = engine.Engine._op_crc

        def bad(self, ins):
            for _ in orig(self, ins):
                if CrcOp(ins.sub) == CrcOp.GET:
                    self.regs[ins.rd] &= 0x07FF
                yield
        monkeypatch.setattr(engine.Engine, "_op_crc", bad)
    rep = campaign(seed=3, iters=150, family="crc")
    assert rep.failures, "the planted bug went unseen"
    assert {r for _, res in rep.failures for r in res.rules} == {"value"}
