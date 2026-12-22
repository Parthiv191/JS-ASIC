"""The quadrature library protocol (emu/protocols/quadrature.py): an encoder stepping A and B
through the Gray sequence for a counter and a monitor, in every role assignment, at 2% drift
both ways, at the shortest step the build takes, and the receivers against waveforms built here
from the encoder's public description, not by the library: nominal, edges at the receivers'
limit with reversals, uneven steps, a missed step (both lines at once), a glitch, a receiver
started mid-move, and edges closer than the limit.

The encoder's host pushes signed step counts; the counter and a monitor push the position after
each move (15 bits, ERR = 0x8000 for a move with an illegal transition). They poll, so they never
go quiescent and every run has a fixed length."""
import functools
import itertools
import random

import pytest

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get
from emu.protocols.quadrature import ERR, need, look, min_step, resync_gap, to_word

from descs import BASE, perm_id, PERMS, SLOW
from simutil import sweep

A, B = 0, 1                                     # line indices: the glitches' wires
Q = dict(step_cycles=40, idle_cycles=400)       # short timing keeps runs fast
ALL = (Role.P0, Role.P1, Role.MON)
FAST = (2551, 10000)                            # 2.04% faster than BASE: with SLOW, 4% apart


def gray(p: int) -> tuple[int, int]:
    """(A, B) at count p: the Gray code of p mod 4, A its low bit, so A leads B counting up."""
    g = (p % 4) ^ (p % 4) >> 1
    return g & 1, g >> 1


def expect(moves, err=()):
    """What the receivers push: the running sum after each non-zero move, mod 2^15, ERR on the
    moves listed."""
    out, pos = [], 0
    for k, m in enumerate(moves):
        if m:
            pos += m
            out.append(pos % (1 << 15) | (ERR if k in err else 0))
    return out


@functools.lru_cache(maxsize=None)
def image(**kw):
    return compile_desc(get("quadrature").build(**kw))


def run(perm, moves, clocks=None, phases=None, ticks=None, glitches=(), **kw):
    kw = {**Q, **kw}
    img = image(**kw)
    s = System([EngineSpec(img, r, clock=(clocks or {}).get(i, (1, 1)), phase=(phases or {}).get(i, 0))
                for i, r in enumerate(perm)], glitches=glitches)
    for i, r in enumerate(perm):
        if r == Role.P0:
            s.host_push(i, [to_word(m) for m in moves])
    if ticks is None:
        scale = 4 if clocks else 1
        gap = resync_gap(kw["idle_cycles"], kw.get("tolerance_ppm", 20000))
        ticks = scale * (sum(abs(m) for m in moves) * kw["step_cycles"] + len(moves) * (gap + 100) + 500)
    return s.run(ticks)


def assert_clean(t, perm, want):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else want), f"engine {i} ({role.name}): {[hex(w) for w in et.rx]}"


# ---------------------------------------------------------------- the words
def test_move_words():
    assert [to_word(m) for m in (0, 1, -1, 32767, -32768, 0x5555)] == [0, 1, 0xFFFF, 0x7FFF, 0x8000, 0x5555]
    for m in (32768, -32769):
        with pytest.raises(ValueError):
            to_word(m)
    assert expect([3, -5, 0, 16390]) == [3, (1 << 15) - 2, 0x4004]


# ---------------------------------------------------------------- roles and drift
MOVES = [1, -1, 7, -12, 0, 4, -4, 2]           # each way from every phase; a 0 word moves nothing


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_quadrature_all_role_permutations(perm):
    t = run(perm, MOVES)
    assert_clean(t, perm, expect(MOVES))


@pytest.mark.parametrize("phase", [0, 3])
@pytest.mark.parametrize("enc_fast", [True, False], ids=["enc-fast", "enc-slow"])
def test_quadrature_drift_at_the_tolerance(enc_fast, phase):
    """The encoder 2% faster or slower than the counter and the monitor, at sub-cycle phases."""
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if enc_fast else {0: SLOW, 1: BASE, 2: BASE}
    moves = [9, -3, 5, -11]
    t = run(ALL, moves, clocks=clocks, phases={1: phase, 2: phase})
    assert_clean(t, ALL, expect(moves))


def test_the_shortest_step_runs_clean_at_2pct():
    """Rule cross-check: the shortest step the build takes at 2% is 12 cycles (the receivers need
    11 of theirs between steps one way, `need()`, and 12 on a clock 4% slower is 11.5), it
    compiles, and long moves both ways run clean at sub-cycle phases (every one with
    TOOLCHAIN_LONG=1) with 2% drift either way, and with the 4% the build allows for: the encoder
    2% fast and the receivers 2% slow, and the other way round."""
    def ok(n):
        try:
            get("quadrature").build(step_cycles=n, idle_cycles=400)
            return True
        except ValueError:
            return False
    s = next(n for n in range(2, 40, 2) if ok(n))
    assert ok(11)                                  # odd counts round up to even
    assert s == 12 == min_step(400) and need(400) == 11
    moves = [60, -60, 3, -1]
    pairs = ((BASE, SLOW), (SLOW, BASE), (FAST, SLOW), (SLOW, FAST))   # (encoder, receivers)
    for (enc, rx), phase in sweep(itertools.product(pairs, range(4)), 2):
        t = run(ALL, moves, clocks={0: enc, 1: rx, 2: rx}, phases={1: phase, 2: (phase + 1) % 4},
                step_cycles=s)
        assert_clean(t, ALL, expect(moves))


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_quadrature_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0, at the shortest step."""
    moves = [5, -9, 2]
    t = run(perm, moves, phases={1: 1}, step_cycles=12)
    assert_clean(t, perm, expect(moves))


def test_a_long_move_wraps_the_15_bit_position():
    """16390 steps forward: the position passes 16383 and reads as 15-bit two's complement."""
    t = run((Role.P0, Role.MON), [16390, -10], step_cycles=12, ticks=16400 * 12 + 2 * 600 + 500)
    assert_clean(t, (Role.P0, Role.MON), [0x4006, 0x3FFC])


def test_a_long_idle_count_adds_a_delay_and_keeps_its_bound():
    """Past 8 × 65535 cycles of idle count the loop gets a RAW DELAY (`look` 32 at 2,000,000), and
    the shortest step grows with it (36 at 2%). At that step, with 2% drift, one move counts
    right with no ERR (read from the registers: the push would come 2 M cycles later)."""
    assert look(2_000_000) == 32 and min_step(2_000_000) == 36
    with pytest.raises(ValueError, match="step_cycles"):
        get("quadrature").build(step_cycles=34, idle_cycles=2_000_000)
    for clocks in ({0: BASE, 1: SLOW}, {0: SLOW, 1: BASE}):
        t = run((Role.P0, Role.MON), [40], clocks=clocks, step_cycles=36, idle_cycles=2_000_000,
                ticks=4 * (40 * 36 + 200))
        r4, r7 = t.engines[1].regs[4], t.engines[1].regs[7]
        assert (r4, r7) == (40, 0), (r4, r7)


# ---------------------------------------------------------------- the wire
def test_the_wire_at_40mhz():
    """The default build (a step every 100 µs, pushed after 1 ms still): every edge 4000 cycles
    after the last in a move, A leading B forward, the levels the Gray code of the count, the
    lines still between moves at least `gap_cycles`, and a monitor pushing each position."""
    moves = [3, -2]
    kw = dict(step_cycles=4000, idle_cycles=40000)
    gap = resync_gap(40000)
    t = run((Role.P0, Role.MON), moves, ticks=5 * 4000 + 2 * gap + 2000, **kw)
    assert_clean(t, (Role.P0, Role.MON), expect(moves))
    # undriven lines read 1 before the encoder's start-up drive puts both low at tick 1: with
    # pull-ups the wire makes an illegal transition at RUN (the module's docstring)
    assert t.wire_edges[A][0] == t.wire_edges[B][0] == 1
    edges = sorted((x, ln) for ln in (A, B) for x in t.wire_edges[ln] if x > 1)
    assert len(edges) == 5
    times = [x for x, _ in edges]
    assert [b - a for a, b in zip(times[:3], times[1:3])] == [4000, 4000]
    assert times[4] - times[3] == 4000
    assert gap <= times[3] - times[2] <= gap + 12
    p, levels = 0, {A: 0, B: 0}
    for (x, ln), step in zip(edges, (1, 1, 1, -1, -1)):
        p += step
        levels[ln] ^= 1
        assert (levels[A], levels[B]) == gray(p), (x, ln, p)
    assert [ln for _, ln in edges] == [A, B, A, A, B]


@pytest.mark.parametrize("perm", [ALL, (Role.MON, Role.P1, Role.P0)], ids=perm_id)
def test_lines_idle_high(perm):
    """`idle=1`: the lines rest high (phase 2), so the start-up drive makes no edge where they are
    pulled up; the receivers count from 0 there."""
    moves = [5, -9, 2]
    t = run(perm, moves, idle=1)
    assert_clean(t, perm, expect(moves))
    first = min(t.wire_edges[A][0], t.wire_edges[B][0])
    assert first > 10 and t.wire_edges[A][0] < t.wire_edges[B][0]   # the first step: A falls, phase 3
    with pytest.raises(ValueError, match="idle 2"):
        get("quadrature").build(idle=2)


def test_the_host_running_dry():
    """With no word waiting the encoder waits in its POP with the lines still; the counter pushes
    each move's position once and nothing while it waits, however long."""
    img = image(**Q)
    s = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1)])
    s.host_push(0, [to_word(4)])
    s.host_push(0, [to_word(-6)], at_tick=8000)
    t = s.run(14000)
    assert not t.engines[1].events and t.engines[1].rx == expect([4, -6])
    assert all(x < 1000 or 8000 <= x < 9000 for ln in (A, B) for x in t.wire_edges[ln])


def test_bad_builds_are_refused():
    get("quadrature").build(**Q)
    with pytest.raises(ValueError, match="step_cycles 10"):
        get("quadrature").build(step_cycles=10, idle_cycles=400)
    assert min_step(400, 0) == 12                     # 11 cycles, rounded up to even
    with pytest.raises(ValueError, match="idle_cycles"):
        get("quadrature").build(step_cycles=400, idle_cycles=400)
    least = resync_gap(400)
    get("quadrature").build(gap_cycles=least, **Q)
    with pytest.raises(ValueError, match="gap_cycles"):
        get("quadrature").build(gap_cycles=least - 2, **Q)


def test_the_default_build_compiles():
    compile_desc(get("quadrature").build())
    compile_desc(get("quadrature").build(tolerance_ppm=0))


# ---------------------------------------------------------------- waveforms built here
TPC = 4                                         # ticks per receiver cycle


def waveform(steps, start=400):
    """Forced levels for both lines from `steps`, a list of (cycles since the last change, steps
    added to the count: ±1, or more at once): each line's level is the Gray code of the count.
    Returns the glitches (covering every tick) and the end tick."""
    t, p = start * TPC, 0
    lev = {A: [(0, 0)], B: [(0, 0)]}           # (tick, level) changes per line
    for dt, step in steps:
        t += round(dt * TPC)
        p += step
        a, b = gray(p)
        for ln, v in ((A, a), (B, b)):
            if lev[ln][-1][1] != v:
                lev[ln].append((t, v))
    end = t + 3000 * TPC
    gl = []
    for ln, ch in lev.items():
        for (t0, v), (t1, _) in zip(ch, ch[1:] + [(end, None)]):
            gl.append(Glitch(ln, t0, t1 - t0, v))
    return gl, end


def moves_to_steps(moves, every, pause=1500, rng=None):
    """(dt, step) for each step of each move, `every` cycles apart (or `every()` drawn), moves
    `pause` cycles apart."""
    out = []
    for m in moves:
        for k in range(abs(m)):
            dt = every() if callable(every) else every
            out.append((pause if k == 0 else dt, 1 if m > 0 else -1))
    return out


def receive(glitches, end, clock=(1, TPC), phase=0, roles=(Role.P1, Role.MON), **kw):
    img = image(**{**Q, **kw})
    return System([EngineSpec(img, r, clock=clock, phase=phase) for r in roles], glitches=glitches).run(end)


CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


def assert_rx(t, want):
    for et in t.engines:
        assert not et.events and et.rx == want, f"{et.role.name}: {[hex(w) for w in et.rx]}"


def test_a_waveform_built_here():
    """Moves stepped every 100 cycles, the receivers' clock nominal or 2% off either way."""
    moves = [5, -3, 12, -20, 1, 2]
    g, end = waveform(moves_to_steps(moves, 100))
    for clock, phase in sweep(CLOCKS, 1):
        assert_rx(receive(g, end, clock, phase), expect(moves))


def walk(seed, dt, n=3, k=30):
    """`n` moves of `k` steps each drawn ±1 (reversals on either line as fast as steps), `dt`
    cycles apart, and what the receivers push: the running count after each move."""
    rng = random.Random(seed)
    moves = [[rng.choice((1, -1)) for _ in range(k)] for _ in range(n)]
    steps = [(1500 if j == 0 else dt, s) for mv in moves for j, s in enumerate(mv)]
    return steps, [p % (1 << 15) for p in itertools.accumulate(sum(mv) for mv in moves)]


@pytest.mark.parametrize("phase", range(TPC))
def test_edges_at_the_receivers_limit(phase):
    """Steps one way `need()` (11) receiver cycles apart, and edges with reversals drawn per step
    `need(reversals=True)` (12) apart, at each sub-cycle phase: each push is the count so far."""
    assert (need(400), need(400, reversals=True)) == (11, 12)
    moves = [30, -30, 7, -2]
    g, end = waveform(moves_to_steps(moves, need(400)))
    assert_rx(receive(g, end, phase=phase), expect(moves))
    steps, want = walk(phase, need(400, reversals=True))
    g, end = waveform(steps)
    assert_rx(receive(g, end, phase=phase), want)


def test_uneven_steps():
    """An encoder turned by hand: steps 11 to 300 cycles apart, drawn, and pauses between moves."""
    rng = random.Random(3)
    moves = [7, -15, 4, -1, 22]
    g, end = waveform(moves_to_steps(moves, lambda: rng.randrange(11, 301)))
    assert_rx(receive(g, end), expect(moves))


@pytest.mark.parametrize("phase", range(0, TPC, 2))
def test_a_missed_step_sets_err_and_counts_the_last_way(phase):
    """Two steps at once (both lines change: a step the encoder made too fast to see) in the
    middle of a forward move and of a backward one: the receivers flag ERR on that move and count
    the two steps the way the move was going, so the positions stay right; the next move is clean."""
    steps = moves_to_steps([6], 50) + [(50, 2)] + [(50, 1)] * 3            # 11 forward
    steps += [(1500, -1)] + [(50, -1)] * 4 + [(50, -2)] + [(50, -1)]      # 8 back
    steps += moves_to_steps([3], 50)
    g, end = waveform(steps)
    t = receive(g, end, phase=phase)
    assert_rx(t, expect([11, -8, 3], err=(0, 1)))


def test_a_glitch_counts_a_step_and_back():
    """A 20-cycle pulse on A while the lines are still: seen, it counts a step and its return, and
    the receivers push the same position again when the lines are still once more."""
    steps = moves_to_steps([4], 60)
    g, end = waveform(steps)
    at = end - 2000 * TPC
    # phase 0 at 4 steps: A low; a forced high on top of the waveform's
    t = receive(g + [Glitch(A, at, 20 * TPC, 1)], end)
    assert_rx(t, [4, 4])


@pytest.mark.parametrize("late", [3, 9])
def test_a_receiver_started_mid_move_counts_from_where_it_starts(late):
    """The receivers start after `late` steps of a 12-step move: they take the phase they find as 0
    and count the rest of the move, then the next ones."""
    moves = [12, -5, 2]
    steps = moves_to_steps(moves, 100)
    g, end = waveform(steps)
    at = (400 + 1500 + (late - 1) * 100 + 50) * TPC
    t = receive(g, end, phase=at)
    assert_rx(t, expect([12 - late, -5, 2]))


@pytest.mark.parametrize("case", ["after-a-forward-move", "before-any-step"])
def test_an_illegal_transition_at_a_reversal_is_4_off(case):
    """The documented limit: two steps at once are counted the last step's way, forward before
    any step since RUN. A backward move whose first change is both lines, after a forward move or
    as the run's first change, is counted 2 forward: ERR, and the count 4 off from then on."""
    pre = moves_to_steps([3], 100) if case == "after-a-forward-move" else []
    steps = pre + [(1500, -2)] + [(100, -1)] * 2 + moves_to_steps([1], 100)
    g, end = waveform(steps)
    true = len(pre) - 4                            # where the backward move really ends
    want = ([3] if pre else []) + [(true + 4) % (1 << 15) | ERR, (true + 4 + 1) % (1 << 15)]
    assert_rx(receive(g, end), want)


def test_three_steps_at_once_count_one_the_wrong_way():
    """The documented limit: three steps between two looks (here at once: A goes up and back, B
    changes) look like one step back: the count is 4 off, with no ERR."""
    steps = moves_to_steps([4], 100) + [(1500, 3)] + moves_to_steps([2], 100)
    g, end = waveform(steps)
    assert_rx(receive(g, end), [4, 3, 5])


@pytest.mark.xfail(strict=True, reason="documented limit (quadrature.py): steps closer than need() "
                                       "(11 receiver cycles) can fall into a handler's check or two to a look")
def test_steps_closer_than_the_limit_misread():
    for phase in range(TPC):
        moves = [40, -40]
        g, end = waveform(moves_to_steps(moves, need(400) - 1))
        assert_rx(receive(g, end, phase=phase), expect(moves))


@pytest.mark.xfail(strict=True, reason="documented limit (quadrature.py): with reversals, edges closer "
                                       "than need(reversals=True) (12 receiver cycles) can misread")
def test_reversals_closer_than_the_limit_misread():
    for phase in range(TPC):
        steps, want = walk(phase, need(400, reversals=True) - 1)
        g, end = waveform(steps)
        assert_rx(receive(g, end, phase=phase), want)
