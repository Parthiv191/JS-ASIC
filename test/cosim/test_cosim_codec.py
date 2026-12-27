"""Co-sim of the CODEC lanes (isa §4.10) and the SE0 bus (§4.7): the plan in verification.md §1.

These run on a chip built with the lanes (the default since #232) and are skipped without them, but for
test_without_the_codec, which runs on a build without them. As in test_cosim.py, each test first
checks on the model that its scenario does what it names."""
import os

import cocotb

from harness import CODEC, GATES, TX_WRITE_CLK, cosim
from test_cosim import capture_hooks, gl_one, model, random_case, reset_state_check

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import EDGE_LAT, INF, Op, Role
from emu.model.system import Glitch
from emu.protocols import get, slack
from emu.protocols.usb_ls import crc16, words as usb_words

ON = CODEC and not GATES


def need_codec():
    """cocotb runs a test that COCOTB_TEST_FILTER names even with skip set: say why it can't pass."""
    if not ON:
        raise RuntimeError("the CODEC lanes' co-sim needs an RTL build with them: make, or make CODEC=1")
ROLES = [Role.P0, Role.P1, Role.MON]


# after test_cosim's tests the chip isn't at power-on, and test_reset_state has checked these flops (the shipped build)
@cocotb.test(skip=not ON or "test_cosim" in os.environ.get("COCOTB_TEST_MODULES", "").split(","))
async def test_reset_state_with_the_codec(dut):
    """test_cosim.py's test_reset_state on a build with the CODEC lanes, whose flops the default
    build doesn't have: no X anywhere at power-on (architecture §2). First in the module, at
    power-on (a mutation sample, 12-24: a lane's run or the latched data2 flag left out of the
    reset, which no step reads before RUN sets it, but silicon starts at a random value)."""
    need_codec()
    await reset_state_check(dut)


SLOW = (49, 50)       # the peers, 2% slow
USB_P = 26            # the shortest bit the compiler takes at 2% (tests/test_usb_ls.py)

# Two DATA packets whose bytes are heavy in 1s: stuffs mid-byte (0xFF), across an XFER boundary
# (0x7F's 1s run into the next word), and after an XFER's last bit (0xFC, the last byte, LSB
# first 0 0 1 1 1 1 1 1, ends on seven slots at one level)
USB_PACKETS = [(0xC3, [0xFF, 0x7F, 0xFE, 0x12]), (0x4B, [0x80, 0xDF, 0xFF, 0xFC])]


def usb_run(role):
    """The first packet's words are in the TX FIFO at RUN, the second's written during the run."""
    first, second = (usb_words(pid, data) for pid, data in USB_PACKETS)
    late = [(3000 + TX_WRITE_CLK * k, w) for k, w in enumerate(second)]
    img = compile_desc(get("usb_ls").build(bit_cycles=USB_P, nbytes=4, tolerance_ppm=20000))
    return model(img, role, SLOW, host={Role.P0: first}, late={Role.P0: late}, max_ticks=20_000)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_usb_ls_protocol(dut, role):
    """The library USB low speed (emu/protocols/usb_ls.py) as host, device and monitor, against
    peers 2% slow: two DATA packets, each SYNC, PID, four data bytes and the CRC16 the host's CRC
    unit computed, then an EOP (SE0) that every role's COND STOP takes. NRZI, stuffing mid-byte,
    across XFERs and after an XFER's last bit, `d2_comp` on D−, RESYNC on every edge and the SE0
    detector; toolchain tests/test_sigrok.py has sigrok's USB decoders accept this wire."""
    need_codec()
    rep = usb_run(role)
    et = rep.trace.engines[0]
    want = [w for pid, data in USB_PACKETS for w in usb_words(pid, data) + [0]]
    assert et.rx == want and et.tx_left == 0 and not et.events, (et.rx, et.events)
    assert crc16(USB_PACKETS[0][1]) != crc16(USB_PACKETS[1][1])
    await cosim(dut, rep, role)


# ---- CAN-style stuffing: on levels, no NRZI ---------------------------------------------------
# devOps's frame (test/test_codec.py CAN_FRAME): SOF and an 11-bit ID, then 16 bits, then 10, LSB
# first. SOF goes out alone, as an XFER of one 0, so the rest of the first word is 15 bits
CAN_WORDS = [(0x0140 >> 1, 15), (0x203D, 16), (0x353, 10)]


def can_img(P=40):
    """The transmitter takes its words, then falls and sends the frame. The fall's low is SOF, a
    1-bit XFER from ZERO (R2-pulse: a register's bit 0 might undo the fall the cycle after; as a
    slot of the lane it counts in the stuffing run, as CAN counts SOF). That XFER starts at the
    fall, its anchor, so it has no CHK (T2-window: no window for an edge at the anchor); the
    others have it."""
    d = Description("can", parties=("tx", "rx"), tolerance_ppm=20000)
    ln = d.line("c", owner="tx", idle=1)
    lane = d.lane("C", ln, stuff_n=5)
    bit = d.profile("B", nom=P, min=P - slack(P, 20000), max=P + slack(P, 20000))
    with d.only("tx"):
        for k in range(len(CAN_WORDS)):
            d.pop(f"r{k}")
    d.cond("fall", ln, owner="tx", prof=d.profile("SOF", nom=P, min=0, max=INF))
    d.xfer(1, lane, owner="tx", prof=bit, src="zero", dst="r7", resync=True)
    for k, (_, n) in enumerate(CAN_WORDS):
        d.xfer(n, lane, owner="tx", prof=bit, src=f"r{k}", dst=f"r{k}", check=True, resync=True)
    for k in range(len(CAN_WORDS)):
        d.push(f"r{k}")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_can_stuffing(dut, role):
    """A CODEC lane with `stuff_n` 5 and no NRZI (CAN's bit stuffing, isa §4.10) in every role,
    against peers 2% slow: a stuffed slot after five equal levels, counted on levels, with the
    stuffed slot starting the next run; RESYNC on every XFER, CHK on all but SOF's."""
    need_codec()
    rep = model(can_img(), role, SLOW, host={Role.P0: [w for w, _ in CAN_WORDS]})
    et = rep.trace.engines[0]
    assert et.rx == [w for w, _ in CAN_WORDS] and not et.events, (et.rx, et.events)
    mon = next(e for e in rep.trace.engines if e.role == Role.MON)
    slots = len(mon.samples) - 1                       # a sample a slot, less SOF's
    assert slots > sum(n for _, n in CAN_WORDS), slots    # stuffed slots
    await cosim(dut, rep, role)


# ---- stuff errors -----------------------------------------------------------------------------
P_ERR = 33


def err_img(data, n, abort):
    """J, then `data` (n bits) on an NRZI lane with stuff_n 7, J again and a rise; with ABORT an
    aborted follower restarts at that rise (T5-abort)."""
    d = Description("err", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    d.abort_to("out")
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P_ERR))
    d.li("r1", data)
    d.xfer(n, lane, owner="host", prof=d.profile("BIT", nom=P_ERR, min=P_ERR - 2, max=P_ERR + 2),
           src="r1", dst="r2", abort=abort)
    d.hold(dp, 0, owner="host", prof=d.profile("J2", nom=4 * P_ERR))
    d.label("out")      # an aborted follower waits here for the host's next K
    d.cond("rise", dp, owner="host", prof=d.profile("K", nom=2 * P_ERR, min=0, max=INF))
    d.halt()
    return compile_desc(d)


def stuff_edges(rep, k):
    """The wire edges of line 0 after the HOLD: the XFER's, slot 0's first."""
    return [t for t in rep.trace.wire_edges[0] if t > 4 * P_ERR][k]


# data, n, ABORT; the stuffed slot's edge (the XFER's edges counted from 0) and the level before it
ERR_CASES = {"mid": (0xFFFE, 16, False, 1, 1), "mid_abort": (0xFFFE, 16, True, 1, 1),
             "last": (0xFC, 8, False, 2, 0), "last_abort": (0xFC, 8, True, 2, 0)}


@cocotb.test(skip=not ON)
@cocotb.parametrize(case=list(ERR_CASES), role=[Role.P1, Role.MON])
async def test_stuff_error(dut, case, role):
    """A stuffed slot held at the level before it is a stuff error (isa §4.10): EDGE(0), and with
    ABORT a fatal abort. "mid": 0xFFFE, a 0 then fifteen 1s, so slot 7 is stuffed; held, the slot
    decodes as a data bit and the run restarts. "last": 0xFC from J, two 0s then six 1s, so the
    stuff falls after the last data bit, in the step: held, the error ends the step there."""
    need_codec()
    data, n, abort, k, held = ERR_CASES[case]
    img = err_img(data, n, abort)
    clean = model(img, role)
    assert not clean.trace.engines[0].events and clean.trace.engines[0].regs[2] == data
    rep = model(img, role, glitches=[Glitch(0, stuff_edges(clean, k), P_ERR, held)])
    ev = [(e.kind, e.measured) for e in rep.trace.engines[0].events]
    assert ev[0] == ("EDGE", 0) and (("ABORT" in [k for k, _ in ev]) == abort), ev
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
async def test_chk_edge_and_stuff_error_in_one_cycle(dut):
    """A pulse whose second edge the monitor sees in the cycle it samples a stuffed slot held at the
    level before it: the CHK edge and the stuff error come in one cycle, and the event register has
    one EDGE bit, so one EDGE is logged, the CHK edge's (its measured time; decisions 12-22)."""
    need_codec()
    d = Description("err", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P_ERR, min=4 * P_ERR - 3, max=4 * P_ERR + 3))
    d.li("r1", 0xFFFE)
    d.xfer(16, lane, owner="host", prof=d.profile("BIT", nom=P_ERR, min=P_ERR, max=P_ERR), src="r1", dst="r2",
           check=True)
    d.halt()
    img = compile_desc(d)
    clean = model(img, Role.MON)
    at = [s.cycle for s in clean.trace.engines[0].samples][8]     # the HOLD's, then slots 0..7: the stuffed slot
    e1 = stuff_edges(clean, 1)
    # the stuffed slot held at K (1) but for 3 cycles of J (0) whose end is seen at `at`
    g = [Glitch(0, e1, at - EDGE_LAT - 2 - e1, 1), Glitch(0, at - EDGE_LAT + 1, e1 + P_ERR - (at - EDGE_LAT + 1), 1)]
    rep = model(img, Role.MON, glitches=g)
    at_sample = [(e.kind, e.measured) for e in rep.trace.engines[0].events if e.cycle == at]
    assert len(at_sample) == 1 and at_sample[0][0] == "EDGE" and at_sample[0][1] != 0, rep.trace.engines[0].events
    await cosim(dut, rep, Role.MON)


# ---- windows over stuffed slots --------------------------------------------------------------
P_W = 33


def usb_img(data, tol=500, lead=4, j=None, check=False, bit=None):
    """The toolchain's usb_desc (tests/test_codec.py): `data` LSB first, one XFER a byte, after a J
    lead-in; `j` is the lead-in's (min, max), `bit` the slots' (min, max)."""
    d = Description("usb", parties=("host", "dev"), tolerance_ppm=tol)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    lo, hi = bit or (P_W - 2, P_W + 2)
    bp = d.profile("BIT", nom=P_W, min=lo, max=hi)
    jl, jh = j or (lead * P_W, lead * P_W)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=lead * P_W, min=jl, max=jh))
    for i, b in enumerate(data):
        d.li("r1", b)
        d.xfer(8, lane, owner="host", prof=bp, src="r1", dst=f"r{2 + i}", check=check)
    d.halt()
    return d


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_chk_windows_count_slots(dut, role):
    """CHK windows count slots, stuffed ones too (isa §4.10). 0xDF after SYNC (LSB first 1 1 1 1 1
    0 1 1): five 1s bring the run to 7, a stuff follows, and the 0 after it is an edge at slot 6
    with 5 data bits sampled. The windows are tight (J ±4, a slot ±2), so a window indexed by data
    bits would be a slot off and log EDGE; counting slots, none is."""
    need_codec()
    img = compile_desc(usb_img([0x80, 0xDF, 0xFF], j=(4 * P_W - 4, 4 * P_W + 4), check=True))
    rep = model(img, role)
    et = rep.trace.engines[0]
    assert et.regs[2:5] == [0x80, 0xDF, 0xFF] and not et.events, (et.regs, et.events)
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_slot0_window_with_max_inf(dut, role):
    """isa §4.3 on a CODEC lane: with max = INF slot 0's window is still the accumulated one (0·INF
    = 0; decisions 12-22). A glitch puts the XFER's first edge (NRZI: the 0 toggles J to K) 10
    cycles late, past the window but before slot 0's sample: CHK logs EDGE."""
    need_codec()
    img = compile_desc(usb_img([0x00], j=(4 * P_W - 4, 4 * P_W + 4), check=True, bit=(P_W - 2, INF)))
    clean = model(img, role)
    assert not clean.trace.engines[0].events
    e0 = [t for t in clean.trace.wire_edges[0] if t > 2 * P_W][0]
    rep = model(img, role, glitches=[Glitch(0, e0, 10, 0)])
    assert [e.kind for e in rep.trace.engines[0].events][:1] == ["EDGE"], rep.trace.engines[0].events
    await cosim(dut, rep, role)


# ---- line state: a HOLD and a COND reset it, another lane's XFER doesn't ----------------------
def reset_img(case, index=0):
    """A 0 leaves D+ at K. "hold": a HOLD J on D+ puts the level back at J (and D− at 1), so the
    next 0 toggles to K again. "cond": a COND on another line resets the lane to J (the line stays
    at K), so the next 0 sends K: no edge. "plain": an XFER of a plain lane on D+ leaves the CODEC
    lane's state at K though it drives D+ to 0, so the CODEC lane's next 1 sends K: an edge.
    "two": a second CODEC lane W on D+ (no NRZI, stuff_n 5) sends 1s between two of U's XFERs:
    a level, not a kept one, so the RTL must take W's fields from the step's first slot on: one
    edge, J to K. Then U, whose state W's XFER left at J, sends a 0 as K, where the line already
    is, and a follower that kept J reads it as 0.
    The CODEC lane is lane `index`, after plain lanes on x, so the RTL's per-lane state and fields
    are checked past lane 0; with "hold" at 0, a d2_comp lane on x (data2 z) sits at 3, so a HOLD
    on D+ must drive D−, not z (a mutation sample, 12-23: every case had one CODEC lane, at 0);
    "hold" at 1 and 2 picks data2's line from that lane's fields (12-24)."""
    d = Description("lv", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    x = d.line("x", owner="dev", idle=1)
    z = d.line("z", owner="dev", idle=1) if case == "hold" and index == 0 else None
    plain = d.lane("V", dp) if case == "plain" else d.lane("W", dp, stuff_n=5) if case == "two" else None
    for k in range(index - (plain is not None)):
        d.lane(f"pad{k}", x)
    lane = d.lane("U", dp, data2=dm if case == "hold" else None, nrzi=True, stuff_n=7, d2_comp=case == "hold")
    if z is not None:
        d.lane("pad1", x)
        d.lane("pad2", x)
        d.lane("Z", x, data2=z, nrzi=True, d2_comp=True)
    bit = d.profile("BIT", nom=P_W, min=P_W - 2, max=P_W + 2)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P_W))
    d.xfer(1, lane, owner="host", prof=bit, src="ones" if case == "two" else "zero", dst="r2")
    if case == "hold":
        d.hold(dp, 0, owner="host", prof=d.profile("J2", nom=4 * P_W))
    elif case == "cond":
        d.cond("fall", x, owner="dev", prof=d.profile("F", nom=4 * P_W, min=0, max=INF))
        d.hold(x, 0, owner="dev", prof=d.profile("G", nom=4 * P_W))
    else:
        d.xfer(2, plain, owner="host", prof=bit, src="ones" if case == "two" else "zero", dst="r4")
    d.xfer(1, lane, owner="host", prof=bit, src="ones" if case == "plain" else "zero", dst="r3")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=not ON)
@cocotb.parametrize(case=["hold@0", "hold@1", "hold@2", "hold@3", "cond@1", "plain@2", "two@1"], role=ROLES)
async def test_line_state(dut, case, role):
    """isa §4.10's line state across steps, in every role (the docstring of reset_img): case@the
    CODEC lane's index."""
    need_codec()
    case, index = case.split("@")
    index = int(index)
    img = reset_img(case, index)
    assert img.lanes[index].nrzi
    rep = model(img, role)
    host = next(e for e in rep.trace.engines if e.role == Role.P0)
    dp = [v[0] for v in host.drives if v[0] is not None]
    edges = sum(1 for i in range(1, len(dp)) if dp[i] != dp[i - 1])
    assert edges == {"hold": 3, "cond": 1, "plain": 3, "two": 1}[case], (case, edges)
    for e in rep.trace.engines:
        if e.role != Role.P0:
            want = {"plain": [0, 1], "two": [1, 0]}.get(case, [0, 0])
            assert e.regs[2:4] == want and not e.events, (e.role, e.regs, e.events)
            if case == "two":
                assert e.regs[4] == 3, e.regs
    if case == "hold":
        both = [v for v in host.drives if v[0] is not None and v[1] is not None]
        assert both and all(v[1] == 1 - v[0] for v in both)
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_slot0_in_the_start_cycle(dut, role):
    """An XFER whose slot 0 is due when it starts drives it in its start cycle: the owner's XFER
    right after its own COND RISE (R2-pulse's case). The RTL reads the lane's fields and state by
    the fetched word's lane index in that cycle, the latched one after: U is lane 1 behind a plain
    lane, and the COND's word has 0 where an XFER keeps its lane, so a start cycle that read the
    latched index sends slot 0 with lane 0's fields (a mutation sample, 12-24). 0b1110 from J (0),
    LSB first 0 1 1 1 with NRZI: K (1) for four slots, D+ already at 1 from the RISE."""
    need_codec()
    d = Description("start", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    x = d.line("x", owner="dev", idle=1)
    d.lane("pad", x)
    lane = d.lane("U", dp, nrzi=True, stuff_n=7)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P_W))
    d.li("r1", 0b1110)
    d.cond("rise", dp, owner="host", prof=d.profile("K", nom=2 * P_W, min=0, max=INF))
    d.xfer(4, lane, owner="host", prof=d.profile("BIT", nom=P_W, min=P_W - 2, max=P_W + 2), src="r1", dst="r2")
    d.halt()
    # R2-pulse (#227) rejects it: it can't tell that NRZI's first 0, from the lane's reset to J,
    # drives K, the RISE's own level, so no pulse is made (the wire edges below show none)
    img = compile_desc(d, check_levels=False)
    ins = img.instrs()
    pc = next(i for i, w in enumerate(ins) if w.op == Op.COND)
    assert ins[pc + 1].op == Op.XFER and ins[pc + 1].line == 1 and (img.words[pc] >> 21) & 3 != 1
    rep = model(img, role)
    assert rep.trace.wire_edges[0] == [1, 6 * P_W + 1], rep.trace.wire_edges[0]   # J at RUN, the RISE: K adds none
    assert all(e.regs[2] == 0b1110 and not e.events for e in rep.trace.engines)
    await cosim(dut, rep, role)


# ---- the SE0 bus ------------------------------------------------------------------------------
SE0_CONFIRM = 20


def se0_glitches(se0):
    """J on the wire throughout (D+ 0, D− 1: nobody drives these OD lines, so the bench holds D+
    low), and each (start, length) an SE0, D− low too."""
    return [Glitch(0, 1, 5000, 0)] + [Glitch(1, t, n, 0) for t, n in se0]


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_se0_confirm(dut, role):
    """isa §4.7's SE0 row, in every role (a COND STOP on SE0 is follow-only, D+'s owner too): an
    SE0 a cycle shorter than bus_confirm is no STOP; one that outlasts the COND STOP that cleared
    its flag doesn't STOP again; the next SE0 does."""
    need_codec()
    d = Description("se0", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", "od", owner="host", idle=0)    # open-drain: the bench can pull them low as any role
    dm = d.line("dm", "od", owner="host", idle=1)
    d.bus("se0", dp, dm, confirm=SE0_CONFIRM)
    d.nop()
    w = d.profile("W", nom=100, min=0, max=INF)
    d.cond("stop", owner="host", prof=w)
    d.cond("stop", owner="host", prof=w)
    d.halt()
    img = compile_desc(d)
    se0 = [(300, SE0_CONFIRM), (600, 4 * SE0_CONFIRM), (1200, 2 * SE0_CONFIRM)]   # (start, length)
    rep = model(img, role, glitches=se0_glitches(se0))
    et = rep.trace.engines[0]
    stops = [t for t, k in et.bus_events if k == "STOP"]
    assert len(stops) == 2 and 600 < stops[0] < 700 and 1200 < stops[1] < 1300, et.bus_events
    assert et.halted and not et.events
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_se0_confirm_0(dut, role):
    """bus_confirm 0 on SE0: the first cycle with both lines 0 is the STOP, and J (D+ 0, D- 1),
    one line low, never is (a mutation sample, 12-24: a candidate on either line low, which J
    is, confirmed a STOP with J on the wire)."""
    need_codec()
    d = Description("se0c0", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", "od", owner="host", idle=0)
    dm = d.line("dm", "od", owner="host", idle=1)
    d.bus("se0", dp, dm, confirm=0)
    d.nop()
    d.cond("stop", owner="host", prof=d.profile("W", nom=100, min=0, max=INF))
    d.halt()
    rep = model(compile_desc(d), role, glitches=se0_glitches([(600, 3)]))
    et = rep.trace.engines[0]
    assert [k for _, k in et.bus_events] == ["STOP"] and 600 < et.bus_events[0][0] < 610, et.bus_events
    assert et.halted and not et.events
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON], shift=[0, 2])
async def test_usb_ls_captured(dut, role, shift):
    """The USB packets of test_usb_ls_protocol, followed with the capture writer on (isa §7,
    §4.10): each XFER's DATA record carries the decoded data bits, not the line levels, and each
    end of packet is a BUS record with value 2, as the model's records have them."""
    need_codec()
    from emu.capture import T_BUS, T_DATA, records
    rep = usb_run(role)
    want, lost = records(rep.trace, 0, rep.image, role, shift)
    data = [v for t, _, v in want if t == T_DATA]
    assert [v for t, _, v in want if t == T_BUS] == [2, 2] and not lost, want
    assert data[1:4] == usb_words(*USB_PACKETS[0]), data   # after the SYNC's: the decoded words
    before, after = capture_hooks(want, lost, shift)
    await cosim(dut, rep, role, before_run=before, after_run=after)


# ---- an abort and a bus exit reset the lanes ---------------------------------------------------
P_X = 33
X_FIRST, X_LAST = 0b1110, 0b0111     # LSB first 0 1 1 1 from J: K for four slots; then 1 1 1 0


def exit_img(why):
    """J, then X_FIRST on an NRZI lane with stuff_n 7, which leaves D+ at K with a run of 4.
    "abort": a HOLD on x (dev's) with ABORT, which a glitch makes its followers read wrong: a fatal
    abort. "bus@s": an XFER of 1s with ABORT, the run going on at K, and x a SELECT bus's CS, which
    a glitch pulls low after slot s's sample: a bus exit (with s = 2 the run is at 7, a stuff due).
    "tail@2": as "bus@2", but an XFER of three 1s, so that stuff falls after its last data bit, in
    the step (a tail), and the exit comes before it: the next XFER must not take it as its own.
    At abort_pc the host holds y, then sends X_LAST: from J, as the exit reset the lane (isa §4.10),
    J J J K, with no stuffed slot.
    Compiled without the timing checks: T5-abort puts a COND first on abort_pc's path, which would
    reset the lane itself, so only an image the compiler rejects shows the exit's own reset."""
    d = Description("exit", parties=("host", "dev"), tolerance_ppm=500)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    x = d.line("x", owner="dev", idle=0 if why == "abort" else 1)
    y = d.line("y", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    if why != "abort":
        d.bus("select", x, confirm=1)
    d.abort_to("out")
    bit = d.profile("BIT", nom=P_X, min=P_X - 2, max=P_X + 2)
    gap = d.profile("GAP", nom=4 * P_X)
    d.hold(dp, 0, owner="host", prof=d.profile("J", nom=4 * P_X))
    d.li("r1", X_FIRST)
    d.xfer(4, lane, owner="host", prof=bit, src="r1", dst="r2")
    if why == "abort":
        d.hold(x, 1, owner="dev", prof=gap, abort=True)
    else:
        d.xfer(3 if why.startswith("tail") else 16, lane, owner="host", prof=bit, src="ones", dst="r4",
               abort=True)
    d.halt()
    d.label("out")
    d.hold(y, 1, owner="host", prof=gap)
    d.li("r1", X_LAST)
    d.xfer(4, lane, owner="host", prof=bit, src="r1", dst="r3")
    d.halt()
    return compile_desc(d, check_timing=False)


@cocotb.test(skip=not ON)
@cocotb.parametrize(why=["abort", "bus@1", "bus@2", "tail@2"], role=[Role.P0, Role.MON])
async def test_exits_reset_the_lanes(dut, why, role):
    """isa §4.10: an abort and a bus exit put every CODEC lane back to J with no run (exit_img).
    The host's own exit shows on the wire (as P0, the RTL sends X_LAST from J), a follower's in
    what it reads (r3). "tail@2" is a mutation sample (12-24): the RTL kept the pending tail, so
    X_LAST ended after one slot."""
    need_codec()
    img = exit_img(why)
    clean = model(img, role)
    xfer1 = 8 * P_X + 1   # the second XFER's slot 0: J, then X_FIRST's four slots
    samples = clean.trace.engines[0].samples
    if why == "abort":   # x low over the HOLD's sample
        at = next(s.cycle for s in samples if s.line == 2)
        g = Glitch(2, at - EDGE_LAT - 10, 20, 0)
    else:                # x low from just after slot s's sample of the 1s: a START
        s = int(why.split("@")[1])
        g = Glitch(2, xfer1 + s * P_X + P_X // 2 + EDGE_LAT + 2, 5000, 0)
    rep = model(img, role, glitches=[g])
    et = rep.trace.engines[0]
    kinds = [e.kind for e in et.events]
    assert ("ABORT" in kinds) if why == "abort" else (et.bus_events and "BUS" in kinds), (kinds, et.bus_events)
    assert et.regs[3] == X_LAST and et.halted, (et.regs, et.events)
    if why == "tail@2":  # clean, the tail is the edge at slot 3; the exit comes after slot 2's sample, before it
        assert xfer1 + 3 * P_X in clean.trace.wire_edges[0], clean.trace.wire_edges[0]
        assert xfer1 + 2 * P_X + P_X // 2 < et.bus_events[0][0] < xfer1 + 3 * P_X, et.bus_events
    if role == Role.P0:  # D+ at K when the exit came; from J again, X_LAST is an edge at slot 0 and at slot 3
        edges = [t for t in rep.trace.wire_edges[0] if t > et.events[0].cycle]
        assert len(edges) == 2 and edges[1] - edges[0] == 3 * P_X, edges
    await cosim(dut, rep, role)


# ---- random programs with CODEC lanes ----------------------------------------------------------
RANDOM_CODEC_RUNS = int(os.environ.get("COSIM_RANDOM_CODEC", "24"))


@cocotb.test(skip=not ON)
@cocotb.parametrize(k=list(range(RANDOM_CODEC_RUNS)))
async def test_random_codec_program(dut, k):
    """A random program of emu/gen's codec family (UART-style frames on CODEC lanes: NRZI,
    stuffing, d2_comp, several XFERs a frame, frames with no HOLD before or after, plain-lane XFERs
    on the same line) in one role, its lines on drawn pins, the peers at a tolerance corner on odd
    k. COSIM_RANDOM_CODEC sets the count."""
    need_codec()
    r, rep, role = random_case(k, "codec")
    assert rep.expected, f"recipe {r.seed}: nothing to compare"
    assert not rep.trace.contention, f"recipe {r.seed}: contention on the model"
    assert any(f.codec is not None for f in r.frames), f"recipe {r.seed}: no CODEC frame"
    await cosim(dut, rep, role)


# ---- a chip built without the CODEC ------------------------------------------------------------
@cocotb.test(skip=CODEC)
@cocotb.parametrize(role=gl_one(ROLES))
async def test_without_the_codec(dut, role):
    """isa §4.10: a chip built without the CODEC runs the library usb_ls's image with plain lanes
    (no NRZI, stuffing or data2) and an SE0 detector that never confirms; the peers have the CODEC.
    As P1 or MON its COND STOP waits for good. As P0 it does the COND STOP itself (R1-bus's
    follow-only rule needs the CODEC; decisions 12-23), a rise of D+, reads its own levels back,
    so the CRC checks, pushes the packet and waits for the next one's words. The run is compared
    until every engine waits for good. At gate level (a netlist without the CODEC) P0 only."""
    if CODEC:
        raise RuntimeError("this case needs an RTL build without the CODEC lanes: make CODEC=0")
    first = usb_words(*USB_PACKETS[0])
    img = compile_desc(get("usb_ls").build(bit_cycles=P_W, nbytes=4, tolerance_ppm=500))
    rep = model(img, role, host={Role.P0: first}, max_ticks=8_000)
    et = rep.trace.engines[0]
    assert not et.bus_events and not et.halted and not et.events, (et.bus_events, et.events)
    if role == Role.P0:   # D− left at its idle 1 through the XFERs: it changes at the EOP's RAW SETs only
        dm = [v[1] for v in et.drives if v[1] is not None]
        assert sum(a != b for a, b in zip(dm, dm[1:])) == 2 and et.drives[-1][0] == 1, dm
        assert et.rx == first + [0], et.rx
    else:
        assert not et.rx
    await cosim(dut, rep, role)
