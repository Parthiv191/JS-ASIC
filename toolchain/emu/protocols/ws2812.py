"""WS2812 ("NeoPixel"): a controller sending colours to a chain of LEDs on one wire.

DIN is a push-pull line the controller drives; it idles low. Each bit starts with a rising edge;
a 0 is high for `t0h` cycles, a 1 for `t1h`, and the bit lasts `period`. At the 40 MHz sign-off
clock the defaults (12, 28, 50) give 300/950 ns for a 0 and 700/550 ns for a 1, a 1.25 µs bit:
inside WS2812B's 0.4/0.85 and 0.8/0.45 µs (±150 ns) and SK6812's 0.3/0.9 and 0.6/0.6 µs (±150 ns).
A frame is `leds` × 3 bytes (green, red, blue), each MSB first, after DIN low for `reset` cycles
(default 12000, 300 µs: WS2812B-V5 and newer parts latch after 280 µs, the datasheets say 50 µs,
and older parts already latch after a low of 6-10 µs).

- The controller's host pushes the bytes. The controller takes each with a POP before its first
  bit, so a POP stall ends at the controller's own rising edge (isa §6 T5-stall).
- Every bit starts with a COND RISE, so the LED and a monitor re-anchor on each bit, then one
  XFER from ONES of `t0h + t1h` cycles, which they sample at its middle, `(t0h + t1h) / 2` cycles
  after the rise (20, 500 ns at 40 MHz): one sample decides the bit, as in a real LED. The
  controller shapes the bit in its role block, which nobody follows: RAW DELAYs and a RAW SET 0
  at `t0h` for a 0, at `t1h` for a 1 (so both are even: RAW DELAY counts in pairs of cycles). The
  LED and a monitor push each byte and wait for the next rise about 8 cycles after their sample
  (12 after a byte's last bit), so a controller's bits and bytes may come back to back.
- So at 40 MHz the LED and a monitor decode a 0 high for up to about 485 ns and a 1 for 535 ns or
  more, in bits of 875 ns or longer: WS2812B's nominal timings and its 650 ns corner, the
  original WS2812's, SK6812's, WS2812B-V5's 580 ns 1, FastLED's and the RP2040 PIO driver's
  (also 3% fast), and the SPI encodings (tests/test_ws2812.py builds each controller's waveform
  apart from the library). Not a 0 high for 500-550 ns, which WS2812B allows, or a 1 high for
  450-535 ns, which SK6812 allows (move the sample with `t0h` and `t1h` for such a controller),
  or bits shorter than 875 ns, as WS2812B-V5's shortest 0 (220/580 ns) is; and 875 ns bits only
  with `leds` matching the chain (a receiver whose count ends mid-stream needs about 1.05 µs).
- The controller's 1 is low for 550 ns, under the 580 ns some WS2812B-V5 tables give: a longer
  `period` (52, 1.3 µs) meets it.
- Inside a byte the next rise must come within `max_low` cycles (default 200, 5 µs) of the bit's
  end: a longer low is a reset, so the LED and a monitor log TIMEOUT and abort to the frame's
  start. A monitor started mid-frame lines up again at the next reset inside a byte.

A host that lets TX run dry mid-frame stretches a low between bytes: an older strip latches a
partial frame after 6-10 µs, a newer one after 280 µs, and the rest of the frame lands on the first
LEDs. Limits: a real LED takes its own 24 bits and passes the rest on (DOUT); the LED party here
receives the whole frame, like a monitor, and has no DOUT. The receivers count bytes from their
start: a reset between bytes in the middle of their count isn't seen.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec


def build(t0h: int = 12, t1h: int = 28, period: int = 50, leds: int = 1, reset: int = 12000,
          max_low: int = 200, tolerance_ppm: int = 20000) -> Description:
    if t0h % 2 or t1h % 2 or not 8 <= t0h or t1h < t0h + 4 or period < t0h + t1h:
        # the sample, (t0h + t1h) / 2 after the rise, needs 2 cycles or more on each side, for 2%
        # drift and a cycle of quantization: t0h 16, t1h 18 compiles and misreads at 2% (the review)
        raise ValueError("WS2812 needs even t0h >= 8 and t1h >= t0h + 4 (RAW DELAY counts in pairs of "
                         "cycles), and period >= t0h + t1h")
    if not 1 <= 3 * leds <= 0xFFFF:
        raise ValueError(f"leds {leds}: 1..21845 (the byte count, 3 per LED, is 16 bits; 0 would wrap)")
    d = Description("ws2812", parties=("ctl", "led"), tolerance_ppm=tolerance_ppm)
    din = d.line("din", owner="ctl", idle=0)
    # One XFER from the rise, sampled at its middle: the decision point, (t0h + t1h) / 2
    look = d.profile("LOOK", nom=t0h + t1h)
    # the low after it, to the next rise: a byte's first bit waits for the host's byte
    first = d.profile("FIRST", nom=period - t0h - t1h, min=0, max=INF)
    low = d.profile("LOW", nom=period - t0h - t1h, min=0, max=max_low)

    # Registers: r1 counts bytes in every role. The controller's byte is in r0 and the next bit
    # in r2's bit 0; the LED and a monitor shift the bits into r0, from r3 (the bit read). The
    # controller shapes each bit in its role block, which nobody follows: 8 cycles of fixed work
    # from the rise (the XFER's start, the block's entry, the branch) and two RAW DELAYs, so DIN
    # falls t0h cycles after the rise for a 0 and t1h for a 1.
    # The work at a byte's end is kept short, so the receivers are back for a byte's first rise
    # about as soon as for any other: the controller takes its next byte in its last bit's block,
    # and the byte count goes down at bit 6.
    with d.only("ctl"):
        d.pop("r0")                      # the first byte: with no data the controller sends nothing
        d.alu("shr", "r2", "r0", 7)
    d.abort_to("frame")
    d.label("frame")
    d.li("r1", 3 * leds)
    with d.only("ctl"):
        d.raw_set(din, 0)
        for k in range(0, reset, 4095):
            d.raw_delay(min(4095, reset - k))
    d.label("byte")
    for j in range(7, -1, -1):
        d.cond("rise", din, owner="ctl", prof=first if j == 7 else low, abort=j < 7)
        d.xfer(1, din, owner="ctl", prof=look, src="ones", dst="r3")
        with d.only("ctl"):
            if t0h > 8:
                d.raw_delay(t0h - 8)
            d.br(f"one_{j}", cond="nz", reg="r2")
            d.raw_set(din, 0)            # a 0 ends here
            d.label(f"one_{j}")
            d.raw_delay(t1h - t0h)
            d.raw_set(din, 0)
            if j > 0:
                d.alu("shr", "r2", "r0", j - 1)
                d.alu("and", "r2", "r2", 1)
            else:
                d.pop("r0")              # the next byte, maybe the next frame's: a stall is a low
                d.alu("shr", "r2", "r0", 7)
        with d.only("led", "mon"):
            if j == 7:
                d.alu("or", "r0", "r3", 0)
            else:
                d.alu("shl", "r0", "r0", 1)
                d.alu("or", "r0", "r0", "r3")
            if j == 0:
                d.push("r0")
        if j == 6:
            d.alu("sub", "r1", "r1", 1)
    d.br("byte", cond="nz", reg="r1")
    d.br("frame")
    return d


def payload(rng, n: int, leds: int = 1, **_) -> dict[str, list[int]]:
    return {"ctl": [rng.randrange(256) for _ in range(3 * leds * n)], "led": []}


SPEC = ProtocolSpec(
    name="ws2812",
    build=build,
    defaults=dict(t0h=12, t1h=28, period=50, leds=1, reset=12000, max_low=200, tolerance_ppm=20000),
    space=dict(t0h=[8, 12], t1h=[24, 28], period=[44, 50], leds=[1, 2, 8], reset=[200, 12000],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
