"""Sony SIRC (SIRCS) infrared remote, as an IR receiver module (a TSOP4840, say) hands it on: demodulated.

IR is one push-pull line the remote (tx) drives, as in nec.py: the module's output, idle high,
low while the 40 kHz carrier is on. SIRC codes bits by the width of the burst (NEC codes them by
the space). Every time is a multiple of the unit `unit`, 600 µs (24000 cycles at the 40 MHz
sign-off clock, the default). From SB-Projects' SIRC page (sbprojects.net/knowledge/ir/sirc.php),
which sigrok's ir_sirc decoder cites and matches (2.4 ms start, 1.2 and 0.6 ms bursts, 0.6 ms
spaces, LSB first):

| Part | Wire |
|---|---|
| start | low 4 units (2.4 ms), high 1 unit |
| a bit | low 2 units (1.2 ms) for a 1 or 1 unit for a 0, then high 1 unit |
| the bits | LSB first: 7 command bits, then the address: 5 bits (12-bit frames), 8 (15-bit), or 5 address bits and 8 extended bits (20-bit) |
| repeat (a held key) | the frame again, 45 ms (75 units) from start to start |

The frame width `bits` (12, 15 or 20) is a build parameter: SIRC has no field that tells it.
Host words are the frame's bits, LSB first, the same both ways (`words()` builds them):
- 12 and 15 bits: one word a frame, `command | address << 7` (bits above the frame ignored).
- 20 bits: two words, `command | address << 7` (12 bits), then the extended byte (8 bits).
- The remote's host pushes the words. While words are waiting the remote sends a frame every
  `period` units (default 75, 45 ms) from start to start, to the cycle when `unit` is even (an
  odd unit adds up to a cycle a 0 bit, and one more: untimed instructions take 2). Then it takes
  the next frame: a POP that waits, with IR high, and the receivers wait for the start burst with
  no limit (isa §6 T5-stall).
- The receiver (rx) and a monitor push the words of each frame they decode whole, and only
  those: a frame they can't decode (a burst or space out of its window, a frame of another width)
  is dropped, with the reason in the event log (TIMEOUT or LEVEL, then ABORT), and they wait for
  the next start burst. There's no flag word: SIRC has no check field, so a frame whose every
  burst and space fits its window is pushed as read (a burst read across the 0/1 threshold can't
  be told).

How the receivers decode (times from the last fall they followed, `u` = `unit`; a HOLD checks the
level once, mid-step; a sample is a 1-bit XFER's, mid-slot):
- **Start burst**: low every third of a unit from 0.17u to 2.83u (nine HOLD 0 of u/3), then its
  rise by 5u (a COND with max u after its nominal 4u): it must last 2.83-5u, 4u -29% +25%. Then
  the space: high at 0.5u after the rise, and the first bit's fall by 1.5u.
- **A bit**: from its fall, low at 0.5u, then one sample at 1.5u: low is a 1, whose burst must end
  by 2.5u, then high at 0.5u after that rise and the next fall by 1.5u after it; high is a 0,
  whose burst has ended, and the next fall must come by 2.5u. So a 0's burst may be 0.5-1.5u and a
  1's 1.5-2.5u: the threshold is 900 µs, as SIRC's 0.6 and 1.2 ms are each ±50% and ±25% from it.
- **The end**: after the last bit IR must still be high where a next bit's burst would be low:
  1.5u and 2.5u after the last burst's nominal end (two HOLD 1). Only then does a receiver push.
  A frame wider than `bits` fails this check (LEVEL), a narrower one times out waiting for a fall
  (TIMEOUT): both are dropped.
- **Out of step** (a receiver started mid-frame, or the rest of a wider frame): it takes a bit's
  burst for a start burst. Every space inside a frame it can decode is longer than u/3 (the
  shortest, a 0's, is s - k: a remote's pace s of 0.77 at the least, a module's stretch k of 0.4u
  at the most), so one of the samples a third of a unit apart falls in the first space and the
  receiver drops it (LEVEL), and waits for the next fall, until the next start burst. A burst is
  2.5u at most, so it can't pass for one either. Fewer samples let bits through: with samples at
  1u and 3u, a 1, its space and the next 1 (the 3u sample fell on the next fall); with 1.125u,
  2.5u and 3u, a 0 and the next bit, once the 0's burst outlasted 1.125u (a burst 75 µs long, or
  a remote 12.5% slow): a 12- or 15-bit receiver started inside a wider frame then pushed a fake
  frame (12-22 review). Measuring the burst instead (COND RISE `meas`, then a compare) can't drop
  the frame with an event: a branch on `meas` is only legal in a role block, which may not branch
  to `abort_pc` (isa §5 R2-branch, R3-escape).
- After a sample a receiver takes about 10 cycles to watch for the next edge, so an edge must come
  that much after it (immaterial at 24000).

Limits: from the windows above, a remote's pace may be off by up to 25% (a 1's burst must outlast
the 1.5u sample, a 0's next fall come after it, and the edges after a sample come by 2.5u), less
the receiver's own clock error and turn (0.77 to 1.25 of the pace at a unit of 400,
test_the_pace_window), and a receiver module may stretch or squeeze the bursts by up to 0.5u
(300 µs; their spaces as much the other way), less the same (±240 µs at a unit of 100). Receivers
don't check the gap between frames (SB-Projects says a receiver that counts bits waits 10 ms for
more; with `bits` fixed this one checks 2.5u). A burst's start isn't checked for being early: an
edge before its COND watches is missed (the COND's nominal is 0 after a sample or a HOLD, so its
min must be 0, isa §6 T2). Out of step, a fake start needs every space in its first 2.83u under
u/3, outside the windows above. The shortest unit the compiler takes at 2% is 42 cycles
(T1-sample on the start burst's u/3 HOLDs, the last 2.83u from its fall), and a `period` too
short for the receivers' push before the next start burst is rejected (T5-watch). A 12-bit frame
at `unit` 24000 is about 1M cycles and its period 1.8M, slow in the model: the tests and SPEC's
defaults use short units.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

NOM_UNIT = 24000        # 600 µs at 40 MHz
WIDTHS = (12, 15, 20)
BIG = 65534             # the longest bounded wait (INF is 0xFFFF)
MAX_UNIT = 32766        # LRISE's max, 5u - 9·(u // 3), fits 16 bits
LEAD_HOLDS = 9          # HOLD 0 of a third of a unit in the start burst
TAIL = 2                # HOLD 1 the receivers check after the frame
# Cycles of untimed instructions the remote runs from its last tail HOLD to the next start
# burst's fall, other than the gap's delays (20 bits: a second POP and more to pack): pinned by
# test_the_frame_period
OVERHEAD = {12: 24, 15: 24, 20: 36}


def words(bits: int, command: int, address: int, extended: int = 0) -> list[int]:
    """The host words of a frame: command 0-127, address 0-31 (0-255 for 15 bits), extended 0-255
    (20 bits only)."""
    if bits not in WIDTHS:
        raise ValueError(f"bits {bits}: one of {WIDTHS}")
    amax = 256 if bits == 15 else 32
    if not (0 <= command < 128 and 0 <= address < amax and 0 <= extended < (256 if bits == 20 else 1)):
        raise ValueError(f"command 0-127, address 0-{amax - 1}, extended 0-255 for 20 bits (else 0)")
    return [command | address << 7] + ([extended] if bits == 20 else [])


def frame_bits(bits: int, ws: list[int]) -> list[int]:
    """The frame's bits in wire order (LSB first) from its host words."""
    v = ws[0] & 0xFFF | ws[1] << 12 if bits == 20 else ws[0]
    return [v >> k & 1 for k in range(bits)]


def gap_cycles(unit: int, bits: int, period: int) -> int:
    """The remote's fixed delay after a frame with no 0 bits (each 0 adds a unit), so that the
    start bursts fall every `period` units."""
    return (period - 6 - 3 * bits) * unit - OVERHEAD[bits]


def build(unit: int = NOM_UNIT, bits: int = 12, period: int = 75, tolerance_ppm: int = 20000) -> Description:
    """`unit`: SIRC's 600 µs in cycles. `bits`: the frame width, 12, 15 or 20. `period`: units from
    one frame's start to the next's, while the host has words waiting."""
    u = unit
    if not 8 <= u <= MAX_UNIT:
        raise ValueError(f"unit {u}: 8..{MAX_UNIT} cycles (the compiler takes 42 or more at 2%)")
    if bits not in WIDTHS:
        raise ValueError(f"bits {bits}: one of {WIDTHS}")
    gap = gap_cycles(u, bits, period)
    if gap < 0:
        least = 6 + 3 * bits - (-OVERHEAD[bits] // u)
        raise ValueError(f"period {period}: at least {least} units for {bits}-bit frames at unit {u}")
    d = Description("sirc", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    ir = d.line("ir", owner="tx", idle=1)
    start = d.profile("START", nom=0, min=0, max=INF)          # the start burst's fall
    unit_p = d.profile("UNIT", nom=u)                           # HOLDs and the sample
    third = d.profile("THIRD", nom=u // 3)                      # HOLD 0 in the start burst
    at = LEAD_HOLDS * (u // 3)                                  # about 3u
    lrise = d.profile("LRISE", nom=4 * u - at, min=0, max=5 * u - at)   # its end, at 4u, by 5u
    edge = d.profile("EDGE", nom=0, min=0, max=u // 2)          # a bit's edges, by half a unit late
    wide = bits == 20

    # Registers. tx: r1 (and r2 for 20 bits) the frame's bits inverted (the wire's level in each
    # sample's slot), shifted out from r1's bit 0; r5 the next one; r4 counts the frame's 0 bits;
    # r0 the gap's loop. rx and mon: r3 the slot's level, shifted in at r1's top (r2's for 20
    # bits, on through r1); r4, r5 the words to push. r6 counts bits, r7 scratch.
    def shift_in() -> None:
        hi = "r2" if wide else "r1"
        if wide:
            d.alu("shr", "r1", "r1", 1)
            d.alu("shl", "r7", "r2", 15)
            d.alu("or", "r1", "r1", "r7")
        d.alu("shr", hi, hi, 1)
        d.alu("shl", "r7", "r3", 15)
        d.alu("or", hi, hi, "r7")

    d.abort_to("frame")
    d.label("frame")
    with d.only("tx"):
        d.pop("r1")
        if wide:
            d.pop("r2")
            d.alu("and", "r1", "r1", 0xFFF)
            d.alu("shl", "r7", "r2", 12)
            d.alu("or", "r1", "r1", "r7")
            d.alu("shr", "r2", "r2", 4)
            d.alu("and", "r2", "r2", 0xF)
            d.alu("xor", "r2", "r2", 0xF)
            d.li("r7", 0xFFFF)
        else:
            d.li("r7", (1 << bits) - 1)
            d.alu("and", "r1", "r1", "r7")
        d.alu("xor", "r1", "r1", "r7")
        d.li("r4", bits)
    d.li("r6", bits)
    d.cond("fall", ir, owner="tx", prof=start)                  # the start burst
    # low every third of a unit up to 2.83u: any space a bit leaves inside a decodable frame
    # (a third of a unit at least, a 0's at a remote 23% fast with bursts 0.4u long) holds a sample
    for _ in range(LEAD_HOLDS):
        d.hold(ir, 0, owner="tx", prof=third, abort=True)
    d.cond("rise", ir, owner="tx", prof=lrise, abort=True)
    d.hold(ir, 1, owner="tx", prof=unit_p, abort=True)
    # each bit from its burst's fall: low at 0.5u, the sample at 1.5u. The fall heads the loop: a
    # BR between it and the HOLD would start the remote's HOLD late (T5-overrun)
    d.label("bit")
    d.cond("fall", ir, owner="tx", prof=edge, abort=True)
    d.hold(ir, 0, owner="tx", prof=unit_p, abort=True)
    d.alu("sub", "r6", "r6", 1)
    with d.only("tx"):
        d.alu("and", "r5", "r1", 1)
        d.alu("shr", "r1", "r1", 1)
        if wide:
            d.alu("shl", "r7", "r2", 15)
            d.alu("or", "r1", "r1", "r7")
            d.alu("shr", "r2", "r2", 1)
    with d.only("rx", "mon"):
        shift_in()                  # the bit before (the first time, whatever r3 held: shifted out)
    d.xfer(1, ir, owner="tx", prof=unit_p, src="r5", dst="r3")
    d.br("one", cond="z", reg="r3")
    # a 0: its burst has ended, and the next one falls at 2u (by 2.5u). The RAW SETs restate the
    # level the sample's slot left (the compiler doesn't track an XFER from a register)
    with d.only("tx"):
        d.raw_set(ir, 1)
    d.br("tail", cond="z", reg="r6")
    d.br("bit")
    # a 1: its burst ends at 2u, then a unit's space
    d.label("one")
    with d.only("tx"):
        d.raw_set(ir, 0)
    d.cond("rise", ir, owner="tx", prof=edge, abort=True)
    d.hold(ir, 1, owner="tx", prof=unit_p, abort=True)
    with d.only("tx"):
        d.alu("sub", "r4", "r4", 1)
    d.br("tail", cond="z", reg="r6")
    d.br("bit")
    # IR still high where a next bit's burst would be low; only then the push
    d.label("tail")
    for _ in range(TAIL):
        d.hold(ir, 1, owner="tx", prof=unit_p, abort=True)
    with d.only("rx", "mon"):
        shift_in()
        if wide:
            d.alu("shr", "r4", "r1", 12)
            d.alu("shl", "r7", "r2", 4)
            d.alu("or", "r4", "r4", "r7")
            d.alu("and", "r4", "r4", 0xFFF)
            d.alu("xor", "r4", "r4", 0xFFF)
            d.alu("shr", "r5", "r2", 8)
            d.alu("xor", "r5", "r5", 0xFF)
            d.push("r4")
            d.push("r5")
        else:
            d.alu("shr", "r4", "r1", 16 - bits)
            d.li("r7", (1 << bits) - 1)
            d.alu("xor", "r4", "r4", "r7")
            d.push("r4")
    with d.only("tx"):
        _delay(d, gap)
        # a unit more for each 0 bit: the loop's BR, SUB and BR take 6 cycles
        d.label("zeros")
        d.br("sent", cond="z", reg="r4")
        _delay(d, u - 6, loop=False)
        d.alu("sub", "r4", "r4", 1)
        d.br("zeros")
        d.label("sent")
    d.br("frame")
    return d


def _delay(d: Description, cycles: int, loop: bool = True) -> None:
    """Untimed delays of `cycles` cycles (rounded up to even, U = 2), counting the loop's own
    (r0); `loop=False` for a straight run of DELAYs."""
    cycles += cycles & 1
    if loop and cycles >= 2 + 4098:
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


def payload(rng, n: int, bits: int = 12, **_) -> dict[str, list[int]]:
    ws = []
    for _ in range(n):
        ws += words(bits, rng.randrange(128), rng.randrange(256 if bits == 15 else 32),
                    rng.randrange(256) if bits == 20 else 0)
    return {"tx": ws, "rx": []}


SPEC = ProtocolSpec(
    name="sirc",
    build=build,
    # a short unit keeps model runs short: 24000 (40 MHz) is 1.8M cycles a period
    defaults=dict(unit=200, bits=12, period=75, tolerance_ppm=20000),
    space=dict(unit=[200, 1000, 9000, NOM_UNIT, MAX_UNIT], bits=list(WIDTHS), period=[75, 120],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
