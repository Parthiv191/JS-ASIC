"""Co-simulation's model side (test/cosim/README.md): pulses, the comparator and the replay.

A comparator that can't fail is worse than none, so each kind of difference is planted and
must be reported at the right index."""
from dataclasses import replace

import pytest

from emu.compiler import compile_desc
from emu.cosim import Kind, Pulse, act, compare, compare_pins, cut, expected, pins, replay, status
from emu.desc import Description
from emu.isa import Role
from emu.model.engine import Event
from emu.model.system import EngineSpec, Glitch, System


def P(now, kind, pc, *fields):
    return Pulse(now, kind, pc, tuple(fields))


ISSUE, STEP, EVT, MARK, BR = Kind.ISSUE, Kind.STEP, Kind.EVT, Kind.MARK, Kind.BR


def test_compare_equal_is_none():
    run = [P(2, ISSUE, 0), P(2, STEP, 0, 2, 1, 0, 3), P(4, ISSUE, 1)]
    assert compare(run, list(run)) is None


def test_compare_reports_a_one_cycle_shift():
    m = compare([P(2, ISSUE, 0), P(4, ISSUE, 1)], [P(2, ISSUE, 0), P(5, ISSUE, 1)])
    assert m.index == 1 and m.expected.now == 4 and m.observed.now == 5


def test_compare_reports_a_changed_field():
    m = compare([P(9, STEP, 3, 3, 0, 0xA5, 40)], [P(9, STEP, 3, 3, 0, 0xA4, 40)])
    assert m.index == 0 and m.expected.fields[2] == 0xA5 and m.observed.fields[2] == 0xA4


def test_compare_reports_a_dropped_pulse():
    m = compare([P(2, ISSUE, 0), P(4, ISSUE, 1)], [P(2, ISSUE, 0)])
    assert m.index == 1 and m.expected == P(4, ISSUE, 1) and m.observed is None


def test_compare_reports_an_extra_pulse():
    m = compare([P(2, ISSUE, 0)], [P(2, ISSUE, 0), P(4, ISSUE, 1)])
    assert m.index == 1 and m.expected is None and m.observed == P(4, ISSUE, 1)


def test_compare_ignores_order_within_a_cycle():
    """The trace port pulses in parallel, so signal order inside one cycle means nothing."""
    assert compare([P(6, EVT, 1, 0), P(6, BR, 1, 1)], [P(6, BR, 1, 1), P(6, EVT, 1, 0)]) is None


def test_compare_context_is_the_last_5_matched():
    same = [P(2 * i, ISSUE, i) for i in range(8)]
    m = compare(same + [P(16, ISSUE, 8)], same + [P(17, ISSUE, 8)])
    assert m.index == 8 and m.matched == same[3:]
    assert "expected" in str(m) and "observed" in str(m)


def _one_engine(build):
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    build(d, ln)
    img = compile_desc(d, check_timing=False)
    return System([EngineSpec(img, Role.P0)]).run(100)


def test_expected_from_hold_and_mark():
    """HOLD at pc 0 starts at 2 and ends at tb = 3 (isa §4.0, §4.2); MARK at 4; HALT at 6."""
    def b(d, ln):
        d.hold(ln, 0, owner="a", prof=d.profile("A", nom=3))
        d.mark(7)
        d.halt()
    assert expected(_one_engine(b), 0) == [
        P(2, ISSUE, 0), P(2, STEP, 0, 2, 1, 0, 3), P(4, ISSUE, 1), P(4, MARK, 1, 7),
        P(6, ISSUE, 2), P(6, Kind.HALT, 2)]


def test_expected_rejects_an_unknown_event():
    t = _one_engine(lambda d, ln: d.halt())
    t.engines[0].events.append(Event("NOT_A_KIND", 0, 2))
    with pytest.raises(ValueError, match="NOT_A_KIND"):
        expected(t, 0)


# ---------------------------------------------------------------- replay and stimulus
def _holds():
    """P0 owns PP line l (idle 1) and holds it 0 then 1, nom 4 each; P1 follows."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    p = d.profile("H", nom=4)
    d.hold(ln, 0, owner="a", prof=p)
    d.hold(ln, 1, owner="a", prof=p)
    d.halt()
    return compile_desc(d, check_timing=False)


def test_stimulus_is_the_peer_wire():
    """The peer P0 drives 0 at now = 2 (on the wire from 3) and 1 at 4 (from 5): isa §4.0, §4.2."""
    img = _holds()
    rep = replay([EngineSpec(img, Role.P1), EngineSpec(img, Role.P0)], 0)
    assert rep.stimulus[:7] == [0xFF] * 3 + [0xFE] * 2 + [0xFF] * 2
    assert rep.expected == expected(rep.trace, 0) and rep.engine == 0 and rep.image is img


def test_stimulus_excludes_the_rtl_engine():
    img = _holds()
    rep = replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)], 0)
    assert set(rep.stimulus) == {0xFF} and len(rep.stimulus) == rep.trace.ticks


def test_stimulus_maps_lines_to_pins():
    img = _holds()
    img = replace(img, lines=[replace(img.lines[0], pin=5)] + img.lines[1:])
    rep = replay([EngineSpec(img, Role.P1), EngineSpec(img, Role.P0)], 0)
    assert rep.stimulus[:7] == [0xFF] * 3 + [0xDF] * 2 + [0xFF] * 2


def test_stimulus_applies_glitches():
    img = _holds()
    rep = replay([EngineSpec(img, Role.P1), EngineSpec(img, Role.P0)], 0, glitches=[Glitch(0, 20, 2, 0)])
    assert rep.stimulus[19:23] == [0xFF, 0xFE, 0xFE, 0xFF]


def test_replay_rejects_a_glitch_over_the_rtl_drive():
    """The chip reads its own drive inside, so a glitch over it would reach only the model."""
    img = _holds()
    with pytest.raises(ValueError, match="glitch"):
        replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)], 0, glitches=[Glitch(0, 20, 2, 0)])


@pytest.mark.parametrize("clock,phase", [((49, 50), 0), ((1, 1), 1)])
def test_replay_rejects_a_slow_or_late_rtl_engine(clock, phase):
    img = _holds()
    with pytest.raises(ValueError, match="clock"):
        replay([EngineSpec(img, Role.P1, clock=clock, phase=phase), EngineSpec(img, Role.P0)], 0)


def test_replay_takes_up_to_tx_depth_host_words_for_the_rtl_engine():
    """The harness writes the RTL's host words to TXDATA before RUN, as the model pushes them at
    tick 0, so at most TX_DEPTH (4) fit; more would need a host push timed during the run."""
    img = _holds()
    specs = [EngineSpec(img, Role.P1), EngineSpec(img, Role.P0)]
    rep = replay(specs, 0, tx={0: [1, 2, 3, 4], 1: [9]})
    assert rep.tx == [1, 2, 3, 4] and rep.trace.engines[0].tx_left == 4
    assert replay(specs, 0).tx == []
    with pytest.raises(ValueError, match="TX_DEPTH"):
        replay(specs, 0, tx={0: [1, 2, 3, 4, 5]})


def test_replay_rejects_two_images():
    with pytest.raises(ValueError, match="image"):
        replay([EngineSpec(_holds(), Role.P1), EngineSpec(replace(_holds(), name="other"), Role.P0)], 0)


def test_trace_keeps_the_final_registers():
    """The trace port has no register writes, so the harness compares r0-r7 after the run."""
    def b(d, ln):
        d.li("r3", 0x1234)
        d.alu("add", "r4", "r3", 1)
        d.halt()
    assert _one_engine(b).engines[0].regs == [0, 0, 0, 0x1234, 0x1235, 0, 0, 0]


def test_replay_host_reads_rx_only_after_the_run():
    """The harness reads RX after the run, so the replay's model host must too: a peer that pushes
    9 words overflows (isa §4.9), as the chip would."""
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    with d.only("b"):
        for i in range(9):
            d.li("r0", i)
            d.push("r0")
    d.halt()
    img = compile_desc(d, check_timing=False)
    rep = replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)], 0)
    peer = rep.trace.engines[1]
    assert peer.rx == list(range(8)) and [e.kind for e in peer.events] == ["OVERFLOW"]


def _uart_replay():
    """The library UART, P0 sending 2 words to P1 and a MON, and P1 checking its frames."""
    from emu.protocols import get
    img = compile_desc(get("uart").build())
    specs = [EngineSpec(img, r) for r in (Role.P1, Role.P0, Role.MON)]
    return replay(specs, 0, tx={1: [0xA5, 0x3C]})


def test_cut_at_the_end_is_the_run():
    rep = _uart_replay()
    c = cut(rep, rep.trace.ticks)
    full, et = rep.trace.engines[0], c.trace.engines[0]
    assert (et.regs, et.rx, et.evt, et.records, et.events) == (full.regs, full.rx, full.evt, full.records, full.events)
    assert full.rx == [0xA5, 0x3C] and c.now == rep.trace.ticks - 1


def test_cut_is_the_run_up_to_a_tick():
    """A RUN stop after the cycle in tick t - 1 (architecture §4's RUN row): the pulses are the full
    run's before t, every one of them made by then, and r0-r7 and RX change only at what the full
    run did before t."""
    rep = _uart_replay()
    full = rep.trace.engines[0]
    pushes = 0
    for t in range(1, rep.trace.ticks, 7):
        c = cut(rep, t)
        et = c.trace.engines[0]
        assert c.trace.ticks == t and c.now == t - 1
        assert expected(c.trace, 0) == [p for p in rep.expected if p.now < t], t
        assert et.rx == full.rx[:len(et.rx)] and len(et.rx) >= pushes
        pushes = len(et.rx)
    assert pushes == 2


@pytest.mark.parametrize("family, seed, role", [("lines", 1001, Role.P0), ("i2c", 2009, Role.MON)])
def test_the_per_tick_logs_are_what_a_stop_there_shows(family, seed, role):
    """EngineTrace's tbs, reg_log and evt_log hold, at every tick t, the tb, r0-r7 and event
    register of the run cut after t ticks: what co-sim compares the RTL with each cycle. Checked
    at each change and the ticks either side, on a random lines program that writes 13 register
    values, and an I2C one whose monitor's bus detector sets event bits. This checks the logs
    against cut(), engine 0's; whether cut() is what the RTL shows after a stop is
    test_random_stop's (co-sim)."""
    from emu.gen.check import FAMILIES, compile_recipe
    img, rejected = compile_recipe(FAMILIES[family](seed))
    assert rejected is None
    words = {p: [(seed * 7919 + 31 * i) & 0xFFFF for i in range(4 if p == role else 24)] for p in (Role.P0, Role.P1)}
    specs = [EngineSpec(img, role)] + [EngineSpec(img, r) for r in Role if r != role]
    rep = replay(specs, 0, tx={i: words[s.role] for i, s in enumerate(specs) if s.role != Role.MON})
    full = rep.trace.engines[0]

    def held(log, t):
        return [v for k, v in log if k <= t][-1]
    assert len(full.reg_log) > 2 and len(full.tbs) > 2 and (len(full.evt_log) > 2 or family == "lines")
    changes = {k for log in (full.reg_log, full.evt_log, full.tbs) for k, _ in log}
    for t in sorted({t + d for t in changes for d in (-1, 0, 1)} & set(range(1, rep.trace.ticks + 1))):
        c = cut(rep, t)
        et = c.trace.engines[0]
        assert (held(full.reg_log, t), held(full.evt_log, t), held(full.tbs, t)) == (tuple(et.regs), et.evt, c.tb), t
    assert full.reg_log[-1][1] == tuple(full.regs) and full.evt_log[-1][1] == full.evt


def test_cut_rejects_a_fuzz_unit_and_a_tick_past_the_run():
    from emu.fuzz.unit import FuzzUnit
    rep = _uart_replay()
    with pytest.raises(ValueError, match="ticks"):
        cut(rep, rep.trace.ticks + 1)
    rep.specs[0] = replace(rep.specs[0], fuzz=FuzzUnit())
    with pytest.raises(ValueError, match="fuzz"):
        cut(rep, 10)


# ---------------------------------------------------------------- pins
def _holds_od():
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", "od", owner="a", idle=1)
    p = d.profile("H", nom=4)
    d.hold(ln, 0, owner="a", prof=p)
    d.hold(ln, 1, owner="a", prof=p)
    d.halt()
    return compile_desc(d, check_timing=False)


def test_trace_keeps_the_drive_after_the_run():
    """drives has one entry per tick plus the drive after the run, which holds from then on."""
    t = System([EngineSpec(_holds(), Role.P0)]).run(100)
    assert len(t.engines[0].drives) == t.ticks + 1 and t.engines[0].drives[-1] == (1,)


def test_pins_follow_the_drives():
    """PP line l on pin 0: released before RUN and in s0, idle 1 from now = 1 (isa §2), HOLD 0 on
    the wire from 3, HOLD 1 from 5 (isa §4.2), still driven after HALT and after the run."""
    t = System([EngineSpec(_holds(), Role.P0)]).run(100)
    assert pins(t, 0, range(-1, 7)) == [(0, 0), (0, 0), (1, 1), (1, 1), (1, 0), (1, 0), (1, 1), (1, 1)]
    assert pins(t, 0, range(t.ticks - 1, t.ticks + 3)) == [(1, 1)] * 4


def test_pins_od_releases_its_1s():
    """An OD line is driven only to 0; its idle 1 and its 1s are released (isa §4.3)."""
    t = System([EngineSpec(_holds_od(), Role.P0)]).run(100)
    assert pins(t, 0, range(0, 7)) == [(0, 0), (0, 0), (0, 0), (1, 0), (1, 0), (0, 0), (0, 0)]


def test_pins_map_lines_to_pins():
    img = _holds()
    img = replace(img, lines=[replace(img.lines[0], pin=5)] + img.lines[1:])
    t = System([EngineSpec(img, Role.P0)]).run(100)
    assert pins(t, 0, range(3, 6)) == [(0x20, 0), (0x20, 0), (0x20, 0x20)]


def test_pins_of_a_follower_are_released():
    img = _holds()
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)]).run(100)
    assert set(pins(t, 1, range(-2, t.ticks + 2))) == {(0, 0)}


def test_compare_pins_equal_is_none():
    run = [(0, 0), (1, 1), (1, 0)]
    assert compare_pins(run, list(run), first=-1) is None


def test_compare_pins_reports_the_first_tick_and_pin():
    m = compare_pins([(0, 0), (0x09, 0x08), (0x09, 0)], [(0, 0), (0x01, 0), (0x08, 0)], first=10)
    assert (m.tick, m.pins, m.expected, m.observed) == (11, [3], (0x09, 0x08), (0x01, 0))
    assert "pin 3: expected driven 1, observed released" in str(m)


def test_compare_pins_reports_a_wrong_level():
    m = compare_pins([(0x04, 0)], [(0x04, 0x04)], first=0)
    assert m.pins == [2] and "pin 2: expected driven 0, observed driven 1" in str(m)


def test_compare_pins_ignores_out_on_released_pins():
    """uio_out of a pin with uio_oe = 0 never reaches the wire."""
    assert compare_pins([(0x01, 0x01)], [(0x01, 0xFF)], first=0) is None


def test_act_reads_running_through_one_flop():
    """architecture §8: ACT is engine 0's running state through one flop. It runs from now = 1
    through its HALT's start cycle, so ACT reads 1 from now = 2 through that cycle + 1."""
    t = System([EngineSpec(_holds(), Role.P0)]).run(100)
    h = t.engines[0].halt_cycle
    assert act(t, 0, range(-1, h + 4)) == [0, 0, 0] + [1] * h + [0, 0]


def test_act_stays_1_while_the_engine_never_halts():
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    d.cond("fall", ln, owner="a")  # unbounded, and no one makes the fall
    d.halt()  # never reached
    t = System([EngineSpec(compile_desc(d, check_timing=False), Role.P1)]).run(200)
    assert t.engines[0].halt_cycle is None and act(t, 0, range(0, 5)) == [0, 0, 1, 1, 1]
    assert act(t, 0, range(t.ticks, t.ticks + 3)) == [1, 1, 1]


# ---------------------------------------------------------------- the status the host reads
def test_status_takes_viol_bits_first_viol_and_the_last_irq():
    """isa §7: VIOL has a bit per kind logged but BUS; FIRST_VIOL the first fatal or timing kind,
    the lowest code among those in its cycle; IRQ_ID the last MARK with IRQ's id (a MARK without
    IRQ raises nothing). Built by hand, not from the code under test."""
    from types import SimpleNamespace

    from emu.isa import F_IRQ, Instr, Op, Owner
    instrs = [Instr(Op.MARK, flags=F_IRQ, operand=7), Instr(Op.MARK, operand=9), Instr(Op.MARK, flags=F_IRQ, operand=0x123),
              Instr(Op.HALT)]
    img = SimpleNamespace(instrs=lambda: instrs)
    ev = [Event("MARK", 0, 3, measured=7), Event("BUS", 1, 4), Event("OVERFLOW", 1, 5), Event("MARK", 1, 6, measured=9),
          Event("TIMEOUT", 1, 8), Event("EARLY", 1, 8), Event("ABORT", 1, 8), Event("LEVEL", 2, 20),
          Event("MARK", 2, 21, measured=0x123)]
    tr = SimpleNamespace(engines=[SimpleNamespace(events=ev)])
    st = status(tr, 0, img)
    assert st.viol == (1 << 7) | (1 << 2) | (1 << 1) | (1 << 6) | (1 << 3)    # no bit 9 (BUS)
    assert st.first == (1, 1)                        # cycle 8: EARLY (1) beats TIMEOUT (2) and ABORT (6)
    assert (st.irq, st.irq_id, st.err) == (True, 0x123, True)
    quiet = status(SimpleNamespace(engines=[SimpleNamespace(events=[Event("BUS", 0, 1), Event("MARK", 1, 2, measured=9)])]),
                   0, img)
    assert (quiet.viol, quiet.first, quiet.irq, quiet.irq_id, quiet.err) == (0, None, False, 0, False)


# ---------------------------------------------------------------- both of the chip's engines
def _both(img, *more, **kw):
    """The chip's engine 0 plays P0 and its engine 1 P1, a tick behind (isa §4.0); `more` run on
    the model only."""
    specs = [EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, phase=1, engine=1), *more]
    return replay(specs, 0, engine1=1, **kw)


def test_replay_runs_both_engines_on_the_chip():
    """With engine1 the RTL plays two model engines: each has its expected pulses in its own now
    (engine 1's is the tick less 1), and the stimulus is the wire of every engine off the chip."""
    img = _holds()
    rep = _both(img)
    t = rep.trace
    assert rep.chip == (0, 1) and rep.expected == expected(t, 0) and rep.expected1 == expected(t, 1)
    assert [et.cycle_tick[0] for et in t.engines] == [0, 1] and rep.expected1[0] == P(2, ISSUE, 0)
    assert set(rep.stimulus) == {0xFF}   # P0 drives l, from the chip
    specs = [EngineSpec(img, Role.P1), EngineSpec(img, Role.MON, phase=1, engine=1), EngineSpec(img, Role.P0)]
    rep = replay(specs, 0, engine1=1)
    assert rep.stimulus[:7] == [0xFF] * 3 + [0xFE] * 2 + [0xFF] * 2   # P0 off it: test_stimulus_is_the_peer_wire
    rep = replay([EngineSpec(img, Role.P1), EngineSpec(img, Role.P0, phase=1, engine=1)], 0, engine1=1)
    assert any(d[0] == 0 for d in rep.trace.engines[1].drives) and set(rep.stimulus) == {0xFF}   # P0 on engine 1


@pytest.mark.parametrize("spec", [dict(phase=0, engine=1), dict(phase=1, engine=0),
                                  dict(clock=(49, 50), phase=1, engine=1)])
def test_replay_rejects_an_engine_1_not_a_tick_behind(spec):
    """One RUN write starts engine 1 a clk after engine 0, on the same clock (isa §4.0)."""
    img = _holds()
    with pytest.raises(ValueError, match="engine 1"):
        replay([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, **spec)], 0, engine1=1)
    with pytest.raises(ValueError, match="engine 1"):
        replay([EngineSpec(img, Role.P0)], 0, engine1=0)


def test_replay_rejects_engine_0_as_the_chips_engine_1():
    with pytest.raises(ValueError, match="engine 0"):
        replay([EngineSpec(_holds(), Role.P0, engine=1), EngineSpec(_holds(), Role.P1)], 0)


def test_replay_takes_host_words_for_both_engines():
    img = _holds()
    rep = _both(img, tx={0: [1, 2], 1: [3, 4, 5, 6]})
    assert (rep.tx, rep.tx1) == ([1, 2], [3, 4, 5, 6])
    assert [et.tx_left for et in rep.trace.engines] == [2, 4]
    with pytest.raises(ValueError, match="TX_DEPTH"):
        _both(img, tx={1: [1, 2, 3, 4, 5]})


def test_pins_of_both_engines_are_the_chips():
    """architecture §2: uio_oe ORs the engines' drives and uio_out is the NOR of their pull-lows.
    P0 (engine 0) pulls OD line l (pin 0) low on the wire at 3-4; P1 (engine 1) owns PP line m
    (pin 1), idle 1 from its now 1 (tick 2), held 0 from 12, and pulls l low at 14-17."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", "od", owner="shared", idle=1)
    m = d.line("m", owner="b", idle=1)
    p = d.profile("H", nom=4)
    d.hold(ln, 0, owner="a", prof=p)
    d.hold(ln, 1, owner="a", prof=p)
    d.hold(m, 0, owner="b", prof=p)
    d.hold(ln, 0, owner="b", prof=p)
    d.hold(ln, 1, owner="b", prof=p)
    d.halt()
    img = compile_desc(d, check_timing=False)
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, phase=1, engine=1)]).run(200)
    assert pins(t, (0, 1), range(1, 19)) == ([(0, 0), (2, 2)] + [(3, 2)] * 2 + [(2, 2)] * 7 + [(2, 0)] * 2
                                             + [(3, 0)] * 4 + [(2, 0)])


def test_pins_two_pulls_on_one_line_read_0():
    from emu.cosim import _drive
    assert _drive(((0, None, None, 1), (0, 0, None, None))) == (0, 0, None, 1)
    assert _drive(((None, 1),)) == (None, 1)


def test_act_of_both_engines_is_either_running():
    """ACT ORs the engines' running states (architecture §8); engine 1's come a tick later."""
    t = _both(_holds()).trace
    h0, h1 = t.engines[0].halt_cycle, t.engines[1].halt_cycle
    assert h1 + 1 > h0 + 1   # engine 1 runs on past engine 0
    assert act(t, (0, 1), range(-1, h1 + 6)) == [int(2 <= k <= h1 + 2) for k in range(-1, h1 + 6)]


def test_replay_rejects_a_late_word_the_rtl_would_drop():
    """The RTL pushes a cycle before the word enters the model's FIFO, and drops it if the FIFO
    is full then, even while a POP takes a word in that cycle: replay must not accept that tick."""
    from test_system import raw_image
    img = raw_image(lambda d, ln: (d.pop("r0"), d.raw_delay(50), d.pop("r1"), d.pop("r2"), d.pop("r3"),
                                   d.pop("r4"), d.halt()))
    takes = []
    for t in range(1, 6):
        try:
            rep = replay([EngineSpec(img, Role.P1)], 0, tx={0: [1, 2, 3, 4]}, late={0: [(t, 5)]})
            takes.append(t)
            assert rep.trace.engines[0].regs[:5] == [1, 2, 3, 4, 5]
        except ValueError as e:
            assert "entered its TX FIFO" in str(e)
            if t == 3:   # the first POP takes in tick 2, so the model has room at 3; the RTL's push at 2 doesn't
                assert "drops the word" in str(e)
    assert takes == [4, 5]

