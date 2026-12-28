"""Co-sim of the library's CAN (emu/protocols/can.py): each role on the RTL, behind a transceiver.

A model bus (toolchain/tests/can_bus.py) runs the whole case first: every node's bits, delayed and
wired together. What the RTL's node sees on R is then forced onto its input lines, its own bits'
echo included, and the RTL is compared with the model as in test_cosim.py. Run it alone:
`make COCOTB_TEST_MODULES=test_cosim_can`."""
import sys
from pathlib import Path

import cocotb

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "toolchain" / d) for d in ("", "tests")]
import can_bus  # noqa: E402
import can_oracle as oracle  # noqa: E402
from can_bus import ACK, FRAME, Node, lows  # noqa: E402
from harness import CODEC, GATES, cosim  # noqa: E402

from emu.compiler import compile_desc  # noqa: E402
from emu.cosim import replay  # noqa: E402
from emu.isa import TX_DEPTH, Role  # noqa: E402
from emu.model.system import EngineSpec  # noqa: E402
from emu.protocols import can  # noqa: E402

ON = CODEC and not GATES
HZ, P = 40_000_000, 80
PINS = (4, 1, 6)        # D, R and a monitor's second R
TX, RX, MON = Role.P0, Role.P1, Role.MON
SOF = 1851              # the sender's first SOF, on D, with a quiet bus from RUN


def frame(ident, data=(), rtr=0, dlc=None):
    return dict(id=ident, rtr=rtr, dlc=len(data) if dlc is None else dlc, data=list(data))


def pushes(f, acked=True):
    return can.pushes(f["id"], f["data"], f["rtr"], f["dlc"], acked)


def words(f):
    return can.words(f["id"], f["data"], f["rtr"], f["dlc"])


SMALL, FULL = frame(0x123, [1, 2, 3]), frame(0x000, [0, 0, 0xFF, 0xFF, 0x55, 0, 0, 0xA5])
REMOTE = frame(0x5C5, rtr=1, dlc=5)
RIVAL = frame(0x7C1, [9])       # its first five bits are recessive: a stuff bit follows the fifth


def at(bits, start, profile="nominal"):
    """The bits as a waveform whose first one, a SOF, falls at tick `start`."""
    return [(0, 1)] + [(t + start, v) for t, v in oracle.render(bits, profile, HZ, lead=0)[1:]]


def damaged(f, how):
    """The frame's bits on the wire, unacknowledged, with one error, then 11 recessive bits."""
    bits = oracle.body(f)
    if how == "crc":
        bits[25] ^= 1
        return oracle.stuff(bits) + [1] * 3 + [1] * 10
    stuffed = oracle.stuff(bits)
    if how == "early":
        return stuffed[:4] + [0] * 7 + [1] * 11
    if how == "stuff":
        return stuffed[:30] + [0] * 7 + [1] * 11
    assert how == "form"
    return stuffed + [0] + [1] * 13


def case(name, role):
    """(image, the nodes with the RTL's first, outside waveforms, ticks, what it must push, the
    MARKs, the event kinds)."""
    flag = name.startswith("flag_")
    img = compile_desc(can.build(error_flag=flag))
    ok = {TX: [0], RX: pushes(SMALL), MON: pushes(SMALL)}
    if name in ("small", "full", "remote"):
        f = {"small": SMALL, "full": FULL, "remote": REMOTE}[name]
        nodes = [Node(r, words(f) if r == TX else []) for r in (role, *(r for r in Role if r != role))]
        return img, nodes, [], SOF + 150 * P, [0] if role == TX else pushes(f), [], []
    if name == "no_ack":
        nodes = [Node(r, words(SMALL) if r == TX else []) for r in (role, TX if role == MON else MON)]
        return img, nodes, [], SOF + 100 * P, [1] if role == TX else pushes(SMALL, False), [], []
    if name.startswith("lost"):
        k = int(name[4:])
        winner = frame(RIVAL["id"] & ~((1 << (11 - k)) - 1), [0x11])
        wave = at(oracle.wire(winner, 1), SOF + 4)
        return img, [Node(TX, words(RIVAL)), Node(RX)], [wave], SOF + 90 * P, [], [can.LOST + k], []
    if name == "late_sof":
        wave = at(oracle.wire(SMALL, 1), SOF - 8)
        return img, [Node(TX, words(RIVAL)), Node(RX)], [wave], SOF + 100 * P, [], [can.LOST + 12], []
    if name == "wins":
        wave = at([0] + oracle.field(0x7D0, 11)[:5], SOF + 4)      # the rival withdraws after its loss
        return img, [Node(TX, words(RIVAL)), Node(RX)], [wave], SOF + 100 * P, [0], [], []
    if name.startswith("queued"):                   # the host's words come while another node sends two frames
        after, clock, want, marks = {"queued": (0, "nominal", [], [can.LOST + 1]),       # REMOTE's ID wins
                                     "queued_fast": (0, "crystal_fast", [], [can.LOST + 12]),   # its SOF is first
                                     "queued_late": (60, "crystal_slow", [0], [])}[name]
        wave = at([b for f in (SMALL, REMOTE) for b in oracle.wire(f, 1) + [1] * 3], SOF, clock)
        return img, [Node(TX, words(RIVAL), at=SOF + after * P), Node(RX)], [wave], SOF + 240 * P, want, marks, []
    if name in ("rejected", "stopped"):             # another node's error flag, over the ACK slot or in the data
        first = len(oracle.wire(SMALL)) - 9 if name == "rejected" else 26
        wave = at([0] * 6 + [1], SOF + first * P + 4)
        return img, [Node(TX, words(SMALL)), Node(RX)], [wave], SOF + 100 * P, [], [can.FLAGGED], []
    if name in ("crystal_fast", "crystal_slow"):    # the sender's clock 0.5% off: RESYNC follows it
        nodes = [Node(role)] + ([Node(RX)] if role == MON else [])
        return img, nodes, [at(oracle.wire(FULL, int(role == RX)), 25 * P, name)], 170 * P, pushes(FULL), [], []
    if name == "mid_frame":
        bits = oracle.wire(FULL, 0) + [1] * 3 + oracle.wire(SMALL, int(role == RX))
        nodes = [Node(role)] + ([Node(RX)] if role == MON else [])
        return img, nodes, [at(bits, -40 * P)], 210 * P, ok[role], [], None
    if name == "glitch":
        wave = [(0, 1), (20 * P, 0), (20 * P + 30, 1)] + at(oracle.wire(SMALL, 1), 40 * P)[1:]
        return img, [Node(role)] + ([Node(RX)] if role == MON else []), [wave], 130 * P, ok[role], [], []
    how = name.split("_")[-1]
    # after an error flag nobody here starts again for a while, as on a real bus
    bits = damaged(SMALL, how) + [1] * (20 if flag else 0) + oracle.wire(SMALL, 1)
    nodes = [Node(role)] + ([Node(RX)] if role == MON else [])
    kinds = {"crc": [], "stuff": ["EDGE", "ABORT"], "early": ["EDGE", "ABORT"], "form": ["LEVEL", "ABORT"]}[how]
    return img, nodes, [at(bits, 25 * P)], 250 * P, [can.ERROR] + ok[role], [], kinds


CASES = ([(n, r) for n in ("small", "full", "remote") for r in Role]
         + [("no_ack", TX), ("no_ack", MON)]
         + [(n, TX) for n in ("lost2", "lost4", "lost10", "late_sof", "wins")]
         + [(n, TX) for n in ("queued", "queued_fast", "queued_late", "rejected", "stopped")]
         + [(n, r) for n in ("mid_frame", "glitch", "crystal_fast", "crystal_slow") for r in (RX, MON)]
         + [(f"bad_{e}", r) for e in ("crc", "stuff", "early", "form") for r in (RX, MON)]
         + [(f"flag_{e}", RX) for e in ("crc", "stuff", "early", "form")])


def on_the_bus(name, role):
    """The case on the model's bus, checked, then the RTL's node alone on what it saw."""
    img, nodes, outside, ticks, want, marks, kinds = case(name, role)
    outside = [[(t, v) for t, v in w if t >= 0] for w in outside]
    r = can_bus.run(img, nodes, ticks, outside)
    me = nodes[0]
    assert me.rx == want, (me.rx, want)
    assert [e.measured for e in me.engine.events if e.kind == "MARK"] == marks
    logged = [k for k in me.kinds if k != "MARK"]
    assert logged == kinds if kinds is not None else logged, logged
    inputs = {TX: [ACK], RX: [FRAME], MON: [FRAME, ACK]}[role]
    glitches = [g for line in inputs for g in lows(r, line, ticks)]
    rep = replay([EngineSpec(can.wired(img, role, *PINS), role)], 0, glitches=glitches,
                 tx={0: [] if me.at else me.tx[:TX_DEPTH]}, late={0: me.late}, max_ticks=ticks + 5000)
    et = rep.trace.engines[0]
    assert et.rx == want and [e.kind for e in et.events] == me.kinds, "the replay isn't the bus run"
    return rep


@cocotb.test(skip=not ON)
@cocotb.parametrize((("name", "role"), CASES))
async def test_can_on_a_bus(dut, name, role):
    """Good frames (stuffing-heavy and remote ones too), a missing ACK, arbitration lost at a plain
    and at a stuffed bit, to an earlier SOF, and won, frames queued on a busy bus, another node's error
    flag, RUN in mid-frame, a glitch, a sender's clock 0.5% off, and a CRC, a stuff (in the ID too) and a
    form error with and without error flags."""
    if not ON:
        raise RuntimeError("needs an RTL build with the CODEC")
    await cosim(dut, on_the_bus(name, role), role, reuse_program=True)
