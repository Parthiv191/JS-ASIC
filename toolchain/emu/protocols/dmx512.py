"""DMX512: a lighting console (`ctl`) sending packets to a fixture (`dev`) at 250 kbit/s.

A packet is a BREAK (the line low for at least 88 µs; this sends 176 µs), a MARK AFTER BREAK (high
for at least 8 µs; this sends 12 µs), the start code (0 for dimmer data), then `slots` slots. Each
code and slot is a UART 8N2 frame: a start bit, 8 data bits LSB first, two stop bits. Times are in
bits of `bit_cycles` cycles (160: 4 µs at the 40 MHz sign-off clock).

- The console's host pushes the `slots` values of each packet. The console takes slot 1's before
  the BREAK, so with no data it starts no packet, and each later one after the slot before it, so
  a slow host only stretches the mark between slots, which DMX allows (up to 1 s). A POP stall
  ends at the console's own edge (isa §6 T5-stall).
- A fixture and a monitor push only the slots in their window, channels `first` to
  `first + count - 1` (channel 1 is the first slot after the start code), and only from a packet
  whose start code is `start_code`, as a dimmer does with its start address.
- They log EARLY for a BREAK shorter than 88 µs or a MARK AFTER BREAK shorter than 8 µs, and
  LEVEL for a low stop bit.

Limits: the receivers count slots and don't resynchronize on a BREAK. They must start in step
with the console (before a packet's BREAK) and see exactly `slots` slots in every packet. A
packet of another length (fewer slots, which E1.11 allows, or an RDM packet's 24-257), or a
fixture started mid-packet, puts them out of step for good: they push nothing, or wrong values
once a 0 slot is taken for a start code. So a fixture follows a console that sends packets of
one length from before the fixture starts.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack


def build(bit_cycles: int = 160, slots: int = 8, first: int = 1, count: int = 4, start_code: int = 0,
          tolerance_ppm: int = 20000, break_bits: int = 44, mab_bits: int = 3) -> Description:
    """`break_bits` and `mab_bits` are what the console sends (176 µs and 12 µs): tests use
    shorter ones for a console out of spec. The receivers accept 22 bits (88 µs) and 2 (8 µs)."""
    if not 1 <= slots <= 512 or not 1 <= first <= slots or not 1 <= count <= slots - first + 1:
        raise ValueError(f"need 1 <= first <= first + count - 1 <= slots <= 512, got {first}, {count}, {slots}")
    P = bit_cycles
    s = slack(P, tolerance_ppm)
    d = Description("dmx512", parties=("ctl", "dev"), tolerance_ppm=tolerance_ppm)
    line = d.line("line", owner="ctl", idle=1)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    stop = d.profile("STOP", nom=2 * P)
    brk = d.profile("BREAK", nom=break_bits * P, min=min(22, break_bits) * P, max=INF)
    mab = d.profile("MAB", nom=mab_bits * P, min=min(2, mab_bits) * P, max=INF)

    def frame(fall) -> None:
        """One 8N2 frame from the console's r0; every role reads it into r3."""
        d.cond("fall", line, owner="ctl", prof=fall)
        d.hold(line, 0, owner="ctl", prof=bit)
        d.xfer(8, line, owner="ctl", prof=bit, src="r0", dst="r3", check=True)
        d.hold(line, 1, owner="ctl", prof=stop)

    d.label("packet")
    with d.only("ctl"):
        d.pop("r6")                                   # slot 1's value: with no data, no packet starts
    d.cond("fall", line, owner="ctl")                 # the BREAK starts, any time after the last slot
    d.cond("rise", line, owner="ctl", prof=brk)
    with d.only("ctl"):
        d.li("r0", start_code)
    frame(mab)                                        # the start code, after the MARK AFTER BREAK
    with d.only("dev", "mon"):
        d.alu("ne", "r2", "r3", start_code)          # r2: not our start code, so push nothing
    d.li("r1", slots)
    d.label("slot")
    with d.only("ctl"):
        d.alu("or", "r0", "r6", 0)
    frame(None)
    with d.only("dev", "mon"):
        # push r3 if this slot's channel, slots - r1 + 1, is in the window and r2 is 0
        d.li("r4", slots)
        d.alu("sub", "r4", "r4", "r1")               # the slot's index from 0
        d.alu("lt", "r5", "r4", first - 1)
        d.alu("or", "r5", "r5", "r2")
        d.br("skip", cond="nz", reg="r5")
        d.alu("lt", "r5", "r4", first - 1 + count)
        d.br("skip", cond="z", reg="r5")
        d.push("r3")
    d.label("skip")
    d.alu("sub", "r1", "r1", 1)
    d.br("packet", cond="z", reg="r1")
    with d.only("ctl"):
        d.pop("r6")                                   # the next slot's value
    d.br("slot")
    return d


def payload(rng, n: int, slots: int = 8, **_) -> dict[str, list[int]]:
    return {"ctl": [rng.randrange(256) for _ in range(n * slots)], "dev": []}


def window(values: list[int], slots: int = 8, first: int = 1, count: int = 4, **_) -> list[int]:
    """What a fixture pushes for the slot values of whole packets."""
    out: list[int] = []
    for k in range(0, len(values), slots):
        out += values[k + first - 1:k + first - 1 + count]
    return out


SPEC = ProtocolSpec(
    name="dmx512",
    build=build,
    defaults=dict(bit_cycles=160, slots=8, first=1, count=4, start_code=0, tolerance_ppm=20000),
    space=dict(bit_cycles=[40, 160], slots=[1, 8, 512], first=[1], count=[1], start_code=[0, 0xCC],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
