"""PS/2 device to host: a keyboard or mouse sending bytes (scan codes, mouse packets).

CLK and DATA are open-drain lines with pull-ups, and the device drives the clock. A frame is 11
bits, LSB first: a start bit (0), 8 data bits, odd parity, a stop bit (1). The device changes
DATA while CLK is high, and the host reads it on CLK's falling edge: a cpol 1, cpha 0 lane, with
`ldelay` cycles between CLK's rise and the next bit. A real device clocks at 10–16.7 kHz, a half
period of 30–50 µs (1200–2000 cycles at the 40 MHz sign-off clock).

- The device's host pushes the data bytes. The device takes each with a POP in its own role
  block, computes the odd parity there, and sends the frame from a register. The XFER's profile
  has no maximum, so the host and a monitor wait for the device's first falling edge however
  long its host takes (isa §6 T5-stall).
- The host and a monitor receive the 11 bits, check the start bit, the stop bit and the parity,
  and push the data byte into RX, with `ERR` (0x100, above any byte) added when a check fails.

Limits: the host never inhibits the clock or sends a command (host to device: the host pulls CLK
low, then DATA, and the device clocks the command in and ACKs it). The receivers count CLK's falls
and never resynchronize: one missed or stray edge (or a host that starts mid-frame, during a
keyboard's power-up 0xAA, say) misaligns every frame after it, each pushed with `ERR`. A real host
times out between bits instead. The device doesn't wait for CLK to be high for 50 µs before a
frame, or check for a host holding it low, so it suits hosts that only listen. DATA changes
`ldelay` cycles (at most 15, 0.375 µs at 40 MHz) after CLK rises and so is stable for about a half
period (30-50 µs) before the fall; the PS/2 spec asks for at least 5 µs after the rise and 5-25 µs
before the fall, which a host sampling on the fall doesn't need.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ERR = 0x100


def frame(byte: int) -> int:
    """The 11-bit frame for `byte`, LSB first on the wire: start 0, data, odd parity, stop 1."""
    parity = 1 ^ (bin(byte).count("1") & 1)
    return byte << 1 | parity << 9 | 1 << 10


def build(half_cycles: int = 1500, ldelay: int = 4, tolerance_ppm: int = 20000) -> Description:
    H = half_cycles
    d = Description("ps2", parties=("dev", "host"), tolerance_ppm=tolerance_ppm)
    data = d.line("data", "od", owner="dev", idle=1)
    clk = d.line("clk", "od", owner="dev", idle=1)
    lane = d.lane("L", data, clk=clk, cpol=1, cpha=0, ldelay=ldelay)
    half = d.profile("HALF", nom=H, min=0, max=INF)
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
        # the frame: odd parity is the even parity flipped
        d.alu("xor", "r1", "r1", 1)
        d.alu("shl", "r1", "r1", 9)
        d.alu("shl", "r2", "r0", 1)
        d.alu("or", "r1", "r1", "r2")
        d.alu("or", "r1", "r1", 1 << 10)
    d.xfer(11, lane, owner="dev", prof=half, src="r1", dst="r3")
    with d.only("host", "mon"):
        # r4 := the parity of the 9 data and parity bits: 1 if it is odd, as it should be
        d.alu("shr", "r4", "r3", 1)
        d.alu("and", "r4", "r4", 0x1FF)
        d.alu("shr", "r5", "r4", 8)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 4)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 2)
        d.alu("xor", "r4", "r4", "r5")
        d.alu("shr", "r5", "r4", 1)
        d.alu("xor", "r4", "r4", "r5")
        # r6 := ERR unless start = 0, stop = 1 and the parity is odd: bit 0 of
        # start | ~stop | ~parity, moved up to bit 8
        d.alu("shr", "r6", "r3", 10)
        d.alu("and", "r6", "r6", "r4")
        d.alu("xor", "r6", "r6", 1)
        d.alu("or", "r6", "r6", "r3")
        d.alu("and", "r6", "r6", 1)
        d.alu("shl", "r6", "r6", 8)
        d.alu("shr", "r5", "r3", 1)
        d.alu("and", "r5", "r5", 0xFF)
        d.alu("or", "r5", "r5", "r6")
        d.push("r5")
    d.br("frame")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"dev": [rng.randrange(256) for _ in range(n)], "host": []}


SPEC = ProtocolSpec(
    name="ps2",
    build=build,
    # 1500 is a 13.3 kHz clock at 40 MHz; 1200 and 2000 are the spec's 16.7 and 10 kHz
    defaults=dict(half_cycles=1500, ldelay=4, tolerance_ppm=20000),
    space=dict(half_cycles=[49, 1200, 1500, 2000], ldelay=[0, 4, 15], tolerance_ppm=[0, 20000]),
    payload=payload,
)
