"""The USB low-speed device firmware (emu/usb_device.py) against tests/usb_host.py, a host written from the
USB 2.0 text that raises on anything the text forbids. Host clocks from table 7-10; the chip's crystal +-100 ppm
moves the ratio by less than the sweep's steps."""
import os
import random
from dataclasses import replace

import pytest

from emu import sigrok
from emu.image import Profile
from emu.isa import INF, NUM_PROFILES, PROG_DEPTH, Role
from emu.model.engine import Engine
from emu.usb_device import CONFIG, DEVICE, REPORT, build, report
from usb_host import J, K, SE0, Host, ProtocolError, Stall, Wire, crc, data_bits, line_states, lsb, pid_bits, token_bits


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


class Script:
    """A device that answers the host's packets, one after the other, with the waves of a list: each is
    [(bit times from the packet's EOP J, line state or None to let go)]."""

    def __init__(self, waves, bit):
        self.waves, self.bit = list(waves), bit
        self.drv, self.tx = [None, None, 1, None], []
        self.t = self.low = 0
        self.wave = []

    def cycle(self, wire):
        self.t += 1
        low = self.drv[0] is None and tuple(wire[:2]) == SE0
        if self.low > self.bit and not low and self.waves:
            self.wave = [(self.t + at * self.bit, x) for at, x in self.waves.pop(0)]
        self.low = self.low + 1 if low else 0
        while self.wave and self.wave[0][0] <= self.t:
            self.drv[:2] = self.wave.pop(0)[1] or (None, None)


DESC, ONES, ZEROS = DEVICE[:8], b"\xff" * 8, bytes(8)
NS = 1.5e-3                                          # bit times in a ns


def wave(data=DESC, pid="DATA0", bits=None, states=None, start=4.0, rate=0.0, se0=2.0, se0_ns=0, j=1.0, edge_ns=0):
    """A data packet, or `bits` after the SYNC, or bare line states, `start` bit times after the host's.
    `rate`: the error of the bit rate; `edge_ns` moves the 20th edge."""
    states = states or line_states(bits or data_bits(pid, data))
    at = [start + i / (1 + rate) for i in range(len(states))]
    edges = [i for i, s in enumerate(states) if i == 0 or s != states[i - 1]]
    end = at[edges[-1]] + len(states) - edges[-1] + se0_ns * NS     # on time after the last edge, whatever the rate
    if edge_ns:
        at[edges[19]] += edge_ns * NS
    packet = [(at[i], states[i]) for i in edges]
    return [(start - 0.5, J)] + packet + [(end, SE0), (end + se0, J), (end + se0 + j, None)]


def flipped(n):
    bits = data_bits("DATA0", DESC)
    bits[n] ^= 1
    return bits


GOOD = wave()
END = GOOD[-1][0]
FAULTS = {   # name: the device's waves, what the host says. Of two waves the first one's ACK is lost.
    "no answer": ([], "three tries"),
    "too early": ([wave(start=1.9)], "the reply starts"),
    "too late": ([wave(start=6.6)], "the reply starts"),
    "after the host gave up": ([wave(start=25)], "unasked"),
    **{f"rate {rate:+.1%}, {name}": ([wave(bits=bits, rate=rate)], "a bit rate") for rate in (-0.016, 0.016)
       for name, bits in (("text", data_bits("DATA0", DESC)), ("ones", data_bits("DATA0", ONES)),
                          ("zeros", data_bits("DATA0", ZEROS)), ("a NAK", pid_bits("NAK")))},
    "an edge 100 ns late": ([wave(edge_ns=100)], "jitter"),
    "a short SE0": ([wave(se0=1.8)], "an EOP of"),
    "a long SE0": ([wave(se0=2.3)], "an EOP of"),
    "the SE0 early": ([wave(se0_ns=-50)], "the SE0 starts"),
    "the SE0 late": ([wave(se0_ns=110)], "the SE0 starts"),
    "no J after the SE0": ([wave(j=0)], "not driven"),
    "a quarter bit of J": ([wave(j=0.25)], "not driven"),
    "lets go in the packet": ([GOOD[:10] + [(GOOD[10][0], None)] + GOOD[11:]], "not driven"),
    "holds the bus": ([wave(j=3)], "holds the bus"),
    "SYNC two bits short": ([wave(states=line_states(data_bits("DATA0", DESC))[2:])], "a bad SYNC"),
    "ends in half a byte": ([wave(bits=data_bits("DATA0", DESC) + [0, 1, 0, 1])], "a bad SYNC or length"),
    "no bit stuffing": ([wave(states=line_states(pid_bits("DATA0")) + [J] * 8)], "without a transition"),
    "a wrong PID check": ([wave(bits=flipped(5))], "a bad PID"),
    "a wrong data bit": ([wave(bits=flipped(12))], "a bad CRC16"),
    "a wrong CRC16": ([wave(bits=flipped(-1))], "a bad CRC16"),
    "nine bytes": ([wave(DEVICE[:9])], "IN answered"),
    "an ACK for data": ([wave(bits=pid_bits("ACK"))], "IN answered"),
    "a wrong toggle": ([wave(pid="DATA1")], "wanted DATA0"),
    "a wrong toggle, its ACK lost": ([wave(pid="DATA1")] * 2, "wanted DATA0"),
    "no repeat after a lost ACK": ([GOOD, wave(ONES, "DATA1")], "wanted"),
    "a repeat with other data": ([GOOD, wave(ONES)], "wanted"),
    "talks while the host does": ([GOOD + [(END + 3, K), (END + 8, None)]], "both drive"),
    "talks when nobody asked": ([GOOD + [(END + 40, K), (END + 48, None)]], "unasked"),
}


def ask(waves):
    """One IN to a scripted device, with 5 ns ticks so that a rate is what it says."""
    w = Wire(Script(waves, 1 / NS / 5), tick_ns=5)
    h = Host(w, spare_ticks=100 * w.bit)
    w.run(100)
    h.drop_acks = max(0, len(waves) - 1)
    return h.in_(0)


@pytest.mark.parametrize("fault", FAULTS)
def test_the_host_rejects(fault):
    waves, says = FAULTS[fault]
    with pytest.raises(ProtocolError, match=says):
        ask(waves)


def lane(**bits):
    img = build()
    img.lanes[0] = replace(img.lanes[0], **bits)
    return img


def short_eop():
    img = build()
    img.profiles[3] = Profile("EOP", 0, 40, INF)
    return img


@pytest.mark.parametrize("img, says", [(build(turn=20), "both drive"), (build(turn=230), "the reply starts"),
                                       (lane(stuff_n=0), "a bad SYNC or length"), (lane(stuff_n=6), "a bad SYNC or length"),
                                       (short_eop(), "an EOP of")],
                         ids=["answers early", "answers late", "no stuffing", "stuffs after five", "a short SE0"])
def test_the_host_rejects_broken_firmware(img, says):
    e, h = plug(img)
    with pytest.raises(ProtocolError, match=says):
        h.enumerate()


@pytest.mark.parametrize("ok", [{}, dict(rate=0.014), dict(rate=-0.014), dict(edge_ns=80), dict(start=2.1),
                                dict(start=6.4)])
def test_the_host_accepts(ok):
    """What the text still allows, so a rejection above is for its fault alone."""
    assert ask([wave(**ok)]) == DESC
    assert ask([wave(**ok)] * 2) == DESC            # a repeat after a lost ACK


@pytest.mark.parametrize("rate", [-0.016, 0.016])
def test_the_firmware_at_a_wrong_rate(rate):
    e, h = plug(tick_ns=1 / NS / 27 / (1 + rate))
    with pytest.raises(ProtocolError, match="a bit rate"):
        h.enumerate()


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


def test_suspend_and_resume():
    """3 ms without a keep-alive, then a resume (1 ms here; test_real_time has the 20) and a token at once."""
    e, h = enumerated()
    h.w.ms(3.1)
    h.w.resume(1)
    assert h.control_read(0x80, 6, 0x0100, 0, 18) == DEVICE
    move(e, h, 1)
    assert h.retries == 0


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


def test_every_length_asked():
    """The first wLength bytes of a descriptor, or all of it (§9.4.3), and never late between two sends."""
    e, h = enumerated()
    before = len(e.events)
    for rtype, value, whole in (0x80, 0x0100, DEVICE), (0x80, 0x0200, CONFIG), (0x81, 0x2200, REPORT):
        for n in range(1, len(whole) + 2):
            h.drop_acks = n % 3 == 0                 # and some packets twice
            assert h.control_read(rtype, 6, value, 0, n) == whole[:n]
    assert "OVERRUN" not in {x.kind for x in e.events[before:]}


def test_status_and_configuration():
    e, h = enumerated()
    status = lambda recipient, index=0: h.control_read(0x80 | recipient, 0, 0, index, 2)
    configuration = lambda: h.control_read(0x80, 8, 0, 0, 1)
    assert status(0) == b"\1\0" and status(1) == status(2, 0x81) == b"\0\0"     # self-powered; not halted
    assert configuration() == b"\1"
    h.control_write(0, 9, 0, 0)
    assert configuration() == b"\0"
    with pytest.raises(Stall):
        h.control_write(0, 9, 2, 0)                  # there is no such one, and nothing changes
    assert configuration() == b"\0"
    h.control_write(0, 9, 1, 0)
    assert configuration() == b"\1"
    h.reset(0.01)
    h.set_address(9)
    assert configuration() == b"\0"


def move(e, h, n):
    """One report through both polls."""
    e.tx.extend(report(n, n))
    assert h.in_(1) is None and h.in_(1) == bytes([0, n * 0x11])


def test_clear_halt_resets_the_toggle():
    e, h = enumerated()
    move(e, h, 1)
    h.control_write(2, 1, 0, 0x80)                   # endpoint 0's: not this toggle
    move(e, h, 2)
    move(e, h, 3)
    h.control_write(2, 1, 0, 0x81)
    h.toggle[1] = 0
    move(e, h, 4)


def test_reports_in_the_middle_of_a_control_read():
    """Linux polls endpoint 1 while it asks for descriptors. Both toggles: they share r6 with the bytes left."""
    e, h = enumerated()
    h.setup([0x80, 6, 0, 2, 0, 0, 34, 0])
    got = b""
    for n in range(1, 6):
        got += h.in_(0)
        move(e, h, n)
    h.toggle[0] = 1
    h.out(0, b"")
    assert got == CONFIG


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
    apart, a suspend of 5 ms with a resume of 20 ms, and idle long enough that `now` wraps its 24 bits (419 ms)."""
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
    h.w.ms(5)                                       # suspend
    h.w.resume(20)
    h.next_frame = h.w.t
    h.pause(10 * ms)
    h.pause(max(0, (1 << 24) + ms - h.w.t))
    e.tx.extend(report(1, 2))
    assert h.in_(1) is None and h.in_(1) == bytes([0, 0x21])
    assert h.w.t > 1 << 24 and h.retries == 0
