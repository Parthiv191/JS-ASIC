"""WS2812 ("NeoPixel"): a controller sending colours to a chain of LEDs on one wire.

DIN is a push-pull line the controller drives; it idles low. Each bit is three sub-bits of
`cycles` cycles from a rising edge: high, the bit, low. So a 0 is high for one sub-bit and low
for two, and a 1 high for two and low for one. At the 40 MHz sign-off clock the default 17 cycles
gives 425 ns and 850 ns, inside the datasheet's 0.4/0.85 µs and 0.8/0.45 µs, ±150 ns. A frame is
`leds` × 3 bytes (green, red, blue), each MSB first, and starts with DIN low for `reset` cycles
(default 12000, 300 µs: the newer parts latch after 280 µs, the older ones after 50 µs).

- The controller's host pushes the bytes. The controller takes each with a POP before its first
  bit, so a POP stall ends at the controller's own rising edge (isa §6 T5-stall).
- Every bit starts with a COND RISE, so the LED and a monitor re-anchor on each bit, and ends with
  a sub-bit from ZERO, so the compiler knows DIN is low before the next rise (isa §5 R2-edge).
  The LED and a monitor read the bit's middle sub-bit and push each byte.
- A byte's first bit comes `BYTE_GAP` (4) cycles later than the others, for the byte loop: only
  the high times carry data, and a low up to several µs is safe.

A host that lets TX run dry mid-frame stretches a low: past 50–280 µs the LEDs take it as the
reset and latch a partial frame, and the rest of the frame lands on the first LEDs. Limits: a real
LED takes its own 24 bits and passes the rest on (DOUT); the LED party here receives the whole
frame, like a monitor, and has no DOUT.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

BYTE_GAP = 4   # extra low cycles before each byte: 525 ns for a 1's low at 40 MHz, under 600


def build(cycles: int = 17, leds: int = 1, reset: int = 12000, tolerance_ppm: int = 20000) -> Description:
    d = Description("ws2812", parties=("ctl", "led"), tolerance_ppm=tolerance_ppm)
    din = d.line("din", owner="ctl", idle=0)
    rst = d.profile("RESET", nom=reset)
    rise = d.profile("RISE", nom=0, min=0, max=INF)   # right after the last sub-bit; the others wait
    # a byte's first rise comes BYTE_GAP cycles later: the byte loop and the POP need the time
    rise1 = d.profile("RISE1", nom=BYTE_GAP, min=0, max=INF)
    sub = d.profile("SUB", nom=cycles)

    def ctl_bit_value(j: int) -> None:
        """r2 := 0b{bit j}1: the high sub-bit, then bit j of the byte in r0."""
        with d.only("ctl"):
            if j >= 1:
                d.alu("shr", "r2", "r0", j - 1)
            else:
                d.alu("shl", "r2", "r0", 1)
            d.alu("and", "r2", "r2", 2)
            d.alu("or", "r2", "r2", 1)

    # Registers: r1 counts bytes in every role. The controller's byte is in r0 and its next two
    # sub-bits in r2; the LED and a monitor shift the bits into r0, from r3 (the sub-bits read).
    # Each window between steps is short (a sub-bit at most), so the work is spread out: the
    # controller works out bit j - 1 while the others decode bit j, between its two XFERs.
    d.label("frame")
    d.hold(din, 0, owner="ctl", prof=rst)
    d.li("r1", 3 * leds)
    d.label("byte")
    with d.only("ctl"):
        d.pop("r0")
    ctl_bit_value(7)
    for j in range(7, -1, -1):
        d.cond("rise", din, owner="ctl", prof=rise1 if j == 7 else rise)
        d.xfer(2, din, owner="ctl", prof=sub, src="r2", dst="r3")
        with d.only("led", "mon"):
            if j == 7:
                d.alu("shr", "r0", "r3", 1)
            else:
                d.alu("shr", "r4", "r3", 1)
                d.alu("shl", "r0", "r0", 1)
                d.alu("or", "r0", "r0", "r4")
            if j == 0:
                d.push("r0")
        if j > 0:
            ctl_bit_value(j - 1)
        d.xfer(1, din, owner="ctl", prof=sub, src="zero")
    d.alu("sub", "r1", "r1", 1)
    d.br("byte", cond="nz", reg="r1")
    d.br("frame")
    return d


def payload(rng, n: int, leds: int = 1, **_) -> dict[str, list[int]]:
    return {"ctl": [rng.randrange(256) for _ in range(3 * leds * n)], "led": []}


SPEC = ProtocolSpec(
    name="ws2812",
    build=build,
    defaults=dict(cycles=17, leds=1, reset=12000, tolerance_ppm=20000),
    space=dict(cycles=[13, 17, 20], leds=[1, 2, 8], reset=[200, 12000], tolerance_ppm=[0, 20000]),
    payload=payload,
)
