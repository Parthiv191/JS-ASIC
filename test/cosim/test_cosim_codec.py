"""Co-sim of the CODEC lanes (isa §4.10) and the SE0 bus (§4.7): the plan in verification.md §1.

These run on a chip built with the lanes (`make CODEC=1`) and are skipped without them. As in
test_cosim.py, each test first checks on the model that its scenario does what it names."""
import cocotb

from harness import CODEC, GATES, TX_WRITE_CLK, cosim
from test_cosim import model

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import EDGE_LAT, INF, Role
from emu.model.system import Glitch
from emu.protocols import get, slack
from emu.protocols.usb_ls import crc16, words as usb_words

ON = CODEC and not GATES


def need_codec():
    """cocotb runs a test that COCOTB_TEST_FILTER names even with skip set: say why it can't pass."""
    if not ON:
        raise RuntimeError("the CODEC lanes' co-sim needs an RTL build with them: make CODEC=1")
ROLES = [Role.P0, Role.P1, Role.MON]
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
# devOps's frame (test/test_codec.py CAN_FRAME): SOF and an 11-bit ID, then 16 bits, then 10, LSB first
CAN_WORDS = [(0x0140, 16), (0x203D, 16), (0x353, 10)]


def can_img(P=40):
    """The transmitter takes its words, then falls (SOF: the frame's first bit, 0, starts the first
    run) and sends the frame. The first XFER starts at the fall, its anchor, so it has no CHK
    (T2-window: no window for an edge at the anchor); the others have it."""
    d = Description("can", parties=("tx", "rx"), tolerance_ppm=20000)
    ln = d.line("c", owner="tx", idle=1)
    lane = d.lane("C", ln, stuff_n=5)
    bit = d.profile("B", nom=P, min=P - slack(P, 20000), max=P + slack(P, 20000))
    with d.only("tx"):
        for k in range(len(CAN_WORDS)):
            d.pop(f"r{k}")
    d.cond("fall", ln, owner="tx", prof=d.profile("SOF", nom=P, min=0, max=INF))
    for k, (_, n) in enumerate(CAN_WORDS):
        d.xfer(n, lane, owner="tx", prof=bit, src=f"r{k}", dst=f"r{k}", check=k > 0, resync=True)
    for k in range(len(CAN_WORDS)):
        d.push(f"r{k}")
    d.halt()
    return compile_desc(d)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_can_stuffing(dut, role):
    """A CODEC lane with `stuff_n` 5 and no NRZI (CAN's bit stuffing, isa §4.10) in every role,
    against peers 2% slow: a stuffed slot after five equal levels, counted on levels, with the
    stuffed slot starting the next run; CHK and RESYNC on every XFER."""
    need_codec()
    rep = model(can_img(), role, SLOW, host={Role.P0: [w for w, _ in CAN_WORDS]})
    et = rep.trace.engines[0]
    assert et.rx == [w for w, _ in CAN_WORDS] and not et.events, (et.rx, et.events)
    mon = next(e for e in rep.trace.engines if e.role == Role.MON)
    slots = len(mon.samples) - 1                       # the HOLD's sample, then one a slot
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
    on D+ must drive D−, not z (a mutation sample, 12-23: every case had one CODEC lane, at 0)."""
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
@cocotb.parametrize(case=["hold@0", "hold@3", "cond@1", "plain@2", "two@1"], role=ROLES)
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
        assert all(v[1] == 1 - v[0] for v in host.drives if v[0] is not None and v[1] is not None)
    await cosim(dut, rep, role)


# ---- the SE0 bus ------------------------------------------------------------------------------
SE0_CONFIRM = 20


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
    g = [Glitch(wire, t, n, 0) for t, n in se0 for wire in (0, 1)]
    rep = model(img, role, glitches=g)
    et = rep.trace.engines[0]
    stops = [t for t, k in et.bus_events if k == "STOP"]
    assert len(stops) == 2 and 600 < stops[0] < 700 and 1200 < stops[1] < 1300, et.bus_events
    assert et.halted and not et.events
    await cosim(dut, rep, role)
