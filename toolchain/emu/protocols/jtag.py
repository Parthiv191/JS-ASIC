"""JTAG: an IDCODE read through the TAP (IEEE 1149.1). After a Test-Logic-Reset the data register
is the 32-bit IDCODE, so the controller walks the TAP to Shift-DR and shifts it out.

TCK, TMS and TDI belong to the controller; TDO to the target. All are push-pull, and TCK idles
low. The target samples TMS and TDI on TCK's rise and changes TDO on its fall, and the controller
samples TDO on the rise: a cpol 0, cpha 0 lane for TDI with TDO as its second data line, and a
second lane for TMS on the same clock. Each transaction, as TMS bits on TCK's rises:

- 1 1 1 1 1 (Test-Logic-Reset from any state), 0 (Run-Test/Idle), 1 0 0 (Select-DR-Scan,
  Capture-DR, Shift-DR): one 9-bit XFER on the TMS lane;
- 32 rises in Shift-DR, TMS 0 for the first 31 and 1 on the last (to Exit1-DR): duplex XFERs of
  8, 8, 8 and 7 bits, then a RAW SET of TMS in the controller's role block and a 1-bit XFER. Each
  rise shifts TDI in and IDCODE out, LSB first;
- 1 0 (Update-DR, Run-Test/Idle): a 2-bit XFER on the TMS lane.

The controller's host pushes the 32 TDI bits as two 16-bit words, low first (real tools send all
1s, the BYPASS instruction's code, while they read a DR). The controller takes them with POPs
before the first TMS XFER, which it clocks, so a stall ends at its own first edge (isa §6
T5-stall). The target's IDCODE is compiled into the image (`idcode`), as `i2c_reg`'s values are:
a target can't POP in time for a clock it doesn't drive. The controller and a monitor push the
IDCODE, and the target pushes the TDI bits, each as two 16-bit words, low first.

Limits:
- The controller works with a real TAP whose data register after Test-Logic-Reset is a 32-bit
  IDCODE (one device on the chain).
- The target and a monitor don't run a TAP state machine: they count TCK rises and expect
  exactly this transaction, 43 rises. A controller that walks the TAP any other way (more idle
  clocks, an instruction register scan, a DR scan longer than 32 bits, as OpenOCD's chain
  detection makes) puts them out of step for good. So the target answers this library's
  controller, or a debugger scripted to do the same.
- The target drives TDO (high) outside Shift-DR, where a real TAP leaves it floating, so it can't
  share TDO with another device. A chain of several devices isn't modelled.
- Speed: the target serves TCK up to 909 kHz (half periods from 22 cycles, 550 ns at 40 MHz;
  tests/test_heldout.py, with a held-out controller). Between XFERs it unpacks the bits it read
  (up to 7 ALUs and a ROLE_IF), which it starts after TCK's fall, and its next TDO bit goes out
  only then: one half period has to hold that. Our own controller does the same work between
  the same XFERs, so the compiler, which checks the target against it, accepts 23 cycles; a
  debugger's adapter that runs TCK freely at 1 MHz or more gets bit 31 wrong.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

# An ARM CoreSight SW-DP/JTAG-DP style IDCODE: version 0x4, part 0xBA00, designer 0x23B (ARM), bit 0 = 1
DEFAULT_IDCODE = 0x4BA00477
TMS_TO_SHIFT_DR = 0b0_0101_1111   # LSB first: 1 1 1 1 1, 0, 1, 0, 0
TMS_TO_IDLE = 0b01                # LSB first: 1, 0


def build(half_cycles: int = 40, idcode: int = DEFAULT_IDCODE, tolerance_ppm: int = 20000) -> Description:
    if not 0 <= idcode < 1 << 32 or not idcode & 1:
        raise ValueError("an IDCODE is 32 bits with bit 0 = 1 (IEEE 1149.1)")
    H = half_cycles
    d = Description("jtag", parties=("ctl", "tgt"), tolerance_ppm=tolerance_ppm)
    tck = d.line("tck", owner="ctl", idle=0)
    tms = d.line("tms", owner="ctl", idle=1)
    tdi = d.line("tdi", owner="ctl", idle=1)
    tdo = d.line("tdo", owner="tgt", idle=1)
    lane = d.lane("L", tdi, clk=tck, cpol=0, cpha=0, data2=tdo)
    tms_lane = d.lane("T", tms, clk=tck, cpol=0, cpha=0)
    half = d.profile("HALF", nom=H, min=0, max=INF)

    # Registers. r0, r1: what this party sends, low and high word (the controller TDI, the target
    # IDCODE), shifted down as it goes; r0 is scratch once the low word is out. r2: an XFER's
    # packed value, (TDO << n) | TDI; r3: scratch, and the controller's TMS bits. r4, r5: the TDO
    # bits; r6, r7: the TDI bits.
    with d.only("tgt"):
        d.li("r0", idcode & 0xFFFF)
        d.li("r1", idcode >> 16)
    d.label("frame")
    with d.only("ctl"):
        d.pop("r0")
        d.pop("r1")
        d.li("r3", TMS_TO_SHIFT_DR)
    d.xfer(9, tms_lane, owner="ctl", prof=half, src="r3")
    # bits 0-7 and 8-15
    d.xfer(8, lane, owner="ctl", prof=half, src="r0", dst="r2")
    d.alu("shr", "r4", "r2", 8)
    d.alu("and", "r6", "r2", 0xFF)
    d.alu("shr", "r0", "r0", 8)
    d.xfer(8, lane, owner="ctl", prof=half, src="r0", dst="r2")
    d.alu("shr", "r3", "r2", 8)
    d.alu("shl", "r3", "r3", 8)
    d.alu("or", "r4", "r4", "r3")
    d.alu("shl", "r3", "r2", 8)
    d.alu("or", "r6", "r6", "r3")
    # bits 16-23, 24-30 and 31
    d.xfer(8, lane, owner="ctl", prof=half, src="r1", dst="r2")
    d.alu("shr", "r5", "r2", 8)
    d.alu("and", "r7", "r2", 0xFF)
    d.alu("shr", "r1", "r1", 8)
    d.xfer(7, lane, owner="ctl", prof=half, src="r1", dst="r2")
    with d.only("ctl"):
        d.raw_set(tms, 1)              # the last bit's rise takes the TAP to Exit1-DR
    d.alu("shr", "r1", "r1", 7)
    d.alu("shr", "r0", "r2", 7)        # bits 24-30: TDO, then TDI
    d.alu("shl", "r0", "r0", 8)
    d.alu("or", "r5", "r5", "r0")
    d.alu("and", "r0", "r2", 0x7F)
    d.alu("shl", "r0", "r0", 8)
    d.alu("or", "r7", "r7", "r0")
    d.xfer(1, lane, owner="ctl", prof=half, src="r1", dst="r2")
    d.alu("shr", "r0", "r2", 1)        # bit 31: TDO, then TDI
    d.alu("shl", "r0", "r0", 15)
    d.alu("or", "r5", "r5", "r0")
    d.alu("shl", "r0", "r2", 15)
    d.alu("or", "r7", "r7", "r0")
    with d.only("ctl"):
        d.li("r3", TMS_TO_IDLE)
    d.xfer(2, tms_lane, owner="ctl", prof=half, src="r3")
    with d.only("ctl", "mon"):
        d.push("r4")
        d.push("r5")
    with d.only("tgt"):
        d.push("r6")
        d.push("r7")
        d.li("r0", idcode & 0xFFFF)
        d.li("r1", idcode >> 16)
    d.br("frame")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    ctl: list[int] = []
    for _ in range(n):
        ctl += [rng.randrange(1 << 16), rng.randrange(1 << 16)]
    return {"ctl": ctl, "tgt": []}


SPEC = ProtocolSpec(
    name="jtag",
    build=build,
    # 40 is a 500 kHz TCK at 40 MHz; at 2% the compiler accepts 23 (870 kHz) and up
    defaults=dict(half_cycles=40, idcode=DEFAULT_IDCODE, tolerance_ppm=20000),
    space=dict(half_cycles=[23, 40, 200], idcode=[DEFAULT_IDCODE, 0x00000001, 0xFFFFFFFF], tolerance_ppm=[0, 20000]),
    payload=payload,
)
