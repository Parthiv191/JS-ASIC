"""EM Microelectronic EM4100 125 kHz read-only RFID tag, as a reader's front end hands it on: demodulated.

`data` is one push-pull line the tag drives: the reader's demodulated output, taken here as the
coil's amplitude (high while the tag's modulator is off). The tag sends a 64-bit frame, Manchester coded,
each bit two halves of `half` cycles: 64 carrier periods a bit at 125 kHz (RF/64, 512 µs) is
10240 cycles a half at the 40 MHz sign-off clock, the default; RF/32 and RF/16 are 5120 and 2560
(`half_cycles`). The EM4102 datasheet (EM Microelectronic, 2002: Fig. 5 the memory array, Fig. 6
the Manchester code) draws a 1 as modulation control low (modulator on, the coil damped) then
high, a 0 high then low; on the amplitude line too a 1 is low then high, a rise mid-bit. sigrok's
em4100 decoder reads that with `polarity=active-low` (its decoder takes a bit as its second
half's level, inverted for active-high, its default). `polarity` here names the same two codes
as sigrok's option; the default, active-low, is the datasheet's, and active-high its complement
(a front end that inverts), with the line idle high:

| Bits | Field |
|---|---|
| 0-8 | header: nine 1s |
| 9-58 | 10 rows: 4 data bits (D0-D3, MSB first) and their even parity bit; rows 0-1 the version or customer ID byte, rows 2-9 the 32-bit serial, MSB first |
| 59-62 | 4 column parity bits (even, over each column of the 10 rows; column 0 first) |
| 63 | stop bit: 0 |

A real tag repeats its frame while it is in the field, so a frame's stop bit 0 is followed by the
next header; the row parities keep nine 1s out of the rest of the frame (at most eight in a row),
so a 0 then nine 1s is found only at a header. A reader started inside a header has seen no 0
there, and finds a false header if the version begins with 1s (below: the stop bit shows it).

Host words, three an ID, the same both ways: the version byte (bits 0-7; the tag ignores the
rest), the serial's high 16 bits, its low 16 bits.
- The tag's host pushes an ID; the tag sends it `frames` times (default 1), back to back, then
  takes the next ID (POPs that wait). Frames follow each other with no gap while the host keeps up;
  with no ID waiting the tag stops after a stop bit, the line at the stop bit's second-half level
  (low at active-low: the tag out of the field), and the receivers wait for the next header's
  first mid-bit edge with no limit (isa §6 T5-stall). `frames=0` sends the first ID for ever, as a
  real tag does (a run never goes quiescent).
- The reader and a monitor push the three words of each frame they decode whole and clean: every
  row parity, the column parities and the stop bit right. Nothing is pushed for a bad frame (a
  reader just reads the tag's next one).

How the receivers decode (times from the last mid-bit edge, which every bit has; `h` = `half`; a
HOLD checks the level once, mid-step; a sample is a 1-bit XFER's, mid-slot), as rc5.py does:
- Each bit: the line still at the last bit's second-half level at 0.5h (HOLD); the sample at
  1.5h is the next bit's first half, so its value; then its mid-bit edge by 2h + h/2 (a COND with
  max h/2), the next anchor. An edge missing (TIMEOUT) or a level wrong (LEVEL) aborts.
- Finding the frame: one loop decodes every bit and keeps the last ten in a shift register
  outside role blocks, on the samples alone, so every role (the tag too, on its readback) takes
  the same branches. A 0 then nine 1s is the header: the next 55 bits are counted into rows. Each
  data bit is shifted into r0-r2 (40 bits, so whatever they held is gone by the stop bit) and
  into the row's parity; each parity bit is checked, and the row's nibble folded into the column
  parities; the column parity bits are checked; then the stop bit. A clean frame's three words
  are pushed after its stop bit's second half (HOLD).
- After a stop bit 0 the next header's first mid-bit edge (a 1's) is waited for with no limit:
  frames back to back, or the next ID after a gap.
- At RUN and after an abort a receiver waits, with no limit, for a mid-bit edge of a 1 and takes
  it as a header's first bit after a 0. If it was a boundary edge between two 0s instead, the
  receiver runs half a bit out of step, reading each 0 as a 1, until the run of 0s ends, where
  the mid-bit edge it waits for doesn't come (TIMEOUT); it aborts and waits again, which catches
  the 1's mid-bit edge. Out of step, it reads a run of 0s as 1s and may find a false header in it,
  but a row of 1s has parity 0, so the frame is bad; and a false header inside a real one (a
  receiver started in the header, with the ID's first bits 1s) puts its stop bit in the next
  frame's header, a 1. Either way nothing is pushed, and the next real header is found. After a
  stop bit read 1 the shift register is set to all 1s, so the next header must follow a 0.

The tag: its sending is the same loop. It keeps the ID in r0-r2 and sends r0's bit 7 for each
data bit: the shift above rotates its own readback in at r2's bottom, so after 40 bits the ID is
back in place for the next frame. The parity bits it sends are the parities the shared code
computes from its readback. Only the POPs and the choice of the next bit (one of the header's 1s,
a data bit, a parity, or the stop bit) are in its role block.

Limits:
- **Speed**: the shortest half the compiler takes at 2% is 80 cycles (78 at active-high, an
  instruction less): T5-overrun, the tag's own turn between a bit's HOLD and the next bit's
  first half (its state update and its choice of the next bit). RF/16 is 2560.
- A mid-bit edge must come by 2.5h after the last, and after the 1.5h sample plus the receiver's
  turn (a few cycles): at h 100 a tag from 22% fast to 26% slow decodes, and a front end's highs
  up to 110 µs (0.43h) long or short, lows as much the other way (test_em4100's pace and skew
  windows). EM4100's bit clock is the reader's own carrier divided, so a real tag drifts far less.
- The mid-bit COND can't log EARLY (its nominal is 0 after the sample, so its min must be 0, isa
  §6 T2), as in rc5.py: an edge before the receiver's turn ends is missed and the bit times out.
- A frame whose stop bit reads 1 loses the next frame too: that frame's header follows a 1. A
  receiver started inside a header whose ID begins with 1s loses the next frame so too.
- A receiver not yet in step with the frames (hunting, or on a false header) when the tag pauses
  for its next ID times out in the pause once it is past h/2 and restarts; with a pause from h/2
  to h/2 plus that turn (about 15 cycles, 0.6h at h 100) the restart comes after the next header's
  first rise, and that frame is lost too (test_em4100's false header before a pause).
- Only the Manchester version (A6/A5, EM4102's ordering codes); not biphase (B6/B5) or PSK (C4).
  Nothing checks the gap between IDs, and a receiver can't tell a tag that stopped from a lost one: a monitor that hadn't found a
  header when the tag stops logs TIMEOUT and ABORT.
- Receivers push every clean frame: a reader that wants two matching reads compares them on its
  host.
- A frame at the real half is 1.3M cycles, slow in the model: the tests and SPEC's defaults use a
  short half.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

NOM_HALF = 10240        # RF/64 at 125 kHz: 256 µs a half-bit at 40 MHz
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)
HEADER = 0x1FF          # the shift register after a 0 then nine 1s
FRAME0 = 0x400          # r6 in a frame: FRAME0 | row << 4 | column
STOP = FRAME0 | 10 << 4 | 4
POLARITIES = ("active-low", "active-high")    # as sigrok names them: a 1 low then high, high then low


def half_cycles(rate: int = 64, carrier_hz: int = 125_000, clock_hz: int = 40_000_000) -> int:
    """The half-bit in cycles for RF/`rate` (64, 32 or 16 carrier periods a bit)."""
    if rate not in (64, 32, 16):
        raise ValueError(f"rate {rate}: RF/64, RF/32 or RF/16")
    return round(rate * clock_hz / carrier_hz / 2)


def frame_bits(version: int, serial: int) -> list[int]:
    """The 64 bits of a frame, in the order sent (EM4102 datasheet, Fig. 5)."""
    data = (version & 0xFF) << 32 | (serial & 0xFFFF_FFFF)
    bits = [1] * 9
    cols = [0] * 4
    for row in range(10):
        nib = [data >> (39 - 4 * row - k) & 1 for k in range(4)]
        bits += nib + [sum(nib) & 1]
        cols = [c ^ b for c, b in zip(cols, nib)]
    return bits + cols + [0]


def id_words(version: int, serial: int) -> list[int]:
    """The three host words of an ID."""
    return [version & 0xFF, serial >> 16 & 0xFFFF, serial & 0xFFFF]


def build(half: int = NOM_HALF, frames: int = 1, polarity: str = "active-low",
          tolerance_ppm: int = 20000) -> Description:
    """`half`: the half-bit in cycles (`half_cycles`). `frames`: frames the tag sends of each ID
    (0: the first ID for ever). `polarity`: sigrok's name for the code: active-low, a 1 low
    then high (the datasheet's), or active-high, a 1 high then low."""
    h = half
    if not 8 <= h <= BIG:
        raise ValueError(f"half {h}: 8..{BIG} cycles")
    if not 0 <= frames <= 4095:
        raise ValueError(f"frames {frames}: 0..4095 (0: for ever)")
    if polarity not in POLARITIES:
        raise ValueError(f"polarity {polarity!r}: one of {POLARITIES}")
    inv = int(polarity == "active-high")

    def lv(x: int) -> int:
        return x ^ inv

    def edge_to(level: int) -> str:
        return "rise" if level else "fall"

    d = Description("em4100", parties=("tag", "reader"), tolerance_ppm=tolerance_ppm)
    ln = d.line("data", owner="tag", idle=lv(0))
    fstart = d.profile("FSTART", nom=h, min=0, max=INF)     # the header's first mid-bit edge
    half_p = d.profile("HALF", nom=h)                       # a half-bit: HOLD and the sample
    mid = d.profile("MID", nom=0, min=0, max=h // 2)        # a mid-bit edge, 2h after the last

    # Registers, the same in every role: r0-r2 the ID (r0 the version byte), shifted in at r2's
    # bottom; r3 the column parities (column 0 in bit 3); r4 bit 0 the row's parity, bit 1 ERR, and
    # the tag's frames left in bits 4-15; r6 the state (a shift register of the last ten bits while
    # hunting, FRAME0 | row << 4 | column in a frame); r7 the bit; r5 scratch, the tag's next bit.
    d.abort_to("entry")
    d.label("entry")
    d.li("r6", 0)                                           # as if after a 0
    with d.only("tag"):
        d.li("r4", 16 if frames else 0)
    d.br("fstart")

    # after a stop bit 0: push a clean frame, then the next header
    d.label("stop")
    with d.only("reader", "mon"):
        d.alu("and", "r5", "r4", 2)
        d.br("pushed", cond="nz", reg="r5")
        for r in ("r0", "r1", "r2"):
            d.push(r)
    d.label("pushed")
    d.li("r6", 0)
    d.label("fstart")
    with d.only("tag"):
        if frames:
            d.alu("sub", "r4", "r4", 16)
        d.alu("shr", "r5", "r4", 4)
        d.br("keep", cond="nz", reg="r5")
        for r in ("r0", "r1", "r2"):
            d.pop(r)
        d.alu("and", "r0", "r0", 0xFF)
        d.li("r4", (frames or 1) << 4)
    d.label("keep")
    d.cond(edge_to(lv(1)), ln, owner="tag", prof=fstart)    # header bit 0's mid-bit edge
    d.hold(ln, lv(1), owner="tag", prof=half_p, abort=True)
    d.li("r6", 1)

    # the next bit: the tag picks it (r5, then its first half), everyone samples its first half
    d.label("next")
    with d.only("tag"):
        d.li("r5", 1)                                       # one of the header's 1s
        d.alu("shr", "r7", "r6", 10)
        d.br("t_x", cond="z", reg="r7")
        d.alu("and", "r7", "r6", 15)
        d.alu("eq", "r7", "r7", 4)
        d.br("t_p", cond="nz", reg="r7")
        d.alu("shr", "r7", "r6", 4)
        d.alu("and", "r7", "r7", 15)
        d.alu("eq", "r7", "r7", 10)
        d.br("t_c", cond="nz", reg="r7")
        d.alu("shr", "r5", "r0", 7)                         # a data bit
        d.br("t_x")
        d.label("t_c")
        d.alu("shr", "r5", "r3", 3)                         # a column parity
        d.br("t_x")
        d.label("t_p")
        d.alu("and", "r5", "r4", 1)                         # a row parity, or the stop bit
        d.alu("shr", "r7", "r6", 4)
        d.alu("and", "r7", "r7", 15)
        d.alu("eq", "r7", "r7", 10)
        d.br("t_x", cond="z", reg="r7")
        d.li("r5", 0)
        d.label("t_x")
        d.alu("and", "r5", "r5", 1)
        if not inv:
            d.alu("xor", "r5", "r5", 1)                     # the first half: the bit inverted
    d.xfer(1, ln, owner="tag", prof=half_p, src="r5", dst="r7")
    d.br("zero", cond="z" if inv else "nz", reg="r7")
    # a 1: its mid-bit edge
    with d.only("tag"):
        d.raw_set(ln, lv(0))        # restates the sample's slot (the compiler doesn't track an XFER from a register)
    d.cond(edge_to(lv(1)), ln, owner="tag", prof=mid, abort=True)
    d.hold(ln, lv(1), owner="tag", prof=half_p, abort=True)
    d.li("r7", 1)
    d.br("bit")
    # a 0
    d.label("zero")
    with d.only("tag"):
        d.raw_set(ln, lv(1))
    d.cond(edge_to(lv(0)), ln, owner="tag", prof=mid, abort=True)
    d.hold(ln, lv(0), owner="tag", prof=half_p, abort=True)
    d.alu("eq", "r5", "r6", STOP)
    d.br("stop", cond="nz", reg="r5")
    d.li("r7", 0)

    # the bit (r7) into the state
    d.label("bit")
    d.alu("shr", "r5", "r6", 10)
    d.br("frame", cond="nz", reg="r5")
    d.alu("shl", "r6", "r6", 1)                             # hunting
    d.alu("or", "r6", "r6", "r7")
    d.alu("and", "r6", "r6", 0x3FF)
    d.alu("eq", "r5", "r6", HEADER)
    d.br("next", cond="z", reg="r5")
    d.li("r6", FRAME0)                                      # the header: rows follow
    d.li("r3", 0)
    d.alu("and", "r5", "r4", 3)
    d.alu("xor", "r4", "r4", "r5")
    d.br("next")
    d.label("frame")
    d.alu("and", "r5", "r6", 15)
    d.alu("eq", "r5", "r5", 4)
    d.br("pcol", cond="nz", reg="r5")
    d.alu("shr", "r5", "r6", 4)
    d.alu("and", "r5", "r5", 15)
    d.alu("eq", "r5", "r5", 10)
    d.br("cpar", cond="nz", reg="r5")
    # a data bit: r0-r2 one left, the bit in at the bottom
    d.alu("shl", "r0", "r0", 1)
    d.alu("shr", "r5", "r1", 15)
    d.alu("or", "r0", "r0", "r5")
    d.alu("and", "r0", "r0", 0xFF)
    d.alu("shl", "r1", "r1", 1)
    d.alu("shr", "r5", "r2", 15)
    d.alu("or", "r1", "r1", "r5")
    d.alu("shl", "r2", "r2", 1)
    d.alu("or", "r2", "r2", "r7")
    d.alu("xor", "r4", "r4", "r7")
    d.alu("add", "r6", "r6", 1)
    d.br("next")
    # a column parity bit: ERR unless it is column parity's top bit
    d.label("cpar")
    d.alu("shr", "r5", "r3", 3)
    d.alu("xor", "r5", "r5", "r7")
    d.alu("shl", "r5", "r5", 1)
    d.alu("or", "r4", "r4", "r5")
    d.alu("shl", "r3", "r3", 1)
    d.alu("and", "r3", "r3", 15)
    d.alu("add", "r6", "r6", 1)
    d.br("next")
    # column 4: a row's parity bit, or a stop bit read 1 (the stop bit's 0 went to `stop`)
    d.label("pcol")
    d.alu("shr", "r5", "r6", 4)
    d.alu("and", "r5", "r5", 15)
    d.alu("eq", "r5", "r5", 10)
    d.br("badstop", cond="nz", reg="r5")
    d.alu("xor", "r4", "r4", "r7")                          # bit 0: the row's parity, 0 if right
    d.alu("and", "r5", "r4", 1)
    d.alu("xor", "r4", "r4", "r5")
    d.alu("shl", "r5", "r5", 1)
    d.alu("or", "r4", "r4", "r5")                           # ERR
    d.alu("and", "r5", "r2", 15)                            # the row's nibble into the column parities
    d.alu("xor", "r3", "r3", "r5")
    d.alu("add", "r6", "r6", 16 - 4)
    d.br("next")
    d.label("badstop")
    d.li("r6", 0x3FF)                                       # hunt, after a 1
    d.br("next")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"tag": [w for _ in range(n) for w in id_words(rng.randrange(256), rng.randrange(1 << 32))],
            "reader": []}


def expect(tag: list[int], frames: int = 1, **_) -> list[int]:
    """What the reader and a monitor push for the tag's host words (frames > 0)."""
    ids = [[tag[i] & 0xFF, tag[i + 1], tag[i + 2]] for i in range(0, len(tag) - 2, 3)]
    return [w for i in ids for _ in range(frames) for w in i]


SPEC = ProtocolSpec(
    name="em4100",
    build=build,
    # a short half keeps model runs short: 10240 (RF/64 at 40 MHz) is 1.3M cycles a frame
    defaults=dict(half=100, frames=2, polarity="active-low", tolerance_ppm=20000),
    space=dict(half=[100, 2560, NOM_HALF, BIG], frames=[1, 2], polarity=list(POLARITIES),
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
