"""The USB low-speed device firmware (emu/usb_device.py) against tests/usb_host.py, a host written from the
USB 2.0 text that raises on anything the text forbids. Host clocks from table 7-10; the chip's crystal +-100 ppm
moves the ratio by less than the sweep's steps."""
import os
import random

import pytest

from emu import sigrok
from emu.isa import NUM_PROFILES, PROG_DEPTH, Role
from emu.model.engine import Engine
from emu.usb_device import CONFIG, DEVICE, REPORT, build, report
from usb_host import Host, ProtocolError, Stall, Wire, crc, lsb, token_bits


def plug(img=None, **wire):
    e = Engine(img or build(), Role.P1)
    h = Host(Wire(e, **wire))
    return e, h


def enumerated(**wire):
    e, h = plug(**wire)
    assert h.enumerate() == (DEVICE, CONFIG, REPORT)
    return e, h


def test_the_host_is_right():
    """The host's CRCs on the examples of the USB-IF's paper (Cyclic Redundancy Checks in USB)."""
    for name, addr, ep, want in (("SETUP", 0x15, 0xE, "10111"), ("OUT", 0x3A, 0xA, "11100"), ("IN", 0x70, 4, "01110")):
        assert token_bits(name, addr, ep)[-5:] == [int(b) for b in want]
    assert crc([b for v in range(4) for b in lsb(v, 8)], 16, 0x8005) == [int(b) for b in "1111011101011110"]


def test_it_fits():
    img = build()
    assert len(img.words) <= PROG_DEPTH and len(img.profiles) <= NUM_PROFILES


def test_enumerates_and_reports():
    e, h = enumerated()
    assert h.in_(1) is None                         # nothing to say: NAK
    e.tx.extend(report(3, -2) + report(-7, 7, buttons=5))
    assert h.in_(1) is None                         # the doorbell's poll
    assert h.in_(1) == bytes([0, 0xE3])
    assert h.in_(1) is None
    assert h.in_(1) == bytes([5, 0x79])
    assert h.in_(1) is None and not e.tx
    assert h.retries == 0
    m = h.w.margins                                 # the host holds these to the text's 2 and 6.5; ±95, ±150; -40, 100
    assert min(m.reply) > 3 and max(m.reply) < 5.1  # bit times; the slowest is the NAK after a try at the doorbell
    assert min(m.rate) > -0.0124 and max(m.rate) < -0.0123                          # 27 cycles for 26.67; ±0.015
    assert m.next_jitter < 60 and m.paired_jitter < 118       # ns: 7 and 14 bits of 27 cycles for 26.67
    assert min(m.se0_offset) > 0 and max(m.se0_offset) < 51 and set(m.se0) == {1350.0}


@pytest.mark.parametrize("ppm", [-500, 0, 500])
@pytest.mark.parametrize("phase", [0.0, 0.3, 0.7])
def test_drift(ppm, phase):
    """The host's ±0.05 %, at three phases of the chip's clock."""
    e, h = enumerated(host_ppm=ppm, phase=phase)
    assert h.retries == 0


@pytest.mark.parametrize("seed", range(4))
def test_jitter(seed):
    """±75 ns between consecutive edges, what a device's receiver must take (TDJR1), and a D+/D- skew of 50 ns."""
    e, h = enumerated(jitter_ns=37.5, skew_ns=50, seed=seed)
    assert h.retries == 0


def test_lowest_gap():
    """The host sends its packets 2 bit times apart, tokens after handshakes too (§7.1.18.1)."""
    e, h = plug()
    h.spare = 0
    assert h.enumerate() == (DEVICE, CONFIG, REPORT)
    assert h.retries == 0


def test_a_lost_ack_repeats_the_packet():
    e, h = enumerated()
    e.tx.extend(report(1, 1))
    assert h.in_(1) is None
    h.drop_acks = 2
    assert h.in_(1) == bytes([0, 0x11])             # the repeats have the same toggle and data
    assert h.retries == 2
    h.drop_acks = 1                                 # and in a control read
    assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE


def test_a_corrupted_packet_is_not_answered():
    """A flipped line bit in the token, then in SETUP's data: silence, and the retry works."""
    e, h = enumerated()
    for bad in ([25], [None, 40]):
        h.corrupt = list(bad)
        n = h.retries
        assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE
        assert h.retries == n + 1


def test_other_addresses():
    """Traffic for another device: no answer, and ours goes on."""
    e, h = enumerated()
    h.addr = 6
    with pytest.raises(ProtocolError, match="three tries"):
        h.in_(1)
    with pytest.raises(ProtocolError, match="three tries"):
        h.setup([0x80, 6, 0, 1, 0, 0, 18, 0])
    h.addr = 5
    assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE


def test_stall_and_recovery():
    e, h = enumerated()
    for ask in (lambda: h.control_read(0x80, 6, 0x0300, 0, 255),        # a string
                lambda: h.control_read(0x80, 6, 0x0600, 0, 10),         # a device qualifier
                lambda: h.control_read(0x81, 6, 0x2100, 0, 9)):
        with pytest.raises(Stall):
            ask()
        assert h.control_read(0x80, 6, 0x0100, 0, 8) == DEVICE[:8]


def test_a_reset_takes_the_address_back():
    e, h = enumerated()
    assert h.enumerate(addr=77)[0] == DEVICE
    e.tx.extend(report(0, 5))
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0x50])


@pytest.mark.parametrize("addr", [1, 2, 4, 8, 16, 32, 64, 127])
def test_every_address_bit(addr):
    e, h = plug()
    h.enumerate(addr=addr)
    assert h.in_(1) is None


def test_exact_at_39_mhz():
    """26 cycles is a low-speed bit exactly at 39 MHz."""
    e, h = plug(build(bit_cycles=26), tick_ns=1000 / 39)
    h.enumerate()
    assert h.w.margins.next_jitter < 1


def test_more_asked_than_there_is():
    """Windows asks for 64 bytes more than the report descriptor's 48, so an empty packet has to end it."""
    e, h = enumerated()
    assert h.control_read(0x81, 6, 0x2200, 0, 112) == REPORT
    assert h.control_read(0x80, 6, 0x0200, 0, 255) == CONFIG


def test_all_ones():
    """The most stuffing, both ways."""
    e, h = enumerated()
    h.setup([0xFF] * 8)
    with pytest.raises(Stall):
        h.in_(0)
    e.tx.extend([0xFFFF, 0xFFFF])
    assert h.in_(1) is None and h.in_(1) == b"\xff\xff"


def test_a_doorbell_without_its_report():
    """Why host/usb_device.py sends both in one frame: the firmware waits in its POP and answers nothing."""
    e, h = enumerated()
    e.tx.append(1)
    assert h.in_(1) is None
    with pytest.raises(ProtocolError, match="three tries"):
        h.in_(1)


@pytest.mark.skipif(sigrok.find() is None, reason="sigrok-cli not found (PATH or SIGROK_CLI)")
def test_sigrok_reads_the_session():
    """sigrok's USB decoders: every packet, no error, and the requests with their data."""
    e, h = enumerated()
    w = h.w
    wire = {n: [(t, x[0][i]) for t, x in enumerate(w.log) if t == 0 or w.log[t - 1][0][i] != x[0][i]]
            for i, n in enumerate(("dp", "dm"))}
    stack = ["usb_signalling:dp=dp:dm=dm:signalling=low-speed", "usb_packet"]
    said = [x for _, x in sigrok.decode(wire, len(w.log), stack, "usb_packet")]
    assert sum(x.startswith("SYNC") for x in said) == len(w.packets)
    assert not [x for x in said if "ERR" in x.upper() or "INVALID" in x.upper()]
    assert sigrok.decode(wire, len(w.log), stack, "usb_signalling=error") == []
    asked = [x for _, x in sigrok.decode(wire, len(w.log), stack + ["usb_request"], "usb_request")]
    assert len(asked) == 8 and all(x.endswith(": ACK") for x in asked)
    assert [x for x in asked if REPORT.hex(" ").upper() in x]


@pytest.mark.skipif(not os.environ.get("USB_REAL_TIME"), reason="half a second of bus time: minutes; USB_REAL_TIME=1")
def test_real_time():
    """Real durations (USB 2.0 table 7-14, §9.2.6.3): 100 ms from attach, 50 ms and 10 ms resets with 10 ms after
    each, 2 ms after SET_ADDRESS, a keep-alive every 1 ms with tokens 2 bit times behind some, polls 10 ms
    apart, and idle long enough that `now` wraps its 24 bits (419 ms)."""
    ms = 40_000
    e, h = plug(host_ppm=300)
    h.recovery, h.address_recovery, h.frame = 10 * ms, 2 * ms, ms
    h.next_frame = 100 * ms
    h.w.run(100 * ms)
    h.reset(50)
    assert h.enumerate(reset_ms=10) == (DEVICE, CONFIG, REPORT)
    rng = random.Random(1)
    for k in range(12):
        e.tx.extend(report(k % 8, -(k % 8)))
        for want in (None, bytes([0, k % 8 | (-(k % 8) & 15) << 4])):
            h.pause(rng.choice((0, rng.randrange(ms), 10 * ms)))
            if rng.random() < 0.5:
                h.next_frame = h.w.t                # this token comes right behind a keep-alive
            assert h.in_(1) == want
    h.pause(120 * ms)                               # past the 2^22-cycle clamp
    assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE
    h.pause(max(0, (1 << 24) + ms - h.w.t))
    e.tx.extend(report(1, 2))
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0x21])
    assert h.w.t > 1 << 24 and h.retries == 0
