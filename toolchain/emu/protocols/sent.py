"""SAE J2716 SENT (Single Edge Nibble Transmission): a sensor's fast-channel messages to an ECU.

`sent` is one push-pull line the sensor drives, idle high. Time is counted in the sensor's clock
ticks, `tick` cycles each (120 = 3 µs at the 40 MHz sign-off clock, the default and J2716's
shortest; J2716 allows 3-90 µs). Every pulse starts with a falling edge, stays low `low` ticks (5,
J2716's typical; 4 or more), then high for the rest; what it carries is the time from its falling
edge to the next one:

| Pulse | Ticks, fall to fall |
|---|---|
| sync (calibration) | 56 |
| status and communication nibble | 12 + its value (0-15) |
| 6 data nibbles | 12 + value: d1-d3 signal 1, d4-d6 signal 2, each 12 bits MSN first |
| CRC nibble | 12 + value: CRC-4 of d1-d6 |
| pause (with `frame`) | 12-768: pads the message to `frame` ticks (284-920) |

The CRC is J2716's recommended one: polynomial x^4 + x^3 + x^2 + 1, seed 0101, over the data
nibbles (not the status), then one more 0 nibble (`crc4`; the legacy form without that nibble
isn't supported). Sources (J2716 itself is paywalled): Renesas R01AN5553 (RL78/F1x SENT: the
frame, a 5-tick low, sync 56, nibbles 12-27, frames of 284-920 ticks with a 12-768 pause, the
CRC table, seed and the post-process 0 nibble), Microchip's SENT module "Recommended J2716 CRC
Implementation" (the same), TI SPRAB22 (the polynomial, the transmitter's clock within ±25%,
the 1/64 rule) and TI's AM263Px SDK SENT decoder example (data 7 4 8 7 4 8, CRC 3:
tests/test_sent.py checks it). Two 12-bit signals, MSN first, is the layout chosen here; a sensor
format that sends signal 2 LSN first needs its host to reorder the nibbles.

Host words, three a message:
- The sensor's host pushes the status (bits 3-0), signal 1, signal 2 (bits 11-0 each). The
  sensor computes the CRC with ALU steps (the RTL has no CRC unit) and, with `frame`, the pause.
  It takes a message's three words right after the sync's falling edge (POPs that wait, with
  the line low: the receivers wait for the sync's rise with no limit, isa §6 T5-stall); so the
  message before is complete, as its CRC nibble ends at that edge, and a host that runs dry only
  stretches the sync's low, which these receivers don't use (below). A real J2716 ECU measures
  the sync fall to fall, so it would reject or misread the message after such a stall, and after
  a host that keeps up but late, by even a little: feed the sensor ahead when a real ECU listens.
- The ECU (party 1) and a monitor push each message as three words, the same: the status,
  signal 1 and signal 2, each with `ERR` (0x1000) when one of its pulses (the status's; d1-d3;
  d4-d6 or the CRC's) was outside 11.5-27.5 ticks (such a nibble reads 15), and `CRC` (0x2000)
  on the third when the CRC nibble isn't the CRC of the data nibbles as read. The sensor pushes
  nothing.

How the receivers decode. Every edge is a COND (no limit but the sync's end), with MEAS, so each
pulse's low and high are measured to the cycle, on the receiver's clock:
- **The sync**: its rise, then 13 HOLDs with ABORT sample the line 1.25 to 31.25 ticks after it,
  2.5 ticks apart: a nibble's next low, 3 ticks or more with the sensor 25% fast, starts by 28.75
  ticks with it 25% slow, so every pulse but a sync (or a long pause) aborts here. Then the
  sync's end by 66 ticks from its rise ((56 - 4) x 1.25 + 1: a 4-tick low, 25% slow; TIMEOUT
  and ABORT). After an abort a receiver waits for the next rise and tries the high after it, so it
  finds the next sync whatever pulse it was in.
- **Calibration**: real SENT receivers scale every nibble by the sync, as a sensor's tick may be
  off by up to ±25% (TI SPRAB22). S is the sync's high plus, for its low, the status nibble's
  low (J2716 sensors keep one low time; a receiver that just resynced, and a sync whose low the
  dry host stretched, give no low of their own), scaled down by 2^k so that 55 S fits in 16 bits.
  Each floor loses up to a unit, so S and L take one unit more: centred.
- **A nibble**: L, its low plus its high (scaled alike), and the value round(56 L / S) - 12 by
  successive approximation (the chip has no divider or multiplier): 4 steps of shifts, a
  compare and a mask, on 112 L against (23 + 2v) S. ERR when 112 L isn't in 23-55 S (11.5-27.5
  ticks). The CRC: Horner's rule mod x^7 + 1 (which the polynomial divides) as nibbles arrive, a
  7-bit rotation by 4 a nibble, then x^4 more and the reduction to 4 bits before the CRC nibble.
- Each nibble's arithmetic runs in the low after its end, and its bookkeeping in the high after
  that, in role blocks the sensor skips. build() counts both, on every path (the data loop's
  way back too), against the shortest low and high of any sensor the receivers take: its tick
  25% short, its low 4 ticks (J2716's least) for the lows and 6 for the highs, whatever `low`
  this sensor sends; it refuses a tick too short for them.

How the sensor times its pulses: each falling edge is a COND it does, 12 - `low` ticks after the
rise before; before it, the sensor waits in its own role block for the nibble's value in ticks,
a RAW DELAY per bit of it (a loop on r7 past 8188 cycles), whose branches cost the same taken or
not, so every pulse is exact to the cycle (`tick` must be even, as RAW DELAY rounds up to even).

Limits:
- **The sensor's tick against the receivers'**: ±25% decodes, for a sensor low of 4-6 ticks
  (tests/test_sent.py). build() sizes the receivers' work for a sensor 25% fast; the sync check
  alone takes a sensor tick from about 0.62 (its high must outlast the last HOLD sample) to 1.29
  (66 ticks, at low 5) of nominal.
- **Jitter**: a nibble's period decodes to its value within ±0.35 tick of nominal, at any pace
  in ±25% (tested at 0.75, 0.9 and 1.1 for all 16 values). The rest of J2716's half tick goes to
  scaling S and L down by 2^k: an arithmetic replica's worst case is 0.38 tick at ticks 28-64,
  0.41 at 120 and over. A status nibble misread so has no CRC to catch it.
- **Tolerance**: `tolerance_ppm`, 20000 by default, is what the compiler checks, up to 35000
  (37500 at tick 1000): T1-sample, on the sync's last HOLD sample, 31.25 ticks from its anchor.
  Those HOLDs check a level that holds the whole sync, so the receivers do better than the rule
  can show: the ±25% above rests on build()'s own count and the tests, not on the compiler.
- `tick` even, 20-1000 cycles (0.5-25 µs): the sensor's pad before each falling edge is two RAW
  DELAYs, at most 8188 cycles, and at low 4 it is about 8 ticks; so J2716's ticks over 25 µs
  aren't supported. The shortest build() takes is 44 cycles without a pause, 36 with one (any
  `low`): with no pause the CRC nibble's arithmetic and the CRC check run in the next sync's
  low, a 4-tick low 25% fast at worst.
- Not checked: the low time (only fall to fall counts), the pause's length, J2716's 1/64 rule
  (successive syncs within 1.5625%), the status nibble's meaning (the slow channel's serial
  messages in its bits 2-3 are the host's to collect). The sync's own low isn't measured: a
  sensor whose sync low differs from its nibbles' gets its tick misjudged.
- A receiver out of step takes any pulse whose high lasts 32-66 of its ticks for a sync: a pause
  of about 37-71 ticks can hold it misframed, a pulse late, flagging every message. One fixed
  shape: a status, 6 data nibbles and the CRC; no short (single-signal) formats, one sensor.
- A lost falling edge merges two pulses: that message comes with ERR, the receiver runs a pulse
  late into the next sync, aborts there and finds the sync after: the message between is lost.
  A receiver started mid-message drops it and takes the next whole (started in a sync's low, it
  takes that message: it uses only the sync's high).
- A message is about 200 ticks (25k cycles at 120): the tests and SPEC's defaults use short ticks.
"""
from __future__ import annotations

import math

from ..desc import MON, Description
from ..isa import INF
from . import ProtocolSpec

ERR = 0x1000            # on a pushed word: a pulse of its nibbles was out of 11.5-27.5 ticks
CRC = 0x2000            # on the third word: the CRC nibble doesn't match the data
BAD = 0x800             # ERR as the receivers keep it, beside the CRC: shifted out by its rotations
NOM_TICK = 120          # 3 µs at 40 MHz, J2716's shortest tick
MIN_TICK, MAX_TICK = 20, 1000   # see Limits; build() checks the work fits
SYNC, NIB0 = 56, 12     # ticks: the sync pulse; a nibble of value v is 12 + v
SEED = 0b0101
TABLE = (0, 13, 7, 10, 14, 3, 9, 4, 1, 12, 6, 11, 15, 2, 8, 5)  # J2716's CRC4 table: x^4 * c mod 0x1D
FRAME_MIN, FRAME_MAX = 284, 920  # a constant-length message, pause included: pause 12-768 ticks
SLOW, FAST = 1.25, 0.75  # the sensor's tick against the receiver's nominal one, at most ±25%
LOW_MIN, LOW_MAX = 4, 6  # the sensor lows the receivers take, whatever `low` the sensor sends
HOLDS = 13              # sync HOLDs, 2.5 ticks each: samples 1.25-31.25 ticks after its rise
# the sensor's CRC: data nibble i (1-6) times x^(4(7 - i)) mod x^7 + 1
CRC_SHIFT = (3, 6, 2, 5, 1, 4)
RX = ("ecu", MON)


def crc4(data) -> int:
    """J2716's recommended CRC4 over the six data nibbles: seed 5, then one 0 nibble more."""
    c = SEED
    for n in data:
        c = n ^ TABLE[c]
    return TABLE[c]


def nibbles(status: int, sig1: int, sig2: int) -> list[int]:
    """A message's 8 nibbles: status, signal 1 and signal 2 MSN first, the CRC."""
    data = [sig1 >> 8 & 15, sig1 >> 4 & 15, sig1 & 15, sig2 >> 8 & 15, sig2 >> 4 & 15, sig2 & 15]
    return [status & 15] + data + [crc4(data)]


def _cycles(d: Description, i0: int, i1: int, who: str, skip=frozenset()) -> int:
    """Cycles `who` spends running steps i0..i1 straight through (as j1850._cycles), leaving out
    the RAW DELAYs at the indices in `skip`."""
    n, prev = 0, None
    for i, s in enumerate(d.steps[i0:i1], i0):
        if s.block is None:
            prev = None
            n += 2
            continue
        if s.block != prev:
            n += 2
        prev = s.block
        if who in s.block and i not in skip:
            n += s.args["n"] + (s.args["n"] & 1) if s.kind == "raw_delay" else 2
    return n


def _chunks(d: Description, n: int) -> list[int]:
    """Untimed waits of `n` cycles (even) in all, in a role block: RAW DELAYs, and for over
    two of them a loop on r7 (as rc5._delay). Returns their step indices."""
    out = []
    if n > 2 * 4094:
        loops = (n - 2) // 4098                     # li, then loops x (DELAY, sub, br)
        n -= 2 + 4098 * loops
        label = f"wait{len(d.steps)}"
        d.li("r7", loops)
        d.label(label)
        d.raw_delay(4094)
        d.alu("sub", "r7", "r7", 1)
        d.br(label, cond="nz", reg="r7")
        out += range(len(d.steps) - 4, len(d.steps))
    while n > 0:
        step = min(n, 4094)
        d.raw_delay(step)
        out.append(len(d.steps) - 1)
        n -= step
    return out


def _reduce(d: Description, r: str, t: str) -> None:
    """r := r mod (x^4 + x^3 + x^2 + 1), r a polynomial of degree 9 or less; `t` scratch."""
    d.alu("shr", t, r, 7)               # x^7 = 1: fold bits 7-9 onto 0-2
    d.alu("and", r, r, 0x7F)
    d.alu("xor", r, r, t)
    for _ in range(3):                  # x^4 = x^3 + x^2 + 1
        d.alu("shr", t, r, 4)
        d.alu("and", r, r, 0xF)
        d.alu("xor", r, r, t)
        d.alu("shl", t, t, 2)
        d.alu("xor", r, r, t)
        d.alu("shl", t, t, 1)
        d.alu("xor", r, r, t)


def build(tick: int = NOM_TICK, low: int = 5, frame: int | None = None,
          tolerance_ppm: int = 20000) -> Description:
    """`tick`: J2716's clock tick in cycles (even). `low`: the ticks each pulse starts low (4-6).
    `frame`: None for no pause pulse, else the message's constant length in ticks (284-920),
    which a pause pulse after the CRC nibble makes up."""
    T = tick
    if T % 2 or not MIN_TICK <= T <= MAX_TICK:
        raise ValueError(f"tick {T}: even, {MIN_TICK}..{MAX_TICK} cycles")
    if not 4 <= low <= 6:
        raise ValueError(f"low {low}: 4..6 ticks (J2716: 4 or more, 5 typical)")
    if frame is not None and not FRAME_MIN <= frame <= FRAME_MAX:
        raise ValueError(f"frame {frame}: {FRAME_MIN}..{FRAME_MAX} ticks (a pause of 12-768)")
    # the receivers' scale: S >> k, the sync at its slowest, times 55, fits in 16 bits
    k = max(1, math.ceil(math.log2(71 * T / 1170)))
    d = Description("sent", parties=("sensor", "ecu"), tolerance_ppm=tolerance_ppm)
    line = d.line("sent", owner="sensor", idle=1)
    lowp = d.profile("LOW", nom=low * T, min=0, max=INF)
    highp = d.profile("HIGH", nom=(NIB0 - low) * T, min=0, max=INF)
    hs = d.profile("SYNCH", nom=5 * T // 2)
    span = HOLDS * 5 * T // 2
    send = d.profile("SYNCEND", nom=(SYNC - low) * T - span, min=0,
                     max=math.ceil((SYNC - LOW_MIN) * SLOW * T) - span + T)

    # Registers. The sensor: r0 the status, then its CRC in r0[7:4] and, with a pause, the pause's
    # variable part in r0[14:8]; r1, r2 the signals, shifted out a nibble at a time; r6, r7 scratch.
    # The receivers: r0 the sync's period S (scaled); r1 the CRC (7 bits) and BAD (bit 11, ERR to
    # come); r2 the word; r4 a pulse's high (MEAS at the FALL), then its nibble; r5 its low (MEAS
    # at the RISE); r6, r7 scratch. Everyone: r3 counts the data nibbles.
    pads: list[tuple[int, int, int]] = []   # (pad RAW DELAY, the timed step before, its FALL): indices
    fixed: set[int] = set()                 # RAW DELAYs the pads don't count: a value's, a pause's
    # the receivers' time between two edges: (step ranges run, ticks at least, the edge's step)
    windows: list[tuple[list[tuple[int, int]], float, int]] = []
    after_fall = LOW_MIN * FAST             # a sensor with the shortest low, 25% fast
    after_rise = (NIB0 - LOW_MAX) * FAST    # a nibble's shortest high, the longest low, 25% fast

    def window(prev: int, nxt: int | None, ticks: float) -> None:
        windows.append(([(prev + 1, len(d.steps) if nxt is None else nxt)], ticks, prev))

    def timed(kind, prof=None, meas=None, abort=False):
        d.cond(kind, line, owner="sensor", prof=prof, meas=meas, abort=abort)
        return len(d.steps) - 1

    def pops():
        with d.only("sensor"):
            d.pop("r0")                     # status
            d.pop("r1")                     # signal 1
            d.pop("r2")                     # signal 2

    def delay(bits: int, extra: int, prev: int) -> int:
        """The sensor's wait before a FALL (r6's low `bits` bits, each 2^b ticks, after a pad set
        below and `extra` cycles), then the FALL. Returns the FALL's index."""
        with d.only("sensor"):
            d.raw_delay(2)                  # the pad, in two (set below)
            d.raw_delay(2)
            pad = len(d.steps) - 2
            fixed.update(_chunks(d, extra))
            for b in reversed(range(bits)):
                skip = f"skip{len(d.steps)}"
                d.alu("and", "r7", "r6", 1 << b)
                d.br(skip, cond="z", reg="r7")
                fixed.update(_chunks(d, (1 << b) * T))
                d.label(skip)
        fall = timed("fall", highp, meas="r4")
        pads.append((pad, prev, fall))
        window(prev, fall, after_rise)
        return fall

    def decode():
        """After the FALL that ends a pulse: r4 := its nibble, round(56 L / S) - 12 with L = r5 +
        r4 (scaled), by successive approximation on 112 L against (23 + 2v) S; BAD into r1 unless
        23 S <= 112 L < 55 S. 112 L would wrap for L >= S / 2: it reads 0xFFFF instead. A nibble
        out of window reads 15 (every step of the search takes the big or wrapped remainder)."""
        with d.only(*RX):
            d.alu("shr", "r4", "r4", k)
            d.alu("shr", "r5", "r5", k)
            d.alu("add", "r6", "r4", "r5")
            d.alu("add", "r6", "r6", 1)             # L: the two floors lose 0-2 units, so centred
            d.alu("shr", "r7", "r0", 1)
            d.alu("lt", "r7", "r6", "r7")
            d.alu("sub", "r7", "r7", 1)             # 0xFFFF: L >= S / 2
            d.alu("shl", "r4", "r6", 7)
            d.alu("shl", "r6", "r6", 4)
            d.alu("sub", "r6", "r4", "r6")          # 112 L
            d.alu("or", "r6", "r6", "r7")
            d.alu("shl", "r5", "r0", 4)
            d.alu("shl", "r7", "r0", 3)
            d.alu("add", "r5", "r5", "r7")
            d.alu("sub", "r5", "r5", "r0")          # 23 S
            d.alu("sub", "r6", "r6", "r5")          # Y = 112 L - 23 S (wraps, so reads long, when short)
            d.li("r4", 0)
            for b in (8, 4, 2, 1):
                d.alu("shl", "r7", "r0", b.bit_length())     # 2b S
                d.alu("lt", "r5", "r6", "r7")
                d.alu("sub", "r5", "r5", 1)                  # 0xFFFF: Y >= 2b S
                d.alu("and", "r7", "r7", "r5")
                d.alu("sub", "r6", "r6", "r7")
                d.alu("and", "r5", "r5", b)
                d.alu("or", "r4", "r4", "r5")
            d.alu("shl", "r7", "r0", 1)
            d.alu("lt", "r7", "r6", "r7")           # in range: what's left is under 2 S
            d.alu("xor", "r7", "r7", 1)
            d.alu("shl", "r7", "r7", 11)
            d.alu("or", "r1", "r1", "r7")

    def push():
        """The word, with ERR from r1; then clear both."""
        d.alu("and", "r7", "r1", BAD)
        d.alu("shl", "r7", "r7", 1)                 # ERR
        d.alu("or", "r2", "r2", "r7")
        d.push("r2")
        d.li("r2", 0)
        d.alu("and", "r1", "r1", 0x7F)

    def times_x4():
        """r1's CRC times x^4, mod x^7 + 1: a 7-bit rotation (BAD kept; bit 11 shifts out of both
        halves of the rotation)."""
        d.alu("shl", "r6", "r1", 4)
        d.alu("shr", "r7", "r1", 3)
        d.alu("or", "r6", "r6", "r7")
        d.alu("and", "r6", "r6", 0x7F)
        d.alu("and", "r1", "r1", BAD)
        d.alu("or", "r1", "r1", "r6")

    d.abort_to("hunt")
    # the first message's sync starts at once
    timed("fall")
    pops()
    # the sync: its rise, then high at every HOLD sample, then its end by 66 ticks (sensor 25%
    # slow, a 4-tick low) from the rise. A receiver out of step aborts here on any shorter pulse.
    d.label("hunt")
    rise = timed("rise", lowp)
    for _ in range(HOLDS):
        d.hold(line, 1, owner="sensor", prof=hs, abort=True)
    last_hold = len(d.steps) - 1
    with d.only("sensor"):
        # the CRC (J2716's recommended: x^28 seed + the data nibbles times x^(4(7 - i)), mod the
        # polynomial, which divides x^7 + 1) into r0[7:4]; with a pause, 120 less the sum of the
        # nibbles into r0[14:8]
        d.li("r3", SEED)
        for j in range(6):
            reg, sh = ("r1", "r2")[j // 3], (8, 4, 0)[j % 3]
            d.alu("shr", "r6", reg, sh)
            d.alu("and", "r6", "r6", 0xF)
            d.alu("shl", "r6", "r6", CRC_SHIFT[j])
            d.alu("xor", "r3", "r3", "r6")
        _reduce(d, "r3", "r6")
        d.alu("and", "r0", "r0", 0xF)
        if frame is not None:
            d.alu("add", "r7", "r0", "r3")
            for j in range(6):
                reg, sh = ("r1", "r2")[j // 3], (8, 4, 0)[j % 3]
                d.alu("shr", "r6", reg, sh)
                d.alu("and", "r6", "r6", 0xF)
                d.alu("add", "r7", "r7", "r6")
            d.li("r6", 120)
            d.alu("sub", "r6", "r6", "r7")
            d.alu("shl", "r6", "r6", 8)
            d.alu("or", "r0", "r0", "r6")
        d.alu("shl", "r3", "r3", 4)
        d.alu("or", "r0", "r0", "r3")
    end = timed("fall", send, meas="r4", abort=True)
    window(last_hold, end, (SYNC - LOW_MAX) * FAST - HOLDS * 2.5)
    with d.only(*RX):
        d.li("r7", span)                            # MEAS counts from the HOLDs' end
        d.alu("add", "r4", "r4", "r7")
        d.alu("shr", "r0", "r4", k)                 # the sync's high
    prev = timed("rise", lowp, meas="r5")           # the status nibble's low
    window(end, prev, after_fall)
    with d.only(*RX):
        # the sync's period: its high and, for its low, the status nibble's (J2716 sensors keep
        # one low time; a receiver that resynced, or a sensor whose host ran dry, can't measure it)
        d.alu("shr", "r7", "r5", k)
        d.alu("add", "r0", "r0", "r7")
        d.alu("add", "r0", "r0", 1)                 # centred, as L
        d.li("r1", SEED)
        d.li("r2", 0)
    # the status nibble
    with d.only("sensor"):
        d.alu("and", "r6", "r0", 0xF)
    fall = delay(4, 0, prev)
    decode()
    prev = timed("rise", lowp, meas="r5")
    window(fall, prev, after_fall)
    status_rise = prev
    with d.only(*RX):
        d.alu("or", "r2", "r2", "r4")
        push()
    # the data nibbles, d1-d6: signal 1, then signal 2, MSN first
    d.li("r3", 6)
    d.nop()                                         # the loop's path from its RISE is as long
    entry = len(d.steps)
    d.label("data")
    with d.only("sensor"):
        d.alu("shr", "r6", "r1", 8)
        d.alu("and", "r6", "r6", 0xF)
        d.alu("shl", "r1", "r1", 4)
        d.alu("shr", "r7", "r2", 8)
        d.alu("and", "r7", "r7", 0xF)
        d.alu("or", "r1", "r1", "r7")
        d.alu("shl", "r2", "r2", 4)
    fall = delay(4, 0, prev)
    loop_fall = fall
    decode()
    prev = timed("rise", lowp, meas="r5")
    window(fall, prev, after_fall)
    with d.only(*RX):
        times_x4()
        d.alu("xor", "r1", "r1", "r4")
        d.alu("shl", "r2", "r2", 4)
        d.alu("or", "r2", "r2", "r4")
        d.alu("eq", "r7", "r3", 4)                  # after d3: signal 1
        d.br("sig1", cond="z", reg="r7")
        push()
    d.label("sig1")
    d.alu("sub", "r3", "r3", 1)
    d.br("data", cond="nz", reg="r3")
    if _cycles(d, prev + 1, len(d.steps), "sensor") != _cycles(d, status_rise + 1, entry, "sensor"):
        raise AssertionError("the data loop's two ways in differ in length")
    # the loop's way back to its FALL, from its own RISE
    windows.append(([(prev + 1, len(d.steps)), (entry, loop_fall)], after_rise, prev))
    # the CRC nibble: the expected one, x^4 more (the zero nibble J2716 recommends), mod the polynomial
    with d.only(*RX):
        times_x4()
        d.alu("and", "r6", "r1", BAD)
        d.alu("and", "r1", "r1", 0x7F)
        _reduce(d, "r1", "r7")
        d.alu("or", "r1", "r1", "r6")
    with d.only("sensor"):
        d.alu("shr", "r6", "r0", 4)
        d.alu("and", "r6", "r6", 0xF)
    fall = delay(4, 0, prev)
    decode()

    def check():
        with d.only(*RX):
            d.alu("and", "r6", "r1", 0xF)
            d.alu("ne", "r6", "r4", "r6")
            d.alu("shl", "r6", "r6", 13)
            d.alu("or", "r2", "r2", "r6")
            push()

    if frame is None:
        check()
        pops()
        d.br("hunt")
        window(fall, None, after_fall)
    else:
        # the pause: its high is (frame - 284) ticks, plus 120 less the nibbles' sum, plus 7
        prev = timed("rise", lowp)
        window(fall, prev, after_fall)
        check()
        with d.only("sensor"):
            d.alu("shr", "r6", "r0", 8)
        fall = delay(7, (frame - FRAME_MIN) * T, prev)
        pops()
        d.br("hunt")
        window(fall, None, after_fall)

    # The sensor's pads: each FALL comes (12 - low) ticks after the rise before, plus the fixed
    # waits. Its path from the RISE before (whose action is the anchor) is counted from the RISE's
    # start: the action comes U (2) into it, and its successor starts at once after (isa §4.0).
    for pad, prev, fall in pads:
        n = (NIB0 - low) * T + 2 - _cycles(d, prev + 1, fall, "sensor", fixed)
        if n < 4:
            raise ValueError(f"tick {T}: the sensor's work before a falling edge doesn't fit in "
                             f"{NIB0 - low} ticks")
        d.steps[pad].args["n"] = n // 4 * 2         # each even and at most 4094
        d.steps[pad + 1].args["n"] = n - n // 4 * 2
    # The sensor's work after a falling edge must fit in its low; the receivers' between two edges
    # in the shortest time between them from any sensor they take: its tick 25% short (FAST), its
    # low 4 to 6 ticks
    for spans, ticks, prev in windows:
        if d.steps[prev].args.get("kind") == "fall" and \
                sum(_cycles(d, a, b, "sensor") for a, b in spans) + 2 > low * T:
            raise ValueError(f"tick {T}: the sensor's work after a falling edge doesn't fit in the low")
        if sum(_cycles(d, a, b, "ecu") for a, b in spans) + 4 > ticks * T:
            raise ValueError(f"tick {T}: the receivers' work between two edges doesn't fit in "
                             f"{ticks:g} ticks (a sensor 25% fast, lows of {LOW_MIN}-{LOW_MAX} ticks)")
    return d

def payload(rng, n: int, **_) -> dict[str, list[int]]:
    """n messages: the status nibble and two 12-bit signals."""
    words = []
    for _ in range(n):
        words += [rng.randrange(16), rng.randrange(4096), rng.randrange(4096)]
    return {"sensor": words, "ecu": []}


SPEC = ProtocolSpec(
    name="sent",
    build=build,
    # a short tick keeps model runs short: 120 (3 µs) is about 25k cycles a message
    defaults=dict(tick=44, low=5, frame=None, tolerance_ppm=20000),
    space=dict(tick=[44, 120, 1000], low=[4, 5, 6], frame=[None, 284, 920], tolerance_ppm=[0, 20000]),
    payload=payload,
)
