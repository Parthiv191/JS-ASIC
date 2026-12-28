"""CAN 2.0A (emu/protocols/can.py) on a bus of transceivers (can_bus.py), against a reference written
from the Bosch specification (can_oracle.py) and, where it is installed, sigrok's decoder."""
import functools
import os

import can_bus as bus
import can_oracle as oracle
import pytest
from can_bus import ACK, FRAME, Node

from emu import sigrok
from emu.compiler import CompileError, compile_desc
from emu.isa import PROG_DEPTH, Role
from emu.protocols import can

HZ, P = 40_000_000, 80
TX, RX, MON = Role.P0, Role.P1, Role.MON
SOF = 1851          # the sender's first SOF, on D, with a quiet bus from RUN


@functools.cache
def image(**params):
    return compile_desc(can.build(**params))


def frame(ident, data=(), rtr=0, dlc=None):
    return dict(id=ident, rtr=rtr, dlc=len(data) if dlc is None else dlc, data=list(data))


SMALL = frame(0x123, [1, 2, 3])
REMOTE = frame(0x5C5, rtr=1, dlc=5)
# every length, long runs of each level, a remote frame, and stuffed CRCs that end in five equal bits
FRAMES = [frame(0x555, [0x0F, 0xF0, 0x3C, 0xA5, 0x5A, 0xFF, 0x00, 0x81][:n]) for n in range(9)] + [
    frame(0x000, [0x00] * 8), frame(0x7EF, [0xFF] * 8), REMOTE, frame(1477, [146]), frame(1467)]


def words(frames):
    return [w for f in frames for w in can.words(f["id"], f["data"], f["rtr"], f["dlc"])]


def pushes(frames, acked=True):
    return [w for f in frames for w in can.pushes(f["id"], f["data"], f["rtr"], f["dlc"], acked)]


def heard(frames, acked=True):
    return [dict(f, ack=acked) for f in frames], []


def length(frames, more=40):
    return SOF + P * (sum(len(oracle.wire(f)) + 9 for f in frames) + more)


def outside(bits, start):
    """Another node's bits, the first (a SOF) at tick `start`."""
    return [(0, 1)] + [(t + start, v) for t, v in oracle.render(bits, "nominal", HZ, lead=0)[1:]]


def marks(node):
    return [e.measured for e in node.engine.events if e.kind == "MARK"]


def received(rx):
    """A receiver's pushes as [(header, data words, status)], and the number of ERRORs."""
    got, errors, k = [], 0, 0
    while k < len(rx):
        head = rx[k]
        k += 1
        if head == can.ERROR:
            errors += 1
            continue
        n = 0 if head & 0x10 else (min(head & 0xF, 8) + 1) // 2
        got.append((head, rx[k:k + n], rx[k + n]))
        k += n + 1
    return got, errors


def test_the_references_crc_is_can():
    """CRC-15/CAN's published check value."""
    assert oracle.number(oracle.crc([b for c in b"123456789" for b in oracle.field(c, 8)])) == 0x059E


@pytest.mark.parametrize("ident,data,crc", [(0x110, "0011", 0x4C12), (0x222, "0011223344", 0x66DA),
                                            (0x550, "aabbccddeeff0a0b", 0x4FBC)])
def test_a_real_controllers_crc(ident, data, crc):
    """The CRC sequences on a Microchip MCP2515's CAN_RX pin, from sigrok-dumps' captures of its demo board
    (can/microchip_mcp2515dm-bm). They cover which bits the CRC runs over, too."""
    assert oracle.number(oracle.body(frame(ident, bytes.fromhex(data)))[-15:]) == crc


# Three frames on a Microchip MCP2515's CAN_RX pin at 125 kbit/s, acknowledged on their bus: how long the
# pin stayed at each level, in samples at 4 MHz, from the first SOF on. From sigrok-dumps,
# can/microchip_mcp2515dm-bm/mcp2515dm-bm-125kbits_msg_222_5bytes.sr (github.com/sigrokproject/sigrok-dumps,
# commit 80d38499e653), whose README says "Unless noted otherwise, all dump files are hereby released into
# the public domain by their authors."; that folder's README notes nothing else.
RECORDED = [
    [64, 32, 96, 32, 96, 32, 160, 64, 32, 32, 160, 32, 160, 32, 32, 32, 97, 31, 65, 31, 97, 32,
     96, 64, 64, 64, 32, 32, 96, 32, 64, 64, 64, 64, 32, 64, 32, 64, 32, 32, 32, 31, 32],
    [64, 32, 96, 32, 96, 32, 160, 64, 32, 32, 160, 32, 161, 31, 33, 31, 97, 32, 64, 32, 96, 32,
     96, 64, 64, 64, 32, 32, 96, 32, 64, 64, 64, 64, 32, 64, 32, 64, 32, 32, 32, 31, 32],
    [65, 31, 97, 32, 96, 32, 160, 64, 32, 32, 160, 32, 160, 32, 32, 32, 96, 32, 64, 32, 96, 32,
     96, 64, 64, 64, 32, 32, 96, 32, 65, 63, 65, 63, 33, 64, 32, 64, 32, 32, 32, 31, 32]]


def test_frames_recorded_from_a_real_controller():
    """Our receiver and monitor read them, 24 bits apart here (0.6 s and more on the recording)."""
    tick, idle = HZ // 4_000_000, 24 * 32
    wave = [(0, 1)]
    t = idle
    for runs in RECORDED:
        for k, n in enumerate(runs):
            wave.append((t * tick, k % 2))
            t += n
        wave.append((t * tick, 1))
        t += idle
    f = frame(0x222, bytes.fromhex("0011223344"))
    nodes = [Node(RX), Node(MON)]
    r = bus.run(image(bit_cycles=320), nodes, t * tick, [wave])
    assert [n.rx for n in nodes] == [pushes([f] * 3)] * 2 and not any(n.kinds for n in nodes)
    assert oracle.decode({"rxd": r}, HZ, bps=125_000) == heard([f] * 3)


# ------------------------------------------------------------------ good frames
@pytest.mark.parametrize("bit_cycles", [64, 160, 320])
def test_other_bit_rates(bit_cycles):
    """625 kbit/s, the fastest, then 250 and 125 kbit/s."""
    frames = [FRAMES[8], FRAMES[10], REMOTE, FRAMES[0]]
    nodes = [Node(TX, words(frames)), Node(RX), Node(MON)]
    r = bus.run(image(bit_cycles=bit_cycles), nodes, length(frames) * bit_cycles // P)
    assert [n.rx for n in nodes] == [[0] * 4, pushes(frames), pushes(frames)] and not any(n.kinds for n in nodes)
    assert oracle.decode({"rxd": r}, HZ, bps=HZ // bit_cycles) == heard(frames)


@pytest.mark.parametrize("loop,error_flag", [(2, False), (4, True), (20, False)])
def test_three_roles_on_one_bus(loop, error_flag):
    """`loop`: a transceiver's delay, D to R, 50 to 500 ns."""
    nodes = [Node(TX, words(FRAMES)), Node(RX), Node(MON)]
    r = bus.run(image(error_flag=error_flag), nodes, length(FRAMES), loop=loop)
    assert [n.rx for n in nodes] == [[0] * len(FRAMES), pushes(FRAMES), pushes(FRAMES)]
    assert not any(n.kinds for n in nodes)
    assert oracle.decode({"rxd": r}, HZ) == heard(FRAMES)


@pytest.mark.parametrize("loop", [3, 18])
@pytest.mark.parametrize("slow", [TX, RX])
def test_crystals_one_percent_apart(slow, loop):
    """Each party 0.5% off, the most CAN 2.0 allows without its section 9, over full frames, at the
    shortest and the longest transceiver delay that still work then."""
    nodes = [Node(r, words(FRAMES) if r == TX else [], clock=(99, 100) if r == slow else (1, 1)) for r in (TX, RX)]
    bus.run(image(), nodes, length(FRAMES) * 102 // 100, loop=loop)
    assert [n.rx for n in nodes] == [[0] * len(FRAMES), pushes(FRAMES)]
    assert not any(n.kinds for n in nodes)


def test_nobody_acknowledges():
    """The sender says so and goes on; nobody hangs."""
    nodes = [Node(TX, words(FRAMES[:4])), Node(MON)]
    r = bus.run(image(), nodes, length(FRAMES[:4]))
    assert [n.rx for n in nodes] == [[can.NO_ACK] * 4, pushes(FRAMES[:4], acked=False)]
    assert oracle.decode({"rxd": r}, HZ) == heard(FRAMES[:4], acked=False)


@pytest.mark.parametrize("ppm", [-9800, 9800])
def test_our_wire_at_a_controllers_clock_limit(ppm):
    """A receiver at the paper's limit for the reference's bit timing (0.98%) reads the sender's wire."""
    assert oracle.tolerance(**oracle.TIMING) >= abs(ppm) / 1e6
    nodes = [Node(TX, words(FRAMES)), Node(RX)]
    r = bus.run(image(), nodes, length(FRAMES))
    assert oracle.decode({"rxd": r}, HZ, ppm=ppm) == heard(FRAMES)


@pytest.mark.parametrize("profile", sorted(oracle.PROFILES))
def test_the_references_sender(profile):
    """The reference sends and leaves the ACK slot to us."""
    wave = oracle.waveform(FRAMES, profile, HZ, rng_seed=1)["rxd"]
    nodes = [Node(RX), Node(MON)]
    r = bus.run(image(), nodes, wave[-1][0] + 20 * P, [wave])
    assert [n.rx for n in nodes] == [pushes(FRAMES)] * 2 and not any(n.kinds for n in nodes)
    assert oracle.decode({"rxd": r}, HZ) == heard(FRAMES)


EXE = sigrok.find()


@pytest.mark.skipif(EXE is None and not os.environ.get("SIGROK_CLI"), reason="sigrok-cli not found")
@pytest.mark.parametrize("acked", [True, False])
def test_sigrok(acked):
    """Its decoder reads the fields and the stuffing; it doesn't check the CRC, so that is compared.
    It looks for data in a remote frame of a length above 0, which CAN 2.0A says has none (3.1.2)."""
    frames = [f for f in FRAMES if not f["rtr"]] + [frame(0x5C5, rtr=1)]
    r = bus.run(image(), [Node(TX, words(frames))] + [Node(RX)] * acked, length(frames))
    got = [text for _, text in sigrok.decode(
        {"rxd": r}, length(frames), ["can:can_rx=rxd:nominal_bitrate=500000:sample_point=75"],
        "can=id:rtr:dlc:data:crc-sequence:crc-delimiter:ack-slot:ack-delimiter:eof:warnings", exe=EXE)]
    want = []
    for f in frames:
        want += [f"Identifier: {f['id']} (0x{f['id']:x})",
                 f"Remote transmission request: {'remote' if f['rtr'] else 'data'} frame",
                 f"Data length code: {f['dlc']}"]
        want += [f"Data byte {k}: 0x{b:02x}" for k, b in enumerate(f["data"])]
        want += [f"CRC-15 sequence: 0x{oracle.number(oracle.body(f)[-15:]):04x}", "CRC delimiter: 1",
                 f"ACK slot: {'ACK' if acked else 'NACK'}", "ACK delimiter: 1", "End of frame"]
    assert got == want


# ------------------------------------------------------------------ errors
CLEAN = oracle.wire(SMALL)
CRC_END = len(oracle.stuff(oracle.body(SMALL)))         # the CRC delimiter's bit


def reads_as_extended(bits):
    """Whether these bits, destuffed, have a recessive IDE."""
    out, run = [], 0
    for k, b in enumerate(bits):
        if run == 5:
            if b == bits[k - 1]:
                return False                            # a stuff error first
            run = 1
            continue
        run = run + 1 if k and b == bits[k - 1] else 1
        out.append(b)
        if len(out) == 14:
            return out[13] == 1


@pytest.mark.parametrize("group", range(4))
def test_one_wrong_bit_is_never_a_good_frame(group):
    """Each bit of a frame flipped, but for the ACK slot and the last bit of the end of frame, which a
    receiver doesn't judge (4). No ACK, and the bus is usable again two frames later at the latest."""
    after = [frame(0x2AA, [0x55]), frame(0x2AB, [0x56])]
    for k in range(group, len(CLEAN) - 1, 4):
        if k in (0, CRC_END + 1):
            continue                                    # without its SOF it is another frame, later
        bits = list(CLEAN)
        bits[k] ^= 1
        bits += [1] * 3 + [b for f in after for b in oracle.wire(f) + [1] * 3]
        nodes = [Node(RX), Node(MON)]
        bus.run(image(), nodes, 25 * P + len(bits) * P + 20 * P, [outside(bits, 25 * P)])
        for n in nodes:
            got, errors = received(n.rx)
            assert all(g in received(pushes(after))[0] for g in got), (k, n.role, got)
            assert got and got[-1] == received(pushes(after[1:]))[0][0], (k, n.role, got)
            assert errors == (not reads_as_extended(bits)), (k, n.role)


def damaged(how):
    bits = oracle.body(SMALL)
    if how == "crc":
        bits[25] ^= 1
        return oracle.stuff(bits) + [1] * 10
    stuffed = oracle.stuff(bits)
    if how == "stuff_low":
        return stuffed[:33] + [0] * 6
    if how == "early_low":
        return stuffed[:4] + [0] * 6                    # in the ID
    if how == "stuff_high":
        return stuffed[:33] + [1] * 6
    return {"delimiter": stuffed + [0] + [1] * 9, "ack_delimiter": stuffed + [1, 1, 0] + [1] * 7,
            "end": stuffed + [1] * 6 + [0] + [1] * 3}[how]


def sixth(bits):
    """The bit after the sixth equal one."""
    return next(k for k in range(6, len(bits)) if len(set(bits[k - 6:k])) == 1)


# (the error, the bits from SOF to where the specification starts the error flag (6.2), events)
ERRORS = [("crc", len(damaged("crc")) - 7, []), ("stuff_low", sixth(damaged("stuff_low") + [1]), ["EDGE", "ABORT"]),
          ("early_low", sixth(damaged("early_low") + [1]), ["EDGE", "ABORT"]),
          ("stuff_high", sixth(damaged("stuff_high") + [1]), ["EDGE", "ABORT"]),
          ("delimiter", CRC_END + 1, ["LEVEL", "ABORT"]),
          ("ack_delimiter", CRC_END + 3, ["LEVEL", "ABORT"]), ("end", CRC_END + 7, ["LEVEL", "ABORT"])]


@pytest.mark.parametrize("how,flag_at,kinds", ERRORS)
@pytest.mark.parametrize("error_flag", [False, True])
def test_an_error(how, flag_at, kinds, error_flag):
    after = [frame(0x2AA, [0x55]), SMALL]
    bits = damaged(how) + [1] * 20 + [b for f in after for b in oracle.wire(f) + [1] * 3]
    if how.endswith("high") and not error_flag:
        after = after[1:]                               # can.py's limits: nobody made a rising edge
    start = 25 * P
    nodes = [Node(RX), Node(MON)]
    bus.run(image(error_flag=error_flag), nodes, start + (len(bits) + 20) * P, [outside(bits, start)])
    for n in nodes:
        assert n.rx == [can.ERROR] + pushes(after)
        # a monitor logs the flag too, as a bus that isn't quiet yet
        assert n.kinds[:2] == kinds and set(n.kinds) <= {"EDGE", "LEVEL", "ABORT"}
    lows = [(t, t1 - t) for (t, v), (t1, _) in zip(nodes[0].d, nodes[0].d[1:]) if v == 0]
    if how == "ack_delimiter" or how == "end":
        assert lows.pop(0)[0] < start + flag_at * P     # the frame had its ACK by then
    if error_flag:
        at, n = lows.pop(0)
        assert 0 <= at - start - flag_at * P <= P // 4 and abs(n - 6 * P) <= 2
    assert len(lows) == len(after)                      # the good frames' ACKs
    assert all(abs(n - P) <= 2 for _, n in lows)


@pytest.mark.parametrize("ns", [200, 800])
def test_a_glitch_is_not_a_frame(ns):
    """Dominant, but recessive again by the sample point: no error, no flag, and the next frame is read."""
    start, glitch = 40 * P, (22 * P, ns * HZ // 10**9, 0)
    nodes = [Node(RX), Node(MON)]
    bus.run(image(error_flag=True), nodes, start + 90 * P, [outside(oracle.wire(SMALL), start)], noise=[glitch])
    assert [n.rx for n in nodes] == [pushes([SMALL])] * 2 and not any(n.kinds for n in nodes)
    assert len([1 for _, v in nodes[0].d if v == 0]) == 1


def test_an_extended_frame_is_skipped():
    """CAN 2.0B's 29-bit frame (SRR and IDE recessive): no push, no ACK, no error flag."""
    head = [0] + oracle.field(0x123, 11) + [1, 1] + oracle.field(0x15555, 18) + [0, 0, 0] + oracle.field(1, 4)
    bits = head + oracle.field(0x42, 8)
    bits = oracle.stuff(bits + oracle.crc(bits)) + [1, 0, 1] + [1] * 10
    start = 25 * P
    skipped = len(bits)
    bits += oracle.wire(SMALL)
    nodes = [Node(RX), Node(MON)]
    bus.run(image(error_flag=True), nodes, start + (len(bits) + 20) * P, [outside(bits, start)])
    assert [n.rx for n in nodes] == [pushes([SMALL])] * 2
    assert all(t > start + skipped * P for t, v in nodes[0].d if v == 0)


@pytest.mark.parametrize("into", range(3, 100, 13))
def test_run_in_mid_frame(into):
    """RUN rises `into` bits into another node's frame: that one is ignored, the next one counts."""
    full = frame(0x000, [0, 0, 0xFF, 0xFF, 0x55, 0, 0, 0xA5])
    bits = oracle.wire(full, ack=0) + [1] * 3 + oracle.wire(SMALL)
    wave = [(0, bits[into])] + [(t - into * P, v) for t, v in outside(bits, 0) if t > into * P]
    nodes = [Node(RX), Node(MON)]
    bus.run(image(error_flag=True), nodes, (len(bits) - into + 20) * P, [wave])
    assert [n.rx for n in nodes] == [pushes([SMALL])] * 2
    assert len([1 for _, v in nodes[0].d if v == 0]) == 1          # its ACK, and no error flag


# ------------------------------------------------------------------ arbitration
def contest(ours, theirs, offset=4, loop=4):
    """Another node starts `offset` ticks from our SOF. Returns the nodes, and what the reference hears."""
    nodes = [Node(TX, words([ours])), Node(RX)]
    r = bus.run(image(), nodes, SOF + 130 * P, [outside(theirs, SOF + offset)], loop=loop)
    return nodes, oracle.decode({"rxd": r}, HZ), r


@pytest.mark.parametrize("ident,bits", [(0x7EF, range(12)), (0x07F, (4, 8, 10)), (0x3E7, (1, 5, 10))])
def test_losing_arbitration(ident, bits):
    """At every bit, stuffed or not, the winner's frame is whole and our sender is off the bus."""
    for k in bits:
        if k < 11:
            ours = frame(ident, [9])
            if not ident >> (10 - k) & 1:
                continue
            winner = frame(ident & ~((2 << (10 - k)) - 1) | 0x15 & ((1 << (10 - k)) - 1), [0x11, 0x22])
        else:
            ours, winner = frame(ident, rtr=1, dlc=1), frame(ident, [0x11])
        nodes, got, _ = contest(ours, oracle.wire(winner))
        assert got == heard([winner]), k
        assert marks(nodes[0]) == [can.LOST + k] and nodes[0].rx == [] and nodes[0].d[-1][1] == 1
        assert nodes[1].rx == pushes([winner])


def test_a_lost_stuff_bit_is_short():
    """Lost at a fifth equal bit: the stuff bit has begun, and is let go within a quarter of a bit."""
    nodes, got, _ = contest(frame(0x7EF, [9]), oracle.wire(frame(0x7D5, [1])))
    assert marks(nodes[0]) == [can.LOST + 5]
    runs = [t1 - t for (t, v), (t1, _) in zip(nodes[0].d, nodes[0].d[1:]) if v == 0]
    assert all(n >= P or n <= P // 4 for n in runs)


@pytest.mark.parametrize("offset", [-60, -12, -8, -3, -1, 0, 2, 14, 30])
def test_another_nodes_sof_near_ours(offset):
    """Whichever came first, the frame with the lower ID is whole: ours waits, stops, or wins."""
    winner = SMALL
    nodes, got, _ = contest(frame(0x7C1, [9]), oracle.wire(winner), offset)
    assert got[0][0] == dict(winner, ack=True) and got[1] == []
    assert nodes[1].rx[:4] == pushes([winner])


@pytest.mark.parametrize("at", [0, 3000])
@pytest.mark.parametrize("offset", [-12, -8, -4])
def test_an_earlier_sof_wins(at, offset):
    """Another node's SOF comes after the sender's last look at a quiet bus but is on R as its own is
    due: it leaves the bus, though its ID is the lower one. `at`: when the host queues the frame."""
    ours, theirs = words([frame(0x123, [9])]), frame(0x7C1, [1, 2])
    quiet = Node(TX, ours, at=at)
    bus.run(image(), [quiet], 80 * P)
    sof = quiet.d[1][0]
    nodes = [Node(TX, ours, at=at), Node(RX)]
    r = bus.run(image(), nodes, sof + 100 * P, [outside(oracle.wire(theirs), sof + offset)])
    assert oracle.decode({"rxd": r}, HZ) == heard([theirs])
    assert marks(nodes[0]) == [can.LOST + 12] and nodes[0].rx == []


def test_winning_arbitration():
    """The other node withdraws at its lost bit; our frame goes on and is acknowledged."""
    ours = frame(0x123, [9])
    nodes, got, _ = contest(ours, oracle.stuff([0] + oracle.field(0x155, 11)[:5]))
    assert got == heard([ours]) and nodes[0].rx == [0] and marks(nodes[0]) == []


# ------------------------------------------------------------------ a busy bus, a rejected frame
@pytest.mark.parametrize("profile", ["nominal", "crystal_slow", "corner_slow", "crystal_fast"])
def test_a_frame_queued_on_a_busy_bus(profile):
    """The host queues a frame at any moment while another node sends lower IDs back to back, 3 bits
    apart: every frame of that node stays whole, and ours loses to one (`LOST`) or comes after them."""
    others = [frame(ident, [k, 0x5A]) for k, ident in enumerate((0x100, 0x2D4, 0x2C1))]
    ours = frame(0x555, [0x33])
    wave = [(t + SOF, v) for t, v in oracle.waveform(others, profile, HZ, rng_seed=1)["rxd"]]
    end = wave[-1][0]
    for at in range(SOF, end, 701):
        nodes = [Node(TX, words([ours]), at=at), Node(RX)]
        r = bus.run(image(), nodes, end + 130 * P, [wave])
        got, bad = oracle.decode({"rxd": r}, HZ)
        lost = marks(nodes[0])
        assert not bad, (at, bad)
        assert got == heard(others + [ours] * (not lost))[0], (at, lost)
        assert (nodes[0].rx, lost) == ([0], []) or (nodes[0].rx == [] and len(lost) == 1
                                                    and can.LOST <= lost[0] <= can.LOST + 12), at


@pytest.mark.parametrize("profile", ["nominal", "crystal_slow"])
@pytest.mark.parametrize("loop", [3, 5])
@pytest.mark.parametrize("theirs,lost", [(0x7D4, None), (0x155, 1), (0x2AB, 4)])
def test_the_ids_decide_on_a_full_bus(theirs, lost, loop, profile):
    """Two nodes wait for the end of a third one's frame, ours (ID 0x2C1) and one with `theirs`, which
    starts 3 bits after it: the lower ID goes first, though the bus is never idle. `lost`: our bit."""
    first, ours, rival = frame(0x100, [0x5A]), frame(0x2C1, [0x33]), frame(theirs, [1])
    bits = oracle.wire(rival)
    if lost is None:                                    # it lets go at its first bit that ours beats
        bits = bits[:next(k for k, (a, b) in enumerate(zip(bits, oracle.wire(ours))) if a > b)] + [1]
    wave = [(t + SOF, v) for t, v in oracle.render(oracle.wire(first) + [1] * 3 + bits, profile, HZ, 1)]
    for at in range(SOF, SOF + 40 * P, 7 * P + 1):
        nodes = [Node(TX, words([ours]), at=at), Node(RX)]
        r = bus.run(image(), nodes, SOF + 220 * P, [wave], loop=loop)
        assert oracle.decode({"rxd": r}, HZ) == heard([first, ours if lost is None else rival]), at
        assert marks(nodes[0]) == ([] if lost is None else [can.LOST + lost]), at


def flagged(f, at, answered=False):
    """The sender's node after another node's error flag, 6 dominant bits from bit `at` of its frame.
    `answered`: our receiver sends its own, too."""
    flag = [(0, 1), (SOF + at * P + 4, 0), (SOF + (at + 6) * P + 4, 1)]
    nodes = [Node(TX, words([f])), Node(RX)]
    bus.run(image(error_flag=answered), nodes, SOF + (len(oracle.wire(f)) + 20) * P, [flag])
    return nodes[0]


def test_a_rejected_frame_is_never_acknowledged():
    """The flag begins at any bit from the data length's to the last of the end of frame, over the ACK
    slot too: a frame counts as sent only if its end of frame ends without an error (4)."""
    for at in range(16, len(CLEAN)):
        node = flagged(SMALL, at)
        assert (node.rx, marks(node)) in (([], [can.FLAGGED]), ([can.NO_ACK], [])), at
        if at >= CRC_END - 5:                           # it is there in the CRC delimiter, or begins later
            assert marks(node) == [can.FLAGGED], at


def test_the_sender_stops_at_an_error_flag():
    """Bytes that end in a recessive bit: it is off the bus at most 9 bits, a byte and its stuff bit,
    after a flag begins."""
    f = frame(0x123, [0x55, 0x01, 0xFF, 0x0F, 0x81])
    end = len(oracle.stuff(oracle.body(f)))
    for at in range(17, end - 16):
        node = flagged(f, at, answered=True)
        assert marks(node) == [can.FLAGGED] and node.rx == [], at
        assert node.d[-1][1] == 1 and node.d[-1][0] <= SOF + (at + 9) * P, at


# ------------------------------------------------------------------ the program
def test_it_fits():
    """The compiler's own limits: every length in one program, at 125 to 500 kbit/s."""
    for bit_cycles in (80, 160, 320):
        assert len(image(bit_cycles=bit_cycles).words) < PROG_DEPTH
    compile_desc(can.build(tolerance_ppm=14500))
    with pytest.raises(CompileError, match="T1-sample"):
        compile_desc(can.build(tolerance_ppm=14900))


def test_pins_follow_the_role():
    pins = {role: [ln.pin for ln in can.wired(image(), role, 4, 1, 6).lines] for role in Role}
    assert pins == {TX: [4, 1], RX: [1, 4], MON: [1, 6]}
    assert (FRAME, ACK) == (0, 1)
    with pytest.raises(ValueError, match="second pin"):
        can.wired(image(), MON, 4, 1)
