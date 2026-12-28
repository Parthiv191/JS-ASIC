"""CAN 2.0A at 500 kbit/s through a transceiver: a sender, a receiver that acknowledges, a monitor.

Two push-pull lines, one per direction, both idle recessive (1; dominant is 0):

| Line | Owner | Carries |
|---|---|---|
| `frame` | `tx` | the sender's bits, SOF to end of frame |
| `ack` | `rx` | the receiver's ACK bit, and its error flags |

A transceiver has two pins: D (TXD, in) drives the bus and R (RXD, out) shows it. R shows every
node's bits, the chip's own included. So the pins depend on the role (`wired` sets them):

| Role | `frame` | `ack` |
|---|---|---|
| `tx` | D | R |
| `rx` | R | D |
| monitor | R | R too, on a second pin (each line has its own pin) |

A frame: SOF, 11-bit ID, RTR, IDE, r0, DLC, 0 to 8 bytes, CRC-15 (poly 0x4599), CRC delimiter, ACK
slot, ACK delimiter, 7 bits of end of frame. SOF to the CRC is stuffed (a CODEC lane, `stuff_n` 5).

Host words. The sender's host pushes `words(frame)`, always 5 a frame: a header
(`id << 5 | rtr << 4 | dlc`) and 8 data bytes, two to a word, first byte high. What each role pushes
(`pushes`):

| Role | A good frame | A bad one |
|---|---|---|
| `rx`, monitor | the header, its data words, then 0 if it was acknowledged or `NO_ACK` | `ERROR` alone |
| `tx` | 0 or `NO_ACK` | |

`ERROR` is a header no legal frame has (the ID's top 7 bits may not all be 1). A stuff error also
logs EDGE, a form error LEVEL, each with ABORT; a CRC error logs nothing.

- **Starting**: every role first wants 9.5 recessive bits (`quiet`), so RUN in mid-frame waits for
  the next one: LEVEL or EDGE with ABORT until the bus is quiet. The sender also waits for 11
  recessive bits on R before each SOF.
- **Arbitration**: the sender sends its ID and RTR a bit at a time and reads R near the end of each
  recessive bit. If it reads dominant it has lost: it sends nothing more, logs `MARK(LOST + bit)`
  with the IRQ, and halts. Its host starts it again and pushes the frame again. If another node's
  SOF was already on R at its own, it leaves at once too (`LOST + 12`).
- **Receiver errors**: no ACK, `ERROR`, then the wait for a quiet bus. With `error_flag` it also
  drives 6 dominant bits, where CAN 2.0 has them: from the next bit after a stuff or form error,
  after the ACK delimiter for a CRC error. It is off by default, which on the wire is an error
  passive node: the chip has no error counters, so one at the wrong bit rate would jam the bus.

Limits:
- R follows D by 3 to 18 cycles (75 to 450 ns at 40 MHz, 500 kbit/s, the clocks 1% apart): the
  sender must read the bus before its own next bit is back, and find the ACK, two such delays late,
  at the middle of its slot.
- Losing at the fifth equal bit, the sender has begun the stuff bit when it sees so: it drives it
  for less than a quarter of a bit, where CAN 2.0 has it send no more.
- The sender watches the bus only during arbitration and the ACK slot. It doesn't see a bit error
  or another node's error flag, sends its frame to the end, and doesn't retransmit. Its frames are
  about 8 bits apart, not the 3 the specification allows.
- After a stuff error a receiver waits for the next rising edge, then for the quiet bus. If the sixth
  equal bit was recessive and no node flagged the error, that edge lies in the next frame, which is
  then missed (a restart after an abort needs a followed edge, isa §5 `T5-abort`).
- No error counters, bus-off or overload frames. A frame with IDE recessive (CAN 2.0B, 29 bits) is
  skipped, neither pushed nor acknowledged.
- Samples lie at 50% of a bit after the last edge of either polarity (isa §4.3). CAN controllers
  sample at 75 to 87.5% and take only recessive to dominant edges.
- DLC 9 to 15 (not legal in 2.0A) are taken as 8 bytes and keep their DLC in the header.
- One tail for DLC 0 to 4 and one for 5 to 8 (`tail`): with one for all, more than the checker's 64
  anchor states would meet there (isa §6).
"""
from __future__ import annotations

from dataclasses import replace

from ..desc import Description
from ..image import Image
from ..isa import INF, Role
from . import ProtocolSpec, slack

ERROR = 0xFFFF
NO_ACK = 1
LOST = 0x100            # MARK(LOST + k): lost at bit k (0 is ID-10, 11 is RTR, 12: a SOF before ours)
CRC_CFG = (15, 0x4599, 0, 0)
IDLE = 0xFFFE           # r0 of a receiver outside a frame; no legal header
TO_WAIT = 12            # the sender's cycles from a bit's start to `wait_k`: it then reads R at 75%


def header(ident: int, dlc: int, rtr: int = 0) -> int:
    return ident << 5 | rtr << 4 | dlc


def words(ident: int, data, rtr: int = 0, dlc: int | None = None) -> list[int]:
    """The sender's host words for a frame."""
    b = list(data) + [0] * (8 - len(data))
    return [header(ident, len(data) if dlc is None else dlc, rtr)] + [b[k] << 8 | b[k + 1] for k in range(0, 8, 2)]


def pushes(ident: int, data, rtr: int = 0, dlc: int | None = None, acked: bool = True) -> list[int]:
    """What a receiver or a monitor pushes for a good frame."""
    head = header(ident, len(data) if dlc is None else dlc, rtr)
    pairs = [data[k:k + 2] for k in range(0, len(data), 2)]
    return [head] + [p[0] << 8 | p[1] if len(p) == 2 else p[0] << 8 for p in pairs] + [0 if acked else NO_ACK]


def wired(img: Image, role: Role, d_pin: int, r_pin: int, r_pin2: int | None = None) -> Image:
    """The image with its lines on the transceiver's pins for `role`. A monitor's R goes to two pins."""
    if role == Role.MON and r_pin2 is None:
        raise ValueError("a monitor needs R on a second pin")
    frame, ack = {Role.P0: (d_pin, r_pin), Role.P1: (r_pin, d_pin), Role.MON: (r_pin, r_pin2)}[role]
    return replace(img, lines=[replace(ln, pin=p) for ln, p in zip(img.lines, (frame, ack), strict=True)])


def build(bit_cycles: int = 80, error_flag: bool = False, tolerance_ppm: int = 10000) -> Description:
    P = bit_cycles
    d = Description("can", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    frame = d.line("frame", owner="tx", idle=1)
    ack = d.line("ack", owner="rx", idle=1)
    stuffed = d.lane("STUFFED", frame, stuff_n=5)
    d.crc(*CRC_CFG)

    def bits(name: str, n: float):
        """`n` bits long; a quarter either way, for a transceiver's unequal edges."""
        nom = int(n * P)
        return d.profile(name, nom=nom, min=nom - nom // 4, max=nom + nom // 4)

    one, quiet = bits("ONE", 1), bits("QUIET", 16)
    # The quiet check starts in mid-bit, with a window too narrow for an edge at either end of the bit
    s = slack(P, tolerance_ppm)
    half = d.profile("HALF", nom=P // 2, min=P // 2 - s, max=P // 2 + s)
    flag = bits("FLAG", 6) if error_flag else None
    ifs = d.profile("IFS", nom=3 * P, min=0, max=INF)

    def send(n: int, src: str, dst: str) -> None:
        d.xfer(n, stuffed, owner="tx", prof=one, src=src, dst=dst, msb_first=True, resync=True, abort=True)

    def label(name: str) -> None:
        """A label before a role block: no branch may go into one (isa §5 R3-escape)."""
        d.label(name)
        d.nop()

    def wait_for_frame(g: str) -> None:
        """Up to and with SOF. The sender takes its words and waits for 11 recessive bits on R."""
        label(f"frame_{g}")
        with d.only("tx"):
            for r in ("r0", "r1", "r2", "r3", "r4"):
                d.pop(r)
            d.label(f"busy_{g}")
            d.li("r7", 11 * P // 6 + 1)
            d.label(f"idle_{g}")
            d.raw_jpin(ack, 0, f"busy_{g}")
            d.alu("sub", "r7", "r7", 1)
            d.br(f"idle_{g}", cond="nz", reg="r7")
        d.cond("fall", frame, owner="tx", prof=ifs)
        d.xfer(1, stuffed, owner="tx", prof=one, src="zero", dst="r7")
        d.raw_get("r5", ack)                       # before the sender's own SOF is back on R

    def lose(k: int) -> None:
        d.raw_set(frame, 1)
        d.mark(LOST + k, irq=True)
        d.halt()

    def arbitrate(k: int) -> None:
        """Bit k of the ID and RTR, sent alone so the sender can stop before the next one."""
        send(1, "r7", "r7")
        d.raw_get("r5", ack)                       # at a stuff bit's start this still reads bit k
        d.alu("add", "r6", "r6", "r6")
        d.alu("or", "r6", "r6", "r7")
        with d.only("tx"):
            d.br(f"won_{k}", cond="z", reg="r7")   # a dominant bit can't lose
            d.raw_jpin(frame, 1, f"wait_{k}")      # the pin is low: a stuff bit follows already
            d.br(f"won_{k}", cond="nz", reg="r5")
            d.label(f"lost_{k}")
            lose(k)
            d.label(f"wait_{k}")
            d.raw_delay(3 * P // 4 - TO_WAIT)
            d.raw_jpin(ack, 0, f"lost_{k}")
            d.label(f"won_{k}")
            if k < 11:
                d.alu("shr", "r7", "r0", 14 - k)
            else:
                d.alu("and", "r7", "r0", 0xF)      # IDE and r0 dominant, then the DLC

    def end_of_frame() -> None:
        """The ACK delimiter and seven bits. A dominant last one isn't a receiver's error (CAN 2.0A,
        message validation)."""
        for _ in range(7):
            d.hold(frame, 1, owner="tx", prof=one, abort=True)
        d.xfer(1, frame, owner="tx", prof=one, src="ones")

    def tail(g: str) -> None:
        """The CRC to the end of frame, then the pushes."""
        d.label(f"crc_{g}")
        d.crc_get("r7")
        send(15, "r7", "r6")
        d.crc_feed("r6", 15)
        d.crc_get("r6")                            # 0: the CRC matches
        d.hold(frame, 1, owner="tx", prof=one, abort=True)
        d.alu("ne", "r7", "r6", 0)
        d.xfer(1, ack, owner="rx", prof=one, src="r7", dst="r5")
        with d.only("rx"):
            d.raw_delay(P - 4)                     # the owner is done as the bit starts
            d.raw_set(ack, 1)
        d.br(f"bad_{g}", cond="nz", reg="r6")
        end_of_frame()
        with d.only("rx", "mon"):
            d.push("r0")
            if g == "short":
                d.alu("and", "r7", "r0", 0x10)
                d.br("pushed_short", cond="nz", reg="r7")
            else:
                d.push("r1")
                d.push("r2")
                d.push("r3")
            d.alu("and", "r7", "r0", 0xF)
            if g == "short":
                d.br("pushed_short", cond="z", reg="r7")
                d.push("r1")
            d.alu("lt", "r7", "r7", 3 if g == "short" else 7)
            d.br(f"pushed_{g}", cond="nz", reg="r7")
            d.push("r2" if g == "short" else "r4")
            d.label(f"pushed_{g}")
            d.li("r0", IDLE)
        d.push("r5")
        d.br(f"frame_{g}")
        # A bad CRC: as many bits as the end of frame, so both ways reach the next SOF in the same
        # anchor states
        label(f"bad_{g}")
        with d.only("rx", "mon"):
            d.li("r0", ERROR)
            d.push("r0")
            d.li("r0", IDLE)
        if error_flag:
            d.xfer(1, frame, owner="tx", prof=one, src="ones")
            d.xfer(1, ack, owner="rx", prof=flag, src="zero")
            d.xfer(1, ack, owner="rx", prof=one, src="ones")
        else:
            end_of_frame()

    d.abort_to("resync")
    # start: 9.5 recessive bits, or resync
    d.xfer(1, frame, owner="tx", prof=one, src="ones")
    label("quiet")
    with d.only("rx", "mon"):
        d.li("r0", IDLE)
    d.hold(frame, 1, owner="tx", prof=half, abort=True)
    d.xfer(1, frame, owner="tx", prof=quiet, src="ones", check=True, abort=True)
    with d.only("tx"):
        d.raw_delay(10 * P)                        # past the quiet check, so SOF comes right after its own
    wait_for_frame("short")

    d.label("sof")
    d.br("quiet", cond="nz", reg="r7")             # gone by its sample point: a glitch
    d.crc_reset()                                  # SOF's 0 leaves a CRC of 0 at 0
    d.li("r6", 0)
    with d.only("tx"):
        d.br("first", cond="nz", reg="r5")
        lose(12)
        d.label("first")
        d.alu("shr", "r7", "r0", 15)
    with d.only("rx", "mon"):
        d.li("r0", 0)                              # in a frame: `resync` reports it
    for k in range(12):
        arbitrate(k)
    send(6, "r7", "r5")
    d.crc_feed("r6", 12)
    d.crc_feed("r5", 6)
    d.alu("and", "r7", "r5", 0x20)
    d.br("extended", cond="nz", reg="r7")
    with d.only("rx", "mon"):
        d.alu("shl", "r0", "r6", 4)
        d.alu("and", "r1", "r5", 0xF)
        d.alu("or", "r0", "r0", "r1")
    d.alu("and", "r7", "r6", 1)
    d.alu("and", "r5", "r5", 0xF)
    d.br("data", cond="z", reg="r7")
    d.li("r5", 0)                                  # a remote frame has no data, whatever its DLC
    d.label("data")
    for k in range(8):
        r, high = f"r{1 + k // 2}", k % 2 == 0
        d.br("crc_short" if k < 5 else "crc_long", cond="z", reg="r5")
        if high:
            with d.only("tx"):
                d.alu("shr", "r7", r, 8)
        send(8, "r7" if high else r, "r6")
        d.crc_feed("r6", 8)
        d.alu("sub", "r5", "r5", 1)
        with d.only("rx", "mon"):
            if high:
                d.alu("shl", r, "r6", 8)
            else:
                d.alu("or", r, r, "r6")
    tail("long")
    wait_for_frame("long")
    d.br("sof")
    tail("short")
    d.br("frame_short")

    d.label("extended")                            # skip it: on to a rise, then a quiet bus
    d.xfer(1, frame, owner="tx", prof=one, src="zero")
    d.br("rise")

    label("resync")                                # a stuff error, a form error or a busy bus
    with d.only("rx", "mon"):
        d.alu("add", "r7", "r0", 0x10000 - IDLE)
        d.br("told", cond="z", reg="r7")
        d.li("r7", ERROR)
        d.push("r7")
        d.label("told")
        d.nop()
    if error_flag:
        with d.only("rx"):
            d.alu("add", "r7", "r0", 0x10000 - IDLE)
            d.br("flagged", cond="z", reg="r7")
            d.raw_delay(P // 2 - 24)               # to the end of the bad bit
            d.raw_set(ack, 0)
            d.raw_delay(6 * P - 2)
            d.label("flagged")
            d.raw_set(ack, 1)
    d.label("rise")
    d.cond("rise", frame, owner="tx", prof=ifs)
    d.xfer(1, frame, owner="tx", prof=one, src="ones")
    d.br("quiet")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    out: list[int] = []
    for _ in range(n):
        size, rtr = rng.randrange(9), int(rng.random() < 0.2)
        data = [] if rtr else [rng.choice((0x00, 0xFF, rng.randrange(256))) for _ in range(size)]
        out += words(rng.randrange(0x7F0), data, rtr, size)
    return {"tx": out}


SPEC = ProtocolSpec(
    name="can",
    build=build,
    defaults=dict(bit_cycles=80, error_flag=False, tolerance_ppm=10000),    # 500 kbit/s at 40 MHz
    space=dict(bit_cycles=[80, 320], error_flag=[False, True], tolerance_ppm=[0, 10000]),
    payload=payload,
)
