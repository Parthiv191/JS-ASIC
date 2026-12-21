"""Philips RC-5 infrared remote, as an IR receiver module (a TSOP38236, say) hands it on: demodulated.

IR is one push-pull line the remote (tx) drives, as in nec.py: the module's output, idle high,
low while the 36 kHz carrier is on. A frame is 14 bits, Manchester coded, MSB first, each bit
two halves of `half` cycles (888.9 µs, 35556 cycles at the 40 MHz sign-off clock, the default).
RC-5 sends a 1 as a space then a burst, so on this line a 1 is high then low and a 0 low then
high (SB-Projects' RC-5 page, and sigrok's ir_rc5 decoder at its default active-low polarity):

| Bits | Field |
|---|---|
| 13, 12 | S1 (always 1), S2 (1; extended RC-5 sends command bit 6 inverted) |
| 11 | toggle: flips at each new key press |
| 10-6 | address (5 bits) |
| 5-0 | command (6 bits) |

Host words are one a frame, the same both ways: the frame's low 13 bits with S2 inverted, so
`toggle << 11 | address << 6 | command`, plus `ERR` (0x1000) for S2 = 0. In standard RC-5 that
is a bad frame; extended RC-5 reads it as command bit 6 (`word()` builds either).
- The remote's host pushes the words (bits above 12 are ignored). After each frame IR stays high
  for the rest of `period` half-bits (default 128: 113.778 ms start to start, RC-5's repeat
  rate while a key is held, to the cycle when `period` is even), then the remote takes the next
  word: a POP that waits, with IR high, and the receivers wait for S1's fall with no limit
  (isa §6 T5-stall).
- The receiver (rx) and a monitor push the word of each frame they decode whole.

How the receivers decode (times from the last mid-bit edge, which every bit has; `h` = `half`;
a HOLD checks the level once, mid-step; a sample is a 1-bit XFER's, mid-slot):
- S1's fall (a COND with no limit) is the first mid-bit edge.
- Each next bit: the line must still be at the last bit's second-half level at 0.5h (HOLD), and
  the sample at 1.5h is the next bit's first half, so its value. Then its mid-bit edge (a fall
  for a 1, a rise for a 0) by 2h + h/2 (a COND with max h/2), the next anchor.
- After bit 0 (C0): a 1 must rise by h + h/2 (the frame's end), and IR must be high at 1.5h
  and 2.5h after C0's mid-bit edge, where a 15th bit would be low. Only then does a receiver
  push the word: an edge missing (TIMEOUT) or a level wrong (LEVEL) aborts the frame, nothing
  is pushed, and the receiver waits for the next fall. A receiver out of step (started
  mid-frame) runs into the idle line after the frame before it has 14 bits, and drops it.

Limits: a mid-bit edge must come by 2.5h after the last, and after the 1.5h sample plus the
receiver's turn (about 10 cycles). So at 100 cycles a half-bit a remote from 22% fast to 26% slow
decodes, and a module's bursts from 320 µs short to 400 µs long (test_rc5's pace and skew
windows); at 35556 the turn is immaterial and the fast and short limits widen to about 25% and
400 µs. The mid-bit COND can't log EARLY (its nominal is 0 after the sample, so its min must be
0, isa §6 T2): an edge before the receiver's turn ends is missed and the bit times out.
Receivers don't check the gap between frames, nor the toggle bit's meaning (that is the host's).
RC-5's half-bit is 32 periods of its 36 kHz carrier, 888.9 µs: the default 35556 cycles is
within 0.002% of it. A frame at 35556 is about 1M cycles and its period 4.6M,
slow in the model: the tests and SPEC's defaults use a short half-bit and period.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ERR = 0x1000            # S2 = 0: a bad standard frame, or extended RC-5's command bit 6
C6 = ERR
NOM_HALF = 35556        # 888.9 µs at 40 MHz
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)
FRAME = 28              # half-bits from S1's start to the frame's end
TAIL = 2                # half-bits the receivers check after it
# Untimed instructions the remote runs between its last tail HOLD and the next S1 fall, other
# than the gap's delays (the HOLD's issue slot counts as one): pinned by test_the_frame_period
OVERHEAD = 11


def word(address: int, command: int, toggle: int = 0) -> int:
    """A host word: command 0-63, or 0-127 for extended RC-5 (bit 6 goes out as S2 inverted)."""
    if not (0 <= address < 32 and 0 <= command < 128 and toggle in (0, 1)):
        raise ValueError("address 0-31, command 0-127, toggle 0 or 1")
    return (command >> 6) << 12 | toggle << 11 | address << 6 | (command & 0x3F)


def fields(w: int) -> tuple[int, int, int]:
    """(address, command, toggle) of a word; the command takes ERR as its bit 6 (extended RC-5)."""
    return w >> 6 & 0x1F, (w >> 12 & 1) << 6 | (w & 0x3F), w >> 11 & 1


def gap_cycles(half: int, period: int) -> int:
    """The remote's delay after a frame's tail, so S1 falls every `period` half-bits."""
    return (period - FRAME - TAIL + 2) * half - 2 * OVERHEAD


def build(half: int = NOM_HALF, period: int = 128, tolerance_ppm: int = 20000) -> Description:
    """`half`: RC-5's half-bit (889 µs) in cycles. `period`: half-bits from one frame's start
    to the next's, while the host has words waiting."""
    h = half
    if not 8 <= h <= BIG:
        raise ValueError(f"half {h}: 8..{BIG} cycles")
    gap = gap_cycles(h, period)
    if period < FRAME + TAIL + 2 or gap < 0:
        raise ValueError(f"period {period}: at least {FRAME + TAIL + 2} half-bits")
    d = Description("rc5", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    ir = d.line("ir", owner="tx", idle=1)
    start = d.profile("START", nom=0, min=0, max=INF)          # S1's fall
    half_p = d.profile("HALF", nom=h)                           # a half-bit: HOLD and the sample
    mid = d.profile("MID", nom=0, min=0, max=h // 2)            # a mid-bit edge, 2h after the last

    # Registers. tx: r1 the frame's 13 bits after S1, S2 at the top, shifted out from bit 15;
    # r5 the next bit. rx and mon: r1 the bits read, shifted in at bit 0. r3 the bit just read
    # (1 for S1), r6 counts bits, r0 the gap's loop, r7 scratch.
    def count(last: str) -> None:
        """The bit just read (r3) into r1; after the 14th, on to `last`."""
        with d.only("rx", "mon"):
            d.alu("shl", "r1", "r1", 1)
            d.alu("or", "r1", "r1", "r3")
        d.alu("sub", "r6", "r6", 1)
        d.br(last, cond="z", reg="r6")

    d.abort_to("frame")
    d.label("frame")
    with d.only("tx"):
        d.pop("r1")
        d.li("r7", ERR)                                         # (ALU immediates are 12 bits)
        d.alu("xor", "r1", "r1", "r7")                          # S2 is ERR inverted
        d.alu("shl", "r1", "r1", 3)
    d.li("r6", 14)
    d.li("r3", 1)
    d.cond("fall", ir, owner="tx", prof=start)                  # S1's mid-bit fall
    d.hold(ir, 0, owner="tx", prof=half_p, abort=True)
    # 0.5h after a 1's mid-bit fall, its second half checked low
    d.label("one")
    count("end")
    d.br("bit")
    # a 0's mid-bit rise
    d.label("rise")
    with d.only("tx"):
        d.raw_set(ir, 0)            # restates the sample's slot (the compiler doesn't track an XFER from a register)
    d.cond("rise", ir, owner="tx", prof=mid, abort=True)
    d.hold(ir, 1, owner="tx", prof=half_p, abort=True)
    count("tail")                   # C0 a 0: IR is high already
    d.label("bit")
    with d.only("tx"):
        d.alu("shr", "r5", "r1", 15)
        d.alu("shl", "r1", "r1", 1)
    d.xfer(1, ir, owner="tx", prof=half_p, src="r5", dst="r3")   # the next bit's first half
    d.br("rise", cond="z", reg="r3")
    with d.only("tx"):
        d.raw_set(ir, 1)
    d.cond("fall", ir, owner="tx", prof=mid, abort=True)        # a 1's mid-bit fall
    d.hold(ir, 0, owner="tx", prof=half_p, abort=True)
    d.br("one")
    # C0 a 1: it rises at the frame's end, 1h after its mid-bit fall
    d.label("end")
    d.cond("rise", ir, owner="tx", prof=mid, abort=True)
    d.label("tail")
    for _ in range(TAIL):                                       # a 15th bit would be low here
        d.hold(ir, 1, owner="tx", prof=half_p, abort=True)
    with d.only("rx", "mon"):
        d.alu("shl", "r1", "r1", 3)                             # drops S1 (and what r1 held)
        d.alu("shr", "r1", "r1", 3)
        d.li("r7", ERR)
        d.alu("xor", "r1", "r1", "r7")
        d.push("r1")
    with d.only("tx"):
        _delay(d, gap)
    d.br("frame")
    return d


def _delay(d: Description, cycles: int) -> None:
    """Untimed delays of `cycles` cycles (rounded up to even, U = 2), counting the loop's own."""
    cycles += cycles & 1
    if cycles >= 2 + 4098:
        n = (cycles - 2) // 4098                                # li, then n × (DELAY, sub, br)
        cycles -= 2 + 4098 * n
        d.li("r0", n)
        d.label("gap")
        d.raw_delay(4094)
        d.alu("sub", "r0", "r0", 1)
        d.br("gap", cond="nz", reg="r0")
    while cycles > 0:
        step = min(cycles, 4094)
        d.raw_delay(step)
        cycles -= step


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"tx": [rng.randrange(1 << 13) for _ in range(n)], "rx": []}   # ERR (S2 = 0) too


SPEC = ProtocolSpec(
    name="rc5",
    build=build,
    # a short half-bit and period keep model runs short: 35556 (40 MHz) is 4.6M cycles a frame
    defaults=dict(half=200, period=40, tolerance_ppm=20000),
    space=dict(half=[200, 1000, 9000, NOM_HALF, BIG], period=[40, 128], tolerance_ppm=[0, 20000]),
    payload=payload,
)
