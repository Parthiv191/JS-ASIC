"""The Microwire library protocol (emu/protocols/microwire.py): a 93Cxx EEPROM and its controller
in every role assignment, at 2% drift, decoded off the wire as the datasheet says a 93C46 and its
controller sample it (DI on SK's rise, DO on SK's fall), and against a held-out controller that
clocks each instruction without a pause.

The controller's host pushes per instruction the instruction word (start bit, opcode, address)
and a WRITE's or WRAL's data word. The controller pushes the word it read; the EEPROM the
instruction word and any written word; a monitor the instruction word and any data word."""
import bisect
import random

import pytest

from emu import sigrok
from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import EDGE_LAT, INF, Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.microwire import (BUSY, DEFAULT_VALUES, HAS_DATA, POLLS, build, host_words, instr,
                                     status_bits)

from descs import BASE, perm_id, PERMS, shortest, SLOW

ALL = (Role.P0, Role.P1, Role.MON)
CS, SK, DI, DO = range(4)                   # line indices
H = get("microwire").defaults["half_cycles"]
SHORTEST = {20000: 11, 0: 10}               # the shortest half periods the compiler accepts
READY_HOLD = 16         # CS high after DO rises that a monitor needs to see ready (the EEPROM: none)
CS_LOW = {"read": 27, "write": 17, "wral": 17, "erase": 15, "eral": 15, "ewen": 15}   # CS low the EEPROM needs


def mixed(n=10, seed=1, A=6):
    """(op, addr, data) instructions: every kind, the first and last addresses, then random."""
    rng = random.Random(seed)
    top = (1 << A) - 1
    out = [("ewen", 0, None), ("read", 0, None), ("read", top, None), ("write", top, 0xFFFF),
           ("write", 0, 0x0000), ("erase", top, None), ("eral", 0, None), ("wral", 0, 0x8001),
           ("ewds", 0, None)]
    ops = ["read", "read", "write", "erase", "ewen", "ewds", "eral", "wral"]
    for _ in range(n):
        op = rng.choice(ops)
        out.append((op, rng.randrange(top + 1), rng.randrange(1 << 16) if op in HAS_DATA else None))
    return out


def words_of(ins, A=6):
    return [w for op, a, v in ins for w in host_words(op, a, v, A)]


def rx_of(role, ins, values=DEFAULT_VALUES, A=6, present=True):
    out = []
    for op, a, v in ins:
        w = instr(op, a, A)
        if op == "read":
            data = values[(w & ((1 << A) - 1)) % len(values)] if present else 0xFFFF
            out += {Role.P0: [data], Role.P1: [w], Role.MON: [w, data]}[role]
        else:
            more = [v] if op in HAS_DATA else []
            out += {Role.P0: [], Role.P1: [w] + more, Role.MON: [w] + more}[role]
    return out


def assert_clean(t, perm, ins, values=DEFAULT_VALUES, A=6):
    assert t.quiescent
    assert not t.contention
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == rx_of(role, ins, values, A), f"engine {i} ({role.name})"


def run(ins, perm=ALL, A=6, **kw):
    params = {k: kw.pop(k) for k in ("half_cycles", "values", "busy_cycles", "cs_cycles", "tolerance_ppm") if k in kw}
    return run_roles(build(addr_bits=A, **params), perm, {"ctl": words_of(ins, A)}, **kw)


# ---------------------------------------------------------------- the wire, decoded independently
def wire(t):
    """Per line, a function tick -> level, from the trace's wire edges."""
    out = []
    for name, ch in sigrok.levels(t).items():
        ticks = [c[0] for c in ch]
        out.append(lambda x, ch=ch, ticks=ticks: ch[bisect.bisect_right(ticks, x) - 1][1])
    return out


def edges(t, line, to):
    """Ticks where `line` changes to `to` (the start-up drive at tick 1 included)."""
    lv = sigrok.levels(t)[t.lines[line].name]
    return [tk for tk, v in lv[1:] if v == to]


def windows(t):
    """(rise, fall) of every CS-high window."""
    return list(zip(edges(t, CS, 1), edges(t, CS, 0)[1:] if edges(t, CS, 0)[:1] == [1] else edges(t, CS, 0)))


def decode(t, A=6):
    """Per CS window: ('frame', DI at each SK rise, DO at each SK fall), or ('status', DO's edges)."""
    lv = wire(t)
    rises, falls = edges(t, SK, 1), edges(t, SK, 0)
    out = []
    for r, f in windows(t):
        sr = [x for x in rises if r < x < f]
        sf = [x for x in falls if r < x < f]
        if sr:
            out.append(("frame", [lv[DI](x) for x in sr], [lv[DO](x) for x in sf]))
        else:
            out.append(("status", [(tk - r, v) for tk, v in sigrok.levels(t)["do"] if r < tk < f]))
    return out


def bits(v, n):
    return [(v >> (n - 1 - k)) & 1 for k in range(n)]


def expected_wire(ins, values=DEFAULT_VALUES, A=6, busy=200):
    """What a 93C46's datasheet says goes on the wire, built from the instructions alone."""
    out = []
    for op, a, v in ins:
        w = instr(op, a, A)
        di = bits(w, 3 + A)
        if op == "read":
            data = values[(w & ((1 << A) - 1)) % len(values)]
            out.append(("read", di, [0] + bits(data, 16)))
        else:
            out.append((op, di + (bits(v, 16) if op in HAS_DATA else []), None))
            if op in BUSY:
                out.append(("status", ready_at(busy)))
    return out


def ready_at(busy):
    """DO's edges in a status window with our EEPROM: low from CS's rise (it pulled DO low after
    the instruction), high after `bits` status bits of `poll` cycles, the first 10 cycles in."""
    poll, bits = status_bits(busy)
    return [(10 + bits * poll, 1)] if bits else []


def assert_wire(t, ins, values=DEFAULT_VALUES, A=6, busy=200):
    got = decode(t, A)
    want = expected_wire(ins, values, A, busy)
    assert len(got) == len(want)
    for g, w in zip(got, want):
        if w[0] == "status":
            assert g == w
        elif w[0] == "read":
            assert g[0] == "frame" and g[1][:3 + A] == w[1], w
            assert g[2][2 + A:] == w[2], w          # the dummy in A0's bit, then the word
            assert len(g[1]) == 3 + A + 16
        else:
            assert g[0] == "frame" and g[1] == w[1], w
            assert set(g[2]) == {1}                 # DO stays high


# ---------------------------------------------------------------- roles, drift, data
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_all_role_permutations(perm):
    ins = mixed()
    t = run(ins, perm)
    assert_clean(t, perm, ins)
    assert_wire(t, ins)


@pytest.mark.parametrize("A", [6, 8, 10])
@pytest.mark.parametrize("values", [(0x1234,), (0x0000, 0xFFFF), DEFAULT_VALUES], ids=["1", "2", "4"])
def test_address_widths_and_contents(A, values):
    """93C46 (6 address bits), 93C56/66 (8), 93C76/86 (10); 1, 2 and 4 words of contents, served
    at every address, the first and last included."""
    top = (1 << A) - 1
    ins = [("read", a, None) for a in (0, 1, 2, 3, top - 1, top)] + mixed(4, seed=A, A=A)
    t = run(ins, A=A, values=values)
    assert_clean(t, ALL, ins, values, A)
    assert_wire(t, ins, values, A)


def test_all_zero_and_all_one_words_and_addresses():
    values = (0x0000, 0xFFFF)
    ins = [("read", 0, None), ("read", 63, None), ("write", 0, 0x0000), ("write", 63, 0xFFFF),
           ("wral", 0, 0xFFFF), ("wral", 0, 0x0000), ("erase", 0, None), ("erase", 63, None)]
    t = run(ins, values=values)
    assert_clean(t, ALL, ins, values)
    assert_wire(t, ins, values)


@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
@pytest.mark.parametrize("phase", range(4))
def test_drift_2pct(ctl_fast, phase):
    ins = mixed(6, seed=phase)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run(ins, clocks=clocks, phases={1: phase, 2: 3 - phase})
    assert_clean(t, ALL, ins)


@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_the_shortest_half_period_runs_clean_at_2pct(ctl_fast):
    """The rule cross-check (verification.md): the compiler's shortest half period at 2% runs
    clean with the full drift, out of phase."""
    for ppm, want in SHORTEST.items():
        assert shortest(lambda h: build(half_cycles=h, tolerance_ppm=ppm), 2, 64, "half period") == want
    ins = mixed(6, seed=5)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run(ins, half_cycles=SHORTEST[20000], clocks=clocks, phases={1: 2, 2: 1})
    assert_clean(t, ALL, ins)


def test_on_chip_engine_1_one_clk_behind():
    ins = mixed(4)
    for perm in [(Role.P0, Role.P1), (Role.P1, Role.P0)]:
        t = run(ins, perm, half_cycles=SHORTEST[20000], phases={1: 1})
        assert_clean(t, perm, ins)


def test_no_eeprom_reads_ones():
    """No EEPROM on the bus: DO undriven reads the pull-up, so the controller reads 0xFFFF."""
    ins = [("read", 5, None), ("read", 6, None)]
    t = run(ins, (Role.P0, Role.MON))
    assert t.engines[0].rx == [0xFFFF, 0xFFFF]
    assert t.engines[1].rx == [instr("read", 5), 0xFFFF, instr("read", 6), 0xFFFF]


# ---------------------------------------------------------------- the wire, bit by bit
def test_read_bit_timing_on_the_wire():
    """DI changes only with SK low and holds through each rise; DO changes EDGE_LAT cycles after
    SK's rise; SK's high half is H, its low half at least H (the controller's work between steps
    stretches it); the dummy 0 is on DO from before A0's rise until the word's first bit."""
    values = (0x8001,)                         # D15 = 1: DO rises out of the dummy
    t = run([("read", 0x2A, None)], values=values)
    (r, f), = windows(t)
    rises = [x for x in edges(t, SK, 1) if r < x < f]
    falls = [x for x in edges(t, SK, 0) if r < x < f]
    assert len(rises) == len(falls) == 3 + 6 + 16
    assert all(b - a == H for a, b in zip(rises, falls))
    assert all(b - a >= H for a, b in zip(falls, rises[1:]))
    lv = wire(t)
    for x in edges(t, DI, 0) + edges(t, DI, 1):
        if r < x < f:
            assert lv[SK](x) == 0 and lv[SK](x + H - 1) == 0      # with SK low, H before the next rise
    a0 = rises[8]
    do_edges = [x for x in t.wire_edges[DO]]
    assert falls[7] < do_edges[0] < a0                       # the dummy: after A1's fall, before A0's rise
    assert do_edges[1] == rises[9] + EDGE_LAT                # D15 = 1, EDGE_LAT after its rise
    assert do_edges[2] == rises[10] + EDGE_LAT               # D14 = 0
    assert do_edges[3] == rises[24] + EDGE_LAT               # D0 = 1
    assert len(do_edges) == 4                                 # DO ends high: nothing at CS's fall


def test_do_returns_high_when_cs_falls():
    """A READ that ends on a 0: the EEPROM sets DO back to 1 once CS is low."""
    t = run([("read", 0, None)], values=(0x0000,))
    (r, f), = windows(t)
    fall, rise = t.wire_edges[DO]
    assert fall < r + 10 * 2 * H and f < rise <= f + CS_LOW["read"]


def test_do_is_low_from_a_writes_cs_fall_until_ready():
    t = run([("write", 1, 0x1234)])
    (r0, f0), (r1, f1) = windows(t)
    fall, rise = t.wire_edges[DO]
    assert f0 < fall < r1 and rise - r1 == ready_at(200)[0][0]


def test_cs_timing():
    """CS rise to the first SK rise: H at least (the start bit goes out with CS); the last SK
    fall to CS's fall: H; CS low between instructions: `cs_cycles` at least. The status check:
    DO is low from the WRITE's CS fall (so from the status CS rise: busy at once), rises after
    the busy status bits, and CS falls H after the first high bit ends."""
    ins = [("read", 1, None), ("write", 2, 0x1234), ("ewen", 0, None)]
    t = run(ins, cs_cycles=40, busy_cycles=300)
    win = windows(t)
    assert len(win) == 4
    rises, falls = edges(t, SK, 1), edges(t, SK, 0)
    for r, f in (win[0], win[1], win[3]):
        assert min(x for x in rises if x > r) - r >= H
        assert f - max(x for x in falls if x < f) == H
    for (_, f), (r, _) in zip(win, win[1:]):
        assert r - f >= 40
    r, f = win[2]
    poll, bits = status_bits(300)
    assert (poll, bits) == (28, 11)
    lv = wire(t)
    assert lv[DO](r) == 0 and lv[DO](win[1][1] - 1) == 1
    assert [x - r for x in t.wire_edges[DO] if r < x < f] == [10 + bits * poll]
    assert f - (r + 10 + (bits + 1) * poll) == H


@pytest.mark.parametrize("op", sorted(CS_LOW))
def test_cs_low_the_eeprom_needs(op):
    """CS forced high early, as a controller that keeps CS low only so long: after an
    instruction's last CS fall the EEPROM and a monitor need CS_LOW cycles (their pushes) to take
    the next READ clean; one cycle less and they miss it. A 93C46 needs 10 (250 ns)."""
    first = {"read": ("read", 3, None), "write": ("write", 1, 0x00FF), "wral": ("wral", 0, 0xFF00),
             "erase": ("erase", 9, None), "eral": ("eral", 0, None), "ewen": ("ewen", 0, None)}[op]
    ins = [first, ("read", 2, None)]
    t0 = run(ins)
    rise = edges(t0, CS, 1)[-1]
    fall = max(x for x in edges(t0, CS, 0) if x < rise)
    need = CS_LOW[op]
    for low, clean in ((need, True), (need - 1, False)):
        t = run(ins, glitches=[Glitch(CS, fall + low, rise - fall - low + 1, 1)], max_ticks=40_000)
        got = [t.engines[i].rx == rx_of(r, ins) for i, r in ((1, Role.P1), (2, Role.MON))]
        assert got == [clean, clean], (low, [e.rx for e in t.engines])


# ---------------------------------------------------------------- a held-out controller
def held_out(ins, A=6, half=H, zeros=0, ppm=20000, status=True, gap_cycles=200, ready_hold=READY_HOLD):
    """A controller written apart from the library's: each instruction in one XFER (leading 0s,
    the start bit, opcode, address), a WRITE's data in the next, a READ's word in the next on the
    DO lane, so SK runs without a pause from the first bit to the last. Reads and writes only."""
    d = Description("mw_ctl", parties=("ctl", "eeprom"), tolerance_ppm=ppm)
    cs = d.line("cs", owner="ctl", idle=0)
    sk = d.line("sk", owner="ctl", idle=0)
    di = d.line("di", owner="ctl", idle=0)
    do = d.line("do", owner="eeprom", idle=1)
    din = d.lane("DI", di, clk=sk, cpol=0, cpha=0)
    dout = d.lane("DO", do, clk=sk, cpol=0, cpha=1)
    p = d.profile("HALF", nom=half, min=0, max=INF)
    gap = d.profile("GAP", nom=gap_cycles, min=0, max=INF)
    d.label("top")
    for op, a, v in ins:
        d.li("r0", instr(op, a, A))
        if op == "write":
            d.li("r1", v)
        d.cond("rise", cs, owner="ctl", prof=gap)
        d.xfer(zeros + 3 + A, din, owner="ctl", prof=p, src="r0", dst="discard", msb_first=True)
        if op == "read":
            d.xfer(16, dout, owner="eeprom", prof=p, src="ones", dst="fifo", msb_first=True)
        else:
            d.xfer(16, din, owner="ctl", prof=p, src="r1", msb_first=True)
        d.cond("fall", cs, owner="ctl", prof=p)
        if op == "write" and status:                         # the status check
            with d.only("eeprom"):                           # (this image's EEPROM role never runs)
                d.raw_set(do, 0)
            d.cond("rise", cs, owner="ctl", prof=gap)    # DO is low (busy) already: wait for it to rise
            d.cond("rise", do, owner="eeprom", prof=gap)
            d.cond("fall", cs, owner="ctl", prof=d.profile("HOLD", nom=ready_hold, min=0, max=INF))
    d.halt()
    return d


@pytest.mark.parametrize("zeros", [0, 1, 4])
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_held_out_controller_without_pauses(zeros, ctl_fast):
    """At the shortest half period, 2% drift, and with leading 0s before the start bit (a 93Cxx
    skips them): the EEPROM keeps up with a clock that never pauses."""
    ins = [("read", 0, None), ("read", 63, None), ("write", 5, 0xA55A), ("read", 0x2A, None), ("read", 3, None)]
    hs = SHORTEST[20000]
    ctl = compile_desc(held_out(ins, half=hs, zeros=zeros))
    lib = compile_desc(build(half_cycles=hs))
    clocks = (BASE, SLOW, SLOW) if ctl_fast else (SLOW, BASE, BASE)
    s = System([EngineSpec(ctl, Role.P0, clock=clocks[0]), EngineSpec(lib, Role.P1, clock=clocks[1], phase=1),
                EngineSpec(lib, Role.MON, clock=clocks[2], phase=3)])
    t = s.run(400_000)
    assert not t.contention
    assert t.engines[0].rx == rx_of(Role.P0, ins)
    for i, role in ((1, Role.P1), (2, Role.MON)):
        assert not t.engines[i].events, t.engines[i].events
        assert t.engines[i].rx == rx_of(role, ins), role


# ---------------------------------------------------------------- the status check without our EEPROM
def status_rise(ins):
    return windows(run(ins))[1][0]


def test_no_busy_is_ready_and_the_next_instruction_goes_out():
    """A 93Cxx that starts no write (write-disabled, or the write already done) leaves DO high in
    the status check, as does no EEPROM: the controller takes that as ready, the next READ goes
    out and every role decodes it. (A wait for the busy edge hung the controller: review.)"""
    ins = [("write", 1, 0x1234), ("read", 2, None), ("erase", 7, None), ("wral", 0, 0x00FF), ("read", 3, None)]
    t = run(ins, (Role.P0, Role.MON))
    assert t.quiescent and not t.engines[0].events and not t.engines[1].events
    assert t.engines[0].tx_left == 0
    assert t.engines[0].rx == rx_of(Role.P0, ins, present=False)
    assert t.engines[1].rx == rx_of(Role.MON, ins, present=False)
    got = decode(t)
    assert [g[0] for g in got] == ["frame", "status", "frame", "frame", "status", "frame", "status", "frame"]
    assert all(g[1] == [] for g in got if g[0] == "status")


NO_EEPROM = (Role.P0, Role.MON)
FIRST_SAMPLE = 20       # the last busy start the first status bit sees, after the status CS rise


def forced_busy(start, length, ins=(("write", 1, 0x1234), ("read", 2, None))):
    """No EEPROM, and DO forced low from `start` cycles after the status CS rise for `length`: a
    real part's busy. Returns the trace and that CS rise."""
    ins = list(ins)
    r = status_rise(ins)
    t = run(ins, NO_EEPROM, glitches=[Glitch(DO, r + start, length, 0)], max_ticks=400_000)
    return t, r, ins


def assert_carries_on(t, ins, r, ready):
    """No role wedges: every word went out and back, nothing logged, and the READ after the
    status check started only once DO was high (its word is the pull-up's 0xFFFF)."""
    assert t.quiescent and t.engines[0].tx_left == 0
    for i, role in enumerate(NO_EEPROM):
        assert not t.engines[i].events
        assert t.engines[i].rx == rx_of(role, ins, present=False), role
    assert windows(t)[-1][0] > ready


@pytest.mark.parametrize("k", range(1, FIRST_SAMPLE + 1))
def test_an_early_busy_is_seen(k):
    """A real part that pulls DO low k cycles after the status CS rise (tSV is 10): seen by the
    first status bit, up to FIRST_SAMPLE cycles; the controller polls until DO is high."""
    t, r, ins = forced_busy(k, 300)
    assert_carries_on(t, ins, r, r + k + 300)


def test_a_busy_starting_after_the_first_status_bit_is_missed():
    """FIRST_SAMPLE + 1: the first bit reads ready, CS falls, and the READ goes out while DO is
    still forced low, so it reads 0x0000. A 93Cxx shows busy within tSV (10 cycles)."""
    t, r, ins = forced_busy(FIRST_SAMPLE + 1, 3000)
    assert t.engines[0].rx == [0x0000] and t.engines[0].tx_left == 0
    assert windows(t)[1][1] - r == 10 + 20 + H                  # one status bit, then CS falls


@pytest.mark.parametrize("end", range(10, 31))
def test_busy_ending_anywhere_near_the_first_status_bits(end):
    """Busy from +2 ending at every offset across the first two status bits (the old edge wait
    hung for ends of +16 to +18: review): every role carries on."""
    t, r, ins = forced_busy(2, end - 2)
    assert_carries_on(t, ins, r, r + end)


@pytest.mark.parametrize("length", [239, 240, 241, 3000, 100_000])
def test_long_busies_poll_again(length):
    """A busy longer than the POLLS status bits (240 cycles): CS low and high again, and poll
    again, as often as it takes; then the next instruction goes out."""
    t, r, ins = forced_busy(2, length)
    assert_carries_on(t, ins, r, r + 2 + length)
    assert POLLS * 20 == 240


def test_cs_high_after_ready():
    """A controller that drops CS soon after DO rises: the EEPROM is back at once (it sent the
    ready bit), but a monitor samples each status bit mid-bit and needs CS high READY_HOLD cycles
    after the rise; 4 fewer and it misses the CS fall and the next instruction."""
    ins = [("read", 0, None), ("write", 5, 0xA55A), ("read", 0x2A, None)]
    lib = compile_desc(build(half_cycles=SHORTEST[20000]))
    for hold, mon_clean in ((1, False), (READY_HOLD - 4, False), (READY_HOLD, True)):
        ctl = compile_desc(held_out(ins, half=SHORTEST[20000], ready_hold=hold))
        engines = [EngineSpec(ctl, Role.P0), EngineSpec(lib, Role.P1, phase=1), EngineSpec(lib, Role.MON, phase=2)]
        t = System(engines).run(400_000)
        assert t.engines[1].rx == rx_of(Role.P1, ins)
        assert (t.engines[2].rx == rx_of(Role.MON, ins)) == mon_clean, hold


# ---------------------------------------------------------------- builds and host words

@pytest.mark.parametrize("kw", [dict(addr_bits=5), dict(addr_bits=11), dict(values=()), dict(values=(1, 2, 3)),
                                dict(values=(1 << 16,)), dict(values=(-1,)), dict(busy_cycles=-1),
                                dict(busy_cycles=(POLLS - 1) * 0xFFFE + 1), dict(cs_cycles=0)], ids=str)
def test_bad_builds_are_refused(kw):
    with pytest.raises(ValueError):
        build(**kw)


def test_the_compiler_refuses_a_half_period_too_short():
    from descs import diags
    assert any(rule == "T5-watch" for rule, _ in diags(build(half_cycles=SHORTEST[20000] - 1)))


@pytest.mark.parametrize("busy", [0, 1, 220, 221, (POLLS - 1) * 0xFFFE])
def test_busy_times(busy):
    """busy_cycles rounds up to whole status bits: 0 shows ready at once, the longest (18 ms, past
    a 93C46's 6 ms tWC) compiles. Clean at 2% drift."""
    ins = [("write", 1, 0x1234), ("read", 2, None)]
    if busy > 100_000:
        compile_desc(build(busy_cycles=busy))
        return
    t = run(ins, busy_cycles=busy, clocks={0: BASE, 1: SLOW, 2: SLOW}, phases={1: 1, 2: 2})
    assert_clean(t, ALL, ins)
    assert decode(run(ins, busy_cycles=busy))[1] == ("status", ready_at(busy))


def test_host_words():
    assert instr("read", 5) == 0x185
    assert instr("write", 3) == 0b1_01_000011 and instr("erase", 63) == 0b1_11_111111
    assert instr("ewen", 0) == 0b1_00_110000 and instr("ewds", 0) == 0b1_00_000000
    assert instr("eral", 0) == 0b1_00_100000 and instr("wral", 0) == 0b1_00_010000
    assert instr("read", 0xFF, addr_bits=8) == 0b1_10_11111111
    assert host_words("write", 3, 0xBEEF) == [instr("write", 3), 0xBEEF]
    for bad in (lambda: host_words("read", 0, 1), lambda: host_words("write", 0), lambda: instr("read", 64)):
        with pytest.raises(ValueError):
            bad()


# ---------------------------------------------------------------- limits, pinned
def test_do_is_push_pull_and_always_driven():
    """Not high impedance with CS low (module docstring): a 93Cxx's DO is."""
    line = build().lines[DO]
    assert (line.kind, line.gated) == ("pp", False)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="the EEPROM keeps no written word: it serves `values`")
def test_limit_a_written_word_reads_back():
    ins = [("ewen", 0, None), ("write", 1, 0x1234), ("read", 1, None)]
    assert run(ins).engines[0].rx == [0x1234]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="EWEN/EWDS aren't tracked: a WRITE after EWDS still shows busy")
def test_limit_a_write_while_disabled_shows_ready_at_once():
    ins = [("ewds", 0, None), ("write", 1, 0x1234)]
    t = run(ins)
    assert decode(t)[-1] == ("status", [])


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="the dummy 0 comes half a bit early, from A1's fall")
def test_limit_the_dummy_comes_at_a0s_rise():
    t = run([("read", 0, None)], values=(0x8000,))
    rises = edges(t, SK, 1)
    assert t.wire_edges[DO][0] >= rises[8]


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="no bus detector: CS falling mid-instruction isn't seen")
def test_limit_cs_low_mid_instruction_cancels_it():
    """CS dropped for a while in a WRITE's address: a 93Cxx drops the instruction, and the
    controller's next READ is the only instruction its host sees."""
    ins = [("write", 1, 0x1234), ("read", 2, None)]
    t0 = run(ins)
    r, _ = windows(t0)[0]
    t = run(ins, glitches=[Glitch(CS, r + 6 * H, 4 * H, 0)], max_ticks=40_000)
    assert t.engines[1].rx == [instr("read", 2)]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="a controller that waits out the write with CS low loses the next instruction")
def test_limit_a_controller_that_skips_the_status_check():
    """A held-out controller that waits 1 ms with CS low after a WRITE, as a 93C46's tWC asks,
    instead of polling: the EEPROM takes the READ's CS rise as the status check and holds DO low
    (busy, 1 ms here) through it, so the READ returns 0x0000, not the word."""
    ins = [("write", 1, 0x1234), ("read", 2, None)]
    ctl = compile_desc(held_out(ins, status=False, gap_cycles=40_000))
    lib = compile_desc(build(busy_cycles=40_000))
    s = System([EngineSpec(ctl, Role.P0), EngineSpec(lib, Role.P1, phase=1)])
    t = s.run(400_000)
    assert t.engines[0].rx == rx_of(Role.P0, ins)
