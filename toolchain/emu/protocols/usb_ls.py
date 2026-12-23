"""USB low speed (1.5 Mb/s): a host's packets, sniffed (isa §4.10, §4.7).

The lines are D+ and D−, push-pull, and the host owns both: J (idle) is D+ low, D− high; K is the
reverse; SE0 is both low. One CODEC lane carries the packet: `nrzi` (a 0 is a transition),
`stuff_n` 7 (a 0 stuffed after six 1s) and `d2_comp` (the chip drives D− as ¬D+). The SE0 bus
detector reads the end of packet. A packet is:

| Field | Bits | On the wire |
|---|---|---|
| SYNC | 8 | KJKJKJKK: a COND RISE on D+ makes the first K, a HOLD K completes it, then 7 bits of 0x40 |
| PID and data | 8 each, LSB first | `nbytes` data bytes after the PID; two bytes to a 16-bit XFER |
| CRC16 | 16, LSB first | CRC-16/USB over the data bytes (poly 0x8005, init 0xFFFF, reflected, xorout 0xFFFF), from the CRC unit |
| EOP | | SE0 for 2 bits exactly, from 0 to 3 cycles after the last slot's end, then J |

Host words: the host's host pushes the packet's bytes two to a word, low byte first: the PID and
the first data byte, then the next two, and so on (`words`). The host takes all of a packet's
words, and its CRC unit computes the CRC over its data bytes, before the first K, so a POP that
waits holds the bus idle (the receivers wait for the K with no limit; isa §6 T5-stall) and the
XFERs run back to back. Every role (the host reads back its own drive) pushes the words as it
received them after the EOP, then a status word: the received CRC XOR the CRC its unit computed
over the received data bytes, 0 when they agree.

How the receivers follow: each waits for D+ to rise (the SYNC's first K) with no limit, then
samples every slot at its middle. Every XFER has RESYNC, so each edge re-anchors the samples, and
NRZI and stuffing make an edge at least every 7 slots (isa §4.10's T1 credit). Every XFER has
CHK, so an edge outside a slot boundary's window logs EDGE, and a stuff error logs EDGE(0). The
end of packet is a COND STOP on the SE0 bus, which every role follows, the host too (isa §5
R1-bus). Nothing runs between two XFERs: the CRC is checked after the EOP.

How the host times the EOP: no step drives both lines low at once (isa §4.10, open), so the host
does it with RAW SETs in its own role block. It waits out the last slot first (`LAST_LAG`; it
finishes an XFER as its last slot starts), then pulls D+ and D− low, follows the COND STOP like
everyone, and lets D− go high after `EOP_LAG` more (the detector confirms a bit after the SE0
starts). Its instructions take whole 2-cycle steps, so the SE0 starts up to 3 cycles after the last
slot's end, depending on the packet's shape; it is always 2 bits long (tests/test_usb_ls.py).

Limits:
- **Fixed shape**: every packet has `nbytes` data bytes (0 to 8) and a CRC16 (a DATA0/DATA1
  packet's shape). Token and handshake packets (no CRC16, or a CRC5) aren't built. The PID's
  check bits aren't checked.
- **The host sends, nobody answers**: a device's packet would need the lines' ownership to turn
  around.
- **No error recovery**: no XFER has ABORT, so a receiver that loses the packet logs events and
  reads on; it is back in step at the next packet if it sees this one's EOP.
- **The first K**: the COND RISE drives D+ a cycle before the HOLD drives D− low, so the lines
  show SE1 (both high) for a cycle at the start of each packet.
- **Tolerance**: 15000 ppm by default (USB low speed's ±1.5%). `bit_cycles` is 27 at 40 MHz
  (1.5 Mb/s is 26.7). The shortest bit the compiler takes is 18 at 1.5% and 26 at 2% (27 isn't:
  at 2% its samples lie a cycle too far from a re-anchoring; tests/test_usb_ls.py).
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

SYNC_REST = 0x40        # SYNC 0x80 LSB first, but its first bit (the first K, a COND and a HOLD)
LAST_LAG, EOP_LAG = 4, 8   # cycles the host's instructions take around the EOP (docstring)
WORD_REGS = ("r0", "r1", "r4", "r5", "r6")   # a packet's words, up to 9 bytes
CRC_CFG = (16, 0x8005, 0xFFFF, 0xFFFF, True)   # CRC-16/USB


def crc16(data) -> int:
    """CRC-16/USB, written apart from the chip's CRC unit (check value 0xB4C8 for '123456789')."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = crc >> 1 ^ 0xA001 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def words(pid: int, data) -> list[int]:
    """The host's words for a packet: its bytes two to a word, low byte first."""
    b = [pid] + list(data)
    return [b[i] | (b[i + 1] << 8 if i + 1 < len(b) else 0) for i in range(0, len(b), 2)]


def build(bit_cycles: int = 27, nbytes: int = 4, tolerance_ppm: int = 15000) -> Description:
    if not 0 <= nbytes <= 8:
        raise ValueError(f"nbytes must be 0..8 (a low-speed data payload), got {nbytes}")
    P = bit_cycles
    s = slack(P, tolerance_ppm)
    d = Description("usb_ls", parties=("host", "dev"), tolerance_ppm=tolerance_ppm)
    dp = d.line("dp", owner="host", idle=0)
    dm = d.line("dm", owner="host", idle=1)
    lane = d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    d.bus("se0", dp, dm, confirm=P)
    d.crc(*CRC_CFG)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    gap = d.profile("GAP", nom=P, min=0, max=INF)
    eop = d.profile("EOP", nom=P, min=0, max=INF)
    nb = 1 + nbytes
    sizes = [16 if 2 * k + 1 < nb else 8 for k in range((nb + 1) // 2)]
    regs = WORD_REGS[:len(sizes)]

    def feed(tmp: str) -> None:
        """CRC-16 over the data bytes: the first word's high byte (through `tmp`), then the other words."""
        d.crc_reset()
        for k, (r, n) in enumerate(zip(regs, sizes)):
            if k:
                d.crc_feed(r, n)
            elif n == 16:
                d.alu("shr", tmp, r, 8)
                d.crc_feed(tmp, 8)

    d.label("packet")
    with d.only("host"):
        for r in regs:
            d.pop(r)
        feed("r3")
        d.crc_get("r2")
    d.li("r3", SYNC_REST)
    d.cond("rise", dp, owner="host", prof=gap)
    d.hold(dp, 1, owner="host", prof=bit)
    d.xfer(7, lane, owner="host", prof=bit, src="r3", dst="discard", check=True, resync=True)
    for r, n in zip(regs, sizes):
        d.xfer(n, lane, owner="host", prof=bit, src=r, dst=r, check=True, resync=True)
    d.xfer(16, lane, owner="host", prof=bit, src="r2", dst="r3", check=True, resync=True)
    with d.only("host"):
        d.raw_delay(P - LAST_LAG)      # to the last slot's end
        d.raw_set(dp, 0)
        d.raw_set(dm, 0)
    d.cond("stop", owner="host", prof=eop)
    with d.only("host"):
        d.raw_delay(P - EOP_LAG)       # SE0 for 2 bits
        d.raw_set(dm, 1)
    feed("r7")
    d.crc_get("r7")
    d.alu("xor", "r3", "r3", "r7")
    for r in regs:
        d.push(r)
    d.push("r3")
    d.br("packet")
    return d


def payload(rng, n: int, nbytes: int = 4, **_) -> dict[str, list[int]]:
    """n packets: DATA0 or DATA1, with data bytes heavy in 1s, so stuffs fall mid-byte, across
    XFERs and after the last bit."""
    out = []
    for _ in range(n):
        out += words(rng.choice((0xC3, 0x4B)), [rng.choice((0xFF, 0x7F, 0xFE, rng.getrandbits(8))) for _ in range(nbytes)])
    return {"host": out}


SPEC = ProtocolSpec(
    name="usb_ls",
    build=build,
    defaults=dict(bit_cycles=27, nbytes=4, tolerance_ppm=15000),
    space=dict(bit_cycles=[27, 40, 100], nbytes=[0, 1, 4, 8], tolerance_ppm=[0, 5000, 15000]),
    payload=payload,
)
