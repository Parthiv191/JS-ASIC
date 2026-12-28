"""Tests for the compiler's checks (emu/analysis.py) that mutation testing found loose
(verification.md §1): each pins a rule's boundary, or the numbers its message gives. The rule rows
are isa §5-6."""
import pytest

from emu.analysis import BIG, drift
from emu.compiler import CompileError, compile_desc
from emu.desc import Description
from emu.isa import INF

from descs import diags as all_diags


def diags(desc: Description) -> list[tuple[str, str]]:
    """(rule, message) for each diagnostic, timing checks on, level checks (R2-edge) off."""
    return all_diags(desc, check_levels=False)


def rules(desc: Description) -> set[str]:
    return {r for r, _ in diags(desc)}


def msgs(desc: Description, rule: str) -> list[str]:
    return [m for r, m in diags(desc) if r == rule]


def two_party(ppm: int = 20000):
    d = Description("t", parties=("a", "b"), tolerance_ppm=ppm)
    return d, d.line("l", owner="a", idle=1)


# ---------------------------------------------------------------- T5-startup
@pytest.mark.parametrize("kind,edge,flagged", [("pp", "fall", True), ("od", "fall", False), ("od", "rise", True)])
def test_t5_startup_flags_a_fall_at_pc_0_only_on_an_idle_0_pp_line(kind, edge, flagged):
    """isa §6 T5-startup: a PP idle-0 line falls back to idle at now = 3, which a COND FALL at
    pc 0 would take as the owner's edge. An OD line rests released, so it never drives that fall,
    but its start-up 1 is still a rise."""
    d = Description("s", parties=("a", "b"))
    ln = d.line("l", kind, owner="a", idle=0)
    d.cond(edge, ln, owner="a")
    d.halt()
    assert rules(d) == ({"T5-startup"} if flagged else set())


# ---------------------------------------------------------------- code reached only from abort_pc
def recovery(P: int, main: bool) -> Description:
    """a's HOLD with ABORT; abort_pc runs an unbounded COND, then an XFER with slots of P. The
    recovery code is in the main loop, or after a HALT, where only an abort reaches it."""
    d, ln = two_party()
    d.abort_to("rec")
    if main:
        d.label("rec")
    d.cond("fall", ln, owner="a", prof=d.profile("G", nom=10, min=0, max=INF))
    d.hold(ln, 0, owner="a", prof=d.profile("P", nom=16, min=14, max=18), abort=True)
    if not main:
        d.halt()
        d.label("rec")
        d.cond("fall", ln, owner="a", prof=d.profile("G2", nom=10, min=0, max=INF))
    d.xfer(8, ln, owner="a", prof=d.profile("F", nom=P, min=P - 1, max=P + 1))
    if main:
        d.br("rec")
    else:
        d.halt()
    return d


AT_ANCHOR = ("edge window [0,0] at boundary 0 does not contain 0±1; a CHK XFER that starts right at "
             "an anchor has no window for its first edge")


def test_the_timeline_starts_at_anchor_0_at_reset():
    """At reset the anchor distance and the window are 0: a CHK XFER at pc 0 is at the anchor."""
    d, ln = two_party()
    d.xfer(8, ln, owner="a", prof=d.profile("X", nom=16, min=14, max=18), check=True)
    d.halt()
    (m,) = msgs(d, "T2-window")
    assert m.startswith(f"pc 0: {AT_ANCHOR}")


def test_abort_pc_starts_at_anchor_0_when_a_step_can_abort():
    """With an ABORT step, a CHK XFER first at abort_pc (after a HALT) is checked at the anchor
    (T5-abort rejects it as the first step there too)."""
    d, ln = two_party()
    d.abort_to("rec")
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("H", nom=16, min=14, max=18), abort=True)
    d.halt()
    d.label("rec")
    d.xfer(8, ln, owner="a", prof=d.profile("X", nom=16, min=14, max=18), check=True)
    d.halt()
    (m,) = msgs(d, "T2-window")
    assert m.startswith(f"pc 3: {AT_ANCHOR}") and "T5-abort" in rules(d)


def test_abort_pc_is_no_anchor_when_no_step_can_abort():
    """With no ABORT step nothing jumps to abort_pc (a bus exit needs ABORT too), so a CHK XFER
    there after its start HOLD is checked only from the HOLD."""
    d, ln = two_party()
    d.abort_to("x")
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("H", nom=16, min=14, max=18))
    d.label("x")
    d.xfer(8, ln, owner="a", prof=d.profile("X", nom=16, min=14, max=18), check=True)
    d.halt()
    assert diags(d) == []


# ---------------------------------------------------------------- T1-unanchored: the caps
@pytest.mark.parametrize("n,bad", [(8, False), (9, True)])
def test_t1_unanchored_past_an_anchor_distance_of_2_to_the_22(n, bad):
    """A_CAP = 2^22, the engine's 24-bit clamp (isa §4.1): n XFERs of 16 bits at 32768 = 2^19
    cycles each, with no re-anchor, reach 8·2^19 = 2^22 (accepted) or 9·2^19 (rejected). The
    windows' lower edge (min 1) stays far below: the cap is on the distance."""
    d, ln = two_party(ppm=0)
    x = d.profile("X", nom=32768, min=1, max=32768)
    d.cond("fall", ln, owner="a")
    for _ in range(n):
        d.xfer(16, ln, owner="a", prof=x)
    d.halt()
    assert ("T1-unanchored" in rules(d)) == bad


def stage_profiles(d, stages: int) -> list:
    return [d.profile(f"H{i}", nom=16 << 2 * i, min=(16 << 2 * i) - 1, max=(16 << 2 * i) + 1) for i in range(stages)]


def skippable_holds(d, ln, hs: list, prefix: str = "s") -> None:
    """4^stages distinct (distance, window) states at the next step: stage i is 3 HOLDs of nominal
    16 * 4^i, each skipped or not by a BR, so the distance holds each stage's count, 0 to 3, as a
    base-4 digit (the chip has 8 profiles, so one per bit can't reach 2^12). Each HOLD after a BR
    also overruns (T5-overrun)."""
    for i, h in enumerate(hs):
        for j in range(3):
            d.br(f"{prefix}{i}_{j}", cond="nz", reg="r0")
            d.hold(ln, 0, owner="a", prof=h)
            d.label(f"{prefix}{i}_{j}")


@pytest.mark.parametrize("stages", [5, 6])
def test_t1_unanchored_not_at_4096_anchor_states_at_one_pc(stages):
    """SET_CAP = 4096 (64 until 12-28): 4^stages states at the last HOLD, 4096 at the most, are
    tracked. The 4097th is below."""
    d, ln = two_party(ppm=0)
    hs = stage_profiles(d, stages)
    d.li("r0", 1)
    d.cond("fall", ln, owner="a")
    skippable_holds(d, ln, hs)
    d.hold(ln, 1, owner="a", prof=hs[0])
    d.halt()
    assert not any(r.startswith("S-") for r in rules(d)) and "T1-unanchored" not in rules(d)


def test_abort_pc_reached_from_pc_0_keeps_only_the_states_that_reach_it():
    """The seed is only for code pc 0 never reaches: here 4096 states flow into abort_pc (18
    optional HOLDs after an ABORT HOLD), whose COND re-anchors. A 4097th, seeded state would trip
    the cap where nothing reads it."""
    d, ln = two_party(ppm=0)
    hs = stage_profiles(d, 6)
    d.abort_to("top")
    d.li("r0", 1)
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=hs[0], abort=True)
    skippable_holds(d, ln, hs)
    d.label("top")
    d.cond("fall", ln, owner="a", prof=d.profile("G", nom=10, min=0, max=INF))
    d.halt()
    assert not any(r.startswith("S-") for r in rules(d)) and "T1-unanchored" not in rules(d)


@pytest.mark.parametrize("live", [True, False])
def test_code_after_abort_pc_is_timed_only_when_a_step_can_abort(live):
    """With no ABORT step nothing reaches the code after the HALT (S-end and R2 skip it too), so
    its second COND, which b reaches late, is no T5-watch; with one, it is. (The path into
    abort_pc itself isn't timed: isa §6, open.)"""
    d, ln = two_party()
    d.abort_to("rec")
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("H", nom=16, min=14, max=18), abort=live)
    d.halt()
    d.label("rec")
    d.cond("fall", ln, owner="a", prof=d.profile("G", nom=10, min=0, max=INF))
    with d.only("b"):
        for _ in range(3):
            d.nop()
    d.cond("rise", ln, owner="a", prof=d.profile("G2", nom=0, min=0, max=INF))
    d.halt()
    assert bool(msgs(d, "T5-watch")) == live


@pytest.mark.parametrize("main", [True, False])
def test_t1_checks_the_steps_only_an_abort_reaches(main):
    """isa §6: every timed step gets T1 and T2, from its anchor. After an abort the first timed
    step at abort_pc is an unbounded COND (T5-abort), which re-anchors, so the steps after it are
    checked from it wherever the code is. Slots of 4 cycles are too short (P//2 = 2 is not above
    drift + QUANT + ISSUE); slots of 16 pass."""
    pc = 2 if main else 4
    assert [m.split(":")[0] for m in msgs(recovery(4, main), "T1-sample")] == [f"pc {pc}"]
    assert diags(recovery(16, main)) == []


# ---------------------------------------------------------------- T4-profile
@pytest.mark.parametrize("nom,bad", [(0, True), (1, False)])
def test_t4_needs_nom_at_least_1_for_a_hold(nom, bad):
    d, ln = two_party()
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("H", nom=nom, min=0, max=INF))
    d.halt()
    assert ("T4-profile" in rules(d)) == bad


def clocked(H: int, ppm: int = 20000, mn: int = 0, mx: int = INF, chk: bool = False,
            cs_hold: int = 0, late: int = 0, up: int = 0) -> Description:
    """a clocks a lane whose data it owns too, half period H; b follows the clock. Between a's COND
    FALL on cs and the XFER: a HOLDs cs low for `cs_hold` (± 2), and b and MON run `late` NOPs.
    After it a HOLDs cs high for `up`."""
    d = Description("c", parties=("a", "b"), tolerance_ppm=ppm)
    clk = d.line("clk", owner="a", idle=0)
    dat = d.line("dat", owner="a", idle=0)
    cs = d.line("cs", owner="a", idle=1)
    lane = d.lane("L", data=dat, clk=clk)
    d.li("r0", 0x5A)
    d.cond("fall", cs, owner="a", prof=d.profile("SU", nom=40, min=0, max=INF))
    if cs_hold:
        d.hold(cs, 0, owner="a", prof=d.profile("CS", nom=cs_hold, min=cs_hold - 2, max=cs_hold + 2))
    if late:
        with d.only("b", "mon"):
            for _ in range(late):
                d.nop()
    d.xfer(8, lane, owner="a", prof=d.profile("HALF", nom=H, min=mn, max=mx), src="r0", dst="r1",
           check=chk)
    if up:
        d.hold(cs, 1, owner="a", prof=d.profile("UP", nom=up, min=0, max=INF))
    d.halt()
    return d


@pytest.mark.parametrize("H,bad", [(1, True), (2, False)])
def test_t4_needs_a_half_period_of_at_least_2(H, bad):
    assert ("T4-profile" in rules(clocked(H))) == bad


# ---------------------------------------------------------------- T2-window
def chk_frame(xfer: dict, hold: dict | None = None) -> Description:
    """A start HOLD (16, 14, 18 unless given), then a CHK XFER of 8 bits: the XFER's windows
    accumulate onto the HOLD's (isa §4.3)."""
    d, ln = two_party()
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("H", **(hold or dict(nom=16, min=14, max=18))))
    d.xfer(8, ln, owner="a", prof=d.profile("X", **xfer), check=True)
    d.halt()
    return d


@pytest.mark.parametrize("mn,mx,window", [
    (15, 18, None), (16, 18, "[62,72]"),    # boundary 3: 14 + 3·16 = 62 > 64 − 3
    (14, 17, None), (14, 16, "[56,66]"),    # boundary 3: 18 + 3·16 = 66 < 64 + 3
    (14, INF, None),                        # no upper bound
])
def test_t2_accumulates_each_bit_s_min_and_max(mn, mx, window):
    """isa §6 T2: boundary j of a CHK XFER after the HOLD is checked against [lo + j·min,
    hi + j·max] = [14 + j·min, 18 + j·max], which must hold nominal = 16 + 16j ± (drift + QUANT).
    At j = 3, nominal = 64 and the margin is ceil(0.02·64) + 1 = 3."""
    got = msgs(chk_frame(dict(nom=16, min=mn, max=mx)), "T2-window")
    if window is None:
        assert got == []
    else:
        assert got == [f"pc 2: edge window {window} at boundary 3 does not contain 64±3"]


def test_t2_names_the_anchor_hint_only_for_boundary_0_at_the_anchor():
    """A tight HOLD fails the XFER's boundary 0 at anchor distance 16, not 0: no hint to drop
    check or add a start HOLD (that is for an XFER right at an anchor, D2)."""
    got = msgs(chk_frame(dict(nom=16, min=14, max=18), hold=dict(nom=16, min=16, max=18)), "T2-window")
    assert got == ["pc 2: edge window [16,18] at boundary 0 does not contain 16±2"]


@pytest.mark.parametrize("mn,mx,bad", [(8, INF, False), (9, INF, True), (0, 12, False), (0, 11, True)])
def test_t2_clock_phase_window_holds_h_plus_minus_drift_and_quant(mn, mx, bad):
    """isa §6 T2 for a clocked CHK XFER: [min, max] must hold H ± (ceil(d·H) + QUANT) = 10 ± 2."""
    assert ("T2-window" in rules(clocked(10, mn=mn, mx=mx, chk=True))) == bad


# ---------------------------------------------------------------- T3-latency
@pytest.mark.parametrize("H,bad", [(2, True), (3, False)])
def test_t3_a_clock_follower_needs_h_minus_drift_at_least_2(H, bad):
    """isa §6 T3: H − ceil(0.02·H) ≥ 2, so H = 2 fails (2 − 1) and H = 3 passes (3 − 1)."""
    assert ("T3-latency" in rules(clocked(H))) == bad


def early_data_owner(H: int) -> Description:
    """a clocks a cpha 0 lane whose data b owns. Before the XFER, b HOLDs the data line for 300,
    which it owns, so b finishes it early and starts the XFER at about -296."""
    d = Description("e", parties=("a", "b"), tolerance_ppm=20000)
    clk = d.line("clk", owner="a", idle=0)
    dat = d.line("dat", owner="b", idle=1)
    cs = d.line("cs", owner="a", idle=1)
    lane = d.lane("L", data=dat, clk=clk)
    d.li("r0", 0x5A)
    d.cond("fall", cs, owner="a", prof=d.profile("SU", nom=40, min=0, max=INF))
    d.hold(dat, 0, owner="b", prof=d.profile("P", nom=300, min=298, max=302))
    d.xfer(8, lane, owner="b", prof=d.profile("HALF", nom=H, min=0, max=INF), src="r0", dst="r1")
    d.halt()
    return d


@pytest.mark.parametrize("H,bad", [(7, True), (8, False)])
def test_t3_an_early_data_owner_launches_bit_0_at_the_step_start(H, bad):
    """isa §6 T3: with cpha 0 bit 0 goes out at max(start, tb) (§4.1), so a data owner that starts
    early is bounded from 0: H ≥ 0 + 1 + ceil(0.02·(A + H)), 7 failing and 8 passing at this anchor
    distance. Bounding it from 1 (or any later launch) also rejects 8."""
    got = [m for m in msgs(early_data_owner(H), "T3-latency") if "launches bit 0 at 0" in m]
    assert bool(got) == bad, msgs(early_data_owner(H), "T3-latency")


# ---------------------------------------------------------------- T5-timeout
def bounded_cond_then(next_step) -> Description:
    d, ln = two_party()
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=d.profile("P", nom=16, min=14, max=18))
    d.cond("rise", ln, owner="a", prof=d.profile("W", nom=10, min=8, max=100))
    next_step(d, ln)
    d.halt()
    return d


def test_t5_timeout_says_how_late_a_timed_out_follower_finishes():
    """max − nom + QUANT + EDGE_LAT + 1 = 100 − 10 + 1 + 3 + 1 = 95 cycles late."""
    d = bounded_cond_then(lambda d, ln: d.hold(ln, 1, owner="a", prof=d.profile("P2", nom=16, min=14, max=18)))
    (m,) = msgs(d, "T5-timeout")
    assert "finishes up to 95 cycles late" in m


def test_t5_timeout_rejects_a_bounded_cond_next():
    """Only an unbounded COND may follow (isa §6): a bounded one would time out too."""
    d = bounded_cond_then(lambda d, ln: d.cond("fall", ln, owner="a", prof=d.profile("W2", nom=10, min=0, max=100)))
    assert rules(d) == {"T5-timeout"}


# ---------------------------------------------------------------- T5-watch: a bus edge after another
@pytest.mark.parametrize("nom,bad", [(11, True), (12, False)])
def test_t5_watch_a_stop_right_after_a_start_clears_its_confirm(nom, bad):
    """isa §6 T5-watch: a COND STOP right after a COND START needs nom − ceil(d·nom) − QUANT ≥
    bus_confirm = 10: 12 − 1 − 1 = 10 passes, 11 − 1 − 1 = 9 fails."""
    d = Description("b", parties=("a", "b"))
    cs = d.line("cs", owner="a", idle=1)
    d.bus("select", cs, confirm=10)
    d.cond("start", owner="a", prof=d.profile("S", nom=20, min=0, max=INF))
    d.cond("stop", owner="a", prof=d.profile("T", nom=nom, min=0, max=INF))
    d.halt()
    assert any("replaces that one's candidate" in m for m in msgs(d, "T5-watch")) == bad


# ---------------------------------------------------------------- T5-abort: fz ops on the way
def test_t5_abort_compares_the_slowest_path_with_and_without_fz_ops():
    """With no FZ op, the paths from abort_pc cost the same either way, even when a branch makes
    the fastest (LI, BR: 4) and the slowest (LI, BR, NOP: 6) differ."""
    d, ln = two_party()
    d.abort_to("top")
    d.label("top")
    d.li("r0", 1)
    d.br("skip", cond="nz", reg="r0")
    d.nop()
    d.label("skip")
    d.cond("fall", ln, owner="a", prof=d.profile("G", nom=10, min=0, max=INF))
    d.hold(ln, 0, owner="a", prof=d.profile("P", nom=16, min=14, max=18), abort=True)
    d.br("top")
    assert diags(d) == []


# ---------------------------------------------------------------- the start times the pair checks use
def late_follower(nops: int, after_step: bool) -> Description:
    """b runs `nops` NOPs in a role block, then a's unbounded COND with nom 0: from reset
    (instruction 0 starts at now = 2), or after a's COND FALL."""
    d, ln = two_party()
    if after_step:
        d.cond("fall", ln, owner="a")
    with d.only("b"):
        for _ in range(nops):
            d.nop()
    d.cond("rise" if after_step else "fall", ln, owner="a", prof=d.profile("W", nom=0, min=0, max=INF))
    d.halt()
    return d


def test_pair_checks_start_both_parties_at_2_after_reset():
    """From reset both start at now = 2, and the ROLE_IF costs U = 2: a's COND starts at 4, so its
    event is at max(nom 0, 4) = 4, visible at 4 + EDGE_LAT = 7. b starts at 2 + 2 + 3·2 = 10. The
    anchor distance at reset is 0 and the event comes 4 after it, so the drift is ceil(d·4) = 1 at
    2% (since 12-04 the drift runs to the event, not to nom: the owner's lead drifts too)."""
    assert msgs(late_follower(3, after_step=False), "T5-watch") == [
        "pc 4: P1 starts watching at 10 but the event is visible at 7 (drift 1)"]


def test_pair_checks_start_after_a_step_at_its_completion_plus_1_or_issue():
    """After a's COND FALL (a completes at 0, b at EDGE_LAT = 3): a's next step starts at the
    earliest 0 + 1 + 2 (the ROLE_IF), so its event is visible at 3 + 3 = 6; b's at the latest
    3 + ISSUE 2 + 2 + 3·2 = 13."""
    assert msgs(late_follower(3, after_step=True), "T5-watch") == [
        "pc 5: P1 starts watching at 13 but the event is visible at 6 (drift 1)"]


@pytest.mark.parametrize("nom,bad", [(0, False), (1, True), (2, False)])
def test_t5_overrun_at_pc_0_names_the_owner_s_start_at_2(nom, bad):
    """isa §6 T5-overrun: a bounded COND's owner starts by its planned action at nom, or by ISSUE
    when nom = 0. At pc 0 it starts at 2: nom 2 and nom 0 pass, nom 1 fails."""
    d, ln = two_party()
    d.cond("fall", ln, owner="a", prof=d.profile("W", nom=nom, min=0, max=40))
    d.halt()
    assert msgs(d, "T5-overrun") == (["pc 0: owner starts at 2, after the planned action at 1"] if bad else [])


@pytest.mark.parametrize("mn,mx,bad", [(8, 12, False), (9, 12, True), (8, 11, True)])
def test_t2_a_bounded_cond_s_window_holds_its_event_plus_minus_drift_and_quant(mn, mx, bad):
    """isa §6 T2 for a COND: [min, max] holds [t_lo − drift − QUANT, t_hi + drift + QUANT], where
    the owner acts at t = max(nom, its start). At pc 0 with nom 10 both are 10 (the owner starts at
    2), and the drift is ceil(0.02·10) = 1, so the window must hold [8, 12]."""
    d, ln = two_party()
    d.cond("fall", ln, owner="a", prof=d.profile("W", nom=10, min=mn, max=mx))
    d.halt()
    assert msgs(d, "T2-window") == ([f"pc 0: window [{mn},{mx}] does not contain [8,12]"] if bad else [])


# ---------------------------------------------------------------- the pair checks: clocked XFER
@pytest.mark.parametrize("H,bad", [(2, True), (3, False)])
def test_t5_watch_a_clock_follower_starts_by_the_first_edge(H, bad):
    """After a's COND FALL b starts at the latest at EDGE_LAT + ISSUE = 5. With drift ceil(0.02·H)
    = 1 that must not pass the first edge, visible at H + EDGE_LAT: H = 3 (6) passes, H = 2 (5)
    fails."""
    want = ["pc 2: P1 starts at 5, after the first clock edge is visible at 5"]
    assert msgs(clocked(H), "T5-watch") == (want if bad else [])


@pytest.mark.parametrize("mx,bad", [(10, True), (11, False)])
def test_t3_a_bounded_clock_follower_times_the_first_edge_from_its_own_start(mx, bad):
    """isa §4.1: a bounded clock follower counts max from its own start. a starts at the latest at
    0 + ISSUE = 2 and b at the earliest at EDGE_LAT + 1 = 4. a's first edge (cpha 0) is at 2 + H =
    12, visible at 15, and the drift is ceil(0.02·10) = 1: 15 + 1 − 4 = 12 must not pass
    max + QUANT."""
    want = ["pc 2: P1 may start at 4 and time out: the first clock edge may be visible only at 15 "
            "(drift 1), past max 10 + QUANT after it"]
    assert msgs(clocked(10, mx=mx), "T3-latency") == (want if bad else [])


@pytest.mark.parametrize("mx,bad", [(15, True), (16, False)])
def test_t3_a_clock_owner_that_starts_early_re_bases_to_the_step_start(mx, bad):
    """After its CS HOLD (16) a starts at the latest at 2 − 16 + ISSUE = −12, before the step: it
    re-bases to 0 (cpha 0), so its first edge is at 0 + H = 10, visible at 13. b followed the HOLD
    to its sample at 8 + EDGE_LAT and starts at the earliest at −16 + 11 + 1 = −4, so
    13 − (−4) = 17 must not pass max + QUANT (0 ppm)."""
    want = ["pc 3: P1 may start at -4 and time out: the first clock edge may be visible only at 13 "
            "(drift 0), past max 15 + QUANT after it"]
    assert msgs(clocked(10, ppm=0, mx=mx, cs_hold=16), "T3-latency") == (want if bad else [])


def late_clock(mx: int, k: int = 24) -> Description:
    """b owns the data of an XFER a clocks (half period 20, max `mx`, 10% tolerance); a runs k
    NOPs of its own first, so it starts the XFER late."""
    d = Description("lc", parties=("a", "b"), tolerance_ppm=100000)
    cs = d.line("cs", owner="a", idle=1)
    clk = d.line("clk", owner="a", idle=0)
    miso = d.line("miso", owner="b", idle=0)
    lane = d.lane("L", miso, clk=clk)
    d.cond("fall", cs, owner="a", prof=d.profile("SU", nom=80, min=0, max=INF))
    with d.only("a"):
        for _ in range(k):
            d.nop()
    d.xfer(4, lane, owner="b", prof=d.profile("H", nom=20, min=0, max=mx), src="ones")
    d.halt()
    return d


@pytest.mark.parametrize("mx,bad", [(70, True), (75, True), (76, False)])
def test_t3_takes_the_drift_up_to_the_first_edge(mx, bad):
    """isa §6 T3: a follower's timeout runs from its start to the first edge, so the drift is over
    A + F, not A + H. a starts by 0 + ISSUE + 2 + 24·2 = 52 (its ROLE_IF and NOPs), so the edge is
    seen at F = 52 + 20 + EDGE_LAT = 75; b starts at the earliest at EDGE_LAT + 1 + 2 = 6, so
    75 + ceil(0.1·75) − 6 = 77 ≤ max + QUANT needs max 76. With A + H the drift was 2, which passed
    max 70, and there, with a's clock 5% slow, the followers time out on the model (below)."""
    got = msgs(late_clock(mx), "T3-latency")
    if not bad:
        assert got == []
    else:
        assert got == [f"pc 26: P1 may start at 6 and time out: the first clock edge may be visible only at 75 "
                       f"(drift 8), past max {mx} + QUANT after it"]


def test_the_old_drift_boundary_times_out_on_the_model():
    from simutil import run_sys
    from emu.isa import Role
    img = compile_desc(late_clock(70), check_timing=False, check_levels=False)
    t = run_sys(img, roles=(Role.P0, Role.P1, Role.MON), max_ticks=4000, clocks={0: (19, 20)})
    assert [e.kind for i in (1, 2) for e in t.engines[i].events] == ["TIMEOUT", "TIMEOUT"]


@pytest.mark.parametrize("H,bad", [(50, False), (51, True)])
def test_t3_each_clock_phase_plus_drift_fits_a_bounded_follower_s_max(H, bad):
    """isa §4.1: after the first edge a bounded clock follower counts max from each edge, so
    H + ceil(0.02·H) ≤ max + QUANT, here with max = H: 50 + 1 passes, 51 + 2 fails. (b and MON
    start late, after a NOP, so the first edge's timeout from their start passes.)"""
    want = ["pc 4: a clock phase of 51 plus drift outlasts max 51 + QUANT: a bounded clock follower "
            "would time out"]
    assert msgs(clocked(H, mx=H, late=1), "T3-latency") == (want if bad else [])


# ---------------------------------------------------------------- the pair checks: HOLD
@pytest.mark.parametrize("n,bad", [(4, True), (6, False)])
def test_t5_watch_a_hold_s_follower_starts_by_its_sample(n, bad):
    """isa §6 T5-watch for a HOLD (or an unclocked XFER): the follower's latest start plus drift
    must not pass its first sample at nom//2 + EDGE_LAT. After a clocked XFER (an anchor) b starts
    at the latest at EDGE_LAT + ISSUE = 5, and the drift is ceil(0.02·n) = 1: n = 4 (sample 5)
    fails, n = 6 (sample 6) passes."""
    want = ["pc 3: P1 starts at 5, after its first sample at 5"]
    assert msgs(clocked(10, up=n), "T5-watch") == (want if bad else [])


# ---------------------------------------------------------------- drift, and the control flow
@pytest.mark.parametrize("ppm,x,want", [(20000, 0, 0), (20000, 50, 1), (20000, 51, 2),
                                        (1, 10**6, 1), (1, 10**6 + 1, 2)])
def test_drift_is_ppm_times_x_over_a_million_rounded_up(ppm, x, want):
    """isa §6: drift(x) = ceil(ppm·x / 10^6)."""
    assert drift(ppm, x) == want


def test_a_jpin_jumps_to_its_target_at_an_odd_pc():
    """b's block: NOP, JPIN to pc 5 (odd), BR to the block's exit, then 3 NOPs at pcs 5-7. b's
    slowest path, through the jump, costs 2 (ROLE_IF) + 2 + 2 + 3·2 = 12, so it starts a's COND
    RISE at the latest at EDGE_LAT + ISSUE + 12 = 17."""
    d, ln = two_party()
    d.cond("fall", ln, owner="a")
    with d.only("b"):
        d.nop()
        d.raw_jpin(ln, 0, "late")
        d.br("go")
        d.label("late")
        for _ in range(3):
            d.nop()
    d.label("go")
    d.cond("rise", ln, owner="a", prof=d.profile("W", nom=0, min=0, max=INF))
    d.halt()
    assert msgs(d, "T5-watch") == ["pc 8: P1 starts watching at 17 but the event is visible at 6 (drift 1)"]


def test_the_others_skip_a_role_block_that_halts():
    """The roles of a block that HALTs stop there, and the others skip it, so the code after it is
    still walked: by R2 (r0 from a POP can differ between roles), and for the anchor states (a CHK
    XFER at reset's anchor)."""
    d, ln = two_party()
    d.pop("r0")
    with d.only("b"):
        d.halt()
    d.br("x", cond="nz", reg="r0")
    d.label("x")
    d.halt()
    assert rules(d) == {"R2-branch"}
    d, ln = two_party()
    with d.only("b"):
        d.halt()
    d.xfer(8, ln, owner="a", prof=d.profile("X", nom=16, min=14, max=18), check=True)
    d.halt()
    (m,) = msgs(d, "T2-window")
    assert m.startswith(f"pc 2: {AT_ANCHOR}")


# ---------------------------------------------------------------- gaps: exact, however many paths
def diamonds(k: int) -> Description:
    """k optional NOPs (a BR over each) between a's COND FALL and its unbounded COND RISE (nom
    100): 2^k paths."""
    d, ln = two_party()
    d.li("r0", 1)
    d.cond("fall", ln, owner="a")
    for i in range(k):
        d.br(f"s{i}", cond="nz", reg="r0")
        d.nop()
        d.label(f"s{i}")
    d.cond("rise", ln, owner="a", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    return d


UNBOUNDED_B = f"P1 starts watching at {BIG + 5} but the event is visible at 103 (drift 2)"


@pytest.mark.parametrize("k,start", [(12, None), (24, None), (25, 105), (40, 165)])
def test_gaps_are_exact_however_many_paths(k, start):
    """isa §6 (L): the worst case over 2^k paths, found without walking them (2^40 here): b starts
    by 3 + 2 + 4k, so 24 diamonds are fine (101) and 25 aren't (105). Until 12-22 the checker
    walked paths and gave up past 4096, calling 13 diamonds unbounded."""
    want = [] if start is None else [f"pc {2 + 2 * k}: P1 starts watching at {start} but the event is visible at 103 (drift 2)"]
    assert msgs(diamonds(k), "T5-watch") == want


def test_an_untimed_polling_block_compiles_fast():
    """A role block of 64 states polling two lines (RAW JPIN to the next two states, BR back) has
    no timed step and exponentially many paths: the path walk took 53 s at 32 states (12-22,
    found writing quadrature.py)."""
    import time
    d = Description("r", parties=("p0", "p1"))
    a = d.line("a", owner="p0", idle=0)
    b = d.line("b", owner="p0", idle=0)
    d.label("top")
    with d.only("p1"):
        for k in range(64):
            d.label(f"s{k}")
            d.raw_jpin(a, 1, f"s{(k + 1) % 64}")
            d.raw_jpin(b, 1, f"s{(k + 2) % 64}")
            d.br(f"s{k}")
    d.br("top")
    t = time.perf_counter()
    compile_desc(d)
    assert time.perf_counter() - t < 5


def test_an_untimed_loop_makes_the_gap_unbounded():
    """A loop with no timed step (NOP, BR Z back): r0 is 1, so it never loops, but the checker
    doesn't track register values (isa §6, L), so b may reach the COND after it at any time."""
    d, ln = two_party()
    d.li("r0", 1)
    d.cond("fall", ln, owner="a")
    d.label("loop")
    d.nop()
    d.br("loop", cond="z", reg="r0")
    d.cond("rise", ln, owner="a", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    assert msgs(d, "T5-watch") == [f"pc 4: {UNBOUNDED_B}"]


def frames_after_a_wait(loop: bool) -> Description:
    """Frames of a low pulse then pulses counted down from r1; after the last one BR goes back to
    the top, where (with `loop`) the owner waits in an untimed loop before the next frame."""
    d = Description("r", parties=("a", "b"))
    x = d.line("x", owner="a", idle=1)
    u = d.profile("U", nom=100)
    r = d.profile("R", nom=100, min=0, max=200)
    d.abort_to("top")
    d.label("top")
    if loop:
        with d.only("a"):
            d.li("r0", 3)
            d.label("l")
            d.raw_delay(100)
            d.alu("sub", "r0", "r0", 1)
            d.br("l", cond="nz", reg="r0")
    d.li("r1", 2)
    d.cond("fall", x, owner="a", prof=d.profile("S", nom=0, min=0, max=0xFFFF))
    d.hold(x, 0, owner="a", prof=u)
    d.cond("rise", x, owner="a", prof=r, abort=True)
    d.hold(x, 1, owner="a", prof=u)
    d.label("again")
    d.alu("sub", "r1", "r1", 1)
    d.hold(x, 0, owner="a", prof=u)
    d.cond("rise", x, owner="a", prof=r, abort=True)
    d.hold(x, 1, owner="a", prof=u)
    d.br("again", cond="nz", reg="r1")
    d.br("top")
    return d


@pytest.mark.parametrize("loop", [False, True])
def test_an_untimed_loop_counts_only_for_the_steps_it_leads_to(loop):
    """isa §6 (L): the loop lies between the last HOLD and the frame's COND FALL (unbounded, so
    fine), not between that HOLD and the HOLD at 'again' (2 instructions on). That HOLD's start
    stays bounded, so T5-overrun doesn't fire either way."""
    assert diags(frames_after_a_wait(loop)) == []


# ---------------------------------------------------------------- T5-stall
def test_t5_stall_looks_only_at_lead_blocks_the_staller_leads():
    """After b's POP (in an only block) and a NOP, b's own unbounded COND makes the others wait.
    The POP's block is no lead block, so where it ends decides nothing."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="b", idle=1)
    with d.only("b"):
        d.pop("r1")
    d.nop()
    d.cond("fall", ln, owner="b", prof=d.profile("G", nom=10, min=0, max=INF))
    d.halt()
    assert diags(d) == []


# ---------------------------------------------------------------- R2-branch: what taints a register
def alu_then_branch(ra: str, b) -> Description:
    """Every register LI'd (the same in both roles) but r3, which a POPs in its own block; then
    r1 := ra + b and a branch on r1 outside any block."""
    d, ln = two_party()
    for i in range(8):
        d.li(f"r{i}", 0)
    with d.only("a"):
        d.pop("r3")
    d.alu("add", "r1", ra, b)
    d.br("x", cond="nz", reg="r1")
    d.label("x")
    d.halt()
    return d


@pytest.mark.parametrize("ra,b,bad", [("r3", 0, True), ("r2", "r3", True), ("r2", "r4", False), ("r2", 3, False)])
def test_r2_an_alu_result_is_tainted_by_its_register_operands_only(ra, b, bad):
    """ra = r3, or a register b = r3, taints r1; a clean register b, or an immediate 3, doesn't."""
    assert ("R2-branch" in rules(alu_then_branch(ra, b))) == bad


def test_r2_every_register_may_differ_at_run():
    """Registers keep their values across RUN (isa §1): a branch on r5 at pc 0 is on a register
    that may differ between roles."""
    d, ln = two_party()
    d.br("x", cond="nz", reg="r5")
    d.label("x")
    d.halt()
    assert "R2-branch" in rules(d)


def test_r2_an_xfer_into_r0_on_an_od_lane_taints_it():
    """On an OD line the wire can differ from what the owner sent, so what each role reads into r0
    can too (r0 is the first register a dst names)."""
    d = Description("x0", parties=("a", "b"))
    s = d.line("s", "od", owner="a", idle=1)
    bit = d.profile("B", nom=16, min=14, max=18)
    d.li("r0", 0)
    d.cond("fall", s, owner="a")
    d.xfer(1, s, owner="a", prof=bit, src="ones", dst="r0")
    d.br("x", cond="nz", reg="r0")
    d.label("x")
    d.halt()
    assert "R2-branch" in rules(d)


# ---------------------------------------------------------------- T3-latency: who may hold an OD let-go
@pytest.mark.parametrize("owner,bad", [("a", False), ("shared", True)])
def test_t3_latency_counts_the_other_party_only_where_it_may_drive_the_od_data_line(owner, bad):
    """H 4 < EDGE_LAT + 1 + ldelay 0 + drift 1: too short for a party that drives data and follows
    the clock. On a's own OD line only a drives, and a owns the clock; a shared one, b may drive."""
    d = Description("od", parties=("a", "b"))
    c = d.line("c", owner="a", idle=0)
    dl = d.line("d", "od", owner=owner, idle=1)
    lane = d.lane("L", dl, clk=c, cpol=0, cpha=1)
    d.nop()
    d.xfer(8, lane, owner="a", prof=d.profile("H", nom=4, min=0, max=INF), src="ones")
    d.halt()
    assert any("drives a data line" in m for m in msgs(d, "T3-latency")) == bad


# ---------------------------------------------------------------- T1-unanchored: the 4097th state
def test_t1_unanchored_past_4096_anchor_states_counts_the_4097th():
    """As above, 6 stages of skippable HOLDs give 4096 states at the last HOLD; a path around them
    with a HOLD of 8 adds a 4097th, past SET_CAP."""
    d, ln = two_party(ppm=0)
    hs = stage_profiles(d, 6)
    d.li("r0", 1)
    d.cond("fall", ln, owner="a")
    d.br("main", cond="nz", reg="r0")
    d.hold(ln, 0, owner="a", prof=d.profile("H8", nom=8, min=7, max=9))
    d.br("end")
    d.label("main")
    skippable_holds(d, ln, hs)
    d.label("end")
    d.hold(ln, 1, owner="a", prof=hs[0])
    d.halt()
    assert not any(r.startswith("S-") for r in rules(d)) and "T1-unanchored" in rules(d)


# ---------------------------------------------------------------- a COND on a stretch lane's clock
@pytest.mark.parametrize("stretch", [True, False])
def test_a_cond_on_a_stretch_clock_completes_where_the_model_does(stretch):
    """isa §4.3, §6: the owner of a COND RISE on a stretch lane's clock waits to see the release, so
    it completes EDGE_LAT after the edge; a FALL, or a COND off a stretch lane, at the edge. The
    compiler's completion() matches the model in every role."""
    from emu.analysis import _steps, completion
    from emu.compiler import lower
    from emu.isa import Op, Role
    from simutil import run_sys
    from test_engine_clocked import stretch_desc

    def body(d, scl, sda, lane, prof):
        d.cond("fall", scl, owner="a", prof=prof)
        d.cond("rise", scl, owner="a", prof=prof)
        d.cond("fall", scl, owner="a", prof=prof)
    d = stretch_desc(stretch=stretch, body=body)
    steps = _steps(lower(d))
    conds = sorted(pc for pc, s in steps.items() if s.op == Op.COND)
    t = run_sys(compile_desc(d, check_timing=False, check_levels=False))   # (the last FALL, then HALT: R2-pulse)
    for i, r in enumerate((Role.P0, Role.P1, Role.MON)):
        recs = [rec for rec in t.engines[i].records if rec.op == "COND"]
        assert [rec.cycle - rec.tb for rec in recs] == [completion(steps[pc], r)[0] for pc in conds], r


# ---------------------------------------------------------------- lead blocks (isa §5 R3-lead, §6 T3)
def i2c_lead_successor(n: int):
    """The controller reads the target's ACK in a lead block: on a NACK its exit path takes SCL low,
    HOLDs SDA low, takes SCL high and STOPs; on an ACK it falls through to S, the target's n-bit
    byte, which the controller clocks. So the block is paced (the target waits in S for the
    controller's edges) and the NACK path's HOLD 0 on SDA doesn't count at S."""
    d = Description("lx", parties=("ctl", "tgt"))
    sda = d.line("sda", "od", owner="shared", idle=1)
    scl = d.line("scl", "od", owner="ctl", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, ldelay=2)
    half = d.profile("HALF", nom=20, min=0, max=INF)
    w = d.profile("W", nom=40, min=0, max=INF)
    d.abort_to("frame")
    d.label("frame")
    d.cond("start", owner="ctl", prof=w)
    d.xfer(8, lane, owner="ctl", prof=half, src="zero", abort=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero", dst="r4", abort=True)
    with d.lead("ctl"):
        d.br("nack", cond="nz", reg="r4")
        d.br("ok")
        d.label("nack")
        d.cond("fall", scl, owner="ctl", prof=w)
        d.hold(sda, 0, owner="ctl", prof=d.profile("H0", nom=20))
        d.cond("rise", scl, owner="ctl", prof=w)
        d.cond("stop", owner="ctl", prof=w)
        d.br("frame")
    d.label("ok")
    d.xfer(n, lane, owner="tgt", prof=half, src="ones", abort=True)
    d.xfer(1, lane, owner="ctl", prof=half, src="zero", abort=True)
    d.cond("stop", owner="ctl", prof=w)
    d.halt()
    return d


@pytest.mark.parametrize("n", [3, 7, 8])
def test_a_paced_lead_blocks_successor_of_any_width_ignores_the_exit_paths_drives(n):
    """Only a COND START successor is left unpaced. An XFER S of 3 or 7 bits has operand bits [1:0]
    = 2, a COND's START code, so the check must test the opcode, not just the operand (mutation
    #371). The target's ONES read all 1s on the model."""
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    from test_edge_rule import runs_clean
    d = i2c_lead_successor(n)
    try:
        compile_desc(d)
    except CompileError as e:
        pytest.fail(str([(x.rule, x.msg) for x in e.diags]))
    runs_clean(d)
    img = compile_desc(d, check_levels=False, check_timing=False)
    t = System([EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)]).run(100_000)
    assert [r.value for r in t.engines[2].records if r.op == "XFER"][2] == (1 << n) - 1


def spi_first_lead(k: int = 0):
    """b leads a block before any timed step: its bounded 8-bit XFER on a's clock (max 20), then
    the exit, a's START, to abort_pc. a skips the block (after k NOPs of its own) and clocks S, b's
    unbounded XFER on the same clock, so b's XFER gets S's edges, timed from reset."""
    d = Description("s", parties=("a", "b"), tolerance_ppm=0)
    cs = d.line("cs", owner="a", idle=1)
    clk = d.line("clk", owner="a", idle=0)
    miso = d.line("miso", owner="b", idle=0)
    d.bus("select", cs)
    lane = d.lane("L", miso, clk=clk)
    w = d.profile("W", nom=20, min=0, max=INF)
    d.abort_to("abt")
    with d.only("b"):
        d.li("r2", 1)
    if k:
        with d.only("a"):
            for _ in range(k):
                d.nop()
    with d.lead("b"):
        d.br("go", cond="z", reg="r2")
        d.xfer(8, lane, owner="b", prof=d.profile("Bb", nom=20, min=0, max=20), src="ones")
        d.cond("start", owner="a", prof=w)
        d.br("abt")
    d.label("go")
    d.xfer(8, lane, owner="b", prof=d.profile("B", nom=20, min=0, max=INF), src="zero", abort=True)
    d.cond("start", owner="a", prof=w)
    d.label("abt")
    d.cond("stop", owner="a", prof=w)
    d.halt()
    return d


@pytest.mark.parametrize("k,bad", [(0, False), (10, True)])
def test_a_first_step_on_the_other_partys_clock_in_a_lead_block_is_timed_from_reset(k, bad):
    """isa §6 T3: b's first timed step is in the lead block, so its predecessor is reset, and a's
    start of S counts from reset too (mutation #1830 read the predecessor's pc there). With a's 10
    NOPs b times out, on the model too."""
    from emu.isa import Role
    from simutil import run_sys
    want = ["pc 15: P1 may start at 12 and time out: the first clock edge may be visible only at 51 "
            "(drift 0), past max 20 + QUANT after it"]
    assert msgs(spi_first_lead(k), "T3-latency") == (want if bad else [])
    t = run_sys(compile_desc(spi_first_lead(k), check_timing=False), roles=(Role.P0, Role.P1), max_ticks=3000)
    assert [e.kind for e in t.engines[1].events] == (["TIMEOUT"] if bad else [])


def spi_loop_lead(k: int = 0):
    """a STARTs, then a loop: b's lead block (its bounded XFER on a's clock, max 20), S (b's
    unbounded XFER on a's clock), then back to the block, after k NOPs of a's. b takes S the first
    time (r2 = 0) and the block's XFER the second, right after S: a skips the block and clocks S
    again, so that XFER's predecessor is S itself, the block's successor."""
    d = Description("s", parties=("a", "b"), tolerance_ppm=0)
    cs = d.line("cs", owner="a", idle=1)
    clk = d.line("clk", owner="a", idle=0)
    miso = d.line("miso", owner="b", idle=0)
    d.bus("select", cs)
    lane = d.lane("L", miso, clk=clk)
    w = d.profile("W", nom=20, min=0, max=INF)
    d.abort_to("top")
    d.label("top")
    d.cond("start", owner="a", prof=w)
    d.label("loop")
    with d.lead("b"):
        d.br("go", cond="z", reg="r2")
        d.xfer(8, lane, owner="b", prof=d.profile("Bb", nom=20, min=0, max=20), src="ones")
        d.cond("stop", owner="a", prof=w)
        d.br("top")
    d.label("go")
    d.xfer(8, lane, owner="b", prof=d.profile("B", nom=20, min=0, max=INF), src="zero", abort=True)
    d.li("r2", 1)
    if k:
        with d.only("a"):
            for _ in range(k):
                d.nop()
    d.br("loop")
    return d


@pytest.mark.parametrize("k,bad", [(0, False), (10, True)])
def test_a_lead_block_step_right_after_its_own_successor_is_timed_from_the_successor(k, bad):
    """isa §6 T3: the predecessor S is outside the block (at its end), so a's next start of S
    times b's XFER (mutation #1832 took S as inside the block and gave up). With a's 10 NOPs b
    times out, on the model too; without, b's XFER gets a's edges and reads its ONES."""
    from emu.isa import Role
    from simutil import run_sys
    want = ["pc 3: P1 may start at 14 and time out: the first clock edge may be visible only at 53 "
            "(drift 0), past max 20 + QUANT after it"]
    assert msgs(spi_loop_lead(k), "T3-latency") == (want if bad else [])
    t = run_sys(compile_desc(spi_loop_lead(k), check_timing=False), roles=(Role.P0, Role.P1), max_ticks=3000)
    assert [e.kind for e in t.engines[1].events] == (["TIMEOUT"] if bad else [])
    if not bad:
        assert [(r.pc, r.value) for r in t.engines[1].records if r.op == "XFER"][:2] == [(6, 0), (3, 0xFF)]
