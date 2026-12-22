"""DALI (IEC 62386-101): a control device (ctl) and a control gear (gear, an LED driver, say).

The bus as a logic interface sees it: one shared open-drain line `dali`, idle high (the bus
powered), active low (a party pulls it low). Times are in half bits `te`, Te = 416.67 µs (16667
cycles at the 40 MHz sign-off clock, the default). Each bit is two halves, Manchester: a 1 is low
then high (a rise mid-bit), a 0 high then low. Source for the polarity: sigrok's dali decoder
(libsigrokdecode, active-low by default, takes a bit as the level of its second half), which
agrees with IEC 62386-101's "1 = rising edge mid-bit" on the bus.

| Frame | Wire |
|---|---|
| forward (ctl) | a start bit (a 1), 16 bits MSB first (address byte, then data byte), 2 stop bits (4 Te high) |
| backward (gear) | a start bit, 8 bits MSB first, 2 stop bits; `reply_te` Te (default 8) after the forward frame's stop bits |

`query=False` (the default): forward frames only. `query=True`: every forward frame is a query,
and the gear answers each with a backward frame. One description can't mix the two: whether a
frame is answered is data, and on an open-drain line no role may branch on what it read outside
a role block (isa §5 R2-branch: an OD XFER's `dst` is tainted), so every role runs the same steps
for every frame.

Host words:
- ctl's host pushes one word per forward frame: `address << 8 | data`. The ctl takes each word
  after the transaction before (a POP that waits, waits with the bus idle, and everyone waits
  for the next start bit with no limit: T5-stall), and starts the frame `gap_te` Te (default 22)
  after the last frame's stop bits: exactly up to one 16-bit wait (3.9 Te at te 16667); past
  that a RAW DELAY loop and the untimed push, POP and spread add a little (about 470 cycles,
  0.03 Te, at te 16667 with query=True), harmless as 22 Te is a minimum.
- gear's host (with `query=True` and `level=None`) pushes one word per backward frame: the byte,
  and `ERR` (0x100) to send it with its last bit's halves both alike (a Manchester violation), a
  deliberately bad frame. With `level` set the gear answers every query with that byte, compiled
  into the image, and pops nothing.
- The gear and a monitor push each forward frame's word, as the ctl's host pushed it. With
  `query=True` the ctl and a monitor push each backward frame's byte, with `ERR` when a half bit
  pair isn't a 0 or a 1 or the start bit's second half isn't high; so a monitor pushes pairs
  (forward word, reply word).

How the receivers decode (from the start bit's mid rise; `w` = `slack(te, tolerance_ppm)`, 2%
of te and a cycle at the default 10000 ppm):
- **Start bit**: its fall with no limit, then its mid rise at Te ± w (EARLY or TIMEOUT; a
  forward frame's TIMEOUT aborts), then high at 1.5 Te (forward: LEVEL aborts).
- **Bits**: an XFER samples every half bit at its middle (16 halves a byte), with CHK and RESYNC:
  every edge must lie on a half-bit boundary within ±k·w of its nominal time k halves from the
  mid rise (EDGE; forward: abort), and re-anchors the sampling, so drift doesn't build up.
- **Stop bits**: high at 1 Te and 3 Te after the last bit (forward: LEVEL aborts).
- Then the halves are checked in pairs: a forward frame with a bad pair is dropped (nothing
  pushed); a backward frame's byte gets `ERR`.
- **Backward frame start**: the gear holds the line released for 6 Te after the forward frame's
  stop bits (the ctl and a monitor check it high at 1, 3 and 5 Te, LEVEL), then falls at
  `reply_te`; the receivers log EARLY for a fall before 7 Te less the drift over the 44 Te since
  the start bit's rise (6.56 Te at 10000 ppm), and wait for it with no limit.
- Nothing in a backward frame aborts: the ctl follows it, and a ctl that aborted would start its
  next frame unsynced (isa §6 T5-abort). Errors there are logged and flagged with `ERR`.

Limits:
- **Tolerance**: 10000 ppm by default (each clock 1% off, so 2% between two), not DALI's ±10%.
  The compiler takes the forward frame's last sample as 33 Te from its anchor, the start bit's
  mid rise (RESYNC isn't counted: an edge may not come), so it refuses 20000 ppm at any te
  (T1-sample) and takes 15000 only from te 800. The receivers re-anchor on every edge, so the
  CHK window `w` is what limits them: a sender up to about 2% off (tests/test_dali.py pins it).
  A wider window would take more, but lets a glitch slip the sampling: the CHK window at k half
  bits from the anchor is ±k·w (RESYNC moves only the sampling anchor, isa §4.3), and with a
  glitch's edges taken as re-anchors, a real edge then counted one half bit off must fall
  outside it to be caught, which needs 33·w plus the drift under te. At te // 8 a 0.2 Te glitch
  late in an all-0s frame slipped the sampling by one half bit, and the shifted halves, still
  Manchester, made a wrong word with nothing logged (found while writing the tests). At 15000
  ppm the window is 3% and that margin is gone near the frame's end.
- A missing mid-bit edge isn't a timing failure: a receiver finds it only in the pair check, so
  a forward frame with one is dropped without an abort, and with `query=True` the gear still
  answers it, and a monitor's pairs lose their forward word.
- With `query=True` the ctl waits for every answer with no limit: a gear that never answers
  stops the ctl, as LIN's commander waits for a missing responder. So does a gear that aborts on
  a forward frame's stop bit (it waits for a start bit nobody sends); one that aborts earlier
  takes a later fall in the frame for a start bit and answers that. DALI's NO (no answer) can't
  be told. Late answers (after 22 Te) aren't flagged. The gear's `reply_te` is 7-22 Te at short
  `te`, and at most 9 Te at 16667 cycles (6 Te held plus one 16-bit wait). The gear times its
  answer from its last re-anchor (as late as the last bit's mid edge, about 12.5 Te before the
  answer), so with its clock 2% off the ctl's an 8 Te answer lands at 7.75-8.25 Te.
- The timings are IEC 62386-101 edition 1's (the answer 7-22 Te after the stop bits, 22 Te
  between forward frames). Edition 2 asks for a 5.5-10.5 ms settling time before an answer
  (about 13-25 Te): `reply_te` 13 or more meets it at short `te`, but at 16667 cycles `reply_te`
  is at most 9 Te (3.75 ms), so a gear here answers early for a controller that checks edition 2.
- With `query=True` a monitor that aborts a forward frame (a glitch, say) then takes the answer
  for the next frame's forward word: it pushes a word made from the answer (0x12D, ERR set, in a
  probe with a glitch at 2.4 Te) in the forward word's slot, until the next
  transaction. A host can't tell it from a forward word with address 0x00 or 0x01.
- Receivers resynchronize on a start bit only: one that starts mid-frame takes a later fall for
  a start bit, and the stop bits or the pair check drop that frame. With `query=True` a monitor
  must start between transactions, as it counts frames (forward, then backward).
- No collision detection or multi-master arbitration (IEC 62386-101 ed. 2), no 24-bit frames
  (IEC 62386-103 control devices), no addressing or commands: the gear answers every forward
  frame alike with `query=True`, whatever its address byte, and the frame times between two
  forward frames (`gap_te`) aren't checked by the receivers.
- A frame at te 16667 is about 633k cycles, slow in the model: tests and SPEC's defaults use
  short half bits.
"""
from __future__ import annotations

import math

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

ERR = 0x100
NOM_TE = 16667          # 416.67 µs at 40 MHz
HELD = 6                # Te the gear holds the bus released after a forward frame's stop bits
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)


def halves(byte: int) -> int:
    """The 16 half bits of a byte as the XFERs send them, MSB first: bit i's first half at bit
    2i + 1, its second half (the bit's value) at bit 2i."""
    h = 0
    for i in range(8):
        b = byte >> i & 1
        h |= b << 2 * i | (b ^ 1) << 2 * i + 1
    return h


def build(te: int = NOM_TE, query: bool = False, level: int | None = None, reply_te: int = 8,
          gap_te: int = 22, tolerance_ppm: int = 10000) -> Description:
    """`te`: the half bit in cycles. `query`: the gear answers every forward frame. `level`: the
    gear's answer, compiled in (None: its host pushes each). `reply_te`: the gear's answer starts
    that many Te after the forward frame's stop bits. `gap_te`: the ctl's idle after each
    transaction."""
    if not 8 <= te <= BIG // 2:
        raise ValueError(f"te {te}: 8..{BIG // 2} cycles")
    if query:
        if not 7 <= reply_te <= 22:
            raise ValueError(f"reply_te {reply_te}: DALI (IEC 62386-101 ed. 1) answers 7-22 Te after a forward frame")
        if (reply_te - HELD) * te > BIG:
            raise ValueError(f"reply_te {reply_te}: at most {HELD + BIG // te} Te at te {te} (a 16-bit wait)")
        if level is not None and not 0 <= level <= 0xFF:
            raise ValueError(f"level {level}: a byte")
    if gap_te < 0:
        raise ValueError("gap_te must be >= 0")
    w = slack(te, tolerance_ppm)        # the CHK window a half bit (module docstring)
    d = Description("dali", parties=("ctl", "gear"), tolerance_ppm=tolerance_ppm)
    bus = d.line("dali", "od", owner="shared", idle=1)
    half = d.profile("HALF", nom=te, min=te - w, max=te + w)           # a half bit; the start bit's rise
    stop = d.profile("STOP", nom=2 * te)                                # a stop bit; the gear's quiet time
    gap = gap_te * te
    start = d.profile("GAP", nom=gap, min=0, max=INF) if 0 < gap <= BIG else None
    if query:
        # EARLY before 7 Te, less the drift since the forward frame's anchor (33 + 4 + HELD Te
        # before, and 1 Te more: T2-window)
        early = max(0, (7 - HELD) * te - math.ceil(tolerance_ppm * (34 + 4 + HELD) * te / 1e6) - 1)
        rfall = d.profile("RFALL", nom=(reply_te - HELD) * te, min=early, max=INF)
        rmid = d.profile("RMID", nom=te, min=te - w, max=INF)

    # Registers. ctl: r0 the host word, then the gap count; r1, r2 the forward frame's halves.
    # gear: r0 its answer, r1 its halves. Every role: r3, r4 the halves read (the ctl's and the
    # gear's readback too), r5 a backward start bit's second half; r0 the receivers' pair check;
    # r6, r7 scratch.
    d.abort_to("frame")
    d.label("frame")
    with d.only("ctl"):
        d.pop("r0")
        d.alu("shr", "r1", "r0", 8)
        _spread(d, "r1")
        d.alu("and", "r2", "r0", 0xFF)
        _spread(d, "r2")
        if gap > BIG:
            # past one 16-bit wait: counted from where the ctl finished its last step, 2 Te (its
            # own stop bit) or 1 Te (the gear's, which it follows to the middle) before its end
            extra = gap + (te if query else 2 * te)
            if extra >= 4094:
                d.li("r0", extra // 4094)
                d.label("gap")
                d.raw_delay(4094)
                d.alu("sub", "r0", "r0", 1)
                d.br("gap", cond="nz", reg="r0")
            if extra % 4094:
                d.raw_delay(extra % 4094)
    # the forward frame, `gap_te` after the last frame's stop bits
    d.cond("fall", bus, owner="ctl", prof=start)
    d.cond("rise", bus, owner="ctl", prof=half, abort=True)
    d.hold(bus, 1, owner="ctl", prof=half, abort=True)
    d.xfer(16, bus, owner="ctl", prof=half, src="r1", dst="r3", msb_first=True, check=True, resync=True, abort=True)
    d.xfer(16, bus, owner="ctl", prof=half, src="r2", dst="r4", msb_first=True, check=True, resync=True, abort=True)
    d.hold(bus, 1, owner="ctl", prof=stop, abort=True)
    d.hold(bus, 1, owner="ctl", prof=stop, abort=True)
    with d.only("gear", "mon"):
        d.li("r0", 1)
        _check(d, "r3", "r0")
        _check(d, "r4", "r0")
        _gather(d, "r3")
        _gather(d, "r4")
        d.alu("shl", "r3", "r3", 8)
        d.alu("or", "r3", "r3", "r4")
        d.br("pushed", cond="z", reg="r0")
        d.push("r3")
    d.label("pushed")
    if not query:
        d.br("frame")
        return d
    # the backward frame: the gear keeps the bus released, then answers
    for _ in range(HELD // 2):
        d.hold(bus, 1, owner="gear", prof=stop)
    with d.only("gear"):
        if level is None:
            d.pop("r0")
        else:
            d.li("r0", level)
        d.alu("and", "r1", "r0", 0xFF)
        _spread(d, "r1")
        # ERR: the last bit's first half like its second
        d.alu("shr", "r7", "r0", 7)
        d.alu("and", "r7", "r7", 2)
        d.alu("xor", "r1", "r1", "r7")
    d.cond("fall", bus, owner="gear", prof=rfall)
    d.cond("rise", bus, owner="gear", prof=rmid)
    d.xfer(1, bus, owner="gear", prof=half, src="ones", dst="r5")
    d.xfer(16, bus, owner="gear", prof=half, src="r1", dst="r3", msb_first=True, check=True, resync=True)
    d.hold(bus, 1, owner="gear", prof=stop)
    d.hold(bus, 1, owner="gear", prof=stop)
    with d.only("ctl", "mon"):
        d.alu("and", "r0", "r5", 1)
        _check(d, "r3", "r0")
        _gather(d, "r3")
        d.alu("xor", "r0", "r0", 1)
        d.alu("shl", "r0", "r0", 8)
        d.alu("or", "r3", "r3", "r0")
        d.push("r3")
    d.br("frame")
    return d


def _spread(d: Description, reg: str) -> None:
    """reg (a byte) := its 16 half bits (`halves`); r6, r7 scratch."""
    d.alu("shl", "r7", reg, 4)
    d.alu("or", reg, reg, "r7")
    d.alu("and", reg, reg, 0x0F0F)
    d.alu("shl", "r7", reg, 2)
    d.alu("or", reg, reg, "r7")
    d.li("r6", 0x3333)
    d.alu("and", reg, reg, "r6")
    d.alu("shl", "r7", reg, 1)
    d.alu("or", reg, reg, "r7")
    d.li("r6", 0x5555)
    d.alu("and", reg, reg, "r6")
    d.alu("xor", "r7", reg, "r6")
    d.alu("shl", "r7", "r7", 1)
    d.alu("or", reg, reg, "r7")


def _check(d: Description, reg: str, ok: str) -> None:
    """ok := 0 unless every half bit pair in reg differs (a 0 or a 1); r6, r7 scratch."""
    d.li("r6", 0x5555)
    d.alu("shr", "r7", reg, 1)
    d.alu("xor", "r7", "r7", reg)
    d.alu("and", "r7", "r7", "r6")
    d.alu("eq", "r7", "r7", "r6")
    d.alu("and", ok, ok, "r7")


def _gather(d: Description, reg: str) -> None:
    """reg (16 half bits) := the byte its second halves hold; r6, r7 scratch."""
    d.li("r6", 0x5555)
    d.alu("and", reg, reg, "r6")
    d.alu("shr", "r7", reg, 1)
    d.alu("or", reg, reg, "r7")
    d.li("r6", 0x3333)
    d.alu("and", reg, reg, "r6")
    d.alu("shr", "r7", reg, 2)
    d.alu("or", reg, reg, "r7")
    d.alu("and", reg, reg, 0x0F0F)
    d.alu("shr", "r7", reg, 4)
    d.alu("or", reg, reg, "r7")
    d.alu("and", reg, reg, 0xFF)


def payload(rng, n: int, query: bool = False, level: int | None = None, **_) -> dict[str, list[int]]:
    return {"ctl": [rng.randrange(1 << 16) for _ in range(n)],
            "gear": [rng.randrange(256) for _ in range(n)] if query and level is None else []}


def expect(ctl: list[int], gear: list[int], query: bool = False, level: int | None = None,
           **_) -> dict[str, list[int]]:
    """What the ctl, the gear and a monitor push for these host words (none with ERR)."""
    if not query:
        return {"ctl": [], "gear": list(ctl), "mon": list(ctl)}
    replies = [level] * len(ctl) if level is not None else list(gear[:len(ctl)])
    return {"ctl": replies, "gear": list(ctl), "mon": [w for p in zip(ctl, replies) for w in p]}


SPEC = ProtocolSpec(
    name="dali",
    build=build,
    # a short half bit and gap keep model runs short: 16667 (40 MHz) is about 633k cycles a frame
    defaults=dict(te=200, query=True, level=None, reply_te=8, gap_te=4, tolerance_ppm=10000),
    # 15000 ppm compiles from te 800 (T1-sample)
    space=dict(te=[1000, NOM_TE, 32767], query=[False, True], level=[None, 0xFE], reply_te=[7, 8],
               gap_te=[0, 22], tolerance_ppm=[0, 10000, 15000]),
    payload=payload,
)
