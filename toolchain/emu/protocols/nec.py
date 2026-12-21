"""NEC infrared remote, as an IR receiver module (a TSOP38238, say) hands it on: demodulated.

IR is one push-pull line the remote (tx) drives: the receiver module's output, idle high, low
while the 38 kHz carrier is on. (A real module's output is open-collector with a pull-up; it is
the only driver, so push-pull is the same wire and lets the remote's side be checked as a
driver.) Every time is a multiple of the NEC unit `unit`, 562.5 µs (22500 cycles at the 40 MHz
sign-off clock, the default):

| Code | Wire |
|---|---|
| frame | low 16 units (9 ms), high 8 (4.5 ms), 32 bits, then low 1 unit (the final burst) |
| the 32 bits | LSB first: address, ~address, command, ~command (8 bits each) |
| bit | low 1 unit, then high 1 unit for a 0 or 3 units (1.6875 ms) for a 1 |
| repeat (a held button) | low 16 units, high 4 (2.25 ms), low 1 unit |

Host words come in pairs, one pair a code, the same both ways: the address word, then the
command word (FIFO words are 16 bits: an address, a command and a flag don't fit one). The
address is 8 bits (bit 8 `ERR`), or 16 bits sent as they are with `extended=True` ("extended
NEC": no inverted address, no check, no `ERR`). The command word is the command (bits 0-7),
`ERR` (0x100) and `REPEAT` (0x200).
- The remote's host pushes the pairs. `REPEAT` sends a repeat code (the address word is ignored;
  push 0). `ERR` on a word makes the remote send that byte's inverse with bit 0 wrong, a
  deliberately bad frame. After each code the remote keeps IR high for 2 + `gap_units` units
  (default 71, so 41 ms), then takes the next pair: a POP that waits, waits with IR high, and
  the receivers wait for the leading burst with no limit (isa §6 T5-stall).
- The receiver (rx) and a monitor push a pair for each code: the address (8 bits, with `ERR`
  when ~address isn't its inverse; 16 bits extended) and the command, with `ERR` when ~command
  isn't its inverse; for a repeat code (0, `REPEAT`). So what the remote's host pushes comes out
  of the receivers as it went in.

How the receivers decode (all times from the last edge they followed, `u` = `unit`; a HOLD
checks the level once, mid-step; a sample is a 1-bit XFER's, mid-slot):
- **Leading burst**: still low at its HOLD samples (0.5u, 1.5u, then evenly up to the early
  limit), then its rise by a COND's maximum: it must last 16u ± `lead_margin()` (±20% from
  `unit` 15000 down; ±13%, 7.81 to 10.19 ms, at 22500, as each limit is one 16-bit wait). A
  receiver out of step takes a data burst's fall for a leading burst's, and its sample at 1.5u
  falls in the space after that burst (burst s + k, space s - k, at a remote's pace s of 0.8 to
  1.25 and a receiver module's skew k up to 100 µs, with 2% for the receiver's clock): LEVEL,
  abort, and it waits for the next fall, until the next leading burst.
- **Leading space**: high at 0.5u to 3.5u (HOLD samples), then one sample at 4.5u: low is a
  repeat code's burst, which must span it (start after 3.5u, end after 4.5u and by 5.625u);
  high is a frame, whose space must still be high at 5.5u and 6.5u and end by 7u + min(3u,
  65534) (5.576 ms, +23.9%, at 22500; +25% from 21845 down).
- **A bit**: from its burst's end, high at 0.5u, then one sample at 1.5u: low (the next burst
  has started) is a 0, and that burst must end by 2.625u; high is a 1, whose space must end by
  3.75u. A burst after a 1's space must end within 0.75-1.25u of its start (shorter logs EARLY,
  longer is a TIMEOUT). So a 0's space may be 0.5-1.5u and a 1's 1.5-3.75u: the threshold is
  843.75 µs, and both are well inside NEC's ±25%. The final burst ends the same way, and IR
  must still be high 1.5u after it. Only then does a receiver push the code's pair.
- A burst or space outside its window (TIMEOUT or LEVEL) aborts the code: nothing is pushed and
  the receiver waits for the next falling edge, taking the next leading burst as above. A space
  read wrong (a 0's longer than 1.5u reads as a 1) comes out as a frame whose inverse check
  fails: `ERR`.
- After a sample a receiver takes about 10 cycles to watch for the next edge, so an edge must
  come that much after the sample: a 1's space must be 1.5u plus those cycles (immaterial at
  22500, 0.1u at a unit of 100), and a repeat code's burst must end that much after 4.5u.

Limits: the repeat code is the tightest window. Its burst must span the sample at 4.5u, so it
decodes from a remote about 10% fast (its burst then ends at 4.5u) to 12.5% slow (it starts
there, and ends at 5.625u, its latest), less the receiver's own clock error; a frame takes a
remote about 20% off (13% for its 9 ms burst at 22500). (A sample at 4.45u would center it, but
the 7 profiles, the chip's most, are all used.) The remote doesn't keep NEC's 108 ms from code start to code start: it leaves
`gap_units` after each code (a frame with 16 ones then repeats every 109 ms, but repeat codes
every 53 ms); receivers don't time it.
A 0's burst is checked only for where it ends (1.5-2.625u after the previous burst's end), not for
how long it lasts. The shortest unit the compiler takes at 2% is 53 cycles. A frame at `unit`
22500 is about 2.7M cycles, slow in the model: the tests and SPEC's defaults use short units.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ERR = 0x100
REPEAT = 0x200
NOM_UNIT = 22500        # 562.5 µs at 40 MHz
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)


def lead_plan(unit: int, target_pct: int = 20) -> tuple[int, int, int, int]:
    """(k, c, r, rmax): the leading burst after its first 2 units (two HOLD 0 of a unit, which
    sample it at 0.5u and 1.5u) as k HOLD 0 steps of c cycles, then a COND RISE of nom r, max
    rmax, so that it lasts 16u ± about `target_pct`% (each limit is a 16-bit wait: the last
    HOLD's sample is c/2 + r before 16u, and the latest rise rmax - r after it)."""
    total = 14 * unit
    target = 16 * unit * target_pct // 100
    h = 7 * unit                                            # total / 2
    best = None
    for k in range(1, 12):
        f = 1 - 1 / (2 * k)                                 # early margin e(r) = r·f + 7u/k
        r_bal = (BIG - h / k) / (2 - 1 / (2 * k))           # where e(r) = 65534 - r, the late one
        r = max(0.0, (target - h / k) / f) if r_bal * f + h / k >= target else r_bal
        if r < 0:
            continue
        c = (total - int(r)) // k
        if not 0 < c <= BIG:
            continue
        r = total - k * c
        rmax = min(BIG, r + target)
        early, late = r + c // 2, rmax - r
        score = (min(early, late, target), -abs(early - late))
        if best is None or score > best[0]:
            best = (score, (k, c, r, rmax))
    if best is None:
        raise ValueError(f"unit {unit}: no leading-burst plan")
    return best[1]


def lead_margin(unit: int) -> tuple[int, int]:
    """The leading burst's (early, late) margins in cycles around 16 units."""
    k, c, r, rmax = lead_plan(unit)
    return r + c // 2, rmax - r


def build(unit: int = NOM_UNIT, extended: bool = False, gap_units: int = 71,
          tolerance_ppm: int = 20000) -> Description:
    """`unit`: NEC's 562.5 µs in cycles. `extended`: a 16-bit address, sent as it is.
    `gap_units`: the remote keeps IR high that many units more after each code."""
    u = unit
    if not 8 <= u <= BIG // 2:
        raise ValueError(f"unit {u}: 8..{BIG // 2} cycles (the compiler takes 53 or more at 2%)")
    if gap_units < 0:
        raise ValueError("gap_units must be >= 0")
    k, c, r, rmax = lead_plan(u)
    d = Description("nec", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    ir = d.line("ir", owner="tx", idle=1)
    # 7 profiles, the chip's most (profile 0 is IDLE)
    start = d.profile("START", nom=0, min=0, max=INF)             # the leading burst's fall
    chunk = d.profile("LEAD", nom=c)                               # HOLD 0 inside it
    lrise = d.profile("LRISE", nom=r, min=0, max=rmax)             # its end
    unit_p = d.profile("UNIT", nom=u, min=u - u // 4, max=u + u // 4)   # a burst; HOLD 1 and samples
    zrise = d.profile("ZRISE", nom=0, min=0, max=5 * u // 8)       # a burst begun in a sample's slot
    onefall = d.profile("ONEFALL", nom=u, min=0, max=u + 3 * u // 4)    # a 1's space ends
    lfall = d.profile("LFALL", nom=u, min=0, max=min(BIG, 3 * u))  # the leading space ends

    def high(n: int) -> None:
        for _ in range(n):
            d.hold(ir, 1, owner="tx", prof=unit_p, abort=True)

    # Registers. tx: r1, r2 the frame's low and high 16 bits, shifted out from r1's bit 0; r4 the
    # leading space's sample (1 a frame, 0 a repeat code); r5 the next bit; r0, r7 scratch. rx and
    # mon: r3 the bit read, shifted in at r2's top and on through r1; r4, r5 the pair to push; r7
    # scratch. r6 counts bits.
    d.abort_to("code")
    d.label("code")
    with d.only("tx"):
        d.pop("r1")
        d.pop("r2")
        d.alu("shr", "r4", "r2", 9)
        d.alu("and", "r4", "r4", 1)
        d.alu("xor", "r4", "r4", 1)
        for reg in (("r2",) if extended else ("r1", "r2")):
            # reg := byte | (~byte, with bit 0 flipped if ERR) << 8
            d.alu("and", reg, reg, 0x1FF)
            d.alu("xor", "r7", reg, 0xFF)
            d.alu("shr", "r0", "r7", 8)
            d.alu("xor", "r7", "r7", "r0")
            d.alu("and", "r7", "r7", 0xFF)
            d.alu("shl", "r7", "r7", 8)
            d.alu("and", reg, reg, 0xFF)
            d.alu("or", reg, reg, "r7")
        gap = gap_units * u
        if gap >= 4094:
            d.li("r0", gap // 4094)
            d.label("gap")
            d.raw_delay(4094)
            d.alu("sub", "r0", "r0", 1)
            d.br("gap", cond="nz", reg="r0")
        if gap % 4094:
            d.raw_delay(gap % 4094)
    # the leading burst. Its sample at 1.5u is what a data burst fails, whatever the remote's
    # pace: a receiver out of step that takes a data burst's fall for the leading burst's sees
    # the space after it there (a burst of s + k units then a space of s - k, at a remote's
    # pace s of 0.8 to 1.25 and a receiver module's skew k up to 100 µs, 0.18u)
    d.cond("fall", ir, owner="tx", prof=start)
    for _ in range(2):
        d.hold(ir, 0, owner="tx", prof=unit_p, abort=True)
    for _ in range(k):
        d.hold(ir, 0, owner="tx", prof=chunk, abort=True)
    d.cond("rise", ir, owner="tx", prof=lrise, abort=True)
    # the leading space: the sample at 4.5u tells a frame (high) from a repeat code (low)
    high(4)
    d.xfer(1, ir, owner="tx", prof=unit_p, src="r4", dst="r3")
    d.br("repeat", cond="z", reg="r3")
    high(2)
    d.cond("fall", ir, owner="tx", prof=lfall, abort=True)
    d.cond("rise", ir, owner="tx", prof=unit_p, abort=True)        # bit 0's burst
    high(1)
    d.li("r6", 32)
    def shift_in() -> None:
        # r2:r1 >>= 1, with r3's bit 0 in at the top: the bit before (the first time, the leading
        # space's sample, a 1, which the 32 data bits shift out). Here, not right after the
        # sample, so a receiver watches for a 1's space ending as soon as it can
        d.alu("shr", "r1", "r1", 1)
        d.alu("shl", "r7", "r2", 15)
        d.alu("or", "r1", "r1", "r7")
        d.alu("shr", "r2", "r2", 1)
        d.alu("shl", "r7", "r3", 15)
        d.alu("or", "r2", "r2", "r7")

    # each bit from its space's second unit: the sample at 1.5u from its burst's end
    d.label("bit")
    d.alu("sub", "r6", "r6", 1)
    with d.only("tx"):
        d.alu("and", "r5", "r1", 1)
        d.alu("shr", "r1", "r1", 1)
        d.alu("shl", "r7", "r2", 15)
        d.alu("or", "r1", "r1", "r7")
        d.alu("shr", "r2", "r2", 1)
    with d.only("rx", "mon"):
        shift_in()
    d.xfer(1, ir, owner="tx", prof=unit_p, src="r5", dst="r3")
    d.br("zero", cond="z", reg="r3")
    # a 1: the space's third unit, then the next burst (or the final one). The RAW SETs restate
    # the level the sample's slot left (the compiler doesn't track an XFER from a register)
    with d.only("tx"):
        d.raw_set(ir, 1)
    d.cond("fall", ir, owner="tx", prof=onefall, abort=True)
    d.cond("rise", ir, owner="tx", prof=unit_p, abort=True)
    high(1)
    d.br("bit", cond="nz", reg="r6")
    d.br("done")
    # a 0: the sample's slot was the next burst
    d.label("zero")
    with d.only("tx"):
        d.raw_set(ir, 0)
    d.cond("rise", ir, owner="tx", prof=zrise, abort=True)
    high(1)
    d.br("bit", cond="nz", reg="r6")
    d.label("done")
    with d.only("rx", "mon"):
        shift_in()
        if extended:
            d.alu("or", "r4", "r1", 0)
        else:
            _checked(d, "r1", "r4")
        _checked(d, "r2", "r5")
    d.br("tail")
    # a repeat code: the sample's slot was its burst
    d.label("repeat")
    with d.only("tx"):
        d.raw_set(ir, 0)
    d.cond("rise", ir, owner="tx", prof=zrise, abort=True)
    high(1)
    with d.only("rx", "mon"):
        d.li("r4", 0)
        d.li("r5", REPEAT)
    # IR still high 1.5u after the code's last burst (a 33rd bit's burst would be low there), and
    # only then the push: a code that fails its last check pushes nothing. This step also keeps
    # the gap's loop out of reach of the bit loop's last HOLD: the timing checker takes the
    # untimed path from a step as unbounded to every step it reaches when any path from it loops
    # (analysis.gaps)
    d.label("tail")
    high(1)
    with d.only("rx", "mon"):
        d.push("r4")
        d.push("r5")
    d.br("code")
    return d


def _checked(d: Description, reg: str, dst: str) -> None:
    """dst := reg's low byte, with ERR unless its high byte is the low byte's inverse."""
    d.alu("shr", "r7", reg, 8)
    d.alu("xor", "r7", "r7", reg)
    d.alu("and", "r7", "r7", 0xFF)
    d.alu("ne", "r7", "r7", 0xFF)
    d.alu("shl", "r7", "r7", 8)
    d.alu("and", dst, reg, 0xFF)
    d.alu("or", dst, dst, "r7")


def payload(rng, n: int, extended: bool = False, **_) -> dict[str, list[int]]:
    words = []
    for _ in range(n):
        words += [rng.randrange(1 << 16 if extended else 256), rng.randrange(256)]
    return {"tx": words, "rx": []}


SPEC = ProtocolSpec(
    name="nec",
    build=build,
    # a short unit and gap keep model runs short: 22500 (40 MHz) is about 2.7M cycles a frame
    defaults=dict(unit=200, extended=False, gap_units=4, tolerance_ppm=20000),
    space=dict(unit=[200, 1000, 9000, NOM_UNIT, 25000], extended=[False, True], gap_units=[0, 71],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
