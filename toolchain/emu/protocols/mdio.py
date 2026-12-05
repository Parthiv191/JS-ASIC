"""MDIO (IEEE 802.3 Clause 22): an Ethernet PHY's management interface, register reads or writes
(`op`).

MDC is the station's (STA's) clock, push-pull, idling low; MDIO is one open-drain line both
drive. A frame, MSB first in each field: 32 preamble 1s, ST 01, OP (10 read, 01 write), the
5-bit PHY address, the 5-bit register, a 2-bit turnaround, 16 data bits: 64 MDC rises. Every
party samples MDIO on MDC's rise, as Clause 22 says, and whoever drives it changes it after the
fall: a cpol 0, cpha 0 lane on (MDIO, MDC), for both directions.

- The STA's host pushes the 14 bits before the turnaround (`header`: ST, OP, PHY address,
  register), then for a write the data word. The STA takes both with POPs before the preamble,
  which it clocks, so a stall ends at its own first edge (isa §6 T5-stall).
- **Read:** the PHY answers in the turnaround: released, then 0, then the register's 16 bits.
- **Write:** the STA sends the turnaround (1 0) and the data.
- The PHY answers only its own address (`phy`). Its register value is compiled into the image
  (`value`), as `i2c_reg`'s values are: a PHY can't POP in time for a clock it doesn't drive. A
  PHY that isn't addressed, or no PHY at all, leaves MDIO released, so the STA reads 0xFFFF, as
  on a real bus.

What each party pushes into RX: the STA the word it read (read); the PHY, when addressed, the
header, then (write) the data; a monitor the header, then the data.

Limits:
- One operation per image, as every party's steps are fixed: a branch on what MDIO carried
  isn't allowed outside a role block (isa §5 R2-branch: an open-drain line can differ from what
  was sent). A PHY built for reads leaves a write's frame alone and pushes nothing; one built for
  writes leaves MDIO released in a read, so the STA reads 0xFFFF.
- The PHY and a monitor count MDC rises from their start, 64 to a frame: they expect exactly 32
  preamble bits and no clocks between frames. A real PHY instead looks for ST after the preamble,
  so it also takes a longer one.
- Clause 22 has a PHY change MDIO within 300 ns of MDC's rise. The library PHY changes it after
  MDC falls, when it sees the fall (`EDGE_LAT` cycles, 75 ns at 40 MHz, or `ldelay` if longer), so
  it is in time for an STA that samples on the next rise, as Clause 22 and MAC hardware do. An STA
  that reads soon after the fall, as Linux's mdio-bitbang does, may read each bit one clock late
  and miss the turnaround's 0.
- The PHY serves `value` for every register and keeps no written value; there's no Clause 45
  (indirect, 16-bit register addresses).
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ST, OP_READ, OP_WRITE, TA_WRITE = 0b01, 0b10, 0b01, 0b10
OPS = {"read": OP_READ, "write": OP_WRITE}


def header(op: str, phy: int, reg: int) -> int:
    """The 14 bits a frame sends before the turnaround: ST, OP, PHY address, register."""
    return ST << 12 | OPS[op] << 10 | (phy & 0x1F) << 5 | (reg & 0x1F)


def read_header(phy: int, reg: int) -> int:
    return header("read", phy, reg)


def write_header(phy: int, reg: int) -> int:
    return header("write", phy, reg)


def build(op: str = "read", half_cycles: int = 25, phy: int = 1, value: int = 0x1622, ldelay: int = 2,
          tolerance_ppm: int = 20000) -> Description:
    if op not in OPS:
        raise ValueError(f"op is 'read' or 'write', not {op!r}")
    if not 0 <= phy < 32 or not 0 <= value < 1 << 16:
        raise ValueError("a PHY address is 5 bits and a register value 16")
    H = half_cycles
    d = Description(f"mdio_{op}", parties=("sta", "phy"), tolerance_ppm=tolerance_ppm)
    mdc = d.line("mdc", owner="sta", idle=0)
    mdio = d.line("mdio", "od", owner="shared", idle=1)
    lane = d.lane("L", mdio, clk=mdc, cpol=0, cpha=0, ldelay=ldelay)
    half = d.profile("HALF", nom=H, min=0, max=INF)
    mine = (ST << 2 | OPS[op]) << 5 | phy      # ST, OP and the PHY address of a frame for this PHY

    # Registers. The STA: r0 the header, r3 its top 9 bits, r1 the data to write, r7 the write's
    # turnaround. Every party: r2 the top 9 bits read back, r5 the register read back, r6 the
    # data. The PHY: r4 1 when the frame isn't for it, r7 its register value, r3 its turnaround
    # in a read. A data owner's first bit goes out at its step's start (cpha 0), so the PHY's
    # work is spread over the gaps between the XFERs before its own.
    with d.only("phy"):
        d.li("r7", value)
    d.label("frame")
    with d.only("sta"):
        d.pop("r0")
        if op == "write":
            d.pop("r1")
            d.li("r7", TA_WRITE)
        d.alu("shr", "r3", "r0", 5)
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    d.xfer(9, lane, owner="sta", prof=half, src="r3", dst="r2", msb_first=True)   # ST, OP, PHY
    with d.only("phy"):
        d.alu("eq", "r4", "r2", mine)
        d.alu("xor", "r4", "r4", 1)
    d.xfer(5, lane, owner="sta", prof=half, src="r0", dst="r5", msb_first=True)   # register
    with d.only("mon") if op == "read" else d.only("phy", "mon"):
        d.alu("shl", "r2", "r2", 5)
        d.alu("or", "r2", "r2", "r5")              # r2 := the header
    if op == "read":
        with d.only("phy"):
            # the turnaround (Z 0, or Z Z: released) and the data (the value, or 0xFFFF released)
            d.alu("or", "r3", "r4", 0b10)
            d.li("r6", 0)
        with d.only("mon"):
            d.push("r2")
        d.xfer(2, lane, owner="phy", prof=half, src="r3", msb_first=True)
        with d.only("phy"):
            d.alu("sub", "r6", "r6", "r4")
            d.alu("or", "r6", "r6", "r7")
        d.xfer(16, lane, owner="phy", prof=half, src="r6", dst="fifo", msb_first=True)
        with d.only("phy"):
            d.br("served", cond="nz", reg="r4")     # not this PHY: push nothing
            d.alu("shl", "r2", "r2", 5)
            d.alu("or", "r2", "r2", "r5")
            d.push("r2")
        d.label("served")
    else:
        d.xfer(2, lane, owner="sta", prof=half, src="r7", msb_first=True)
        d.xfer(16, lane, owner="sta", prof=half, src="r1", dst="r6", msb_first=True)
        with d.only("phy"):
            d.br("written", cond="nz", reg="r4")    # not this PHY: push nothing
            d.push("r2")
            d.push("r6")
        d.label("written")
        with d.only("mon"):
            d.push("r2")
            d.push("r6")
    d.br("frame")
    return d


def payload(rng, n: int, op: str = "read", phy: int = 1, **_) -> dict[str, list[int]]:
    sta: list[int] = []
    for _ in range(n):
        reg = rng.randrange(32)
        sta += [header(op, phy, reg)] + ([rng.randrange(1 << 16)] if op == "write" else [])
    return {"sta": sta, "phy": []}


SPEC = ProtocolSpec(
    name="mdio",
    build=build,
    # 25 is an 800 kHz MDC at 40 MHz (Clause 22 allows up to 2.5 MHz)
    defaults=dict(op="read", half_cycles=25, phy=1, value=0x1622, ldelay=2, tolerance_ppm=20000),
    space=dict(op=["read", "write"], half_cycles=[25, 50, 200], phy=[0, 1, 31], ldelay=[0, 2, 12],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
