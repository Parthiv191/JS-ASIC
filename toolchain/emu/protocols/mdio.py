"""MDIO (IEEE 802.3 Clause 22): an Ethernet PHY's management interface, one register read or
write per frame (`op`).

MDC is the station's (STA's) clock, push-pull, idling low; MDIO is one open-drain line both
drive. A frame, MSB first in each field: 32 preamble 1s, ST 01, OP (10 read, 01 write), the
5-bit PHY address, the 5-bit register, a 2-bit turnaround, 16 data bits. Whoever drives a bit
launches it just after MDC rises (`ldelay` cycles), and a real device samples it on the next
rise; the library samples it on the fall between: a cpol 0, cpha 1 lane on (MDIO, MDC), for both
directions.

- **Read:** the STA's host pushes the 14 header bits (`read_header`). After them the PHY takes
  the turnaround: released, then 0, then the register's 16 bits.
- **Write:** the STA's host pushes the header with its turnaround (10), 16 bits
  (`write_header`), then the data word. The STA takes both with POPs before the preamble, which
  it clocks, so a stall ends at its own first edge (isa §6 T5-stall).
- The PHY answers only its own address (`phy`). Its register value is compiled into the image
  (`value`), as `i2c_reg`'s values are: a PHY can't POP in time for a clock it doesn't drive. A
  PHY that isn't addressed, or no PHY at all, leaves MDIO released, so the STA reads 0xFFFF, as
  on a real bus.

What each party pushes into RX: the STA the word it read (read); the PHY, when addressed, the
register number, then (write) the data; a monitor the header word, then the data.

Limits: the PHY serves `value` for any register and keeps no written value; there's no Clause 45
(indirect, 16-bit register addresses) and no preamble suppression.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ST, OP_READ, OP_WRITE, TA_WRITE = 0b01, 0b10, 0b01, 0b10


def read_header(phy: int, reg: int) -> int:
    """The 14 bits a read sends before the turnaround: ST, OP, PHY address, register."""
    return ST << 12 | OP_READ << 10 | (phy & 0x1F) << 5 | (reg & 0x1F)


def write_header(phy: int, reg: int) -> int:
    """The 16 bits a write sends before its data: ST, OP, PHY address, register, turnaround."""
    return (ST << 12 | OP_WRITE << 10 | (phy & 0x1F) << 5 | (reg & 0x1F)) << 2 | TA_WRITE


def build(op: str = "read", half_cycles: int = 25, phy: int = 1, value: int = 0x1622, ldelay: int = 2,
          tolerance_ppm: int = 20000) -> Description:
    if op not in ("read", "write"):
        raise ValueError(f"op is 'read' or 'write', not {op!r}")
    if not 0 <= phy < 32 or not 0 <= value < 1 << 16:
        raise ValueError("a PHY address is 5 bits and a register value 16")
    H = half_cycles
    d = Description(f"mdio_{op}", parties=("sta", "phy"), tolerance_ppm=tolerance_ppm)
    mdc = d.line("mdc", owner="sta", idle=0)
    mdio = d.line("mdio", "od", owner="shared", idle=1)
    lane = d.lane("L", mdio, clk=mdc, cpol=0, cpha=1, ldelay=ldelay)
    half = d.profile("HALF", nom=H, min=0, max=INF)

    d.label("frame")
    with d.only("sta"):
        d.pop("r0")                       # the header
        if op == "write":
            d.pop("r1")                   # the data
    if op == "read":
        with d.only("phy"):
            d.li("r7", value)
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    if op == "read":
        d.xfer(14, lane, owner="sta", prof=half, src="r0", dst="r2", msb_first=True)
        with d.only("phy"):
            # r3 := 1 if this read is for this PHY; r4 := its complement; r5 := the turnaround
            # (10, or 11 released); r6 := the data (the value, or 0xFFFF released)
            d.alu("shr", "r3", "r2", 5)
            d.alu("eq", "r3", "r3", (ST << 2 | OP_READ) << 5 | phy)
            d.alu("xor", "r4", "r3", 1)
            d.alu("or", "r5", "r4", 0b10)
            d.li("r6", 0)
            d.alu("sub", "r6", "r6", "r4")
            d.alu("or", "r6", "r6", "r7")
        with d.only("mon"):
            d.push("r2")
        d.xfer(2, lane, owner="phy", prof=half, src="r5", msb_first=True)
        d.xfer(16, lane, owner="phy", prof=half, src="r6", dst="fifo", msb_first=True)
        with d.only("phy"):
            d.br("served", cond="z", reg="r3")   # not this PHY: push nothing
            d.alu("and", "r2", "r2", 0x1F)
            d.push("r2")
        d.label("served")
    else:
        d.xfer(16, lane, owner="sta", prof=half, src="r0", dst="r2", msb_first=True)
        with d.only("phy"):
            d.alu("shr", "r4", "r2", 7)
            d.alu("eq", "r4", "r4", (ST << 2 | OP_WRITE) << 5 | phy)
        d.xfer(16, lane, owner="sta", prof=half, src="r1", dst="r3", msb_first=True)
        with d.only("phy"):
            d.br("written", cond="z", reg="r4")  # not this PHY: push nothing
            d.alu("shr", "r2", "r2", 2)
            d.alu("and", "r2", "r2", 0x1F)
            d.push("r2")
            d.push("r3")
        d.label("written")
        with d.only("mon"):
            d.push("r2")
            d.push("r3")
    d.br("frame")
    return d


def payload(rng, n: int, op: str = "read", phy: int = 1, **_) -> dict[str, list[int]]:
    sta: list[int] = []
    for _ in range(n):
        reg = rng.randrange(32)
        sta += [read_header(phy, reg)] if op == "read" else [write_header(phy, reg), rng.randrange(1 << 16)]
    return {"sta": sta, "phy": []}


SPEC = ProtocolSpec(
    name="mdio",
    build=build,
    # 25 is an 800 kHz MDC at 40 MHz (Clause 22 allows up to 2.5 MHz); at 2% the compiler accepts
    # 21 and up, as the PHY decodes the header between two XFERs
    defaults=dict(op="read", half_cycles=25, phy=1, value=0x1622, ldelay=2, tolerance_ppm=20000),
    space=dict(op=["read", "write"], half_cycles=[21, 50, 200], phy=[0, 1, 31], ldelay=[0, 2, 12],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
