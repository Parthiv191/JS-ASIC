"""HD44780 character LCD, 4-bit bus, write only: a controller sending commands and characters.

RS, E and D4-D7 are push-pull lines the controller drives; RW is tied low on the board. Each byte
goes as two nibbles, the high one first: the controller sets RS and D4-D7, raises E, and drops it
`pulse` cycles later; the LCD latches the nibble as E falls. At the 40 MHz sign-off clock the
defaults are E high for 500 ns (the datasheet asks 450 ns), 1.6 µs low between a byte's nibbles,
and 40 µs from one byte to the next (most commands take 37 µs).

- The controller's host pushes `(RS << 8) | byte` words: RS 0 for a command, 1 for a character.
  The controller takes each with a POP, sets the lines with RAW SET in its own role block
  (a branch per bit, isa §5 R3-raw-drive), and makes E's edges with COND RISE and FALL, so a POP
  stall ends at its own rising edge (isa §6 T5-stall).
- The LCD and a monitor read RS and D4-D7 with RAW GET while E is high (the lines are steady from
  before the rise until after the fall), and push the same `(RS << 8) | byte` word.

Limits: write only, so the controller never reads the busy flag; it keeps to fixed times instead.
Clear display and return home take 1.52 ms, longer than `gap`: the host pushes the next word only
after that time. The 4-bit start-up (three 0x3 nibbles, then 0x2) can go as the commands 0x33 and
0x32, as many drivers send it, with the waits it needs left to the host as well.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

RS = 0x100


def build(pulse: int = 20, nibble: int = 64, gap: int = 1600, tolerance_ppm: int = 20000) -> Description:
    d = Description("hd44780", parties=("ctl", "lcd"), tolerance_ppm=tolerance_ppm)
    rs = d.line("rs", owner="ctl", idle=0)
    e = d.line("e", owner="ctl", idle=0)
    data = [d.line(f"d{k}", owner="ctl", idle=0) for k in (4, 5, 6, 7)]
    gap_p = d.profile("GAP", nom=gap, min=0, max=INF)
    nib_p = d.profile("NIB", nom=nibble, min=0, max=INF)
    pulse_p = d.profile("PULSE", nom=pulse, min=0, max=INF)

    def ctl_set(lines_bits: list) -> None:
        """Set each line to its bit of the word in r0, in the controller's role block."""
        with d.only("ctl"):
            for line, bit in lines_bits:
                d.alu("and", "r2", "r0", 1 << bit)
                d.br(f"{line.name}_{bit}_0", cond="z", reg="r2")
                d.raw_set(line, 1)
                d.br(f"{line.name}_{bit}_set")
                d.label(f"{line.name}_{bit}_0")
                d.raw_set(line, 0)
                d.label(f"{line.name}_{bit}_set")   # the next line's AND, or the block's exit

    high = [(rs, 8)] + [(data[k], 4 + k) for k in (3, 2, 1, 0)]
    low = [(data[k], k) for k in (3, 2, 1, 0)]

    d.label("frame")
    with d.only("ctl"):
        d.pop("r0")
    ctl_set(high)
    d.cond("rise", e, owner="ctl", prof=gap_p)
    with d.only("lcd", "mon"):
        for reg, (line, _) in zip(("r1", "r2", "r3", "r4", "r5"), high):
            d.raw_get(reg, line)
    d.cond("fall", e, owner="ctl", prof=pulse_p)
    ctl_set(low)
    with d.only("lcd", "mon"):
        d.alu("shl", "r0", "r1", 8)
        for reg, (_, bit) in zip(("r2", "r3", "r4", "r5"), high[1:]):
            d.alu("shl", reg, reg, bit)
            d.alu("or", "r0", "r0", reg)
    d.cond("rise", e, owner="ctl", prof=nib_p)
    with d.only("lcd", "mon"):
        for reg, (line, _) in zip(("r2", "r3", "r4", "r5"), low):
            d.raw_get(reg, line)
    d.cond("fall", e, owner="ctl", prof=pulse_p)
    with d.only("lcd", "mon"):
        for reg, (_, bit) in zip(("r2", "r3", "r4", "r5"), low):
            if bit:
                d.alu("shl", reg, reg, bit)
            d.alu("or", "r0", "r0", reg)
        d.push("r0")
    d.br("frame")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    """A command, then characters."""
    words = [0x01 if i == 0 else RS | rng.randrange(0x20, 0x7F) for i in range(n)]
    return {"ctl": words, "lcd": []}


SPEC = ProtocolSpec(
    name="hd44780",
    build=build,
    defaults=dict(pulse=20, nibble=64, gap=1600, tolerance_ppm=20000),
    space=dict(pulse=[15, 20, 40], nibble=[64, 200], gap=[1600, 4000], tolerance_ppm=[0, 20000]),
    payload=payload,
)
