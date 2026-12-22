"""MIDI 1.0 on its DIN serial link: a sender (out) and a receiver (in), with the message layer
(running status, real-time bytes anywhere, SysEx) done on the chip.

`line` is one push-pull line the sender drives, as the receiver's optocoupler hands it on: idle
high (no current), a start bit low. Each byte is a UART 8N1 frame at 31250 baud (±1%): a start
bit, 8 data bits LSB first, a stop bit; 1280 cycles a bit at the 40 MHz sign-off clock, the
default (MIDI 1.0 Detailed Specification 4.2 and its Electrical Specification, CA-033, The MIDI
Association). Bytes 0x80-0xFF are status bytes, 0x00-0x7F data bytes:

| Status | Message | Data bytes | Running status |
|---|---|---|---|
| 0x8n 0x9n 0xAn 0xBn 0xEn | note off, note on, key pressure, control change, pitch bend (channel n+1) | 2 | sets it |
| 0xCn, 0xDn | program change, channel pressure | 1 | sets it |
| 0xF0 ... 0xF7 | SysEx: any number of data bytes, ended by 0xF7 (EOX) or any other status | any | cancels it |
| 0xF1, 0xF3 | MTC quarter frame, song select | 1 | cancels it |
| 0xF2 | song position pointer | 2 | cancels it |
| 0xF4, 0xF5, 0xF6, 0xF7 | undefined, undefined, tune request, EOX | 0 | cancels it |
| 0xF8-0xFF | real time (clock, start, continue, stop, active sensing, reset; F9 and FD undefined) | 0 | leaves it |

Running status: a sender may leave out a channel message's status byte when it equals the last
one it sent; a receiver takes data bytes that come with no status for the last channel status.
Real-time bytes may come anywhere, even between a message's data bytes or in SysEx.

Host words are MIDI's bytes, one a word, with running status expanded (each message whole):
- The sender's host pushes whole messages, status byte first (bits above 7 are ignored). The
  sender leaves out a channel status equal to the last one it sent (its running status), but
  only when that message had all its data bytes: it counts those still due. A system common
  status (0xF0-0xF7) cancels running status, and so does a data byte with none due (a stray, or
  SysEx data), so the next status goes out in full; a real-time byte leaves it. It sends every
  other word as it is, so a real-time word the host puts between a message's bytes goes out
  there. With `running_status=False` it sends every status in full.
  Each word is taken with a POP before the byte's start edge, with the line high: a slow host
  only widens the gap between bytes, which MIDI allows.
- The receiver and a monitor push each message whole, status included, when its last byte
  arrives: so in the order of their last bytes. A real-time byte goes out at once, so one that
  comes between a message's bytes is pushed before that message. SysEx streams instead: 0xF0, each
  data byte and the 0xF7 as each arrives (a real-time byte between them is pushed between them).
- Errors, flagged in a word of their own, the byte in bits 0-7 and a flag above:
  - `ORPHAN | byte` (0x100): a data byte with no message open, no running status and no SysEx.
    It is dropped.
  - `CUT | status` (0x200): a status byte (not real time) came before the open message had all
    its data bytes. That message's bytes are dropped; the new status goes on.
  - `FERR` (0x400): a framing error: the start bit high at its middle, a data bit's edge out of
    its window, or a low stop bit (the receiver logs LEVEL or EDGE, then ABORT). The byte, the
    open message and running status are dropped, and the receiver waits for the next start edge.

How the receivers decode: each byte is library UART's frame (uart.py): the start edge a COND with
no limit, the start bit a HOLD checked at its middle, 8 data bits a CHK XFER into r3, the stop
bit a HOLD checked at its middle, each with ABORT, so that any framing error goes to `ferr`.
Then a role block parses r3, with the parser's state in registers: r4 running status (0: none),
r6 the open message's status (0xF0 in SysEx), r5 the data bytes it still needs, r0 its data
bytes in all, r1 its first data byte. The sender's role block before the start edge pops the
next word and drops it while it equals its running status, r2, and r5, the data bytes due from
the last message, is 0. Everything is untimed between the stop bit's middle, where a receiver
completes it, and the next start edge, half a bit on: the receivers' longest parse there (a
no-data system common, 0xF0 or 0xF4-0xF7, cutting a message short: 24 instructions with the role
blocks' ROLE_IFs and the loop's branch) sets the shortest bit.

Limits:
- Bit rate: from 165 cycles a bit at 2% (T5-watch: the receivers' parse, from the stop bit's
  middle, must end before the next start edge, half a bit on less 2% drift over a whole byte) up
  to where the bit's window still fits a profile (63012 at 2%). At MIDI's 1280 a sender from 4%
  fast to 4% slow decodes (MIDI allows 1%); at short bits the parse takes the fast side's margin
  (3% at 200 cycles: test_midi's pace window).
- SysEx goes through as a byte stream, unchecked: its length isn't bounded and no ID is read. A
  SysEx ended by another status (which MIDI allows) is not flagged; a lone 0xF7 is pushed as a
  one-byte message.
- The receivers don't act on messages (a System Reset 0xFF is pushed, not obeyed) and don't time
  Active Sensing (0xFE, 300 ms): both are the host's. They keep running status across real-time
  bytes and drop it on a framing error, since the lost byte may have been a status.
- So after one framing error, every later message the sender sends by running status comes out
  as ORPHAN words, its data bytes, for as long as its host keeps that status: the library sender
  never resends a status it thinks the receivers have. A host recovers by sending another channel status or a
  system common message (which makes the next status go out in full), or builds the sender with
  `running_status=False`, which costs a byte a message and makes each status resynchronize.
- The sender sends what its host gives: a message short of data bytes, or a data byte with no
  message, goes out as it is (a receiver flags it, CUT or ORPHAN), and the status after it in
  full. One exception: a status with no data bytes at all, equal to the running status after a
  whole message, is left out as running status and lost unflagged (`D1 01 | D1 | D1 02` goes out
  as `D1 01 D1 02`); with `running_status=False` the receivers flag it CUT. Its running status is
  only what it sent last, so after its own RUN it sends the first channel status in full.
- A receiver waits for a fall to start a byte, as a UART does. Started mid-byte, after a glitch
  mid-byte, or after a low stop bit with the next start bit right behind it (no rise between),
  it takes a later fall for a start bit: it may push FERR, ORPHAN, CUT or wrong bytes until a gap
  of a byte or more on the line, or a frame whose data has no fall, puts it back in step.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

NOM_BIT = 1280          # 31250 baud at 40 MHz
ORPHAN = 0x100
CUT = 0x200
FERR = 0x400


def data_bytes(status: int) -> int | None:
    """The data bytes a message with this status carries; None for SysEx (0xF0: any number)."""
    if status < 0x80:
        raise ValueError(f"{status:#x} is a data byte")
    if status == 0xF0:
        return None
    if status >= 0xF4:
        return 0
    if status >= 0xF0:
        return {0xF1: 1, 0xF2: 2, 0xF3: 1}[status]
    return 1 if 0xC0 <= status < 0xE0 else 2


def build(bit_cycles: int = NOM_BIT, tolerance_ppm: int = 20000, running_status: bool = True) -> Description:
    """`running_status=False`: the sender sends every status in full (the receivers take either)."""
    P = bit_cycles
    s = slack(P, tolerance_ppm)
    if P < 8 or P + s >= INF:
        raise ValueError(f"bit_cycles {P}: at least 8, and the window's top, {P} + {s}, under INF (0xFFFF)")
    d = Description("midi", parties=("out", "in"), tolerance_ppm=tolerance_ppm)
    line = d.line("line", owner="out", idle=1)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)

    # registers kept across RUN (isa §1): clear the state
    with d.only("out"):
        d.li("r2", 0)                                   # the sender's running status
        d.li("r5", 0)                                   # data bytes its last message still has due
    with d.only("in", "mon"):
        d.li("r4", 0)                                   # running status
        d.li("r5", 0)                                   # data bytes the open message still needs
        d.li("r6", 0)                                   # the open (or last) message's status
    d.abort_to("ferr")
    d.label("byte")
    with d.only("out"):
        d.label("next")
        d.pop("r0")
        d.alu("and", "r0", "r0", 0xFF)
        if running_status:
            d.alu("lt", "r7", "r0", 0x80)
            d.br("odata", cond="nz", reg="r7")
            d.alu("lt", "r7", "r0", 0xF8)
            d.br("send", cond="z", reg="r7")            # real time: running status stays
            d.alu("lt", "r7", "r0", 0xF0)
            d.br("chan", cond="nz", reg="r7")
            d.li("r2", 0)                               # system common: cancels it
            d.li("r5", 0)
            d.br("send")
            d.label("odata")
            d.br("due", cond="nz", reg="r5")
            d.li("r2", 0)                               # a data byte with none due: the next status in full
            d.br("send")
            d.label("due")
            d.alu("sub", "r5", "r5", 1)
            d.br("send")
            d.label("chan")
            d.alu("shr", "r7", "r0", 4)                 # r6 := its data bytes, 1 for 0xCn, 0xDn, else 2
            d.alu("sub", "r7", "r7", 0xC)
            d.alu("lt", "r7", "r7", 2)
            d.li("r6", 2)
            d.alu("sub", "r6", "r6", "r7")
            d.alu("eq", "r7", "r0", "r2")               # leave it out if it is the running status
            d.alu("lt", "r1", "r5", 1)                  # and the last message had all its data
            d.alu("and", "r7", "r7", "r1")
            d.alu("or", "r5", "r6", 0)
            d.alu("or", "r2", "r0", 0)
            d.br("next", cond="nz", reg="r7")
    # one 8N1 frame; every role reads the byte into r3
    d.label("send")
    d.cond("fall", line, owner="out")
    d.hold(line, 0, owner="out", prof=bit, abort=True)
    d.xfer(8, line, owner="out", prof=bit, src="r0", dst="r3", check=True, abort=True)
    d.hold(line, 1, owner="out", prof=bit, abort=True)
    with d.only("in", "mon"):
        d.alu("lt", "r7", "r3", 0x80)
        d.br("data", cond="nz", reg="r7")
        d.alu("lt", "r7", "r3", 0xF8)
        d.br("now", cond="z", reg="r7")                 # real time: pushed at once
        d.br("status", cond="z", reg="r5")
        d.alu("or", "r7", "r6", CUT)                    # the open message is cut short
        d.push("r7")
        d.label("status")
        d.alu("or", "r6", "r3", 0)
        d.alu("shr", "r2", "r3", 4)
        d.alu("eq", "r7", "r2", 0xF)
        d.br("sys", cond="nz", reg="r7")
        d.alu("or", "r4", "r3", 0)                      # a channel status: running status
        d.alu("sub", "r7", "r2", 0xC)
        d.alu("lt", "r7", "r7", 2)                      # 0xCn, 0xDn: one data byte
        d.li("r5", 2)
        d.alu("sub", "r5", "r5", "r7")
        d.alu("or", "r0", "r5", 0)
        d.br("done")
        d.label("sys")
        d.li("r4", 0)                                   # system common: cancels running status
        d.alu("eq", "r5", "r3", 0xF2)
        d.alu("shl", "r5", "r5", 1)                     # 0xF2: two data bytes
        d.alu("and", "r7", "r3", 0xFD)
        d.alu("eq", "r7", "r7", 0xF1)
        d.alu("or", "r5", "r5", "r7")                   # 0xF1, 0xF3: one
        d.alu("or", "r0", "r5", 0)
        d.br("done", cond="nz", reg="r5")
        d.br("now")                                     # 0xF0 and 0xF4-0xF7: pushed at once
        d.label("data")
        d.br("more", cond="nz", reg="r5")
        d.alu("eq", "r7", "r6", 0xF0)
        d.br("now", cond="nz", reg="r7")                # SysEx data: pushed as it comes
        d.br("orphan", cond="z", reg="r4")
        d.alu("or", "r5", "r0", 0)                      # running status: r6 and r0 are its still
        d.label("more")
        d.alu("sub", "r5", "r5", 1)
        d.br("last", cond="z", reg="r5")
        d.alu("or", "r1", "r3", 0)                      # the first of two
        d.br("done")
        d.label("last")
        d.push("r6")
        d.alu("eq", "r7", "r0", 2)
        d.br("now", cond="z", reg="r7")
        d.push("r1")
        d.br("now")
        d.label("orphan")
        d.alu("or", "r3", "r3", ORPHAN)
        d.label("now")
        d.push("r3")
    d.label("done")
    d.br("byte")
    # a framing error (an abort from the frame): the byte, the open message and running status go
    d.label("ferr")
    with d.only("in", "mon"):
        d.li("r7", FERR)
        d.push("r7")
        d.li("r4", 0)
        d.li("r5", 0)
        d.li("r6", 0)
    d.br("byte")
    return d


def wire_bytes(words: list[int]) -> list[int]:
    """The bytes a sender puts on the wire for its host's words, for whole messages only: a
    channel status equal to the last one sent is left out, a system common status cancels that,
    real time leaves it. (The sender also counts the data bytes due: see the module docstring.)"""
    out: list[int] = []
    rs = 0
    for w in words:
        b = w & 0xFF
        if 0x80 <= b < 0xF0:
            if b == rs:
                continue
            rs = b
        elif 0xF0 <= b < 0xF8:
            rs = 0
        out.append(b)
    return out


CHANNEL = (0x80, 0x90, 0xA0, 0xB0, 0xC0, 0xD0, 0xE0)


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    """n whole messages: channel messages on a few channels (so running status comes up), with
    now and then a real-time byte or a system common message between them."""
    words: list[int] = []
    for _ in range(n):
        k = rng.randrange(10)
        if k == 0:
            words.append(rng.choice((0xF8, 0xFA, 0xFB, 0xFC, 0xFE)))
        elif k == 1:
            st = rng.choice((0xF1, 0xF2, 0xF3, 0xF6))
            words += [st] + [rng.randrange(128) for _ in range(data_bytes(st))]
        else:
            st = rng.choice(CHANNEL) | rng.randrange(2)
            words += [st] + [rng.randrange(128) for _ in range(data_bytes(st))]
    return {"out": words, "in": []}


SPEC = ProtocolSpec(
    name="midi",
    build=build,
    # a short bit keeps model runs short: 1280 (31250 baud at 40 MHz) is 12800 cycles a byte
    defaults=dict(bit_cycles=200, tolerance_ppm=20000, running_status=True),
    space=dict(bit_cycles=[165, 200, 640, NOM_BIT, 61440], tolerance_ppm=[0, 10000, 20000],
               running_status=[True, False]),
    payload=payload,
)
