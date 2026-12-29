"""The USB device firmware (toolchain/emu/usb_device.py) on the RTL: a session of tests/usb_host.py's host
with the model's engine gives the wire, and co-sim replays it into the chip. The host reacts only to pins that
co-sim then compares on every clk, so the chip would have the same session. Not in the default modules:

    make COCOTB_TEST_MODULES=test_cosim_usb_device"""
import sys
from itertools import groupby

import cocotb

from harness import CODEC, GATES, HERE, cosim

sys.path.insert(0, str(HERE.parents[1] / "toolchain" / "tests"))

from emu.cosim import replay  # noqa: E402
from emu.isa import Role  # noqa: E402
from emu.model.engine import Engine  # noqa: E402
from emu.model.system import EngineSpec, Glitch  # noqa: E402
from emu.usb_device import CONFIG, DEVICE, REPORT, build, report  # noqa: E402
from usb_host import Host, Wire  # noqa: E402

BEFORE = report(3, -2)                       # in the TX FIFO before RUN
LATE = dict(zip((5000, 6000), report(-7, 7, 5)))   # written while the chip enumerates


def session(play, **wire):
    e = Engine(build(), Role.P1)
    e.tx.extend(BEFORE)
    w = Wire(e, **wire)
    w.feed = LATE
    h = Host(w)
    play(h)
    return w


def as_replay(w):
    """The host's side of the wire as glitches: each line where the chip doesn't drive it."""
    glitches = []
    for line in (0, 1):
        t = 0
        for v, run in groupby(w.log, key=lambda x: None if x[1][line] else x[0][line]):
            n = len(list(run))
            if v is not None:
                glitches.append(Glitch(line, t, n, v))
            t += n
    rep = replay([EngineSpec(build(), Role.P1)], 0, glitches=glitches, tx={0: BEFORE},
                 late={0: sorted(LATE.items())}, max_ticks=len(w.log) + 5000)
    mine = [tuple(v is not None for v in d[:2]) for d in rep.trace.engines[0].drives[:len(w.log)]]
    assert mine == [who for _, who in w.log], "the replay isn't the session"
    return rep


def reads(h):
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0xE3])
    assert h.in_(1) is None and h.in_(1) == bytes([5, 0x79])
    assert h.in_(1) is None


def everything(h):
    """Enumeration, reports, and every other request the firmware answers without a STALL."""
    assert h.enumerate() == (DEVICE, CONFIG, REPORT)
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0xE3])
    h.control_write(2, 1, 0, 0x81)               # CLEAR_FEATURE(halt): the next report is DATA0 again
    h.toggle[1] = 0
    assert h.in_(1) is None and h.in_(1) == bytes([5, 0x79])
    assert [h.control_read(0x80 | r, 0, 0, i, 2) for r, i in ((0, 0), (1, 0), (2, 0x81))] == [b"\1\0", b"\0\0", b"\0\0"]
    for n in 1, 4, 11, 16:                       # a word cut in two, a word, a second packet, no short one
        assert h.control_read(0x80, 6, 0x0200, 0, n) == CONFIG[:n]
    assert h.control_read(0x80, 8, 0, 0, 1) == b"\1"
    h.control_write(0, 9, 0, 0)
    assert h.control_read(0x80, 8, 0, 0, 1) == b"\0"


def trouble(h):
    """The host 500 ppm fast with jitter: corrupted packets and lost ACKs."""
    assert h.enumerate(addr=77)[0] == DEVICE
    h.corrupt = [25]
    h.drop_acks = 2
    reads(h)
    h.corrupt = [None, 40]
    assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE
    assert h.retries == 4


def asleep(h):
    """3.1 ms of idle, a suspend, then a resume. The K is 1 ms, not the 20 a host sends: 10 minutes here."""
    h.w.run(400)
    h.reset(0.01)
    h.set_address(5)
    assert h.in_(1) is None
    h.w.ms(3.1)
    h.w.resume(1)
    assert h.in_(1) == bytes([0, 0xE3])
    assert h.control_read(0x80, 6, 0x0200, 0, 9) == CONFIG[:9]
    assert h.retries == 0


@cocotb.test(skip=GATES or not CODEC)
@cocotb.parametrize(case=[0, 1, 2])
async def test_usb_device(dut, case):
    play, wire = [(everything, {}), (trouble, dict(host_ppm=-500, jitter_ns=37.5, skew_ns=50, phase=0.4)),
                  (asleep, {})][case]
    w = session(play, **wire)
    dut._log.info(f"{len(w.log)} ticks, {len(w.packets)} packets")
    await cosim(dut, as_replay(w), Role.P1)
