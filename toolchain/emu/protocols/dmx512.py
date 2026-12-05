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
- They log EARLY for a BREAK shorter than 88 µs or a MARK AFTER BREAK shorter than 8 µs.

Resynchronizing, as a UART-based receiver does on a BREAK:
- Each slot's stop bit is followed with ABORT. A BREAK that comes while the receivers wait for a
  slot (a packet shorter than `slots`, which E1.11 allows, an RDM packet, or a fixture started
  mid-packet) is low there: they log LEVEL and ABORT, wait for the line to rise, and go on with
  the MARK AFTER BREAK and the start code.
- They measure each low they take for a BREAK (COND meas): from its fall it must last 10 bits,
  longer than any slot's low (9 bits, a 0x00 slot); after a low stop bit, one more bit. A shorter
  one was a slot's start bit (a packet longer than `slots`, where they wait for a BREAK while
  slots go by) or a framing error's glitch: they push nothing until the next BREAK, rather than
  take a slot that reads `start_code` (a 0, often) for one.
- So a packet of another length, or a start mid-packet, costs at most the packet it happens in.

Limits: a framing error (a low stop bit that isn't a BREAK) drops the rest of its packet, where a
receiver counting slots kept the others. A packet longer than `slots` logs EARLY each time, for
the slot taken for a BREAK. The receivers push the window of each packet as it arrives, and can't
take back a packet that a BREAK cuts short.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack


def below(d: Description, r: str, least: int) -> None:
    """r := 1 if r < least, else 0. An immediate has 12 bits, so a larger `least` compares r and it
    shifted right alike (a cycle or so of rounding)."""
    k = max(0, least.bit_length() - 12)
    if k:
        d.alu("shr", r, r, k)
    d.alu("lt", r, r, least >> k)


def build(bit_cycles: int = 160, slots: int = 8, first: int = 1, count: int = 4, start_code: int = 0,
          tolerance_ppm: int = 20000, break_bits: int = 44, mab_bits: int = 3, b2b_bits: int = 301) -> Description:
    """`break_bits` and `mab_bits` are what the console sends (176 µs and 12 µs): tests use
    shorter ones for a console out of spec. `b2b_bits`: the least BREAK to BREAK the console
    keeps, in bits (E1.11's 1204 µs; until 12-04 there was none, and the held-out oracle flagged
    an 8-slot packet's 584 µs). The receivers log EARLY below 22 bits (88 µs) and 2
    (8 µs), and take a low of 10 bits or more for a BREAK."""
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
    brk_rest = d.profile("BREAK_REST", nom=break_bits * P, min=0, max=INF)
    # E1.11 has a transmitter's BREAK-to-BREAK at least 1204 µs (301 bits): a short packet gets a
    # MARK BEFORE BREAK to make it up; the receivers take any (no minimum, no maximum)
    pad = max(0, b2b_bits - (break_bits + mab_bits + 11 * (slots + 1))) * P
    mbb = d.profile("MBB", nom=min(pad, 0xFFFF), min=0, max=INF)
    # What a receiver takes for a BREAK, as a UART does: a low longer than any frame's (9 bits, a
    # 0x00 slot's start and data bits), so 10 bits from the fall; or, after a low stop bit, a low
    # that lasts another bit (a framing error's glitch ends sooner). Shorter than 88 µs logs EARLY.
    brk_least = 10 * P - s
    rest_least = P - s

    def frame(fall) -> None:
        """One 8N2 frame from the console's r0; every role reads it into r3."""
        d.cond("fall", line, owner="ctl", prof=fall)
        d.hold(line, 0, owner="ctl", prof=bit)
        d.xfer(8, line, owner="ctl", prof=bit, src="r0", dst="r3", check=True)
        # a low stop bit is a BREAK (or a framing error): with ABORT the receivers go to `resync`
        d.hold(line, 1, owner="ctl", prof=stop, abort=True)

    d.abort_to("resync")
    d.label("packet")
    with d.only("ctl"):
        if pad > 0xFFFF:
            # what the profile can't hold: from the last stop bit's start (its HOLD ends there),
            # so its 2 bits count too; RAW DELAY n waits n cycles
            for k in range(0, 2 * P + pad, 4094):
                d.raw_delay(min(4094, 2 * P + pad - k))
        d.pop("r6")                                   # slot 1's value: with no data, no packet starts
    d.cond("fall", line, owner="ctl", prof=mbb)       # the BREAK starts, padded to BREAK-to-BREAK
    d.cond("rise", line, owner="ctl", prof=brk, meas="r7")
    with d.only("dev", "mon"):
        below(d, "r7", brk_least)                    # r7: low too short for a BREAK
    d.br("mab")
    # A receiver that found a low stop bit waits here for the line to rise: no minimum, as it comes
    # in partway (isa §6 T5-abort). A BREAK has more than `rest_least` left by then; a shorter low
    # was a framing error, and r7 makes the packet after it push nothing.
    d.label("resync")
    d.cond("rise", line, owner="ctl", prof=brk_rest, meas="r7")
    with d.only("dev", "mon"):
        below(d, "r7", rest_least)
    d.label("mab")
    with d.only("ctl"):
        d.li("r0", start_code)
    frame(mab)                                        # the start code, after the MARK AFTER BREAK
    with d.only("dev", "mon"):
        d.alu("ne", "r2", "r3", start_code)          # r2: not our start code, or no BREAK before
        d.alu("or", "r2", "r2", "r7")                # it, so push nothing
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
