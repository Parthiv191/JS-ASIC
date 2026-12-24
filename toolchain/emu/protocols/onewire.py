"""1-Wire (standard speed): a reset with a presence pulse, `wbytes` bytes the controller writes,
then `rbytes` bytes the device sends. The default is Read ROM: the command 0x33, then the
device's 8-byte ROM (family code, 48-bit serial number, CRC-8).

DQ is one open-drain line with a pull-up. The controller starts every time slot by pulling it
low; bytes go LSB first. Times are in µs, `us` cycles each (40 at the 40 MHz sign-off clock):

- **Reset:** the controller holds DQ low for 480 µs and releases it. The device waits 30 µs and
  pulls it low for 70 µs (presence), and the controller samples 65 µs after its release, as real
  controllers do (60-75 µs). DQ is released for 650 µs in all.
- **Write slot:** 5 sub-bits of 6 µs from the controller's fall (the first a HOLD 0, R2-pulse), a 30 µs tail, then 3 µs
  released: a 1 is low for 6 µs, a 0 for 60 µs. The device and a monitor read sub-bit 4, sampled
  27 µs after the fall (a real device samples at 15-60 µs).
- **Read slot:** the controller pulls DQ low for 3 µs and lets go for `max(12, us // 2)` cycles
  (0.5 µs), below a real bus's rise time. The device then holds a 0 low for 24 µs, to 27.5 µs
  after the fall, and lets go. The controller and a monitor read 12.5 µs after the fall (a real
  device holds a 0 for at least 15 µs). DQ is then released to 60.5 µs.
- The next slot starts 2 µs after one ends: 65 µs from fall to fall to write, 62.5 µs to read.
  Below 13 cycles per µs the short steps are stretched to at least 40 and 12 cycles, so the
  model can run fast; the µs above hold at 40 MHz.
- **Following another controller:** the device and a monitor follow each slot to its last step's
  sample point: they wait for the next fall from about 61.5 µs into a write slot and 45.5 µs into a
  read slot (and 2% of that later on a 2% slow clock). So they follow slots of 64 µs or more from
  fall to fall (63 µs on a nominal clock), which real controllers use (Arduino's OneWire 65-70 µs,
  Maxim's AN126 70 µs), but not the standard's shortest, 61 µs. They can't stop following sooner:
  every timed step is followed, and the compiler knows DQ released only after a step from ONES or a
  HOLD 1.

What each party pushes into RX: the device and a monitor push each written byte; the controller
and a monitor push each read byte, and `NOPRES` (0x100, above any byte) when no device answered
the reset. The controller's host pushes the written bytes; the controller takes the first before
the reset and each other one after the byte before it, so it never resets the bus without data,
and a POP stall ends at the controller's own fall (isa §6 T5-stall).
The device's answer is compiled into the image (`rom`): it can't POP, since the controller times
the read slots and a late host would leave it behind.

Limits:
- The device and a monitor count slots: a reset, `wbytes` written, `rbytes` read. They must
  start in step with the controller, and they don't resynchronize on a reset: a transaction of
  another shape (a reset mid-transaction, a command with other byte counts, Search ROM) puts them
  out of step for good. So the device answers controllers that only ever run this transaction:
  Linux's w1 core, which finds devices with Search ROM, won't find it.
- The device answers every transaction the same way, whatever the command; there's no Search ROM
  (two read slots and a write per bit, three-way) or overdrive speed, and the reset's length
  isn't checked.
- One device on the bus: the device pulls a read slot's 0 low 3.5 µs after the fall, after the
  controller has let go (at 3 µs, the library controller too), so DQ is high for about 0.5 µs in
  between. A controller that samples at 12-15 µs reads the bit right, but a spec observer (the
  held-out decoder, tests/test_heldout.py) sees two slots, and another device on the bus would
  take the second fall as a new slot. Maxim's AN126 timing and Linux's w1 hold the low 6 µs, past
  the device's pull, so they make one slot (tests/test_heldout.py).
- A monitor reads a read slot 12.5 µs after the fall, so it reads a 1 as 0 from a controller that
  holds the low longer (the standard allows up to 15 µs, as the held-out slowest controller's
  13 µs does). The device isn't affected: it answers such a controller right.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

NOPRES = 0x100
READ_ROM = 0x33
ROM_REGS = ("r4", "r5", "r6", "r7")


def crc8(data) -> int:
    """The Dallas/Maxim CRC-8 (x^8 + x^5 + x^4 + 1, reflected) the ROM's last byte holds."""
    crc = 0
    for b in data:
        for _ in range(8):
            mix = (crc ^ b) & 1
            crc >>= 1
            if mix:
                crc ^= 0x8C
            b >>= 1
    return crc


def default_rom() -> tuple[int, ...]:
    """A DS18B20-style ROM: family 0x28, a serial number, its CRC-8."""
    head = (0x28, 0xA4, 0x3C, 0x5A, 0x11, 0x00, 0x00)
    return head + (crc8(head),)


def rom_bytes(rbytes: int = 8, rom: tuple[int, ...] | None = None, **_) -> list[int]:
    vals = list(default_rom()[:rbytes] if rom is None else rom)
    if len(vals) != rbytes or not 1 <= rbytes <= 2 * len(ROM_REGS) or any(not 0 <= v < 256 for v in vals):
        raise ValueError(f"need 1..{2 * len(ROM_REGS)} bytes, one byte each, for rbytes = {rbytes}")
    return vals


def build(us: int = 40, wbytes: int = 1, rbytes: int = 8, rom: tuple[int, ...] | None = None,
          tolerance_ppm: int = 20000) -> Description:
    vals = rom_bytes(rbytes, rom)
    if not 1 <= wbytes <= 0xFFFF:
        raise ValueError(f"wbytes {wbytes}: the byte count is 1..65535 (0 would wrap)")
    d = Description("onewire", parties=("ctl", "dev"), tolerance_ppm=tolerance_ppm)
    dq = d.line("dq", "od", owner="shared", idle=1)
    gap = d.profile("GAP", nom=max(2 * us, 64), min=0, max=INF)   # a slot's end to the next fall
    rstl = d.profile("RSTL", nom=480 * us, min=0, max=INF)   # a real controller may hold it longer
    pres = d.profile("PRES", nom=70 * us)
    sub = d.profile("SUB", nom=6 * us)
    pulse = d.profile("PULSE", nom=max(3 * us, 40))   # at least 40: T1 late in a slot
    tail = d.profile("TAIL", nom=30 * us)
    rel = d.profile("REL", nom=max(12, us // 2))

    def rx_bit(sub_bit: int, tmp: str, acc: str) -> None:
        """acc := (acc >> 1) | (bit << 7), the bit being sub-bit `sub_bit` of the slot (r3): it goes
        in at the top, so after 8 slots acc holds the byte, LSB first."""
        d.alu("shr", tmp, "r3", sub_bit)
        d.alu("and", tmp, tmp, 1)
        d.alu("shl", tmp, tmp, 7)
        d.alu("shr", acc, acc, 1)
        d.alu("or", acc, acc, tmp)

    def slot_fall() -> None:
        d.cond("fall", dq, owner="ctl", prof=gap)

    # Registers. Write phase: r4 counts bytes; the controller shifts its byte out of r0 and the
    # others shift theirs into r0; r1 counts bits, r2 is the slot (the controller's) or scratch,
    # r3 the slot read back. Read phase: r0 counts bytes; the device's ROM is in r4-r7, with the
    # byte it sends in r4's low half, and the controller and a monitor shift theirs into r5.
    # An XFER from a register leaves DQ's drive unknown to the compiler (isa §5 R2-edge), so each
    # one is followed by one from ONES: its sender lets go, and the compiler knows it.
    d.label("frame")
    with d.only("ctl"):
        d.pop("r0")    # the first byte: with no data the controller waits here, not after a reset
    # reset and presence
    d.cond("fall", dq, owner="ctl", prof=gap)
    d.cond("rise", dq, owner="ctl", prof=rstl)   # the others re-anchor on the release
    d.hold(dq, 1, owner="ctl", prof=tail)
    d.xfer(1, dq, owner="dev", prof=pres, src="zero", dst="r3")
    d.xfer(1, dq, owner="dev", prof=pres, src="ones")
    d.hold(dq, 1, owner="ctl", prof=rstl)
    with d.only("ctl", "mon"):
        d.br("present", cond="z", reg="r3")
        d.li("r2", NOPRES)
        d.push("r2")
    d.label("present")
    # write slots: the device and a monitor shift into r0, which an earlier RUN may have left set
    # (registers keep their values across RUN, isa §1), so it starts at 0
    with d.only("dev", "mon"):
        d.li("r0", 0)
    d.li("r4", wbytes)
    d.label("wbyte")
    d.li("r1", 8)
    d.label("wbit")
    with d.only("ctl"):
        # r2 := 0xF for a 1 (released from sub-bit 1 on), 0 for a 0
        d.alu("and", "r2", "r0", 1)
        d.alu("xor", "r2", "r2", 1)
        d.alu("sub", "r2", "r2", 1)
        d.alu("and", "r2", "r2", 0xF)
    slot_fall()
    d.hold(dq, 0, owner="ctl", prof=sub)    # sub-bit 0, low in every slot: the fall's low (R2-pulse)
    d.xfer(4, dq, owner="ctl", prof=sub, src="r2", dst="r3")   # sub-bits 1-4
    with d.only("dev", "mon"):
        rx_bit(3, "r2", "r0")
    d.xfer(1, dq, owner="ctl", prof=tail, src="r0")      # bit 0 of r0: low to 60 µs for a 0
    d.xfer(1, dq, owner="ctl", prof=pulse, src="ones")
    with d.only("ctl"):
        d.alu("shr", "r0", "r0", 1)
    d.alu("sub", "r1", "r1", 1)
    d.br("wbit", cond="nz", reg="r1")
    with d.only("dev", "mon"):
        d.push("r0")
    d.alu("sub", "r4", "r4", 1)
    d.br("written", cond="z", reg="r4")
    with d.only("ctl"):
        d.pop("r0")
    d.br("wbyte")
    d.label("written")
    # read slots
    with d.only("dev"):
        for reg, k in zip(ROM_REGS, range(0, 8, 2)):
            word = sum(v << 8 * i for i, v in enumerate(vals[k:k + 2]))
            d.li(reg, word)
    with d.only("ctl", "mon"):
        d.li("r5", 0)   # their accumulator, as r0 above
    d.li("r0", rbytes)
    d.label("rbyte")
    d.li("r1", 8)
    d.label("rbit")
    with d.only("dev"):
        # r2 := 0xF for a 1, 0 for a 0 (low for all 4 sub-bits)
        d.alu("and", "r2", "r4", 1)
        d.alu("sub", "r2", "r2", 1)
        d.alu("xor", "r2", "r2", 0xF)
        d.alu("shr", "r4", "r4", 1)
    slot_fall()
    d.xfer(1, dq, owner="ctl", prof=pulse, src="zero")
    d.xfer(1, dq, owner="ctl", prof=rel, src="ones")
    d.xfer(4, dq, owner="dev", prof=sub, src="r2", dst="r3")
    d.xfer(1, dq, owner="dev", prof=pulse, src="ones")
    d.hold(dq, 1, owner="ctl", prof=tail)
    with d.only("ctl", "mon"):
        rx_bit(1, "r4", "r5")
    d.alu("sub", "r1", "r1", 1)
    d.br("rbit", cond="nz", reg="r1")
    with d.only("ctl", "mon"):
        d.push("r5")
    with d.only("dev"):
        # the ROM moves down a byte: r4's low half is its next byte already
        d.alu("shl", "r2", "r5", 8)
        d.alu("or", "r4", "r4", "r2")
        d.alu("shr", "r5", "r5", 8)
        d.alu("shl", "r2", "r6", 8)
        d.alu("or", "r5", "r5", "r2")
        d.alu("shr", "r6", "r6", 8)
        d.alu("shl", "r2", "r7", 8)
        d.alu("or", "r6", "r6", "r2")
        d.alu("shr", "r7", "r7", 8)
    d.alu("sub", "r0", "r0", 1)
    d.br("rbyte", cond="nz", reg="r0")
    d.br("frame")
    return d


def payload(rng, n: int, wbytes: int = 1, **_) -> dict[str, list[int]]:
    ctl: list[int] = []
    for _ in range(n):
        ctl += [READ_ROM] + [rng.randrange(256) for _ in range(wbytes - 1)]
    return {"ctl": ctl, "dev": []}


SPEC = ProtocolSpec(
    name="onewire",
    build=build,
    defaults=dict(us=40, wbytes=1, rbytes=8, tolerance_ppm=20000),
    space=dict(us=[4, 10, 40], wbytes=[1, 2], rbytes=[1, 2, 8], tolerance_ppm=[0, 20000]),
    payload=payload,
)
