"""PS/2 device to host: a keyboard or mouse sending bytes (scan codes, mouse packets).

CLK and DATA are open-drain lines with pull-ups, and the device drives the clock. A frame is 11
bits, LSB first: a start bit (0), 8 data bits, odd parity, a stop bit (1). The device changes
DATA while CLK is high, and the host reads it on CLK's falling edge: a cpol 1, cpha 0 lane, with
`ldelay` cycles between CLK's rise and the next bit (data bit 0 changes when its XFER starts, 2
cycles after the start bit's rise). A real device clocks at 10–16.7 kHz, a half
period of 30–50 µs (1200–2000 cycles at the 40 MHz sign-off clock; up to 1996 here, as the
high after the start bit runs 2 cycles long: 50.05 µs at 2000, the held-out decoder found).

- The device's host pushes the data bytes. The device takes each with a POP in its own role
  block, computes the odd parity there, waits, and pulls DATA low for the start bit half a
  half period before it makes CLK's first fall, `H + gap_cycles` after its last step, or after
  the POP if that waited. (Until 12-04 it pulled DATA low at once and held it through the gap: the held-out
  oracle flagged it.) The receivers wait for that fall with no maximum, however long the device's host takes
  (isa §6 T5-stall), and read the start bit there with RAW GET.
- The rest of the frame (CLK's rise, then 10 bits: data, parity, stop) is followed with a
  maximum of `timeout_halves` half periods (4 by default) between edges, and ABORT: a receiver
  that sees CLK stop inside a frame logs TIMEOUT and ABORT, drops the frame and waits for the
  next start bit, as a real host times out between bits.
- The host and a monitor check the start bit, the stop bit and the parity, and push the data
  byte into RX, with `ERR` (0x100, above any byte) added when a check fails.

Resynchronizing: a receiver takes the first CLK fall it sees as a start bit, so one that starts
mid-frame (a host reset during a keyboard's power-up 0xAA, say), or that a stray or missing edge
puts out of step, misreads frames until CLK stays high past its timeout inside what it takes for
a frame. It aborts there and waits for the next fall, and that fall must come after the abort
has brought it back (about 8 cycles), at either end of the drift: CLK must stay high between
frames for `resync_gap()` more than a half period. A real device leaves gaps between bytes. The
library device leaves `gap_cycles`, by default `resync_gap()` (about 120 µs at 13.3 kHz, so CLK
is high for 156 µs before each frame, past the 50 µs a device must see before it sends); 0
sends frames back to back, where a receiver out of step stays so. `build` rejects a gap longer
than 0 but shorter than `resync_gap()`: CLK would stay high only just past the timeout, a
receiver out of step would still be coming back from its abort at each start bit, and it would
miss every one and push nothing.

Limits: the host never inhibits the clock or sends a command (host to device: the host pulls CLK
low, then DATA, and the device clocks the command in and ACKs it). The device doesn't wait for
CLK to be high for 50 µs before a frame, or check for a host holding it low, so it suits hosts
that only listen. DATA changes `ldelay` cycles (at most 15, 0.375 µs at 40 MHz) after CLK rises
and so is stable for about a half period (30-50 µs) before the fall; the PS/2 spec asks for at
least 5 µs after the rise and 5-25 µs before the fall, which a host sampling on the fall doesn't
need.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import EDGE_LAT, INF, QUANT, U
from . import ProtocolSpec

ERR = 0x100
PREP = 30   # cycles of the device's role block before its first RAW DELAY: its ROLE_IF and the
            # loop's BR before it, a POP and 12 ALUs (U each)


def frame(byte: int) -> int:
    """The 11-bit frame for `byte`, LSB first on the wire: start 0, data, odd parity, stop 1."""
    parity = 1 ^ (bin(byte).count("1") & 1)
    return byte << 1 | parity << 9 | 1 << 10


def resync_gap(half_cycles: int, timeout_halves: int = 4, tolerance_ppm: int = 20000) -> int:
    """The shortest `gap_cycles` after which a receiver out of step comes back: CLK, high for
    `half_cycles + gap_cycles` between frames, stays high past the timeout (`timeout_halves` half
    periods after the last rise, plus EDGE_LAT and QUANT) and the abort back to the start bit's
    COND FALL (4 cycles and abort_pc's role block, U), with the device and the receiver each at
    their end of the tolerance, and 2 cycles to spare."""
    t = timeout_halves * half_cycles
    drift = -(-2 * tolerance_ppm * t // 1_000_000)
    return t - half_cycles + EDGE_LAT + QUANT + 4 + U + drift + 2


def build(half_cycles: int = 1500, ldelay: int = 4, timeout_halves: int = 4, gap_cycles: int | None = None,
          tolerance_ppm: int = 20000) -> Description:
    """`timeout_halves`: a receiver that sees no CLK edge for that many half periods inside a
    frame aborts it and waits for the next start bit. `gap_cycles`: the device keeps CLK high that
    much longer than a half period between frames: 0, or at least `resync_gap()`, the default."""
    H = half_cycles
    if gap_cycles is None:
        gap_cycles = resync_gap(half_cycles, timeout_halves, tolerance_ppm)
    if timeout_halves < 2:
        raise ValueError("timeout_halves must be at least 2: from the start bit's rise to data bit 0's fall "
                         "is a half period and the device's own latency")
    least = resync_gap(half_cycles, timeout_halves, tolerance_ppm)
    if 0 < gap_cycles < least:
        raise ValueError(f"gap_cycles {gap_cycles}: CLK would stay high only just past the receivers' timeout before each "
                         f"start bit, so one out of step would miss every start bit; use 0 or at least {least}")
    d = Description("ps2", parties=("dev", "host"), tolerance_ppm=tolerance_ppm)
    data = d.line("data", "od", owner="dev", idle=1)
    clk = d.line("clk", "od", owner="dev", idle=1)
    lane = d.lane("L", data, clk=clk, cpol=1, cpha=0, ldelay=ldelay)
    # the start bit's fall: whenever the device's host gives it a byte (no maximum), and no
    # minimum, as it is where the receivers start again after an abort (isa §6 T5-abort)
    start = d.profile("START", nom=0, min=0, max=INF)
    setup = max(1, H // 2 - 4)                  # DATA low before the start bit's fall: H//2 - 2 with the RAW SET
    half = d.profile("HALF", nom=H, min=0, max=timeout_halves * H)
    d.abort_to("frame")
    d.label("frame")
    with d.only("dev"):
        d.pop("r0")
        d.alu("and", "r0", "r0", 0xFF)
        # r1 := the parity of r0's 8 bits, folded down to bit 0
        d.alu("shr", "r1", "r0", 4)
        d.alu("xor", "r1", "r1", "r0")
        d.alu("shr", "r2", "r1", 2)
        d.alu("xor", "r1", "r1", "r2")
        d.alu("shr", "r2", "r1", 1)
        d.alu("xor", "r1", "r1", "r2")
        d.alu("and", "r1", "r1", 1)
        # the bits after the start bit: data, odd parity (the even parity flipped), stop
        d.alu("xor", "r1", "r1", 1)
        d.alu("shl", "r1", "r1", 8)
        d.alu("or", "r1", "r1", "r0")
        d.alu("or", "r1", "r1", 1 << 9)
        # The gap, then the start bit: DATA low half a half period before CLK falls (PS/2's 5-25 µs
        # at its 30-50 µs halves), not for the whole gap. Both waits are the device's own, here,
        # so they hold after a POP that waited too: the fall then acts at once (START's nom is 0),
        # `H + gap_cycles` after the last frame or the POP. RAW DELAY n waits n cycles (a pair's
        # worth); PREP is the ~30 cycles above
        for n in (max(0, H + gap_cycles - setup - PREP), None, setup):
            if n is None:
                d.raw_set(data, 0)
            for k in range(0, n or 0, 4094):
                d.raw_delay(min(4094, n - k))
    d.cond("fall", clk, owner="dev", prof=start)
    with d.only("host", "mon"):
        d.raw_get("r7", data)                    # the start bit, read on CLK's fall
    d.cond("rise", clk, owner="dev", prof=half, abort=True)
    d.xfer(10, lane, owner="dev", prof=half, src="r1", dst="r3", abort=True)
    with d.only("host", "mon"):
        # r4 := the parity of the 9 data and parity bits: 1 if it is odd, as it should be
        d.alu("and", "r4", "r3", 0x1FF)
        d.alu("shr", "r5", "r4", 8)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 4)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 2)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 1)
        d.alu("xor", "r4", "r4", "r5")
        # r6 := ERR unless start = 0, stop = 1 and the parity is odd: bit 0 of
        # start | ~(stop & parity), moved up to bit 8
        d.alu("shr", "r6", "r3", 9)
        d.alu("and", "r6", "r6", "r4")
        d.alu("xor", "r6", "r6", 1)
        d.alu("or", "r6", "r6", "r7")
        d.alu("and", "r6", "r6", 1)
        d.alu("shl", "r6", "r6", 8)
        d.alu("and", "r5", "r3", 0xFF)
        d.alu("or", "r5", "r5", "r6")
        d.push("r5")
    d.br("frame")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"dev": [rng.randrange(256) for _ in range(n)], "host": []}


SPEC = ProtocolSpec(
    name="ps2",
    build=build,
    # 1500 is a 13.3 kHz clock at 40 MHz; 1200 and 2000 are the spec's 16.7 and 10 kHz (2000's
    # start-bit high runs 2 cycles over the 50 µs)
    defaults=dict(half_cycles=1500, ldelay=4, timeout_halves=4, gap_cycles=None, tolerance_ppm=20000),
    space=dict(half_cycles=[49, 1200, 1500, 2000], ldelay=[0, 4, 15], timeout_halves=[2, 4, 8],
               gap_cycles=[0, 20000], tolerance_ppm=[0, 20000]),
    payload=payload,
)
