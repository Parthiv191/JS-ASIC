"""The USB low-speed device firmware (emu/usb_device.py) against tests/usb_host.py, a host written from the
USB 2.0 text that raises on anything the text forbids. Host clocks from table 7-10; the chip's crystal +-100 ppm
moves the ratio by less than the sweep's steps."""
import pytest

from emu.isa import NUM_PROFILES, PROG_DEPTH, Role
from emu.model.engine import Engine
from emu.usb_device import CONFIG, DEVICE, REPORT, build, report
from usb_host import Host, ProtocolError, Stall, Wire, crc, lsb, token_bits


def plug(img=None, **wire):
    e = Engine(img or build(), Role.P1)
    h = Host(Wire(e, **wire))
    h.recovery_ms = 0.01        # 2 ms on a real bus; the device needs 4 us
    return e, h


def enumerated(**wire):
    e, h = plug(**wire)
    assert h.enumerate(reset_ms=0.01) == (DEVICE, CONFIG, REPORT)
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
    m = h.w.margins
    assert 2.4 < min(m.reply) and max(m.reply) < 5.5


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
    assert h.enumerate(reset_ms=0.01) == (DEVICE, CONFIG, REPORT)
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
    assert h.enumerate(addr=77, reset_ms=0.01)[0] == DEVICE
    e.tx.extend(report(0, 5))
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0x50])


@pytest.mark.parametrize("addr", [1, 2, 4, 8, 16, 32, 64, 127])
def test_every_address_bit(addr):
    e, h = plug()
    h.enumerate(addr=addr, reset_ms=0.01)
    assert h.in_(1) is None


def test_exact_at_39_mhz():
    """26 cycles is a low-speed bit exactly at 39 MHz."""
    e, h = plug(build(bit_cycles=26), tick_ns=1000 / 39)
    h.enumerate(reset_ms=0.01)
    assert h.w.margins.next_jitter < 1
