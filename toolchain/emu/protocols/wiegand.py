"""Wiegand: an access-control card reader sending card numbers to a door panel.

D0 and D1 are open-drain lines with pull-ups, owned by the reader, idle high. Each bit is a low
pulse on one line: on D0 for a 0, on D1 for a 1, MSB first. The pulse is `pulse_cycles` long
(typically 50 µs, 2000 cycles at the 40 MHz sign-off clock; the field allows about 20–100 µs) and
the bits start `interval_cycles` apart (typically 1–2 ms; 200 µs–20 ms in the field). A frame is
`bits` bits. The common format, 26-bit H10301, is an even parity bit over the first 12 data
bits, an 8-bit facility code, a 16-bit card number, and an odd parity bit over the last 12 data
bits. 34-bit (16 + 16) and 37-bit (H10304) frames put their parity the same way: with
`D = bits − 2` data bits, the leading even parity covers data bits `[0, ceil(D/2))` and the
trailing odd parity `[floor(D/2), D)`, which overlap by one bit when D is odd, as H10304's do.

**Waiting for a fall on either of two lines.** Nothing in the ISA waits for an edge on one of
two lines in a timed step: COND FALL/RISE and HOLD watch one line (isa §4.2), an unclocked XFER
samples one data line, and the bus detector (§4.7) sees one line's edges (SELECT) or one line's
edges while the other is high (I2C: a D0 pulse with D1 high would set START, then STOP, but a
D1 pulse sets nothing). The instruction that would do it, `WAIT_ANY` (code 18), is reserved
with no v1 hardware (isa §3). So the panel and a monitor poll, in their own role block, with
`RAW JPIN` (legal only in role blocks, isa §5 R2-branch): `JPIN D0 low → got 0; JPIN D1 low →
got 1`, around a loop of untimed instructions, `U` (2) cycles each. Each line is sampled every
8 cycles, or more where 65535 turns of the poll's 16-bit counter must cover a long timeout (16
at the default 25 ms), far inside the shortest pulse (800 cycles at 20 µs). After a pulse the
receiver waits for both lines to be high again before it looks for the next. No timed step is
followed: the receivers don't anchor on the reader, and its timing is checked only by `build`
(below), not by the compiler's timing rules (isa §6), which have nothing to check here. The
cost in the model: a polling engine is never idle, so a run never goes quiescent and runs to
its tick limit (`SPEC.run_ticks` and `SPEC.quick` give the shared tests a short run).

The reader sends from its own role block too: RAW SET (an OD line's 0 pulls it low, its 1 lets
go) between exact waits, RAW DELAY in chunks of up to 4094 cycles, or a counted loop of them for
waits longer than 16376 cycles. Its waits are counted with each instruction's `U`, so a pulse
is exactly `pulse_cycles` and the bits exactly `interval_cycles` apart on its clock (both
rounded up to an even count).

Word formats (all 16-bit, most significant word first). A frame of `bits` bits takes
`words(bits) = bits // 16 + 1` words: word 0 holds the frame's first `bits % 16` bits
(right-aligned; none when `bits` is a multiple of 16), and each later word 16 bits.
- The reader's host pushes the raw frame, its parity bits included (`frame_words()` builds
  one), so a test can send bad parity on purpose. The reader ignores word 0's bits above the
  frame.
- The panel and a monitor push the frame they read in the same words, with `ERR` (0x8000, above
  word 0's bits) in word 0 when a parity check fails (`parity=True`), or when the frame stops
  short: no pulse for `timeout_cycles` after one inside a frame (a lost pulse, a reader reset).
  A short frame is pushed with the bits it got, right-aligned, and the receiver waits for the
  next frame. Formats with other parity layouts (Corporate 1000's three bits, say) build with
  `parity=False` and check on the host.

The frame ends on its `bits`-th bit, not on a gap: the panel and a monitor count bits. A receiver
that loses a pulse, or starts mid-frame, finishes that frame short on its timeout, so the reader
keeps the lines idle for a bit interval plus `gap_cycles` between frames: by default
`resync_gap()`, past the timeout at either end of the tolerance, so the next frame arrives
clean. `gap_cycles=0` sends frames a bit interval apart, where a receiver out of step stays so.
`build` rejects a gap longer than 0 but shorter than `resync_gap()`. The timeout must outlast a
bit interval at the tolerance, and the poll must sample each pulse.

Limits:
- A receiver takes any low it samples as a bit: there's no glitch filter (a real panel ignores
  lows shorter than a few µs), and the pulse width isn't checked. Both lines low at once read as
  one 0 bit, and a line held low stalls the receiver (with no timeout) until it is released.
- Frames have a fixed length: one image reads one format. A panel that tells 26- from 34-bit
  frames by the gap after them would count bits until a timeout instead.
- The receivers log no events (TIMEOUT and the like are a timed step's, isa §4.1): a short frame
  shows only as `ERR`, and a monitor can't see the reader's timing.
- At most 63 bits (4 words held in r0–r3).
"""
from __future__ import annotations

import itertools
import math

from ..desc import Description
from ..isa import U
from . import ProtocolSpec

ERR = 0x8000
CHUNK = 4094            # the longest RAW DELAY that is a multiple of U (4095 rounds up to 4096)
SPIN = 4092             # the RAW DELAY in a counted wait's loop: with its ALU and BR, 4096 a turn
WORDS = ("r0", "r1", "r2", "r3")
POLL = 4 * U            # the timed-out poll's turn: JPIN, JPIN, ALU, BR
GUARD = 400             # cycles a receiver may take between a pulse's end, or a frame's, and
                        # polling again: the bit shift, or the parity check and the pushes


def words(bits: int) -> int:
    return bits // 16 + 1


def even_up(n: int) -> int:
    return n + (n & 1)


def parity_ranges(bits: int) -> tuple[range, range]:
    """Frame bit indices (0 = first on the wire) covered by the even and the odd parity bit."""
    d = bits - 2
    return range(0, 1 + -(-d // 2)), range(1 + d // 2, bits)


def frame_bits(data: int, bits: int = 26) -> int:
    """The frame for `bits - 2` data bits: even parity, the data, odd parity (first bit highest)."""
    d = bits - 2
    assert 0 <= data < 1 << d
    raw = data << 1
    ev, od = parity_ranges(bits)
    sel = lambda r, v: sum(v >> (bits - 1 - i) & 1 for i in r)   # noqa: E731
    raw |= (sel(od, raw) & 1) ^ 1                       # odd: the parity bit makes the count odd
    raw |= (sel(ev, raw) & 1) << (bits - 1)             # even
    return raw


def to_words(frame: int, bits: int) -> list[int]:
    k = words(bits)
    return [frame >> (16 * (k - 1 - j)) & 0xFFFF for j in range(k)]


def frame_words(data: int, bits: int = 26) -> list[int]:
    """The reader's host words for `data` (facility and card: `facility << 16 | card` at 26 bits)."""
    return to_words(frame_bits(data, bits), bits)


def frame_ok(frame: int, bits: int) -> bool:
    ev, od = parity_ranges(bits)
    sel = lambda r: sum(frame >> (bits - 1 - i) & 1 for i in r)   # noqa: E731
    return sel(ev) % 2 == 0 and sel(od) % 2 == 1


def poll_delay(timeout_cycles: int) -> int:
    """The RAW DELAY in the timed-out poll's turn, so that 65535 turns cover the timeout."""
    return 0 if timeout_cycles <= 0xFFFF * POLL else even_up(-(-timeout_cycles // 0xFFFF) - POLL)


def resync_gap(timeout_cycles: int, interval_cycles: int, pulse_cycles: int, tolerance_ppm: int = 20000) -> int:
    """The shortest `gap_cycles` after which a receiver one bit short times out before the next
    frame: the lines, idle for a bit interval less a pulse plus the gap after a frame's last
    pulse, stay idle past the receiver's timeout (counted from its seeing that pulse end, on a
    clock up to the tolerance slower than the reader's), its last poll turn, and its push."""
    period = POLL + poll_delay(timeout_cycles)
    turns = -(-timeout_cycles // period)
    t = turns * period + period + GUARD
    drift = -(-2 * tolerance_ppm * t // 1_000_000)   # twice isa §6's d·A: on the safe side, ~2 % of t long
    return max(GUARD, even_up(t + drift - (interval_cycles - pulse_cycles)))


def build(bits: int = 26, pulse_cycles: int = 2000, interval_cycles: int = 40000,
          timeout_cycles: int = 1_000_000, gap_cycles: int | None = None, parity: bool = True,
          tolerance_ppm: int = 20000) -> Description:
    """`bits`: the frame length (4–63). `pulse_cycles`, `interval_cycles`: the reader's pulse
    and bit interval. `timeout_cycles`: a receiver that sees no pulse for that long inside a
    frame pushes it short, with ERR (25 ms by default). `gap_cycles`: the reader keeps the lines
    idle that much longer than a bit interval between frames: 0, or at least `resync_gap()`,
    the default. `parity`: the receivers check H10301's parity layout (above)."""
    if not 4 <= bits <= 63:
        raise ValueError(f"bits {bits}: 4..63 (a parity bit at each end, 4 words at most)")
    W, I = even_up(pulse_cycles), even_up(interval_cycles)
    k = words(bits)
    period = POLL + poll_delay(timeout_cycles)
    turns = -(-timeout_cycles // period)
    d = tolerance_ppm / 1e6
    slow = lambda n: math.floor(n * (1 - 2 * d))         # noqa: E731  n reader cycles, on the slowest receiver
    shift = U * (3 * (k - 1) + 1)                        # the reader's chain shift (below)
    rest = I - W - U * 6 - shift
    if slow(W) < period + 1:
        raise ValueError(f"pulse_cycles {pulse_cycles}: the receivers poll each line every {period} cycles, "
                         f"so a pulse must last at least {period + 1} at the tolerance")
    if rest < 0 or slow(I - W) < GUARD:
        raise ValueError(f"interval_cycles {interval_cycles}: the lines must stay high at least {GUARD} cycles "
                         f"between pulses, at the tolerance, for the receivers to take each bit")
    if turns > 0xFFFF or slow(turns * period) < I - W + 2 * period + GUARD:
        raise ValueError(f"timeout_cycles {timeout_cycles}: a receiver would time out between two bits; "
                         f"it must outlast the {I - W} cycles between pulses at the tolerance")
    least = resync_gap(timeout_cycles, I, W, tolerance_ppm)
    if gap_cycles is None:
        gap_cycles = least
    if gap_cycles < 0:
        raise ValueError(f"gap_cycles {gap_cycles}: 0 or more")
    if 0 < gap_cycles < least:
        raise ValueError(f"gap_cycles {gap_cycles}: a receiver out of step would not time out before the next frame; "
                         f"use 0 or at least {least}")
    gap = even_up(gap_cycles)

    desc = Description("wiegand", parties=("reader", "panel"), tolerance_ppm=tolerance_ppm)
    d0 = desc.line("d0", "od", owner="reader", idle=1)
    d1 = desc.line("d1", "od", owner="reader", idle=1)
    c = WORDS[:k]
    names = itertools.count()

    def wait(n: int, reg: str) -> None:
        """Exactly n cycles (n even): RAW DELAYs, or a counted loop of them on `reg`."""
        if n > 4 * CHUNK:
            turns_ = (n - U) // (SPIN + 2 * U)
            desc.li(reg, turns_)
            lbl = f"wait{next(names)}"
            desc.label(lbl)
            desc.raw_delay(SPIN)
            desc.alu("sub", reg, reg, 1)
            desc.br(lbl, "nz", reg)
            n -= U + turns_ * (SPIN + 2 * U)
        while n > 0:
            desc.raw_delay(min(CHUNK, n))
            n -= min(CHUNK, n)

    desc.label("frame")
    # ---- the reader: r0..r3 the frame, r4 the bits left, r5 the wait loop, r6 scratch
    with desc.only("reader"):
        for r in c:
            desc.pop(r)
        s = 16 * k - bits                                # 1..16: move the first bit to r0's bit 15
        for j in range(k - 1):
            if s == 16:
                desc.alu("or", c[j], c[j + 1], 0)
            else:
                desc.alu("shl", c[j], c[j], s)
                desc.alu("shr", "r6", c[j + 1], 16 - s)
                desc.alu("or", c[j], c[j], "r6")
        if s == 16:
            desc.li(c[-1], 0)
        else:
            desc.alu("shl", c[-1], c[-1], s)
        wait(gap, "r5")
        desc.li("r4", bits)
        desc.label("bit")
        desc.alu("shr", "r6", "r0", 15)
        desc.br("one", "nz", "r6")
        for line, nxt in ((d0, "join"), (d1, None)):
            if nxt is None:
                desc.label("one")
            desc.raw_set(line, 0)                        # the pulse: W from this SET to the next
            wait(W - U, "r5")
            desc.raw_set(line, 1)
            if nxt is None:
                desc.nop()                               # both paths the same length
            else:
                desc.br(nxt)
        desc.label("join")
        for j in range(k - 1):                           # the chain left by one: `shift` cycles
            desc.alu("shl", c[j], c[j], 1)
            desc.alu("shr", "r6", c[j + 1], 15)
            desc.alu("or", c[j], c[j], "r6")
        desc.alu("shl", c[-1], c[-1], 1)
        desc.alu("sub", "r4", "r4", 1)
        # fall to fall: W, the rise's SET, BR/NOP, the shift, SUB, the wait, BR, SHR, BR
        wait(rest, "r5")
        desc.br("bit", "nz", "r4")
    # ---- the panel and a monitor: r0..r3 the frame, r4 the bits left, r5 the poll's turns,
    # r6 scratch, r7 the bit
    with desc.only("panel", "mon"):
        for r in c:
            desc.li(r, 0)
        desc.li("r4", bits)
        desc.label("first")                              # the first bit: no timeout
        desc.raw_jpin(d0, 0, "got0")
        desc.raw_jpin(d1, 0, "got1")
        desc.br("first")
        desc.label("next")
        desc.li("r5", turns)
        desc.label("poll")
        desc.raw_jpin(d0, 0, "got0")
        desc.raw_jpin(d1, 0, "got1")
        wait(period - POLL, "r6")
        desc.alu("sub", "r5", "r5", 1)
        desc.br("poll", "nz", "r5")
        desc.li("r6", 1)                                 # timed out: the frame stops short
        desc.br("done")
        desc.label("got0")
        desc.li("r7", 0)
        desc.br("high")
        desc.label("got1")
        desc.li("r7", 1)
        desc.label("high")                               # both lines back high
        desc.raw_jpin(d0, 0, "high")
        desc.raw_jpin(d1, 0, "high")
        for j in range(k - 1):
            desc.alu("shl", c[j], c[j], 1)
            desc.alu("shr", "r6", c[j + 1], 15)
            desc.alu("or", c[j], c[j], "r6")
        desc.alu("shl", c[-1], c[-1], 1)
        desc.alu("or", c[-1], c[-1], "r7")
        desc.alu("sub", "r4", "r4", 1)
        desc.br("next", "nz", "r4")
        if parity:
            # r6 := 1 unless the even bits' count is even and the odd bits' odd. Frame bit i is
            # chain bit bits-1-i: word k-1-p//16, bit p%16
            ev, od = parity_ranges(bits)
            for rng, acc in ((ev, "r4"), (od, "r5")):
                desc.li(acc, 0)
                for j in range(k):
                    mask = sum(1 << (p % 16) for p in (bits - 1 - i for i in rng) if k - 1 - p // 16 == j)
                    if mask:
                        desc.li("r6", mask)
                        desc.alu("and", "r6", "r6", c[j])
                        desc.alu("xor", acc, acc, "r6")
                for sh in (8, 4, 2, 1):
                    desc.alu("shr", "r6", acc, sh)
                    desc.alu("xor", acc, acc, "r6")
            desc.alu("xor", "r6", "r4", 1)               # bit 0: even bits' parity and odd bits' NOT
            desc.alu("and", "r6", "r6", "r5")
            desc.alu("xor", "r6", "r6", 1)
            desc.alu("and", "r6", "r6", 1)
        else:
            desc.li("r6", 0)
        desc.label("done")
        desc.alu("shl", "r6", "r6", 15)
        desc.alu("or", "r0", "r0", "r6")
        for r in c:
            desc.push(r)
    desc.br("frame")
    return desc


def payload(rng, n: int, bits: int = 26, **_) -> dict[str, list[int]]:
    out: list[int] = []
    for _ in range(n):
        out += frame_words(rng.randrange(1 << (bits - 2)), bits)
    return {"reader": out, "panel": []}


SPEC = ProtocolSpec(
    name="wiegand",
    build=build,
    # 2000 and 40000 are a 50 µs pulse 1 ms apart at 40 MHz; 800 and 4000 the field's 20 and
    # 100 µs pulses; 8000 and 800000 its 200 µs and 20 ms intervals
    defaults=dict(bits=26, pulse_cycles=2000, interval_cycles=40000, timeout_cycles=1_000_000, gap_cycles=None,
                  parity=True, tolerance_ppm=20000),
    space=dict(bits=[4, 26, 34, 37, 48, 63], pulse_cycles=[800, 2000, 4000], interval_cycles=[8000, 40000, 800000],
               timeout_cycles=[1_000_000, 4_000_000], gap_cycles=[0, None], parity=[True, False],
               tolerance_ppm=[0, 20000]),
    payload=payload,
    # the receivers poll, so a run never goes quiescent: two frames at a short pulse and interval
    quick=dict(pulse_cycles=40, interval_cycles=600, timeout_cycles=2000),
    run_ticks=40_000,
)
