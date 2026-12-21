import pytest

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.model.system import EngineSpec, Glitch, System



def test_edge_latency_between_engines():
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    with d.only("a"):
        d.raw_delay(3)   # starts at 4 (ROLE_IF at 2), takes 4 (3 rounded up to U)
        d.raw_set(ln, 0)  # now 8
    with d.only("b"):
        d.nop()
        d.label("wait")            # inside the block, so the poll is one check per U
        d.raw_jpin(ln, 1, "wait")
        d.mark(1)
    d.halt()
    image = compile_desc(d, check_timing=False)
    trace = System([EngineSpec(image, Role.P0), EngineSpec(image, Role.P1)]).run(100)
    marks = [e for e in trace.engines[1].events if e.kind == "MARK"]
    # the low is on the wire from 9 and seen from 9 + SYNC_LAT = 11 = 8 + EDGE_LAT, so the first
    # JPIN to see it is the one at 12 (own cycles are even); MARK follows at 14
    assert [m.cycle for m in marks] == [14]
    assert trace.wire_edges[0] == [9]  # driven in tick 8, visible on the wire from tick 9


def test_idle_0_line_reads_the_pin_until_its_owner_drives_it():
    """isa §2: the owner's idle drive is made in s0 and is on the wire from tick 1, so tick 0
    reads the pull-up. Every engine of the same RUN, the owner too, sees that 1 at now = 2 and
    the idle level from now = 3."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=0)
    d.raw_get("r0", ln)  # now 2
    d.raw_get("r1", ln)  # now 4
    d.halt()
    image = compile_desc(d, check_timing=False)
    s = System([EngineSpec(image, Role.P0), EngineSpec(image, Role.P1)])
    trace = s.run(100)
    assert trace.wire_edges[0] == [1]  # 1 at tick 0, the owner's 0 from tick 1
    assert [e.regs[:2] for e in s.engines] == [[1, 0], [1, 0]]


def test_clock_enable_ratio():
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a")
    d.raw_delay(4000)
    d.halt()
    image = compile_desc(d, check_timing=False)
    trace = System([EngineSpec(image, Role.P0, clock=(49, 50), phase=3)]).run(53, stop_when_quiescent=False)
    ticks = trace.engines[0].cycle_tick
    assert len(ticks) == 49 and ticks[0] == 3


def raw_image(build):
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    build(d, ln)
    if not d.steps or d.steps[-1].kind != "halt":
        d.halt()
    return compile_desc(d, check_timing=False)


def watcher(d, ln):
    """b and mon MARK if they ever see the line low."""
    with d.only("b", "mon"):
        d.label("wait")
        d.raw_jpin(ln, 1, "wait")
        d.mark(1)
    d.halt()


def test_phase_offsets_no_spurious_edges():
    image = raw_image(watcher)
    roles = [Role.P0, Role.P1, Role.MON, Role.P1, Role.MON, Role.P1, Role.MON, Role.P1]
    trace = System([EngineSpec(image, r, phase=i) for i, r in enumerate(roles)]).run(200)
    assert all(not et.events for et in trace.engines)
    assert trace.wire_edges == [[]] and trace.contention == []


def test_quiescence_stops_run():
    image = raw_image(lambda d, ln: (d.pop("r0"), d.halt()))
    trace = System([EngineSpec(image, Role.P0), EngineSpec(image, Role.P1)]).run(10_000)
    assert trace.quiescent and trace.ticks < 5


@pytest.mark.parametrize("at", [30, 31])
def test_not_quiescent_while_host_push_pending(at):
    """Nor while a word that came is still to be taken: a POP retries on own cycles only, so a word
    that lands in another cycle waits there a cycle, and the run must not stop in it (found by
    co-sim's late host, test_random_late_host: the model stopped a tick early)."""
    image = raw_image(lambda d, ln: (d.pop("r0"), d.halt()))
    sys_ = System([EngineSpec(image, Role.P1)])
    sys_.host_push(0, [7], at_tick=at)
    trace = sys_.run(10_000)
    et = trace.engines[0]
    assert trace.quiescent and et.halted and trace.ticks > at
    assert et.regs[0] == 7 and et.tx_left == 0 and et.tx_in == [at] and et.host_waits == [30 if at == 30 else 32]


def test_host_push_is_delivered_at_tick():
    def b(d, ln):
        with d.only("a"):
            d.pop("r0")
            d.raw_set(ln, 0)
        d.halt()
    sys_ = System([EngineSpec(raw_image(b), Role.P0)])
    sys_.host_push(0, [0x41], at_tick=50)
    trace = sys_.run(10_000)
    assert trace.wire_edges[0] == [53]  # pop at 50 (an own cycle), drive at 52, visible at 53


def test_glitch_overrides_wire():
    image = raw_image(lambda d, ln: d.raw_delay(100))
    trace = System([EngineSpec(image, Role.P1)], glitches=[Glitch(0, 10, 3, 0)]).run(40)
    assert trace.wire_edges[0] == [10, 13]


def test_contention_reported():
    image = raw_image(lambda d, ln: d.raw_delay(100))
    trace = System([EngineSpec(image, Role.P0), EngineSpec(image, Role.P0)]).run(5)
    assert trace.contention and trace.contention[0] == (1, 0)  # the s0 drives land at tick 1


def test_quiescence_waits_for_an_edge_in_flight():
    """A follower waiting on an unbounded COND counts as idle. The run must still not stop
    while the owner's last edge is crossing the follower's synchronizer."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a")  # owner: COND at cycle 0, ROLE_IF at 1, HALT at 2
    with d.only("b"):
        d.mark(1)
    d.halt()
    image = compile_desc(d)
    trace = System([EngineSpec(image, Role.P0), EngineSpec(image, Role.P1)]).run(10_000)
    assert trace.quiescent
    assert [e.kind for e in trace.engines[1].events] == ["MARK"]


def test_quiescence_waits_for_the_last_glitch_to_end():
    """A forced low that outlasts every engine's work: the run must put the line back on the tick
    the low ends and let a follower that waits for the rise take it, not stop on that tick before
    the wire changes (found by the held-out round, whose controllers end on such a release)."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a")
    d.cond("rise", ln, owner="a", prof=d.profile("UP", nom=100, min=0, max=INF))
    with d.only("b"):
        d.mark(1)
    d.halt()
    trace = System([EngineSpec(compile_desc(d), Role.P1)], glitches=[Glitch(0, 10, 300, 0)]).run(10_000)
    assert trace.quiescent and trace.wire_edges[0] == [10, 310]
    assert [e.kind for e in trace.engines[0].events] == ["MARK"]


def test_sub_cycle_phase_follower_sees_owner_edge_at_cycle_0():
    """A follower whose clock is a fraction of a cycle behind sees the owner's edge a cycle sooner.
    The owner's COND acts at its now = 2 (tick 8), on the wire from tick 9; the follower samples it
    at its now = 2 (tick 9) and detects it at 4, so e = 4 - EDGE_LAT = 1, one cycle before the
    owner's tb = 2: the QUANT the windows allow."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a")
    with d.only("b"):
        d.mark(1)
    d.halt()
    image = compile_desc(d)
    trace = System([EngineSpec(image, Role.P0, clock=(1, 4)),
                    EngineSpec(image, Role.P1, clock=(1, 4), phase=1)]).run(1000)
    assert [e.kind for e in trace.engines[1].events] == ["MARK"]
    (rec,) = trace.engines[1].records
    assert (rec.cycle, rec.tb) == (4, 1)
    assert trace.engines[0].records[0].tb == 2


def _pop_then_halt():
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.pop("r0")
    d.halt()
    return compile_desc(d, check_timing=False)


def test_pop_stall_forever_is_quiescent():
    """A POP that never gets data waits on the host: the run must still end as quiescent, so the
    idle flag holds across the odd cycles POP skips (isa §4.0 stalls). Two engines one clk apart,
    as on chip, so that on every tick one of them is in a skipped cycle."""
    img = _pop_then_halt()
    trace = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, phase=1)]).run(1000)
    assert trace.quiescent and trace.ticks < 100
    assert [et.starts for et in trace.engines] == [[(0, 2)], [(0, 2)]]


def test_phase_1_engine_is_shifted_one_tick():
    """Engine 1 runs one clk behind engine 0 (isa §4.0). Parity is per-engine `now`, so its trace in
    engine time is identical and its cycles land one tick later."""
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.li("r0", 1)
    d.raw_delay(3)
    d.halt()
    image = compile_desc(d, check_timing=False)
    t0 = System([EngineSpec(image, Role.P0, phase=0)]).run(100, stop_when_quiescent=False)
    t1 = System([EngineSpec(image, Role.P0, phase=1)]).run(100, stop_when_quiescent=False)
    assert t0.engines[0].starts == t1.engines[0].starts == [(0, 2), (1, 4), (2, 8)]
    assert t1.engines[0].cycle_tick[:9] == [c + 1 for c in t0.engines[0].cycle_tick[:9]]


def _pop_loop(n):
    """P0 pops n words, pushing each into its RX FIFO."""
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    for _ in range(n):
        d.pop("r0")
        d.push("r0")
    d.halt()
    return compile_desc(d, check_timing=False)


def test_host_keeps_the_tx_fifo_at_most_4_deep():
    """isa §1: TX holds 4 words. The model's host writes only while there is room, so a backlog
    of 8 reaches the engine in order as POP frees space."""
    s = System([EngineSpec(_pop_loop(8), Role.P0)])
    s.host_push(0, list(range(8)))
    s.run(1, stop_when_quiescent=False)
    assert list(s.engines[0].tx) == [0, 1, 2, 3]
    s2 = System([EngineSpec(_pop_loop(8), Role.P0)])
    s2.host_push(0, list(range(8)))
    t = s2.run(1000)
    assert t.engines[0].rx == list(range(8)) and t.engines[0].tx_left == 0 and not t.engines[0].events


def test_without_host_reads_the_rx_fifo_overflows_after_8():
    """With host_reads_rx=False the host reads RX only after the run (as co-sim's host does):
    the 9th word is dropped with OVERFLOW. By default the host drains RX every tick."""
    t = System([EngineSpec(_pop_loop(9), Role.P0)], host_reads_rx=False)
    t.host_push(0, list(range(9)))
    tr = t.run(1000)
    assert tr.engines[0].rx == list(range(8)) and [e.kind for e in tr.engines[0].events] == ["OVERFLOW"]
    s = System([EngineSpec(_pop_loop(9), Role.P0)])
    s.host_push(0, list(range(9)))
    tr = s.run(1000)
    assert tr.engines[0].rx == list(range(9)) and not tr.engines[0].events


def test_tx_left_counts_words_the_host_never_wrote():
    """tx_left: words the engine never popped, also those the host still had to write."""
    s = System([EngineSpec(_pop_loop(0), Role.P0)])
    s.host_push(0, [1, 2], at_tick=5000)
    assert s.run(1000).engines[0].tx_left == 2


def test_a_run_starts_with_the_registers_and_evt_an_earlier_run_left():
    """isa §1 and §4.1: r0-r7 and the sticky evt keep their values across RUN, so a system can
    start from them (EngineSpec.regs, .evt), as a co-sim of programs run back to back does."""
    d = Description("carry", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.raw_evt("r0", 0)
    d.alu("add", "r1", "r1", 1)
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0, regs=(0, 41, 0, 0, 0, 0, 0, 7), evt=0b100101)]).run(100)
    assert t.engines[0].regs == [0b100101, 42, 0, 0, 0, 0, 0, 7] and t.engines[0].evt == 0b100101
    t = System([EngineSpec(img, Role.P0)]).run(100)
    assert t.engines[0].regs[:2] == [0, 1] and t.engines[0].evt == 0


@pytest.mark.parametrize("clock", [(1, 2), (49, 50)])
def test_not_quiescent_while_a_slow_engine_has_a_word_to_take(clock):
    """A word that lands in a tick a slow engine skips: the engine's idle flag is from its last
    cycle, so the run must not stop until it has taken the word (review of the late host)."""
    image = raw_image(lambda d, ln: (d.pop("r0"), d.halt()))
    for at in range(20, 160):
        sys_ = System([EngineSpec(image, Role.P1, clock=clock)])
        sys_.host_push(0, [7], at_tick=at)
        et = sys_.run(10_000).engines[0]
        assert et.halted and et.regs[0] == 7 and et.tx_left == 0, at
