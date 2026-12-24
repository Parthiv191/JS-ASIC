"""CODEC lanes (isa §4.10) and the SE0 bus (§4.7) on the model, and their compiler rules."""
import random

import pytest

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import slack

from descs import diags

P = 33  # USB-LS at 50 MHz: 1.5 Mb/s is 33.3 cycles a bit


def usb_reference(data: bytes) -> list[int]:
    """USB 2.0 §7.1.8–7.1.9, written apart from the model: stuff a 0 after six 1s in the data
    (the run restarts after the stuffed 0, and a stuff due at the end is sent), then NRZI from J,
    a 0 toggling the line. Levels are D+'s, so J (idle) is 0."""
    stuffed, ones = [], 0
    for byte in data:
        for i in range(8):
            b = byte >> i & 1
            stuffed.append(b)
            ones = ones + 1 if b else 0
            if ones == 6:
                stuffed.append(0)
                ones = 0
    level, out = 0, []
    for b in stuffed:
        if b == 0:
            level ^= 1
        out.append(level)
    return out


def can_reference(bits: list[int]) -> list[int]:
    """CAN (ISO 11898-1 §10.5), apart from the model: after five equal bits, one of the other
    value; the stuffed bit counts toward the next run."""
    out, run, last = [], 0, None
    for b in bits:
        out.append(b)
        run = run + 1 if b == last else 1
        last = b
        if run == 5:
            out.append(1 - b)
            last, run = 1 - b, 1
    return out


def usb_desc(data: bytes, tol=500, lead=4):
    """The host sends `data` (SYNC first, usually) LSB first, one XFER a byte, after a J lead-in."""
    d = Description("usb", parties=("host", "dev"), tolerance_ppm=tol)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    bit = d.profile("BIT", nom=P, min=P - 2, max=P + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=lead * P))
    for i, b in enumerate(data):
        d.li("r1", b)
        d.xfer(8, lane, owner="host", prof=bit, src="r1", dst=f"r{2 + i}")
    d.halt()
    return d


def wire(trace, line, start, slots):
    """The owner's drive of `line` at each slot's midpoint, from tick `start` (the log's last
    entry is the drive after the run, which holds from then on)."""
    drv = trace.engines[0].drives
    return [drv[min(start + s * P + P // 2, len(drv) - 1)][line] for s in range(slots)]


def first_rise(trace, line):
    drv = trace.engines[0].drives
    return next(t for t in range(1, len(drv)) if drv[t][line] == 1 and drv[t - 1][line] == 0)


@pytest.mark.parametrize("seed", range(6))
def test_usb_wire_matches_the_usb_rules(seed):
    """SYNC, then bytes heavy in 1s, so stuffs land mid-byte, across byte XFERs and at the end."""
    rng = random.Random(seed)
    data = bytes([0x80] + [rng.choice((0xFF, 0xFE, 0x7F, 0x3F, rng.getrandbits(8))) for _ in range(4)])
    t = System([EngineSpec(compile_desc(usb_desc(data)), Role.P0)]).run(20_000)
    ref = usb_reference(data)
    start = first_rise(t, 0)   # SYNC's first 0 toggles J to K: D+ rises
    assert wire(t, 0, start, len(ref)) == ref
    assert wire(t, 1, start, len(ref)) == [1 - x for x in ref]   # d2_comp
    assert not t.engines[0].events


@pytest.mark.parametrize("seed", range(6))
def test_usb_followers_decode_what_the_owner_sent(seed):
    rng = random.Random(seed)
    data = bytes([0x80] + [rng.choice((0xFF, 0x7E, rng.getrandbits(8))) for _ in range(5)])
    img = compile_desc(usb_desc(data))
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.P1), EngineSpec(img, Role.MON)]).run(20_000)
    for e in t.engines:
        assert e.regs[2:2 + len(data)] == list(data) and not e.events, (e.role, e.events)


def test_a_stuff_after_the_last_bit_is_sent_in_that_step():
    """0xFC (LSB first 0 0 1 1 1 1 1 1) after SYNC: its two 0s toggle, then six 1s leave seven
    slots at one level, so its stuff falls after its last bit, in its own step: 9 slots. The next
    byte starts on a fresh run (8 slots for 0x00)."""
    data = bytes([0x80, 0xFC, 0x00])
    img = compile_desc(usb_desc(data))
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)]).run(20_000)
    tbs = [r.tb for r in t.engines[1].records if r.op == "XFER"]
    assert [b - a for a, b in zip(tbs, tbs[1:])] == [9 * P, 8 * P]
    assert t.engines[1].regs[2:5] == list(data)


@pytest.mark.parametrize("seed", range(4))
def test_can_stuffing_matches_can(seed):
    rng = random.Random(seed)
    bits = [0] + [rng.choice((0, 0, 0, 1, 1, 1, rng.getrandbits(1))) for _ in range(31)]   # SOF, then runs
    d = Description("can", parties=("tx", "rx"), tolerance_ppm=500)
    ln = d.line("c", owner="tx", idle=1)
    lane = d.lane("C", ln, stuff_n=5)
    bit = d.profile("B", nom=50, min=48, max=52)
    d.hold(ln, 1, owner="tx", prof=d.profile("IDLE11", nom=11 * 50))
    for i in range(2):
        v = sum(b << k for k, b in enumerate(bits[16 * i:16 * i + 16]))
        d.li("r1", v)
        d.xfer(16, lane, owner="tx", prof=bit, src="r1", dst=f"r{2 + i}")
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)]).run(20_000)
    ref = can_reference(bits)
    drv = t.engines[0].drives
    start = next(t_ for t_ in range(1, len(drv)) if drv[t_][0] == 0 and drv[t_ - 1][0] == 1)
    assert [drv[start + s * 50 + 25][0] for s in range(len(ref))] == ref
    got = t.engines[1].regs[2] | t.engines[1].regs[3] << 16
    assert got == sum(b << k for k, b in enumerate(bits)) and not t.engines[1].events


def test_a_stuff_error_logs_edge_0():
    """Seven slots at one level: the follower expects a stuff in the 8th and gets the same level.
    The host's engine sends with stuffing off. After the error the run restarts at 1, so the next
    error comes 7 slots later: one toggle, then fifteen 1s give errors at slots 7 and 14."""
    d = Description("err", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    bit = d.profile("BIT", nom=P, min=P - 2, max=P + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P))
    d.li("r1", 0xFFFE)
    d.xfer(16, lane, owner="host", prof=bit, src="r1", dst="r2")
    d.halt()
    img = compile_desc(d)
    # the host's engine runs an image whose lane doesn't stuff, so the 8th slot isn't stuffed
    from dataclasses import replace
    raw = replace(img, lanes=[replace(img.lanes[0], stuff_n=0)])
    t = System([EngineSpec(raw, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
    assert [(e.kind, e.measured) for e in t.engines[1].events] == [("EDGE", 0)] * 2
    assert t.engines[1].regs[2] == 0xFFFE   # decoded as data all the same


def test_hold_on_the_data_line_resets_the_level_and_drives_data2():
    d = Description("hold", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    bit = d.profile("BIT", nom=P, min=P - 2, max=P + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P))
    d.xfer(1, lane, owner="host", prof=bit, src="zero", dst="r2")   # one 0: J -> K
    d.hold(dp, 0, owner="host", prof=d.profile("J2", nom=4 * P))   # back to J; data2 to 1
    d.xfer(1, lane, owner="host", prof=bit, src="zero", dst="r3")   # from J again: K
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
    drv = t.engines[0].drives
    levels = [x[0] for x in drv]
    rises = [i for i in range(1, len(levels)) if levels[i] == 1 and levels[i - 1] == 0]
    assert len(rises) == 2   # each 0 after a J toggles to K: the HOLD put the level back at J
    assert all(x[1] == 1 - x[0] for x in drv[rises[0]:])   # data2 the complement throughout
    assert t.engines[1].regs[2:4] == [0, 0] and not t.engines[1].events


def test_se0_is_a_stop_after_bus_confirm():
    d = Description("se0", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    d.bus("se0", dp, dm, confirm=20)
    d.nop()
    d.cond("stop", owner="host", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    img = compile_desc(d)
    # nobody here drives D+, which reads released (1): an SE0 pulls both lines low
    t = System([EngineSpec(img, Role.MON)], glitches=[Glitch(0, 300, 60, 0), Glitch(1, 300, 60, 0)]).run(5000)
    e = t.engines[0]
    assert [k for _, k in e.bus_events] == ["STOP"] and e.halted and not e.events
    short = System([EngineSpec(img, Role.MON)], glitches=[Glitch(0, 300, 10, 0), Glitch(1, 300, 10, 0)]).run(2000)
    assert short.engines[0].bus_events == [] and not short.engines[0].halted


# ---- compiler ------------------------------------------------------------------------
def lane_desc(**kw):
    d = Description("l", parties=("a", "b"), tolerance_ppm=500)
    x = d.line("x", kw.pop("kind", "pp"), owner="a", idle=0)
    y = d.line("y", owner=kw.pop("d2_owner", "a"), idle=1)
    clk = d.line("k", owner="a", idle=0) if kw.pop("clocked", False) else None
    lane = d.lane("L", x, clk=clk, data2=y if kw.pop("data2", True) else None, **kw)
    d.hold(x, 0, owner="a", prof=d.profile("J", nom=100))
    d.xfer(8, lane, owner="a", prof=d.profile("B", nom=P, min=P - 2, max=P + 2))
    d.halt()
    return d


@pytest.mark.parametrize("kw,msg", [
    (dict(nrzi=True, clocked=True), "has a clock"),
    (dict(nrzi=True, kind="od"), "OD line"),
    (dict(stuff_n=1), "stuff_n 1"),
    (dict(d2_comp=True, data2=False), "needs a data2 line"),
    (dict(d2_comp=True, d2_owner="b"), "needs a data2 line"),
    (dict(nrzi=True), "needs d2_comp"),
])
def test_s_lane_rules(kw, msg):
    assert any(rule == "S-lane" and msg in m for rule, m in diags(lane_desc(**kw), check_timing=False))


def test_no_codec_xfer_in_a_lead_block():
    d = Description("l", parties=("a", "b"), tolerance_ppm=500)
    x = d.line("x", owner="a", idle=0)
    lane = d.lane("L", x, nrzi=True)
    d.nop()
    with d.lead("a"):
        d.xfer(8, lane, owner="a", prof=d.profile("B", nom=P))
    d.halt()
    assert any(rule == "S-lane" and "lead block" in m for rule, m in diags(d, check_timing=False))


def test_se0_has_no_start():
    d = Description("s", parties=("host", "dev"))
    dp, dm = d.line("dp", owner="host", idle=0), d.line("dm", owner="host", idle=1)
    d.bus("se0", dp, dm)
    d.nop()
    d.cond("start", owner="host", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    assert any(rule == "S-bus" and "no START" in m for rule, m in diags(d))


def test_t1_counts_the_most_stuffed_slots():
    """A 16-bit XFER whose last sample is safe at 16 slots but not at the most a stuffing lane can
    take (16 + 1 + 15 // 1 = 32 with stuff_n 2): the compiler checks the longest."""
    def build(stuff_n):
        d = Description("t1", parties=("a", "b"), tolerance_ppm=20000)
        x = d.line("x", owner="a", idle=0)
        lane = d.lane("L", x, stuff_n=stuff_n)
        d.nop()
        d.hold(x, 0, owner="a", prof=d.profile("J", nom=40))
        d.xfer(16, lane, owner="a", prof=d.profile("B", nom=40, min=38, max=42))
        d.halt()
        return d
    assert not [r for r, _ in diags(build(0)) if r == "T1-sample"]
    assert [r for r, _ in diags(build(2)) if r == "T1-sample"]


def test_a_cond_resets_the_level_to_idle():
    """A 0 leaves D+ at K (1). Any COND resets every CODEC lane (isa §4.10): here the device's, on
    another line. So the next 0 sends `¬J` = K again, the line stays at K, and a follower that reset
    too decodes it as 0; one that kept K as its level would read a 1."""
    d = Description("cond", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    x = d.line("x", owner="dev", idle=1)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    bit = d.profile("BIT", nom=P, min=P - 2, max=P + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P))
    d.xfer(1, lane, owner="host", prof=bit, src="zero", dst="r2")
    d.cond("fall", x, owner="dev", prof=d.profile("F", nom=4 * P, min=0, max=INF))
    d.hold(x, 0, owner="dev", prof=d.profile("G", nom=4 * P))   # the host follows it, so its XFER is on time
    d.xfer(1, lane, owner="host", prof=bit, src="zero", dst="r3")
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, r) for r in (Role.P0, Role.P1, Role.MON)]).run(5000)
    levels = [v[0] for v in t.engines[0].drives if v[0] is not None]   # None: before RUN
    assert sum(1 for i in range(1, len(levels)) if levels[i] != levels[i - 1]) == 1   # J -> K, once
    for e in t.engines[1:]:
        assert e.regs[2:4] == [0, 0] and not e.events, (e.role, e.regs[2:4], e.events)


def test_r2_edge_knows_no_level_after_a_codec_xfer():
    """With NRZI a 0 is a transition, so an XFER from ZERO doesn't leave the line at 0: the
    compiler can't tell whether a COND FALL there makes an edge (on a plain lane it would know
    the line is low, and reject it for that)."""
    d = Description("r2", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True)
    d.hold(dp, 1, owner="host", prof=d.profile("K", nom=4 * P))
    d.xfer(1, lane, owner="host", prof=d.profile("BIT", nom=P), src="ones")   # stays at K: high
    d.cond("fall", dp, owner="host", prof=d.profile("F", nom=4 * P, min=0, max=INF))
    d.halt()
    assert [m.split(": ", 1)[1] for r, m in diags(d) if r == "R2-edge"] == [
        "COND FALL by P0: dp may not be high here, so its drive makes no edge and the others wait for one (isa §4.2)"]


def test_msb_first_matches_a_reference():
    """`msb` sends bit n-1 first (isa §4.3): the wire is the USB reference for the bit-reversed
    byte, so an order bug shared by the owner and the follower still shows."""
    data = [0x01, 0x3F, 0xFE]   # 0x01 sent MSB first is SYNC
    d = usb_desc(bytes(data))
    for s in d.steps:
        if s.kind == "xfer":
            s.args["msb_first"] = True
    t = System([EngineSpec(compile_desc(d), Role.P0)]).run(20_000)
    rev = bytes(int(f"{b:08b}"[::-1], 2) for b in data)
    ref = usb_reference(rev)
    assert wire(t, 0, first_rise(t, 0), len(ref)) == ref


def test_a_stuff_error_in_the_last_slot_ends_the_step():
    """0xFC from J: two toggles then six 1s, so a stuff is due after the last bit. A sender that
    doesn't stuff holds the level there: the follower logs EDGE(0) and completes (isa §4.10),
    rather than taking it as a ninth bit."""
    from dataclasses import replace
    for msb in (False, True):
        d = usb_desc(bytes([0xFC if not msb else 0x3F]))
        for s in d.steps:
            if s.kind == "xfer":
                s.args["msb_first"] = msb
        img = compile_desc(d)
        raw = replace(img, lanes=[replace(img.lanes[0], stuff_n=0)])
        t = System([EngineSpec(raw, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
        e = t.engines[1]
        assert [(x.kind, x.measured) for x in e.events] == [("EDGE", 0)] and e.halted, (msb, e.events)
        assert e.regs[2] == (0xFC if not msb else 0x3F)


def test_chk_windows_count_slots():
    """A CHK lane with tight windows. 0xDF after SYNC (LSB first 1 1 1 1 1 0 1 1): five 1s bring
    the run to 7, a stuff follows, and the 0 after it is an edge at slot 6 with 5 data bits
    sampled, so a window indexed by data bits would be a bit off and log EDGE. Counting slots,
    none is logged."""
    from dataclasses import replace
    d = usb_desc(bytes([0x80, 0xDF, 0xFF]))
    for s in d.steps:
        if s.kind == "xfer":
            s.args["check"] = True
    d.profiles = [replace(p, min=p.nom - 4, max=p.nom + 4) if p.name == "J" else p for p in d.profiles]
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)]).run(20_000)
    assert t.engines[1].regs[2:5] == [0x80, 0xDF, 0xFF] and not t.engines[1].events, t.engines[1].events


def test_the_owner_follows_an_se0_stop_too():
    """isa §5 R1-bus: COND STOP on SE0 is follow-only, so D+'s owner waits for the end of packet
    like everyone else and drives nothing."""
    d = Description("se0", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    d.bus("se0", dp, dm, confirm=20)
    d.nop()
    d.cond("stop", owner="host", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0)], glitches=[Glitch(0, 300, 60, 0), Glitch(1, 300, 60, 0)]).run(5000)
    e = t.engines[0]
    assert [k for _, k in e.bus_events] == ["STOP"] and e.halted and not e.events
    assert {v[0] for v in e.drives} <= {None, 0}   # D+ stays at its idle 0: no rise made


def test_se0_capture_records_say_end_of_packet():
    from emu.capture import T_BUS, records
    d = Description("se0", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    d.bus("se0", dp, dm, confirm=20)
    d.nop()
    d.cond("stop", owner="host", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.MON)], glitches=[Glitch(0, 300, 60, 0), Glitch(1, 300, 60, 0)]).run(5000)
    recs, _ = records(t, 0, img, Role.MON)
    assert [v for typ, _, v in recs if typ == T_BUS] == [2]


def test_r2_edge_knows_a_hold_drives_data2_on_a_d2_comp_lane():
    """HOLD D+ 1 drives D- to 0 on a d2_comp lane, so a COND FALL on D- after it makes no edge."""
    d = Description("d2", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    d.lane("U", dp, data2=dm, nrzi=True, d2_comp=True)
    d.hold(dp, 1, owner="host", prof=d.profile("K", nom=4 * P))
    d.cond("fall", dm, owner="host", prof=d.profile("F", nom=4 * P, min=0, max=INF))
    d.halt()
    assert any(r == "R2-edge" and "dm may not be high" in m for r, m in diags(d))


# ---- devOps's questions of 12-22 (decisions.md 12-22) -----------------------------------
def stuff_err_desc(check):
    """As test_a_stuff_error_logs_edge_0, with windows tight enough that a mid-slot edge is out."""
    d = Description("err", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    bit = d.profile("BIT", nom=P, min=P, max=P)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P, min=4 * P - 3, max=4 * P + 3))
    d.li("r1", 0xFFFE)
    d.xfer(16, lane, owner="host", prof=bit, src="r1", dst="r2", check=check)
    d.halt()
    return compile_desc(d)


def test_a_chk_edge_and_a_stuff_error_in_one_cycle_log_one_edge():
    """A pulse whose second edge the follower sees in the cycle of the stuff slot's sample, where
    the level shows no stuff: the CHK edge and the stuff error come in one cycle, and the chip's
    event register has one EDGE bit for it, so the model logs one EDGE, not two."""
    from dataclasses import replace
    from emu.model.engine import EDGE_LAT
    img = stuff_err_desc(True)
    raw = replace(img, lanes=[replace(img.lanes[0], stuff_n=0)])   # the host doesn't stuff
    clean = System([EngineSpec(raw, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
    at = [s.cycle for s in clean.engines[1].samples][8]            # the HOLD's, then slots 0..7
    assert [(e.kind, e.cycle) for e in clean.engines[1].events][0] == ("EDGE", at)
    lv = clean.engines[0].drives[at][0]
    g = Glitch(0, at - EDGE_LAT - 2, 3, 1 - lv)                      # its second edge seen at `at`
    t = System([EngineSpec(raw, Role.P0), EngineSpec(img, Role.MON)], glitches=[g]).run(5000)
    at_sample = [(e.kind, e.measured) for e in t.engines[1].events if e.cycle == at]
    assert len(at_sample) == 1 and at_sample[0][0] == "EDGE", t.engines[1].events
    assert at_sample[0][1] != 0                     # the CHK edge's (its measured time), logged first


def test_stuff_n_1_is_off_as_on_the_chip():
    """The compiler rejects stuff_n 1 (S-lane); an image that has it anyway runs as stuff_n 0, as
    the chip does: no stuffed slots."""
    from dataclasses import replace
    img = stuff_err_desc(False)
    runs = []
    for n in (1, 0):
        im = replace(img, lanes=[replace(img.lanes[0], stuff_n=n)])
        t = System([EngineSpec(im, Role.P0), EngineSpec(im, Role.MON)]).run(5000)
        runs.append((t.engines[0].drives, t.engines[1].regs[2], [e.kind for e in t.engines[1].events]))
    assert runs[0] == runs[1] and runs[0][1] == 0xFFFE and runs[0][2] == []


@pytest.mark.parametrize("codec", [False, True], ids=["plain", "codec"])
def test_slot_0_window_is_the_accumulated_one_with_max_inf(codec):
    """isa §4.3: boundary k's window is the accumulated one plus k·(min, max) of this step, so with
    max = INF slot 0 is still bounded by the steps before (0·INF = 0, as the RTL takes it; the model
    made it unbounded until 12-22). An owner whose HOLD runs 10 cycles long puts the XFER's first
    edge 10 cycles past the follower's window (and before slot 0's sample): CHK logs EDGE."""
    from dataclasses import replace
    d = Description("w", parties=("a", "b"), tolerance_ppm=500)
    x = d.line("x", owner="a", idle=0)
    lane = d.lane("L", x, nrzi=True) if codec else d.lane("L", x)
    d.hold(x, 0, owner="a", prof=d.profile("J", nom=100, min=96, max=104))
    d.li("r1", 0x00 if codec else 0x01)          # slot 0 makes an edge (NRZI: a 0 toggles)
    d.xfer(8, lane, owner="a", prof=d.profile("B", nom=P, min=P - 2, max=INF), src="r1", dst="r2", check=True)
    d.halt()
    img = compile_desc(d)
    late = replace(img, profiles=[replace(p, nom=p.nom + 10, min=p.min + 10, max=p.max + 10) if p.name == "J" else p
                                  for p in img.profiles])
    on_time = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
    assert not on_time.engines[1].events
    t = System([EngineSpec(late, Role.P0), EngineSpec(img, Role.MON)]).run(5000)
    assert [e.kind for e in t.engines[1].events][:1] == ["EDGE"], t.engines[1].events


def two_d2_lanes(same, xfers=True):
    """Two d2_comp lanes on x. Without xfers only HOLDs on x run: the chip still drives one data2 then
    (review 12-22: the rule first ran only at an XFER)."""
    d = Description("l", parties=("a", "b"), tolerance_ppm=500)
    x = d.line("x", owner="a", idle=0)
    y = d.line("y", owner="a", idle=1)
    z = d.line("z", owner="a", idle=1)
    l1 = d.lane("L1", x, data2=y, nrzi=True, d2_comp=True)
    l2 = d.lane("L2", x, data2=y if same else z, stuff_n=7, d2_comp=True)
    d.hold(x, 0, owner="a", prof=d.profile("J", nom=100))
    if xfers:
        for la in (l1, l2):
            d.xfer(8, la, owner="a", prof=d.profile("B" + la.name, nom=P, min=P - 2, max=P + 2))
    else:
        d.hold(x, 1, owner="a", prof=d.profile("K", nom=100))
    d.halt()
    return d


@pytest.mark.parametrize("xfers", [True, False], ids=["xfers", "holds-only"])
@pytest.mark.parametrize("same", [True, False])
def test_d2_comp_lanes_on_one_data_line_name_one_data2(same, xfers):
    """devOps, 12-22: during a HOLD on the data line the chip drives only the lowest such lane's
    data2, the model every one's: so two d2_comp lanes on one data line must share their data2."""
    bad = [m for rule, m in diags(two_d2_lanes(same, xfers), check_timing=False)
           if rule == "S-lane" and "different data2" in m]
    assert len(bad) == (0 if same else 1)


def test_a_d2_comp_lane_without_data2_gets_one_error():
    """It needs a data2 line; it isn't compared with itself as a lane naming another (review 12-22)."""
    msgs = [m for rule, m in diags(lane_desc(d2_comp=True, data2=False), check_timing=False) if rule == "S-lane"]
    assert any("needs a data2 line" in m for m in msgs) and not any("different data2" in m for m in msgs)


@pytest.mark.parametrize("stuff_n", [0, 7])
def test_abort_without_check_is_legal_on_a_stuffing_lane(stuff_n):
    """S-flags asks CHK of an unclocked XFER with ABORT and no bus, as an out-of-window edge is
    its only fatal failure; on a stuffing CODEC lane a stuff error is one too (isa §4.10)."""
    d = Description("l", parties=("a", "b"), tolerance_ppm=500)
    x = d.line("x", owner="a", idle=0)
    lane = d.lane("L", x, nrzi=True, stuff_n=stuff_n)
    d.abort_to("top")
    d.label("top")
    d.hold(x, 0, owner="a", prof=d.profile("J", nom=100))
    d.xfer(8, lane, owner="a", prof=d.profile("B", nom=P, min=P - 2, max=P + 2), abort=True)
    d.halt()
    flagged = any(rule == "S-flags" for rule, _ in diags(d, check_timing=False))
    assert flagged == (stuff_n == 0)


# ---- the T1 credit (isa §4.10) -----------------------------------------------------------------
def credit_desc(resync=True, stuff_n=7, n=16, k=6, P=28, ppm=20000, check=True, tight=False):
    """k n-bit XFERs on an NRZI lane after a K, at 2%: 6 × 16 slots is about 3000 cycles from the
    anchor, past what P//2 holds at 2% (drift 61 > 14) unless RESYNC re-anchors."""
    d = Description("credit", parties=("host", "dev"), tolerance_ppm=ppm)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True, stuff_n=stuff_n)
    s = 0 if tight else slack(P, ppm)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    d.hold(dp, 1, owner="host", prof=bit)
    for i in range(k):
        d.xfer(n, lane, owner="host", prof=bit, src="ones", dst="r2", check=check, resync=resync)
    d.halt()
    return d


def t1(d):
    return [m for r, m in diags(d) if r == "T1-sample"]


def test_t1_credit_takes_resync_on_a_stuffing_lane():
    """With RESYNC on a stuffing lane no slot's sample lies more than stuff_n + 1 slots from an edge
    (isa §4.10), so a long run of XFERs compiles at 2%; without RESYNC, or without stuffing (no
    edge is due), the samples are counted from the K and it doesn't."""
    assert t1(credit_desc()) == []
    assert t1(credit_desc(resync=False))
    assert t1(credit_desc(stuff_n=0))


def test_t1_credit_needs_windows_that_take_the_edges():
    """A follower re-anchors only on an edge inside its window (isa §4.3), CHK or not. With the
    default profile (min = max = nom) the edges drift out of the windows at 2%, so the samples
    are counted from the K: T1-sample fails, with or without CHK. Slack windows without CHK get
    the credit. (Review, 12-23: the credit was taken without the windows, and the model then
    mis-read such a program silently, 0xFFFF as 0xFFFB.)"""
    assert t1(credit_desc(check=False, tight=True))
    assert t1(credit_desc(check=False)) == []


def test_t1_credit_needs_more_bits_than_stuff_n_to_carry_on():
    """A step leaves the closer anchor only with n > stuff_n (isa §4.10): 7-bit XFERs on a lane with
    stuff_n 7 may make no edge (seven 1s from a fresh run need no stuff), so a chain of them is
    counted from the K, and fails; 8-bit ones carry the credit."""
    assert t1(credit_desc(n=7, k=14))
    assert t1(credit_desc(n=8, k=14)) == []


def test_t1_credit_counts_the_first_slots_from_where_the_step_starts():
    """Slots below stuff_n get no credit (after a reset, slot 0 can match the idle level with no
    edge before it), so they are checked from the sampling anchor the step starts with: a long
    HOLD before the XFERs, unanchored by any edge, fails at the XFER's 7th slot, not at the HOLD."""
    def build(lead):
        d = Description("credit", parties=("host", "dev"), tolerance_ppm=20000)
        dp = d.line("dp", owner="host", idle=0)
        lane = d.lane("U", dp, nrzi=True, stuff_n=7)
        bit = d.profile("BIT", nom=28, min=26, max=30)
        sl = slack(lead, 20000)    # windows that take the edges, so RESYNC re-anchors (credit needs it)
        d.hold(dp, 1, owner="host", prof=d.profile("LEAD", nom=lead, min=lead - sl, max=lead + sl))
        d.xfer(16, lane, owner="host", prof=bit, src="ones", dst="r2", resync=True)
        d.halt()
        return d
    # the 7th slot's sample, at lead + 7·28, needs drift + 3 < 14 at 2%: lead + 196 <= 500
    assert t1(build(304)) == [] and t1(build(306))
    assert "anchor distance 306" in t1(build(306))[0]


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("fast", [True, False], ids=["host-fast", "host-slow"])
def test_t1_credit_holds_on_the_model(fast, phase):
    """Rule cross-check: the credit_desc the compiler takes, 2% apart, at each sub-cycle phase, with
    ones only (a stuff every 7 slots, the longest gap between edges): no events, every word read."""
    from descs import BASE, SLOW
    img = compile_desc(credit_desc())
    a, b = (BASE, SLOW) if fast else (SLOW, BASE)
    t = System([EngineSpec(img, Role.P0, clock=a), EngineSpec(img, Role.P1, clock=b, phase=phase),
                EngineSpec(img, Role.MON, clock=b, phase=phase)]).run(20_000)
    for e in t.engines[1:]:
        assert not e.events and e.regs[2] == 0xFFFF, (e.role, e.events)


# ---- a chip built without the CODEC ----------------------------------------------------
def test_without_the_codec_the_lanes_are_plain_and_se0_never_stops():
    """isa §4.10: a chip built without the CODEC runs a CODEC lane as a plain unclocked lane (no
    NRZI, no stuffing, data2 left alone), its SE0 detector never confirms, and a COND STOP on that
    bus is its owner's to do, a rise of D+, as the RTL has it. 0x80 and 0xFF go out as their bits;
    with the CODEC, the 0xFF would need a stuffed slot."""
    d = Description("usb", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    d.bus("se0", dp, dm, confirm=20)
    bit = d.profile("BIT", nom=P, min=P - 2, max=P + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P))
    for i, b in enumerate((0x80, 0xFF)):
        d.li("r1", b)
        d.xfer(8, lane, owner="host", prof=bit, src="r1", dst=f"r{2 + i}")
    d.cond("stop", owner="host", prof=d.profile("W", nom=100, min=0, max=400))   # an end of packet, bounded
    d.halt()
    img = compile_desc(d)
    se0 = [Glitch(0, 1000, 60, 0), Glitch(1, 1000, 60, 0)]
    plain = System([EngineSpec(img, Role.P0, codec_unit=False), EngineSpec(img, Role.MON, codec_unit=False)],
                   glitches=se0).run(5000)
    start = 4 * P
    assert wire(plain, 0, start, 16) == [0] * 7 + [1] * 9           # the bits, LSB first, no stuff
    assert {v[1] for v in plain.engines[0].drives} <= {1, None}      # D− never driven from its idle
    for e in plain.engines:
        assert e.regs[2:4] == [0x80, 0xFF] and e.bus_events == [], (e.role, e.regs, e.bus_events)
    host, mon = plain.engines
    assert not host.events and host.halted and host.drives[-1][0] == 1, host.events   # it did the STOP: D+ rose
    assert [ev.kind for ev in mon.events] == ["TIMEOUT"], mon.events                  # nobody detects it
    full = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)], glitches=se0).run(5000)
    assert all([k for _, k in e.bus_events] == ["STOP"] and not e.events for e in full.engines)
