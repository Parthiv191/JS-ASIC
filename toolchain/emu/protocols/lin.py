"""LIN 2.x: a commander's header and a responder's response on one wire, at 19200 baud by default.

The bus is one open-drain line (dominant 0). A frame is:
- the commander's header: a BREAK (13 bits low), a BREAK DELIMITER (1 bit high), the SYNC byte
  0x55, and the protected identifier (PID): a 6-bit ID with two parity bits,
  P0 = ID0 ^ ID1 ^ ID2 ^ ID4 and P1 = ~(ID1 ^ ID3 ^ ID4 ^ ID5);
- the responder's response: `data_bytes` bytes, then the checksum, the inverted 8-bit sum with
  carry of the PID and the data (enhanced), or of the data alone (classic) for the diagnostic
  IDs 0x3C and 0x3D, as LIN 2.x has it.
Each byte is a UART 8N1 frame, LSB first. Times are in bits of `bit_cycles` cycles (2083: 19200
baud at the 40 MHz sign-off clock).

- The commander's host pushes each frame's 6-bit ID; the commander computes the PID. The
  responder's host pushes each response's `data_bytes` bytes; the responder computes the checksum.
  Each takes its words with a POP before its own start edge, so a stall ends at an edge it makes
  (isa §6 T5-stall). A slow responder host stretches the response space, as a slow responder does.
- The commander and a monitor push the PID, the data bytes, then the checksum with `ERR` (0x100)
  added when the sum with carry over PID, data and checksum isn't 0xFF. The responder pushes the
  PID it heard.
- The receivers sample each bit at its middle and log LEVEL for a low stop bit, and EARLY for a
  BREAK under 11 bits (a responder must accept 11). They don't check edge times within a byte: a
  LIN bus's slow rising edges, which its duty-cycle limits allow, would fail that.

Limits:
- The bit rate: from about 8.4 kbit/s up at 40 MHz. Below it a BREAK's 11 bits (the receivers'
  least) don't fit a 16-bit profile, so LIN's 1-2.4 kbit/s don't build (tests/test_heldout.py).
- The responder answers every header, whatever the ID, with `data_bytes` bytes, so on a real bus
  it would collide with the commander's own response to 0x3C (master request). It answers a
  BREAK under 11 bits too, with EARLY logged, where a real responder ignores it.
- No resynchronizing on a BREAK: every party counts bytes, so a header nobody answers (normal on
  a real bus: event-triggered frames, an empty 0x3D) puts a monitor out of step for a few frames.
- There's no response timeout (a commander waits for a missing responder for ever), the PID's
  parity and the SYNC byte aren't checked, LIN 1.x's classic checksum for every ID isn't an
  option, and there's no wake-up or sleep.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

ERR = 0x100
SYNC = 0x55


def pid(ident: int) -> int:
    """The protected identifier for a 6-bit ID."""
    b = [ident >> i & 1 for i in range(6)]
    p0 = b[0] ^ b[1] ^ b[2] ^ b[4]
    p1 = 1 ^ b[1] ^ b[3] ^ b[4] ^ b[5]
    return ident & 0x3F | p0 << 6 | p1 << 7


def checksum(pid_byte: int, data: list[int]) -> int:
    """LIN 2.x's checksum: the inverted 8-bit sum with carry of the PID and the data (enhanced),
    or of the data alone (classic) for the diagnostic IDs 0x3C and 0x3D."""
    s = 0 if pid_byte & 0x3E == 0x3C else pid_byte
    for b in data:
        s += b
        if s > 0xFF:
            s -= 0xFF
    return s ^ 0xFF


def build(bit_cycles: int = 2083, data_bytes: int = 2, tolerance_ppm: int = 20000) -> Description:
    if not 1 <= data_bytes <= 8:
        raise ValueError(f"data_bytes must be 1..8, got {data_bytes}")
    P = bit_cycles
    s = slack(P, tolerance_ppm)
    d = Description("lin", parties=("cmd", "resp"), tolerance_ppm=tolerance_ppm)
    line = d.line("line", "od", owner="shared", idle=1)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    brk = d.profile("BREAK", nom=13 * P, min=11 * P, max=INF)
    delim = d.profile("DELIM", nom=P, min=0, max=INF)

    def byte(owner: str, src: str, fall=None) -> None:
        """One 8N1 byte from `owner`'s `src`; every role reads it into r3."""
        d.cond("fall", line, owner=owner, prof=fall)
        d.hold(line, 0, owner=owner, prof=bit)
        d.xfer(8, line, owner=owner, prof=bit, src=src, dst="r3")
        d.hold(line, 1, owner=owner, prof=bit)

    def add(acc: str, tmp: str) -> None:
        """acc := acc + r3, an 8-bit sum with carry."""
        d.alu("add", acc, acc, "r3")
        d.alu("shr", tmp, acc, 8)
        d.alu("and", acc, acc, 0xFF)
        d.alu("add", acc, acc, tmp)

    d.label("frame")
    with d.only("cmd"):
        d.pop("r0")
        # r1 := the PID: r0's 6 ID bits and the two parity bits
        d.alu("and", "r0", "r0", 0x3F)
        d.alu("shr", "r1", "r0", 1)
        d.alu("xor", "r1", "r1", "r0")          # bit 0: ID0 ^ ID1
        d.alu("shr", "r2", "r0", 2)
        d.alu("xor", "r1", "r1", "r2")          # ^ ID2
        d.alu("shr", "r2", "r0", 4)
        d.alu("xor", "r1", "r1", "r2")          # ^ ID4: P0 in bit 0
        d.alu("and", "r1", "r1", 1)
        d.alu("shr", "r2", "r0", 1)
        d.alu("shr", "r4", "r0", 3)
        d.alu("xor", "r2", "r2", "r4")          # bit 0: ID1 ^ ID3
        d.alu("shr", "r4", "r0", 4)
        d.alu("xor", "r2", "r2", "r4")          # ^ ID4
        d.alu("shr", "r4", "r0", 5)
        d.alu("xor", "r2", "r2", "r4")          # ^ ID5
        d.alu("xor", "r2", "r2", 1)             # P1, inverted, in bit 0
        d.alu("and", "r2", "r2", 1)
        d.alu("shl", "r2", "r2", 1)
        d.alu("or", "r1", "r1", "r2")
        d.alu("shl", "r1", "r1", 6)
        d.alu("or", "r1", "r1", "r0")
        d.li("r0", SYNC)
    # the header
    d.cond("fall", line, owner="cmd")                    # the BREAK, any time after the last frame
    d.cond("rise", line, owner="cmd", prof=brk)
    byte("cmd", "r0", fall=delim)                        # SYNC, after the BREAK DELIMITER
    byte("cmd", "r1")                                    # the PID
    for roles in (("cmd", "mon"), ("resp",)):
        with d.only(*roles):
            d.push("r3")
            # the sum starts with the PID, or with 0 for 0x3C and 0x3D (the classic checksum)
            d.alu("and", "r5", "r3", 0x3E)
            d.alu("eq", "r5", "r5", 0x3C)
            d.alu("sub", "r5", "r5", 1)
            d.alu("and", "r5", "r5", "r3")
    # the response
    for _ in range(data_bytes):
        with d.only("resp"):
            d.pop("r0")
            d.alu("and", "r0", "r0", 0xFF)
            d.alu("or", "r3", "r0", 0)
            add("r5", "r6")
        byte("resp", "r0")
        with d.only("cmd", "mon"):
            d.push("r3")
            add("r5", "r6")
    with d.only("resp"):
        d.alu("xor", "r0", "r5", 0xFF)                   # the checksum
    byte("resp", "r0")
    with d.only("cmd", "mon"):
        add("r5", "r6")                                  # 0xFF if the checksum is right
        d.alu("xor", "r5", "r5", 0xFF)
        d.alu("ne", "r5", "r5", 0)
        d.alu("shl", "r5", "r5", 8)
        d.alu("or", "r3", "r3", "r5")
        d.push("r3")
    d.br("frame")
    return d


def payload(rng, n: int, data_bytes: int = 2, **_) -> dict[str, list[int]]:
    return {"cmd": [rng.randrange(64) for _ in range(n)],
            "resp": [rng.randrange(256) for _ in range(n * data_bytes)]}


def expect(ids: list[int], data: list[int], data_bytes: int = 2, **_) -> tuple[list[int], list[int]]:
    """What the commander (and a monitor) and the responder push for these frames."""
    cmd: list[int] = []
    resp: list[int] = []
    for k, ident in enumerate(ids):
        p = pid(ident)
        body = data[k * data_bytes:(k + 1) * data_bytes]
        cmd += [p] + body + [checksum(p, body)]
        resp += [p]
    return cmd, resp


SPEC = ProtocolSpec(
    name="lin",
    build=build,
    # 2083 is 19200 baud at 40 MHz; 3846 is 10400 baud
    defaults=dict(bit_cycles=2083, data_bytes=2, tolerance_ppm=20000),
    space=dict(bit_cycles=[64, 2083, 3846], data_bytes=[1, 2, 8], tolerance_ppm=[0, 20000]),
    payload=payload,
)
