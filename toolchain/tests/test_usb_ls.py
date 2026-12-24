"""The USB low-speed library protocol (emu/protocols/usb_ls.py): a host's DATA packets on D+ and D−,
in every role assignment, with drift, the wire to the slot against a reference built here from the
USB rules (tests/test_codec.py's usb_reference: stuffing, then NRZI), the EOP's length, and a
corrupted packet.

Words: the host's host pushes a packet's bytes two to a word (usb_ls.words); every role pushes the
same words as it received them, then 0 when the CRC16 it received matches the one its CRC unit
computed over the data it received."""
import pytest

from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.compiler import compile_desc
from emu.protocols import get, run_roles
from emu.protocols.usb_ls import crc16, words

from descs import BASE, PERMS, SLOW, diags, perm_id, shortest
from test_codec import usb_reference

ALL = (Role.P0, Role.P1, Role.MON)
PACKETS = [(0xC3, [0xFF, 0x7F, 0xFE, 0x12]), (0x4B, [0x80, 0xDF, 0xFF, 0xFC]), (0xC3, [0x00, 0x01, 0xAA, 0x3F])]


def host_words(packets):
    return [w for pid, data in packets for w in words(pid, data)]


def pushed(packets):
    return [w for pid, data in packets for w in words(pid, data) + [0]]


def crc16_bitwise(data) -> int:
    """CRC-16/USB from its definition, apart from the library's: x^16 + x^15 + x^2 + 1, register
    all 1s, bits in LSB first, the result inverted and sent LSB first."""
    reg = 0xFFFF
    for b in data:
        for i in range(8):
            fb = (reg >> 15 & 1) ^ (b >> i & 1)
            reg = reg << 1 & 0xFFFF
            if fb:
                reg ^= 0x8005
    out = 0
    for i in range(16):      # the register's MSB goes out first, as the field's LSB
        out |= (reg >> (15 - i) & 1) << i
    return out ^ 0xFFFF


def test_crc16():
    """The check value of CRC-16/USB, and the library's CRC against the bit-serial one."""
    assert crc16(b"123456789") == crc16_bitwise(b"123456789") == 0xB4C8
    for _, data in PACKETS:
        assert crc16(data) == crc16_bitwise(data)


def slots(trace, line, start, n, P):
    drv = trace.engines[0].drives
    return [drv[min(start + s * P + P // 2, len(drv) - 1)][line] for s in range(n)]


@pytest.mark.parametrize("nbytes", range(9))
def test_the_wire_is_usb(nbytes):
    """D+ slot by slot is the reference for SYNC, PID, data and CRC16 (stuffed, then NRZI from J);
    D− its complement; then an SE0 of exactly 2 bits and J. The last slot is never short: the SE0
    starts 0 to 3 cycles after its end (sigrok's decoder lost the CRC's last bit to an SE0 that came
    5 cycles into it). The host's instructions take whole 2-cycle steps, so where in that range
    depends on the packet's shape."""
    P = 27
    data = [0xFF, 0x7F, 0xFE, 0x12, 0x80, 0xDF, 0xFF, 0xFC][:nbytes]
    img = compile_desc(get("usb_ls").build(bit_cycles=P, nbytes=nbytes))
    s = System([EngineSpec(img, Role.P0)])
    s.host_push(0, words(0xC3, data))
    t = s.run(20_000)
    crc = crc16(data)
    field = bytes([0x80, 0xC3] + data + [crc & 0xFF, crc >> 8])
    ref = usb_reference(field)
    drv = t.engines[0].drives
    dp = [v[0] for v in drv]
    start = next(k for k in range(3, len(dp)) if dp[k] == 1 and dp[k - 1] == 0)   # SYNC's first K
    assert slots(t, 0, start, len(ref), P) == ref
    assert slots(t, 1, start + 2, len(ref), P) == [1 - x for x in ref]   # D− follows a cycle or two late at the first K
    end = start + len(ref) * P
    se0 = [k for k in range(end - 4, len(drv)) if drv[k][0] == 0 and drv[k][1] == 0]
    assert 0 <= se0[0] - end <= 3 and len(se0) == 2 * P and se0[-1] == se0[0] + 2 * P - 1, (end, se0[:1], len(se0))
    assert drv[se0[-1] + 1][1] == 1                    # J after it


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_every_role_assignment(perm):
    t = run_roles(get("usb_ls").build(), perm, {"host": host_words(PACKETS)})
    assert t.quiescent
    for i, r in enumerate(perm):
        e = t.engines[i]
        assert e.rx == pushed(PACKETS) and not e.events, (r.name, e.rx, e.events)


def shortest_bit(ppm):
    return shortest(lambda P: get("usb_ls").build(bit_cycles=P, tolerance_ppm=ppm), 8, 64, "bit")


def test_shortest_bit():
    """18 cycles at USB's own 1.5% (1.5 Mb/s is 26.7 at 40 MHz), 26 at 2%, set by the receivers'
    farthest sample from a re-anchoring (isa §4.10's T1 credit) and by the SYNC's 7-bit XFER, which
    gets none. At 2% 27 fails where 26 passes: both have P//2 = 13, and 27's samples are farther."""
    assert shortest_bit(15000) == 18
    assert shortest_bit(20000) == 26
    assert diags(get("usb_ls").build(bit_cycles=27, tolerance_ppm=20000))


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("host_fast", [True, False], ids=["host-fast", "host-slow"])
def test_drift_at_the_shortest_bit(host_fast, phase):
    """Rule cross-check for the T1 credit: at the shortest bit the compiler takes at 2%, the host 2%
    faster or slower than both receivers, at each sub-cycle phase, every role reads every packet
    (bytes heavy in 1s, so the longest runs between edges come up)."""
    P = shortest_bit(20000)
    fast, slow = (BASE, SLOW) if host_fast else (SLOW, BASE)
    pk = PACKETS + [(0x4B, [0xFF] * 4), (0xC3, [0x7F, 0xFF, 0xFF, 0xFE])]
    t = run_roles(get("usb_ls").build(bit_cycles=P, tolerance_ppm=20000), ALL, {"host": host_words(pk)},
                  clocks={0: fast, 1: slow, 2: slow}, phases={1: phase, 2: phase})
    for e in t.engines:
        assert e.rx == pushed(pk) and not e.events, (e.role, e.rx, e.events)


def test_a_corrupted_packet_fails_its_crc():
    """A data slot inverted on the wire: the receivers' bytes differ from the host's, and their CRC16
    over them no longer matches the one received, so their status word isn't 0. The host reads back
    its own drive, so its words are as sent. The next packet is read cleanly."""
    P = 27
    clean = run_roles(get("usb_ls").build(bit_cycles=P), ALL, {"host": host_words(PACKETS[:2])})
    dp = [v[0] for v in clean.engines[0].drives]
    start = next(k for k in range(3, len(dp)) if dp[k] == 1 and dp[k - 1] == 0)
    at = start + 20 * P                  # a slot of the first data byte's word, past SYNC and PID
    g = Glitch(0, at, P, 1 - dp[at + 1])
    t = run_roles(get("usb_ls").build(bit_cycles=P), ALL, {"host": host_words(PACKETS[:2])}, glitches=[g])
    assert t.engines[0].rx == pushed(PACKETS[:2])
    n = len(words(*PACKETS[0]))
    for e in t.engines[1:]:
        assert e.rx[:n] != pushed(PACKETS[:1])[:n] and e.rx[n] != 0, (e.role, e.rx)
        assert e.rx[n + 1:] == pushed(PACKETS[1:2]), (e.role, e.rx)
