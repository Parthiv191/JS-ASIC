"""HDMI-CEC (HDMI 1.4 Supplement 1, CEC): an initiator (init) and a follower on one line.

CEC is one shared open-drain line `cec`, idle high (pulled up), active low. Every time is a
multiple of `unit`, 50 µs (2000 cycles at the 40 MHz sign-off clock, the default):

| Code | Wire |
|---|---|
| start bit | low 74 units (3.7 ms), then high to 90 units (4.5 ms) |
| data bit | low 12 units (0.6 ms) for a 1, 30 units (1.5 ms) for a 0, then high to 48 units (2.4 ms); read at 21 units (1.05 ms) |
| block | 8 data bits MSB first, EOM (1 on a message's last block), ACK |
| message | a start bit, the header block (`initiator << 4 | destination`), then `blocks` data blocks |
| ACK bit | the initiator sends a 1; a follower that acknowledges holds it low to 30 units (a 0) |

The ACK's sense: a message to one address (destination 0-14) is acknowledged by a 0 (the
follower drives it), a broadcast (destination 15) is refused by a 0 (a follower that rejects it
drives it), so a 1 there means every follower took it. Each bit begins with the initiator's fall,
and the receivers follow it, so drift doesn't build up over a message.

Host words, one per block, `blocks + 1` per message (`blocks` is fixed in the image, 0-15; 0 is a
polling message, a header alone):
- The initiator's host pushes the header byte (`initiator << 4 | destination`), then each data
  byte. `BAD` (0x100) on a word sends that block's EOM inverted, a deliberately bad block. The
  initiator takes each word before its block's first fall, so a POP that waits holds the line
  high (isa §6 T5-stall), and the receivers wait for that fall with no limit. It sets EOM on the
  last block, and leaves the line idle for `gap_bits` bit times (default 7, CEC's signal free
  time for a repeated initiator) before every message.
- Every role (the initiator reads its own blocks back) pushes each block as it heard it: the byte,
  `ERR` (0x100) when its EOM isn't 1 on the last block and 0 on the others, and `NAK` (0x200)
  when it wasn't acknowledged: an ACK of 1 on a message to one address, of 0 on a broadcast.
  So for a clean, acknowledged message every role pushes the initiator's host words.
- The follower answers as logical address `addr` (default 4, a playback device): it acknowledges
  every block of a message whose destination is `addr`; for any other message it still drives
  the ACK low to 12 units, inside the initiator's own 1 (R2-edge needs a ZERO source while the
  initiator holds the line low), so an outside initiator's 0.4 ms 1 reads 0.6 ms, still a 1; on a
  broadcast pulls the ACK low (refuses) only with `bcast_nak=True`. It pops nothing (its answer
  is compiled in): the initiator times every bit, so a late host would leave it behind.

How the receivers decode (from each bit's fall; a HOLD checks the level once, mid-step; a sample is
a 1-bit XFER's, mid-slot):
- **Start bit**: its fall with no limit, low at 6, 21, 39 and 57 units, its rise within 70-78 units
  (3.5-3.9 ms, EARLY before, TIMEOUT after), high 3 units after it, then the first bit's fall
  8-24 units after the rise (0.4-1.2 ms: EARLY before, TIMEOUT after). The receivers re-anchor on
  the rise, so they check the start bit's low and high parts, each within what CEC's limits allow
  (low 3.5-3.9 ms, 4.3-4.7 ms in all), not its total.
- **Data bit**: low at 6 units, sampled at 21 units (low a 0, high a 1), high at 36 units, then
  the next bit's fall by 55 units (2.75 ms), TIMEOUT after. So a 1 may be low 6-21 units (CEC's
  0.4-0.8 ms is inside), a 0 low 21-36 (1.3-1.7 ms inside).
- A level wrong (LEVEL) or a fall missing (TIMEOUT) aborts: nothing is pushed for that block, and
  the receiver waits for the next fall, taking only a start bit's: a data bit within CEC's
  limits is high 34-41 units after its fall, and the start bit is checked low at 39. An EOM
  wrong is `ERR`, an ACK as above `NAK`.
- **ACK bit**: the initiator pulls low for 6 units and the follower takes over the low from 6
  units on (before the initiator lets go at 12), so an acknowledging ACK has one fall and one
  rise. Everyone samples it at 21 units, the follower lets go at 30, and the line must be high at
  39 units (the initiator checks nothing it drives: a HOLD's doer doesn't sample).

Limits:
- **Fixed shape**: every message has `blocks` data blocks. EOM is read off an open-drain line, and
  no role may branch on such a read outside a role block (isa §5 R2-branch), so EOM can't end a
  message early: it is checked (`ERR`), not followed. The initiator sends every block whatever
  the ACKs (a real one stops at a NAK).
- No arbitration and no retransmission: a second initiator's start bit isn't detected, and the
  initiator doesn't watch its data bits for a lost arbitration (its read-back byte shows one).
  CEC's error bit (a follower holding a bit low for 3.6 ms) isn't sent or detected.
- The start bit's total isn't checked (above): a low of 3.5 ms and a high of 0.4 ms, 3.9 ms in
  all, is taken, as is 3.9 and 1.2 ms (5.1 ms), where CEC asks for 4.3-4.7 ms.
- Receivers check levels at their sample points, not edge times inside a bit: they take the
  next bit's fall from 36 units on (39 after an ACK), so a bit of 1.8-2.05 ms (CEC's shortest is
  2.05) isn't flagged. Bits shorter still are caught (LEVEL), but the receiver may then take two
  such bits for a start bit and push wrong words after the logged abort (at 1.9 ms, in
  tests/test_cec.py). A data block's first fall has no limit, so a missing block stalls the
  receivers until the next message's start bit, which they then take for that block's first
  bit and abort on.
- The follower pushes every message, addressed to it or not (as a monitor does), and has one
  logical address, compiled in.
- **Tolerance**: 20000 ppm by default (each clock 1% off). The compiler takes up to 50000 (the
  start bit's rise window, ±0.2 ms around 3.7 ms, holds no more drift), far inside CEC's own
  windows; a party 5% off decodes at 50000 (tests/test_cec.py).
- The shortest unit the compiler takes at 2% is 7 cycles. A block at `unit` 2000 is 960k cycles
  (24 ms), slow in the model: the tests and SPEC's defaults use short units.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

BAD = 0x100             # on an initiator's word: send the block's EOM inverted
ERR = 0x100             # on a pushed word: its EOM was wrong
NAK = 0x200             # on a pushed word: the block wasn't acknowledged
BROADCAST = 15
NOM_UNIT = 2000         # 50 µs at 40 MHz
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)
BIT = 48                # units a bit


def build(unit: int = NOM_UNIT, blocks: int = 1, addr: int = 4, bcast_nak: bool = False,
          gap_bits: int = 7, tolerance_ppm: int = 20000) -> Description:
    """`unit`: 50 µs in cycles. `blocks`: data blocks a message (0-15). `addr`: the follower's
    logical address (0-14). `bcast_nak`: the follower refuses broadcasts. `gap_bits`: the
    initiator's idle before each message, in bit times."""
    u = unit
    if not 1 <= u <= BIG // 18:
        raise ValueError(f"unit {u}: 1..{BIG // 18} cycles (the longest wait is 18 units)")
    if not 0 <= blocks <= 15:
        raise ValueError(f"blocks {blocks}: 0..15 (a CEC message is at most 16 blocks)")
    if not 0 <= addr <= 14:
        raise ValueError(f"addr {addr}: a logical address 0..14 (15 is broadcast)")
    if gap_bits < 0:
        raise ValueError("gap_bits must be >= 0")
    d = Description("cec", parties=("init", "follower"), tolerance_ppm=tolerance_ppm)
    cec = d.line("cec", "od", owner="shared", idle=1)
    # 7 profiles, the chip's most (profile 0 is IDLE)
    first = d.profile("FIRST", nom=6 * u, min=0, max=INF)        # a start bit's or block's first fall
    u6 = d.profile("U6", nom=6 * u)                               # the ACK's hand-over, its tail; the start bit's high
    u12 = d.profile("U12", nom=12 * u)                            # a bit's low; its high tail
    u18 = d.profile("U18", nom=18 * u)                            # a bit's sampled slot; start bit low
    srise = d.profile("SRISE", nom=8 * u, min=4 * u, max=12 * u)  # the start bit's rise, 3.5-3.9 ms
    sfall = d.profile("SFALL", nom=10 * u, min=2 * u, max=18 * u)  # the first bit's, 0.4-1.2 ms after the rise
    fall = d.profile("FALL", nom=6 * u, min=0, max=13 * u)        # the next bit's fall, by 2.75 ms

    # Registers. r0 the initiator's word, then scratch; r1 the block (byte << 1 | EOM): the
    # initiator sends its bit 8 and every role shifts the bit read (r3) in at bit 0, so after 9
    # bits it holds the block as heard; r2 the destination heard; r4 counts blocks, r6 bits; r5
    # the initiator's bit to send (1 in the ACK), the follower's ACK drive; r7 scratch (in the
    # ACK, whether the message is a broadcast). r0 is the word to push after the ACK.
    def low() -> None:
        d.hold(cec, 0, owner="init", prof=u12, abort=True)

    d.abort_to("msg")
    d.label("msg")
    with d.only("init"):
        d.pop("r0")
        # the initiator gets here from the last ACK's HOLD (it finishes a HOLD it does at its
        # start), 12 units before that bit's end
        gap = (gap_bits * BIT + 12) * u if gap_bits else 0
        if gap >= 4094:
            d.li("r7", gap // 4094)
            d.label("gap")
            d.raw_delay(4094)
            d.alu("sub", "r7", "r7", 1)
            d.br("gap", cond="nz", reg="r7")
        if gap % 4094:
            d.raw_delay(gap % 4094)
    d.li("r4", blocks + 1)
    # the start bit
    # Low at 6, 21, 39 and 57 units. A data bit in CEC's limits is high 34-41 units after its
    # fall (a 0 is low 1.7 ms at most, a bit 2.05 ms at least), so the sample at 39 tells a start
    # bit from any data bit's fall: a receiver out of step finds the next start bit
    d.cond("fall", cec, owner="init", prof=first)
    d.hold(cec, 0, owner="init", prof=u12, abort=True)
    for _ in range(3):
        d.hold(cec, 0, owner="init", prof=u18, abort=True)
    d.cond("rise", cec, owner="init", prof=srise, abort=True)
    d.hold(cec, 1, owner="init", prof=u6, abort=True)
    _prepare(d)
    d.cond("fall", cec, owner="init", prof=sfall, abort=True)
    low()
    d.br("bit")
    # a data block: the initiator takes its word before the block's first fall
    d.label("block")
    with d.only("init"):
        d.pop("r0")
    _prepare(d)
    d.cond("fall", cec, owner="init", prof=first)
    low()
    # a data bit (8 and EOM), after its low's first 12 units (each fall is followed at once by
    # its HOLD: a BR between would start the initiator's HOLD late, T5-overrun)
    d.label("bit")
    with d.only("init"):
        d.alu("shr", "r5", "r1", 8)
        d.alu("and", "r5", "r5", 1)
    d.xfer(1, cec, owner="init", prof=u18, src="r5", dst="r3")
    # The work goes here, between the sample and the HOLD after it, so that the receivers watch
    # for the next fall from 36 units on, whoever sends it: an initiator may end a bit at 2.05 ms
    # (41 units). A fall they missed would be taken for the next bit's, with nothing logged.
    d.alu("shl", "r1", "r1", 1)
    d.alu("or", "r1", "r1", "r3")
    d.alu("sub", "r6", "r6", 1)
    d.br("tail", cond="nz", reg="r6")
    # after a header's EOM: the destination, and the follower's answer
    d.alu("eq", "r7", "r4", blocks + 1)
    d.br("tail", cond="z", reg="r7")
    d.alu("shr", "r2", "r1", 1)
    d.alu("and", "r2", "r2", 0xF)
    with d.only("follower"):
        # r5 := 0 (pull the ACK low) for a message to addr, or a broadcast refused; else 1
        d.alu("eq", "r5", "r2", addr)
        d.alu("xor", "r5", "r5", 1)
        if bcast_nak:
            d.alu("eq", "r7", "r2", BROADCAST)
            d.alu("xor", "r5", "r5", "r7")
    d.label("tail")
    d.hold(cec, 1, owner="init", prof=u12, abort=True)
    d.br("ack", cond="z", reg="r6")
    d.cond("fall", cec, owner="init", prof=fall, abort=True)
    low()
    d.br("bit")
    # the ACK bit
    d.label("ack")
    d.cond("fall", cec, owner="init", prof=fall, abort=True)
    d.hold(cec, 0, owner="init", prof=u6, abort=True)
    # The block as heard: the byte, ERR (EOM wrong) and, for NAK, whether it is a broadcast (r7);
    # here, before the follower's step, where the timing rules check the work's length. Before
    # a SHARED XFER they don't yet (isa §6 T5-overrun: a SHARED step's other checks wait for
    # ARB), so only a few instructions lie before each of the two below
    d.alu("eq", "r7", "r4", 1)                  # the last block's EOM is 1
    d.alu("xor", "r7", "r7", "r1")
    d.alu("and", "r7", "r7", 1)
    d.alu("shl", "r0", "r7", 8)
    d.alu("shr", "r7", "r1", 1)
    d.alu("and", "r7", "r7", 0xFF)
    d.alu("or", "r0", "r0", "r7")
    d.alu("eq", "r7", "r2", BROADCAST)
    with d.only("init"):
        d.li("r5", 1)
    d.xfer(1, cec, owner="follower", prof=u6, src="zero")             # the follower takes the low over
    d.xfer(1, cec, owner="shared", prof=u18, src="r5", dst="r3")      # the ACK, read at 1.05 ms
    # NAK: an ACK of 1 to one address, of 0 to a broadcast. Pushed here, before the release, so
    # only a BR or two lie between the ACK's last HOLD and the next block's fall
    d.alu("xor", "r7", "r7", "r3")
    d.alu("and", "r7", "r7", 1)
    d.alu("shl", "r7", "r7", 9)
    d.alu("or", "r0", "r0", "r7")
    d.push("r0")
    d.alu("sub", "r4", "r4", 1)
    d.xfer(1, cec, owner="shared", prof=u6, src="ones")               # everyone lets go at 1.5 ms
    d.hold(cec, 1, owner="init", prof=u6, abort=True)
    d.br("block", cond="nz", reg="r4")
    d.br("msg")
    return d


def _prepare(d: Description) -> None:
    """Before a block's first bit: 9 bits to go; the initiator's r1 := byte << 1 | EOM (1 on the
    last block, r4 = 1), inverted with BAD."""
    d.li("r6", 9)
    with d.only("init"):
        d.alu("and", "r1", "r0", 0xFF)
        d.alu("shl", "r1", "r1", 1)
        d.alu("eq", "r7", "r4", 1)
        d.alu("or", "r1", "r1", "r7")
        d.alu("shr", "r7", "r0", 8)
        d.alu("and", "r7", "r7", 1)
        d.alu("xor", "r1", "r1", "r7")


def payload(rng, n: int, blocks: int = 1, addr: int = 4, **_) -> dict[str, list[int]]:
    """n messages from initiator 0 (TV) to the follower's address, random data."""
    words = []
    for _ in range(n):
        words += [addr] + [rng.randrange(256) for _ in range(blocks)]
    return {"init": words, "follower": []}


SPEC = ProtocolSpec(
    name="cec",
    build=build,
    # a short unit and gap keep model runs short: 2000 (40 MHz) is about 1M cycles a block
    defaults=dict(unit=20, blocks=1, addr=4, bcast_nak=False, gap_bits=1, tolerance_ppm=20000),
    space=dict(unit=[20, 200, NOM_UNIT, BIG // 18], blocks=[0, 1, 15], addr=[0, 4, 14],
               bcast_nak=[False, True], gap_bits=[0, 7], tolerance_ppm=[0, 20000]),
    payload=payload,
)
