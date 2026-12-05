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
  so it also takes a longer one. Linux's mdio-bitbang clocks once more after a write: at its
  250 ns that clock comes while the PHY is still finishing the frame and goes uncounted, which is
  luck, not design; at 10 kHz it is counted (tests/test_heldout.py).
- Clause 22 has a PHY change MDIO within 300 ns of MDC's rise. The library PHY changes it after
  MDC falls, when it sees the fall (`EDGE_LAT` cycles, 75 ns at 40 MHz, or `ldelay` if longer), so
  it is in time for an STA that samples on the next rise, as Clause 22 and MAC hardware do. An STA
  that reads soon after the fall, as Linux's mdio-bitbang does, may read each bit one clock late
  and miss the turnaround's 0.
- Speed: the PHY needs MDC low for 8 cycles (200 ns at 40 MHz), which is a MAC's 2.5 MHz with
  even halves and no margin: Clause 22 also allows a 160 ns low with a 240 ns high, which loses a
  bit, as does a MAC running a little fast. Its work between the STA's XFERs fits that low half:
  it works out the turnaround and the data before the register's and the turnaround's XFERs, and
  every party's pushes wait for the frame's end, for which MDC stays low 450 ns from a read
  frame's last fall to the next frame's first rise, 400 ns after a write (MAC hardware stops it
  between frames; tests/test_heldout.py).
  With this library's STA, which clocks frames back to back, a read needs `half_cycles` 19
  (1.05 MHz) and a write 17.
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
    # data. The PHY: r4 1 when the frame is for it, r7 its register value, r3 its turnaround
    # in a read. A follower's XFER ends when it sees MDC fall after its last bit, and the next one
    # has to start before the next rise; a data owner's first bit goes out at its step's start
    # (cpha 0). Against an STA whose clock runs on regardless (a MAC's), that leaves the PHY one
    # low half between XFERs: three instructions at 2.5 MHz before the register's and the
    # turnaround's XFERs (a ROLE_IF and two ALUs each), none between the turnaround and the data,
    # and every push at the frame's end.
    def sta_takes(read: str | None = None) -> None:
        """The STA pushes the word it read (`read`), then takes the next frame's words: the last
        block of a frame, so that the STA, which clocks the next frame, gets to it last."""
        with d.only("sta"):
            if read:
                d.push(read)
            d.pop("r0")
            if op == "write":
                d.pop("r1")
                d.li("r7", TA_WRITE)
            d.alu("shr", "r3", "r0", 5)

    with d.only("phy"):
        d.li("r7", value)
    sta_takes()
    d.label("frame")
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    d.xfer(16, lane, owner="sta", prof=half, src="ones")
    d.xfer(9, lane, owner="sta", prof=half, src="r3", dst="r2", msb_first=True)   # ST, OP, PHY
    with d.only("phy"):
        d.alu("eq", "r4", "r2", mine)
        if op == "read":
            d.alu("xor", "r3", "r4", 0b11)         # the turnaround: Z 0 for this PHY, else Z Z (released)
    d.xfer(5, lane, owner="sta", prof=half, src="r0", dst="r5", msb_first=True)   # register
    if op == "read":
        with d.only("phy"):
            d.alu("sub", "r6", "r4", 1)            # the data: the value, or 0xFFFF (released)
            d.alu("or", "r6", "r6", "r7")
        d.xfer(2, lane, owner="phy", prof=half, src="r3", msb_first=True)
        d.xfer(16, lane, owner="phy", prof=half, src="r6", dst="r6", msb_first=True)
        # the pushes wait for the frame's end, where MDC rests: none of them is in a gap above
        with d.only("mon"):
            d.alu("shl", "r2", "r2", 5)
            d.alu("or", "r2", "r2", "r5")          # r2 := the header
            d.push("r2")
            d.push("r6")
        with d.only("phy"):
            d.br("served", cond="z", reg="r4")      # not this PHY: push nothing
            d.alu("shl", "r2", "r2", 5)
            d.alu("or", "r2", "r2", "r5")
            d.push("r2")
        d.label("served")
        sta_takes("r6")
    else:
        with d.only("phy", "mon"):
            d.alu("shl", "r2", "r2", 5)
            d.alu("or", "r2", "r2", "r5")          # r2 := the header
        d.xfer(2, lane, owner="sta", prof=half, src="r7", msb_first=True)
        d.xfer(16, lane, owner="sta", prof=half, src="r1", dst="r6", msb_first=True)
        with d.only("phy"):
            d.br("written", cond="z", reg="r4")     # not this PHY: push nothing
            d.push("r2")
            d.push("r6")
        d.label("written")
        with d.only("mon"):
            d.push("r2")
            d.push("r6")
        sta_takes()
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
