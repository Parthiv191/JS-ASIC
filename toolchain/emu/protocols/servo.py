"""RC servo PWM: the control signal of a hobby servo or an ESC (electronic speed controller).

One push-pull line `pwm`, idle low, driven by the controller (ctl). Every frame is one high pulse
whose width sets the position, then the line low until the next pulse (Wikipedia's "Servo
control"; servo makers' manuals, e.g. Hitec's: 1500 µs centre, about ±500 µs of travel, a pulse
every 20 ms; the Arduino Servo library: a 20 ms refresh, widths clamped to its range):

| Part | Wire |
|---|---|
| pulse | high, 1000-2000 µs nominal (1500 µs centre); many servos take about 500-2500 µs |
| gap | low, `gap` µs (default 18500), from the pulse's fall to the next pulse's rise |
| frame | pulse plus gap: 19.5-20.5 ms at the defaults, about 50 Hz (analog servos: 40-200 Hz; digital: to 333 Hz) |

Times are in µs, `unit` cycles each (40 at the 40 MHz sign-off clock). Widths are to the µs.

Host words:
- The controller's host pushes one word per position: the width in µs (bits 11-0) and a repeat
  count `n` (bits 15-12; `word()` builds one): the controller sends that width in `n + 1`
  frames in a row, then takes the next word. A width outside [`lo`, `hi`] is clamped to it (a
  servo driven past its stops strains its gears; the Arduino library clamps the same way).
  A real controller repeats the last width for as long as it has no new one; this one can't,
  as a POP waits for a word and the ISA has no way to see an empty TX FIFO without waiting
  (isa §4.9). So when its host runs dry the line stays low, as a controller that stopped leaves
  it, and the receivers flag the gap when pulses come back (below). The repeat count lets one
  word hold a position for 16 frames (320 ms at 50 Hz), 64 with the TX FIFO full.
- The servo (rx) and a monitor push the width they measured, rounded to the µs (half up), with
  flags: `RANGE` (0x1000) when it is outside [`lo`, `hi`] widened by `slack` (`window()`: two
  clocks each off by the tolerance, 959-2081 µs at the defaults), and `GAP` (0x2000) when the
  pulse's rise didn't come `gap` after the last pulse's fall, to `gap_slack()` (a frame or more
  missing, or the controller paused; not timed for the first pulse, nor the one after an abort),
  or the line was high at a gap sample after the pulse (any pulse, the first too). A
  width the receivers can't measure is 0 with `RANGE` (`fixed()` or shorter) or 4095 with
  `RANGE` (longer than `fixed()` plus 65534 cycles, or than 4094 µs). They push a word only when
  its flags differ from the last one pushed, or its width is more than `deadband` µs from it
  (default 0: any change), so a steady position isn't 50 words a second; the first pulse always
  pushes. So for a run of words each a new width, the receivers push the widths sent.

How the controller times a pulse: a COND RISE, a HOLD 1 of `fixed()` µs (for the receivers,
below), then in its own role block a pad and a loop of `unit` cycles a turn, counted from the
width, then a COND FALL with nominal 0, which it reaches the width after the rise to the cycle
(the instructions on the path are counted in `build`). Then an unclocked XFER of up to 16 zero
bits covers most of the gap (`gap_slots()`) and the next COND RISE comes `rnom` cycles after it,
at the gap's end to the cycle; the POP, the clamp and the loop's count fit before it. Both CONDs
have no maximum: a POP that may wait comes before the rise (isa §6 T5-stall), and the fall after
a loop whose length the timing rules can't bound (the compiler checks T5-overrun only for a
bounded COND, so a late fall would be silent: the wire tests pin every width to the cycle).

How the receivers measure: the rise (any time), the HOLD checks the pulse is still high halfway
through `fixed()` (low there: LEVEL, an abort, and they push 0 with `RANGE`), then the fall's
COND measures it with `meas` from the HOLD's end: the width is `fixed()` plus that, and `meas`
holds up to 65534 cycles (isa §4.2), 1638 µs at `unit` 40. `fixed()` centres that span on the
window, so pulses outside it are measured too: 701-2339 µs at the defaults. The cycles are
divided by `unit` in the receivers' role block (subtracting `unit` << k, unrolled: the timing
rules can't bound a loop, isa §6), then rounded. The gap XFER samples the line once a slot (a 1:
`GAP`), and the next rise's COND measures the rest of the gap (`gap_window()`).

Limits:
- The width window: the widened [`lo`, `hi`] must fit in `meas`'s 65534 cycles, so at `unit` 40
  [`lo`, `hi`] spans at most about 1.55 ms (1000-2000 µs, or 700-2200), not 500-2500 in one
  build. At a smaller `unit` (a slower clock) it grows. `lo` and `hi` are 12-bit µs.
- No timeout on a dead line: both CONDs wait with no limit (above), so a receiver reports a
  missing frame only when the next pulse comes, as `GAP`, and a line stuck high gives nothing
  until it falls.
- The frame period is the width plus `gap`, not a fixed 20 ms: the receivers' gap COND measures
  from the fall, and with a period fixed from rise to rise the width's whole range plus the
  drift over 20 ms would fall in that one measurement, past `meas`'s 65534 cycles at the
  defaults. Servos don't care which.
- The gap is at most 16 XFER slots of 65534 cycles (about 26 ms at `unit` 40). Past about 20 ms
  at 2% its window is wider than the rise's nominal, so an early rise is caught only by the gap
  samples. It is at least what the receivers' arithmetic takes after the fall: 141 µs at `unit`
  4 and 12 µs at 40, at 2% (T5-watch; tests/test_servo.py).
- The gap XFER samples the line once a slot: a glitch between samples isn't seen.
- A blind cycle or two after the HOLD's sample (isa §4.1: edges between timed steps aren't
  latched): a runt pulse whose fall lands there, about `fixed()`/2 long (350 µs at the
  defaults, 17-19 cycles at `unit` 4), isn't seen as short, and the fall's COND takes the next
  pulse's fall instead. The receivers push that merged span as one width (4095 or past `hi`:
  with `RANGE`), and the frame it swallowed isn't flagged. No timed step closes the hole: any
  level sample followed by an edge watch leaves those cycles between them.
- `unit` is even, 4 or more (the controller's loop turn is `unit` cycles of 2-cycle
  instructions), so a 40 MHz chip times µs; a clock that isn't a whole number of MHz can't.
"""
from __future__ import annotations

import itertools
import math

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

WIDTH = 0x0FFF          # a pushed word's width, µs
RANGE = 0x1000          # outside the window, or not measurable (0: too short; 4095: too long)
GAP = 0x2000            # the pulse didn't come `gap` after the last one, or the gap wasn't low
NOM_UNIT = 40           # 1 µs at 40 MHz
SLOT = 65534            # the longest gap XFER slot (a 16-bit profile, INF excluded)
CTL_WORK = 40           # the controller's instructions from the gap XFER to the next rise, at most


def word(width: int, repeat: int = 0) -> int:
    """The controller's host word: `width` µs, sent in `repeat` + 1 frames."""
    if not (0 <= width <= WIDTH and 0 <= repeat <= 15):
        raise ValueError("width 0-4095 µs, repeat 0-15")
    return repeat << 12 | width


def window(lo: int, hi: int, tolerance_ppm: int = 20000) -> tuple[int, int]:
    """The widths, µs, the receivers take without `RANGE`: [lo, hi] widened by `slack` at the
    tolerance (the library's window convention: two clocks each off by it)."""
    return lo - slack(lo, tolerance_ppm), hi + slack(hi, tolerance_ppm)


def fixed(unit: int, lo: int, hi: int, tolerance_ppm: int = 20000) -> int:
    """The HOLD after the rise, µs: the measured span (65534 cycles) centred on the window."""
    rlo, rhi = window(lo, hi, tolerance_ppm)
    span = SLOT // unit
    f = rlo - 1 - max(0, (span - (rhi - rlo + 2)) // 2)
    return max(math.ceil(32 / unit), f)


def gap_slack(unit: int, gap: int, tolerance_ppm: int = 20000) -> int:
    """Cycles the next rise may move from its nominal on a receiver's clock: `slack` of the gap,
    and 2 for the sampling of the fall and the rise."""
    return slack(gap * unit, tolerance_ppm) + 2


def gap_slots(unit: int, gap: int, tolerance_ppm: int = 20000) -> tuple[int, int, int]:
    """(n, slot, rnom): the gap XFER's slots and slot length, and the rise's nominal after it, in
    cycles: n × slot + rnom = gap × unit. The nominal leaves room for the window below it."""
    s = gap_slack(unit, gap, tolerance_ppm)
    total = gap * unit
    least = max(2, min(s + 2, SLOT - s - 48))
    n = max(1, -(-(total - least) // SLOT))
    slot = (total - least) // n // 2 * 2
    return n, slot, total - n * slot


def gap_window(unit: int, gap: int, tolerance_ppm: int = 20000) -> tuple[int, int]:
    """(low, high): the cycles from the gap XFER's end to the rise, on a receiver's clock, that
    don't flag GAP: the nominal ± `gap_slack`, from 0 where the slack is more than the nominal
    (a gap over about 20 ms at 2% and 40 cycles a µs: then an early rise isn't timed, only
    sampled by the gap XFER)."""
    s = gap_slack(unit, gap, tolerance_ppm)
    rnom = gap_slots(unit, gap, tolerance_ppm)[2]
    return max(0, rnom - s), rnom + s


def build(unit: int = NOM_UNIT, lo: int = 1000, hi: int = 2000, gap: int = 18500, deadband: int = 0,
          tolerance_ppm: int = 20000) -> Description:
    """`unit`: 1 µs in cycles. [`lo`, `hi`]: the widths, µs, the controller sends (clamped) and
    the receivers take. `gap`: µs from a pulse's fall to the next rise. `deadband`: the receivers
    push a width when it moves more than this from the last one pushed."""
    u = unit
    if u < 4 or u % 2:
        raise ValueError(f"unit {u}: even, 4 or more cycles a µs (the controller's loop turn is "
                         f"`unit` cycles, of 2-cycle instructions)")
    rlo, rhi = window(lo, hi, tolerance_ppm)
    if not (1 <= lo < hi and rhi <= WIDTH - 1):
        raise ValueError(f"lo {lo}, hi {hi}: 1 <= lo < hi, and hi widened by the tolerance below {WIDTH} µs")
    q = -(-8 // u)                  # µs the controller's fixed instructions take before its loop
    f = fixed(u, lo, hi, tolerance_ppm)
    span = SLOT // u
    if f >= rlo or f * u > SLOT or f + span <= rhi or lo <= q:
        raise ValueError(f"lo {lo}, hi {hi} at unit {u}: the receivers measure {span} µs past a fixed "
                         f"{f} µs; the window, {rlo}-{rhi} µs, doesn't fit in that")
    if not 0 <= deadband <= 2047:
        raise ValueError(f"deadband {deadband}: 0..2047 µs")
    n, slot, rnom = gap_slots(u, gap, tolerance_ppm)
    glo, ghi = gap_window(u, gap, tolerance_ppm)
    if n > 16 or ghi > SLOT:
        raise ValueError(f"gap {gap}: at most 16 slots of {SLOT} cycles (about {16 * SLOT // u} µs)")
    if slot < 2 or slot - 2 + rnom < CTL_WORK:
        raise ValueError(f"gap {gap}: too short for the controller's instructions between pulses")

    d = Description("servo", parties=("ctl", "servo"), tolerance_ppm=tolerance_ppm)
    pwm = d.line("pwm", owner="ctl", idle=0)
    rise = d.profile("RISE", nom=rnom, min=0, max=INF)       # the pulse's rise, `rnom` after the gap XFER
    hold = d.profile("FIXED", nom=f * u)                      # the pulse's first fixed() µs
    fall = d.profile("FALL", nom=0, min=0, max=INF)          # its fall, measured from there
    gslot = d.profile("GAP", nom=slot)                        # a gap slot

    # Registers. Every role: r0 the fall's MEAS, r1 the rise's, r3 the gap's samples. The
    # controller: r2 the width, r4 the loop's count, r5 the repeats left, r6 and r7 scratch.
    # The receivers: r2 the last word pushed, r4 the word, r5 and r7 scratch, r6 1 when the
    # rise isn't measured from a gap (the first pulse, and the one after an abort).
    pushes = itertools.count()

    def push_if_changed() -> str:
        """In the receivers' block: push r4 if its flags differ from r2's or its width is more
        than the deadband from it; r2 := r4 then. Returns the label to put on the block's exit,
        where it branches to skip the push."""
        k = next(pushes)
        d.alu("xor", "r5", "r4", "r2")
        d.alu("shr", "r5", "r5", 12)
        d.br(f"push{k}", cond="nz", reg="r5")
        d.alu("sub", "r5", "r4", "r2")
        if deadband:
            d.alu("add", "r5", "r5", deadband)
        d.alu("lt", "r5", "r5", 2 * deadband + 1)
        d.br(f"kept{k}", cond="nz", reg="r5")
        d.label(f"push{k}")
        d.push("r4")
        d.alu("or", "r2", "r4", 0)
        return f"kept{k}"

    d.abort_to("lost")
    with d.only("ctl"):
        d.li("r5", 0)                                        # no repeats left: POP first
    with d.only("servo", "mon"):
        d.li("r2", 0xFFFF)                                   # no word pushed yet: the first pushes
        d.li("r6", 1)
    d.br("frame")
    # a pulse low at the HOLD's sample: too short to measure
    d.label("lost")
    with d.only("servo", "mon"):
        d.li("r4", RANGE)
        d.li("r6", 1)
        kept = push_if_changed()
    d.label(kept)
    d.br("frame")

    d.label("frame")
    with d.only("ctl"):
        d.br("keep", cond="nz", reg="r5")
        d.pop("r2")
        d.alu("shr", "r5", "r2", 12)
        d.alu("and", "r2", "r2", WIDTH)
        for bound, below in ((lo, True), (hi, False)):       # clamp to [lo, hi]
            d.li("r7", bound)
            if below:
                d.alu("lt", "r6", "r2", "r7")
            else:
                d.alu("lt", "r6", "r7", "r2")
            d.br(f"in{bound}", cond="z", reg="r6")
            d.alu("or", "r2", "r7", 0)
            d.label(f"in{bound}")
        d.br("count")
        d.label("keep")
        d.alu("sub", "r5", "r5", 1)
        d.label("count")
        d.alu("sub", "r4", "r2", q)                          # turns of the pulse's loop
    d.cond("rise", pwm, owner="ctl", prof=rise, meas="r1")
    d.hold(pwm, 1, owner="ctl", prof=hold, abort=True)
    with d.only("ctl"):
        # the fall comes W µs after the rise: COND (rise), HOLD, ROLE_IF take 6 cycles, then the
        # pad, then (W - q) turns of `unit` cycles; q·unit = 6 + pad
        pad = q * u - 6
        while pad > 0:
            d.raw_delay(min(pad, 4094))
            pad -= min(pad, 4094)
        d.label("turn")
        if u > 4:
            d.raw_delay(u - 4)
        d.alu("sub", "r4", "r4", 1)
        d.br("turn", cond="nz", reg="r4")
    d.cond("fall", pwm, owner="ctl", prof=fall, meas="r0")
    d.xfer(n, pwm, owner="ctl", prof=gslot, src="zero", dst="r3")
    with d.only("servo", "mon"):
        # the width: fixed() µs plus r0 cycles, rounded to the µs
        d.alu("add", "r7", "r0", 1)
        d.br("long", cond="z", reg="r7")                     # MEAS saturated
        d.br("short", cond="z", reg="r0")                    # it fell before fixed() µs
        d.li("r4", f)
        qmax = (SLOT // u).bit_length()
        for k in reversed(range(qmax)):                      # r4 += r0 // u, r0 %= u
            d.li("r7", u << k)
            d.alu("lt", "r5", "r0", "r7")
            d.alu("sub", "r5", "r5", 1)                      # 0xFFFF where r0 >= u << k
            d.alu("and", "r7", "r7", "r5")
            d.alu("sub", "r0", "r0", "r7")
            if 1 << k <= 0xFFF:
                d.alu("and", "r5", "r5", 1 << k)
            else:
                d.li("r7", 1 << k)
                d.alu("and", "r5", "r5", "r7")
            d.alu("add", "r4", "r4", "r5")
        d.alu("lt", "r5", "r0", u // 2)                      # round half up
        d.alu("xor", "r5", "r5", 1)
        d.alu("add", "r4", "r4", "r5")
        if f + span + 1 >= WIDTH:
            d.li("r7", WIDTH)
            d.alu("lt", "r5", "r4", "r7")
            d.br("width", cond="nz", reg="r5")
        else:
            d.br("width")
        d.label("long")
        d.li("r4", WIDTH)
        d.br("width")
        d.label("short")
        d.li("r4", 0)
        d.label("width")
        d.alu("sub", "r5", "r4", rlo)                        # RANGE: outside [rlo, rhi]
        d.li("r7", rhi - rlo + 1)
        d.alu("lt", "r5", "r5", "r7")
        d.alu("xor", "r5", "r5", 1)
        d.alu("shl", "r5", "r5", 12)
        d.alu("or", "r4", "r4", "r5")
        d.li("r7", glo)                                      # GAP: the rise off its nominal,
        d.alu("sub", "r5", "r1", "r7")
        d.li("r7", ghi - glo + 1)
        d.alu("lt", "r5", "r5", "r7")
        d.alu("xor", "r5", "r5", 1)
        d.alu("xor", "r7", "r6", 1)                          # (not timed after a start or an abort)
        d.alu("and", "r5", "r5", "r7")
        d.alu("ne", "r7", "r3", 0)                           # or a gap sample high
        d.alu("or", "r5", "r5", "r7")
        d.alu("shl", "r5", "r5", 13)
        d.alu("or", "r4", "r4", "r5")
        d.li("r6", 0)
        kept = push_if_changed()
    d.label(kept)
    d.br("frame")
    return d


def payload(rng, n: int, lo: int = 1000, hi: int = 2000, deadband: int = 0, **_) -> dict[str, list[int]]:
    """n words, each a new width in [lo, hi] (more than the deadband from the last), 1-2 frames."""
    out, last = [], None
    while len(out) < n:
        w = rng.randint(lo, hi)
        if last is None or abs(w - last) > deadband:
            out.append(word(w, rng.randrange(2)))
            last = w
    return {"ctl": out, "servo": []}


SPEC = ProtocolSpec(
    name="servo",
    build=build,
    # a short unit and window keep model runs short: 40 (40 MHz) is about 800k cycles a frame
    defaults=dict(unit=4, lo=100, hi=200, gap=600, deadband=0, tolerance_ppm=20000),
    space=dict(unit=[4, 40], lo=[700, 1000], hi=[1500, 2000], gap=[600, 18500, 24000], deadband=[0, 4],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
