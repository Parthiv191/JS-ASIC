"""Futaba S.BUS: an RC receiver (tx) sending 16 servo channels to a flight controller (rx).

S.BUS is UART at 100000 baud (`bit_cycles` 400 at 40 MHz), 8 data bits LSB first, even parity,
two stop bits, on one push-pull line the receiver-radio (tx) drives, **inverted**: the line idles
low, a start bit is high and a data or parity 1 is low. A frame is 25 bytes, back to back, every
`period` cycles start to start (14 ms; 7 ms in high-speed mode):

| Byte | Field |
|---|---|
| 0 | header 0x0F |
| 1-22 | 16 channels of 11 bits, packed LSB first: channel 1's bits 0-7 are byte 1, its bits 8-10 byte 2's bits 0-2, channel 2's bits 0-4 byte 2's bits 3-7, and so on |
| 23 | flags: bit 0 digital channel 17, bit 1 channel 18, bit 2 frame lost, bit 3 failsafe |
| 24 | footer 0x00 |

Sources: the uzh-rpg quadrotor wiki's SBUS page (100000 baud, 8E2, inverted, the byte and flag
layout) and Bolder Flight Systems' sbus library (the same framing); sigrok's `sbus_futaba`
decoder (read, not copied) reads the layout the same way: the header, 16 × 11 bits LSB first,
the two digital channels, frame lost, failsafe, four more flag bits, the footer; its notes give
the 7 ms and 14 ms repeat. `period` takes either, or any other.

Host words:
- The receiver-radio's host pushes `channels` + 1 words a frame: channels 1 to `channels` (the
  low 11 bits of each), then the flags (the low 8 bits, sent as they are). Channels past
  `channels` go out as the compiled-in `fill` (1024, centre). The tx takes channel 1 (or the
  flags, with `channels` 0) before the header, so with no data it starts no frame, and each later
  word in the stop bits before the byte that first needs it: a slow host stretches the gap before
  that byte (a POP that waits with the line low; the receivers wait for every start bit with no
  limit, isa §6 T5-stall), which the receivers flag ERR_GAP.
- The flight controller (rx) and a monitor push a record a frame: channels 1 to `channels` (11
  bits each), then a status word: STATUS (0x8000, which no channel word has), the flags byte in
  bits 0-7, and ERR_PARITY (0x100: a byte's parity odd), ERR_HEADER (0x200: not 0x0F),
  ERR_FOOTER (0x400: not 0x00), ERR_GAP (0x800: more than a bit of idle between two bytes, past
  the stop bits) and ERR_CUT (0x1000: a start bit or the first stop bit at the wrong level,
  below). A bad
  frame's channel words come as decoded (fewer of them if it was cut); its status says to drop
  them. A host reads records up to each word with STATUS.

How it runs (all roles, one byte loop of 25 turns, the bytes left in r5, a clean register):
- Each byte: a COND RISE (the start bit's edge, no limit, `meas` = the idle before it), a HOLD 1
  (the start bit, ABORT), a 9-bit XFER with CHK (the data and parity bits as the line carries
  them, inverted), and a HOLD 0 (the first stop bit, ABORT). The second stop bit is the next
  COND's nominal time, unchecked (min 0): the receivers take frames with one stop bit, as UART
  receivers do.
- The tx makes each byte in its role block in the stop bits before it: the header, flags and
  footer from constants and the flags word; a data byte from a bit stream (r1, r2 bits of it):
  with fewer than 8 bits, the next channel (a POP, or `fill`) tops it up and its unsent bits
  become the stream. Then the parity bit (an XOR fold) and the 9 bits inverted.
- The receivers, in the stop bits after each byte: the gap check on `meas`, invert, the parity
  (a prefix-XOR fold), then by the byte count the header or footer check, the flags, or the 8
  bits into their stream, and at 11 bits a channel pushed (the first `channels` of them).
- **Resynchronizing.** After the footer every role follows 12 bits of quiet (HOLD 0 steps with
  ABORT; the tx's line is low), longer than any low run inside a frame: 10 bits, a byte's data
  bits 1-7 and parity at 1 and its stop bits, or 11 with a one-bit gap. A receiver out of step
  meets a start bit there, logs LEVEL and aborts, as for a start or stop bit at the wrong level.
  After an abort a receiver pushes the frame's status with ERR_CUT if it was in one, then waits
  for a fall and 12 bits of quiet, so it takes the next header after a frame gap. At RUN every
  role starts with a bit low and the quiet window, so a receiver started mid-frame pushes nothing
  from it.

Limits:
- The shortest bit at 2% is 104 cycles (T1-sample: the quiet window's last sample is 23 bits from
  the footer's edge, the last anchor); the receivers' turn between bytes needs about 78 even at 0.
  400 is 100000 baud at 40 MHz; "fast S.BUS" at 200000 baud builds at 200.
- A sender from 4% fast to 4% slow decodes clean (CHK's window); a gap of a bit between bytes is
  taken, two or more flag ERR_GAP, with the sender 2% off either way.
- The receivers need 12 low bits between a frame's stop bits and the next header with 2% drift
  (11 at nominal clocks; S.BUS's gap is 400 bits and more): closer, the quiet window meets the
  header and they lose frames (at 10 every other one, below that all after the first). So the
  period is at least `(300 + 12) × bit_cycles` (build checks), the 12 bits the tx leaves.
- A frame a byte short is pushed with the next frame's header as its footer (ERR_GAP,
  ERR_FOOTER), and that next frame is lost while the receivers resync. Bytes after a footer that
  checks meet the quiet window after the frame was pushed: the receivers log LEVEL and ABORT,
  but the frame's record stays clean.
- A high pulse in the frame gap (noise) is taken for the header's start bit: its HOLD logs LEVEL
  and aborts, and the receivers wait for a fall and quiet again, so they lose the next frame.
  Going straight back to the header's COND would need a branch on the abort's cause, and at
  `abort_pc` every register is tainted (isa §5 R2-branch, R3-escape).
- Channels past `channels` aren't pushed (the RX FIFO holds 8 words on the chip) and go out as
  `fill`; the model, whose host reads as it goes, runs all 16.
- Only S.BUS's footer 0x00: S.BUS2's telemetry footers (0x04, 0x14, 0x24, 0x34) come out as
  ERR_FOOTER, and its telemetry slots after the frame aren't followed.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack
from .rc5 import _delay

HEADER, FOOTER = 0x0F, 0x00
BYTES = 25
CHANNELS = 16
QUIET = 12                      # bits of quiet after the footer, to resync on
STATUS = 0x8000
ERR_PARITY, ERR_HEADER, ERR_FOOTER, ERR_GAP, ERR_CUT = 0x100, 0x200, 0x400, 0x800, 0x1000
NOM_BIT = 400                   # 100000 baud at 40 MHz
NOM_PERIOD = 560_000            # 14 ms at 40 MHz (7 ms: 280000)
# The tx's untimed cycles from its last quiet HOLD to the next header's COND, other than the gap's
# delay (pinned by test_the_frame_period)
OVERHEAD = 46


def pack(chans: list[int], flags: int = 0) -> list[int]:
    """The 25 bytes of a frame for 16 channels (11 bits each) and a flags byte."""
    if len(chans) != CHANNELS:
        raise ValueError(f"need {CHANNELS} channels, got {len(chans)}")
    stream = sum((c & 0x7FF) << (11 * i) for i, c in enumerate(chans))
    return [HEADER] + [stream >> (8 * i) & 0xFF for i in range(22)] + [flags & 0xFF, FOOTER]


def gap_cycles(bit_cycles: int, period: int | None) -> int:
    """The tx's delay after the quiet window, so headers come every `period` cycles."""
    if period is None:
        return 0
    return period - (298 + QUIET) * bit_cycles - OVERHEAD


def build(bit_cycles: int = NOM_BIT, channels: int = CHANNELS, fill: int = 1024, period: int | None = NOM_PERIOD,
          tolerance_ppm: int = 20000) -> Description:
    """`channels`: how many channels the hosts carry (0-16); the rest go out as `fill`. `period`:
    cycles from one header's start to the next while the host keeps up; None sends each frame
    as soon as the quiet window after the last allows."""
    P = bit_cycles
    if not 0 <= channels <= CHANNELS:
        raise ValueError(f"channels must be 0..{CHANNELS}, got {channels}")
    if not 0 <= fill < 1 << 11:
        raise ValueError(f"fill must be 11 bits, got {fill}")
    if not 8 <= P <= 16000:
        raise ValueError(f"bit_cycles {P}: 8..16000")
    if period is not None and period < (300 + QUIET) * P:
        raise ValueError(f"period {period}: at least {(300 + QUIET) * P} cycles (25 bytes and {QUIET} bits of quiet)")
    s = slack(P, tolerance_ppm)
    # The idle before a start bit: the second stop bit and one more, plus the drift over the 13
    # bits from the last byte's edge (meas counts from tb, not from that edge); 3 bits, a 2-bit
    # gap, still exceeds it at 2%
    limit = 2 * P + slack(13 * P, tolerance_ppm)
    d = Description("sbus", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    line = d.line("sbus", owner="tx", idle=0)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    stop2 = d.profile("STOP2", nom=P, min=0, max=INF)   # the second stop bit, then any idle

    # Registers. Everyone: r0 the byte's 9 bits on the wire (the XFER's src and dst: a dst is
    # written in every role, isa §4.3), r5 bytes left in the frame, r6 the idle before the byte
    # (meas), r6 r7 scratch. tx: r1 the bit stream, r2 its bit count, r3 host channels left, r4
    # the flags word. rx and mon: r1 the stream, r2 its count, r3 channels left to push, r4 the
    # frame's status (0 outside a frame).
    # At RUN: a bit low (no ABORT: r4 isn't known yet), then the quiet window. Instruction 0 is
    # the HOLD, so the tx starts it in its issue slot (isa §6 T5-overrun)
    d.hold(line, 0, owner="tx", prof=bit)
    d.li("r4", 0)
    d.br("quiet")
    # An abort: push what's left of the frame, if in one, then a fall and quiet before a header
    d.abort_to("sync")
    d.label("sync")
    with d.only("rx", "mon"):
        d.br("lost", cond="z", reg="r4")
        d.li("r7", ERR_CUT)
        d.alu("or", "r4", "r4", "r7")
        d.push("r4")
        d.li("r4", 0)
        d.label("lost")
    d.cond("fall", line, owner="tx")
    d.label("quiet")
    for _ in range(QUIET):
        d.hold(line, 0, owner="tx", prof=bit, abort=True)
    with d.only("tx"):
        gap = gap_cycles(P, period)
        if gap > 0:
            _delay(d, gap)
        if channels:
            d.pop("r1")
            d.alu("and", "r1", "r1", 0x7FF)
            d.li("r3", channels - 1)
        else:
            d.pop("r4")
            d.li("r1", fill)
            d.li("r3", 0)
        d.li("r2", 11)
    d.li("r5", BYTES)

    d.label("byte")
    with d.only("tx"):
        d.alu("eq", "r7", "r5", BYTES)
        d.br("t_hdr", cond="nz", reg="r7")
        d.alu("eq", "r7", "r5", 2)
        d.br("t_flags", cond="nz", reg="r7")
        d.alu("eq", "r7", "r5", 1)
        d.br("t_ftr", cond="nz", reg="r7")
        # a data byte: 8 bits of the stream, topped up from the next channel
        d.alu("lt", "r7", "r2", 8)
        d.br("t_more", cond="nz", reg="r7")
        d.alu("and", "r0", "r1", 0xFF)
        d.alu("shr", "r1", "r1", 8)
        d.alu("sub", "r2", "r2", 8)
        d.br("t_par")
        d.label("t_more")
        d.br("t_fill", cond="z", reg="r3")
        d.pop("r6")
        d.alu("and", "r6", "r6", 0x7FF)
        d.alu("sub", "r3", "r3", 1)
        d.br("t_got")
        d.label("t_fill")
        d.li("r6", fill)
        d.label("t_got")
        d.alu("shl", "r7", "r6", "r2")
        d.alu("or", "r0", "r1", "r7")
        d.alu("and", "r0", "r0", 0xFF)
        d.li("r7", 8)
        d.alu("sub", "r7", "r7", "r2")
        d.alu("shr", "r1", "r6", "r7")         # the channel's bits not sent yet: r2 + 3 of them
        d.alu("add", "r2", "r2", 3)
        d.br("t_par")
        d.label("t_hdr")
        d.li("r0", HEADER)
        d.br("t_par")
        d.label("t_flags")
        if channels:
            d.pop("r4")
        d.alu("and", "r0", "r4", 0xFF)
        d.br("t_par")
        d.label("t_ftr")
        d.li("r0", FOOTER)
        d.label("t_par")
        # the parity bit above the data (even: the XOR of the 8 bits), then all 9 inverted
        d.alu("or", "r6", "r0", 0)
        for k in (4, 2, 1):
            d.alu("shr", "r7", "r6", k)
            d.alu("xor", "r6", "r6", "r7")
        d.alu("and", "r6", "r6", 1)
        d.alu("shl", "r6", "r6", 8)
        d.alu("or", "r0", "r0", "r6")
        d.alu("xor", "r0", "r0", 0x1FF)
    d.cond("rise", line, owner="tx", prof=stop2, meas="r6")
    d.hold(line, 1, owner="tx", prof=bit, abort=True)                   # the start bit
    d.xfer(9, line, owner="tx", prof=bit, src="r0", dst="r0", check=True)
    d.hold(line, 0, owner="tx", prof=bit, abort=True)                   # the first stop bit
    with d.only("rx", "mon"):
        # more than a bit of idle before the start bit (r6) is ERR_GAP (before the header too:
        # the header's status overwrites r4, below)
        d.li("r7", limit)
        d.alu("lt", "r7", "r7", "r6")
        d.alu("shl", "r7", "r7", 11)
        d.alu("or", "r4", "r4", "r7")
        # the 9 bits as sent; r6 bit 8 := the XOR of them, 1 for a parity error (ERR_PARITY)
        d.alu("xor", "r0", "r0", 0x1FF)
        d.alu("shl", "r6", "r0", 1)
        d.alu("xor", "r6", "r6", "r0")
        for k in (2, 4, 8):
            d.alu("shl", "r7", "r6", k)
            d.alu("xor", "r6", "r6", "r7")
        d.alu("and", "r6", "r6", ERR_PARITY)
        d.alu("and", "r0", "r0", 0xFF)
        d.alu("eq", "r7", "r5", BYTES)
        d.br("r_hdr", cond="nz", reg="r7")
        d.alu("or", "r4", "r4", "r6")
        d.alu("lt", "r7", "r5", 3)
        d.br("r_tail", cond="nz", reg="r7")
        # a data byte into the stream; at 11 bits, a channel
        d.alu("shl", "r6", "r0", "r2")
        d.alu("or", "r1", "r1", "r6")
        d.alu("add", "r2", "r2", 8)
        d.alu("lt", "r6", "r2", 11)
        d.br("r_done", cond="nz", reg="r6")
        d.br("r_skip", cond="z", reg="r3")
        d.alu("and", "r6", "r1", 0x7FF)
        d.push("r6")
        d.alu("sub", "r3", "r3", 1)
        d.label("r_skip")
        d.alu("sub", "r2", "r2", 11)
        d.li("r6", 8)
        d.alu("sub", "r6", "r6", "r2")
        d.alu("shr", "r1", "r0", "r6")         # the byte's bits past the channel: r2 of them
        d.br("r_done")
        d.label("r_hdr")
        d.alu("ne", "r7", "r0", HEADER)
        d.alu("shl", "r7", "r7", 9)
        d.alu("or", "r4", "r6", "r7")
        d.li("r7", STATUS)
        d.alu("or", "r4", "r4", "r7")
        d.li("r3", channels)
        d.li("r1", 0)
        d.li("r2", 0)
        d.br("r_done")
        d.label("r_tail")
        d.alu("eq", "r7", "r5", 1)
        d.br("r_ftr", cond="nz", reg="r7")
        d.alu("or", "r4", "r4", "r0")          # the flags
        d.br("r_done")
        d.label("r_ftr")
        d.alu("ne", "r7", "r0", FOOTER)
        d.alu("shl", "r7", "r7", 10)
        d.alu("or", "r4", "r4", "r7")
        d.push("r4")
        d.li("r4", 0)
        d.label("r_done")
    d.alu("sub", "r5", "r5", 1)
    d.br("byte", cond="nz", reg="r5")
    d.br("quiet")
    return d


def payload(rng, n: int, channels: int = CHANNELS, **_) -> dict[str, list[int]]:
    words: list[int] = []
    for _ in range(n):
        words += [rng.randrange(1 << 11) for _ in range(channels)] + [rng.randrange(16)]
    return {"tx": words, "rx": []}


def expect(words: list[int], channels: int = CHANNELS, **_) -> list[int]:
    """What the receivers push for the tx host's words, whole frames of `channels` + 1."""
    out: list[int] = []
    for k in range(0, len(words) - channels, channels + 1):
        out += [w & 0x7FF for w in words[k:k + channels]] + [STATUS | words[k + channels] & 0xFF]
    return out


SPEC = ProtocolSpec(
    name="sbus",
    build=build,
    # a short bit and no gap keep model runs short: a frame at 400 cycles a bit is 14 ms
    defaults=dict(bit_cycles=120, channels=4, fill=1024, period=None, tolerance_ppm=20000),
    space=dict(bit_cycles=[104, 200, NOM_BIT], channels=[0, 1, 16], fill=[0, 1024, 2047],
               period=[None, NOM_PERIOD // 2, NOM_PERIOD], tolerance_ppm=[0, 20000]),
    payload=payload,
)
