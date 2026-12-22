"""I2C register read: START, the address with R/W = 0, the register number, a repeated START, the
address with R/W = 1, `data_bytes` bytes from the target, STOP. A sensor's WHO_AM_I read and an
EEPROM's random read look like this; MCU drivers send it with a repeated START (demo steps 8, 9).

The lines, lane and bus are the write's (`i2c.py`): SDA a shared OD line, SCL an OD line the
controller owns, a cpol 1, cpha 1 lane with `ldelay`, bits of half period H, MSB first.

- The controller's host pushes, per transaction, the address byte with W (address << 1), the
  register number, and the address byte with R (address << 1 | 1). The controller takes the first
  with SCL and SDA high, so a POP stall ends at its own START, as in the write. The other two come
  straight from its TX FIFO, in XFERs it clocks.
- The target serves `values`, compiled into the image: on I2C the target doesn't clock, so a POP
  could leave it late for the controller's clock (isa §6 T5-stall). With `regs` (a register map,
  register -> byte) it serves the map instead, as a real device does: byte i of a read is
  `regs[reg + i]` (the register auto-increments), and a register not in the map reads `default`.
  It looks the register up in a role block while SCL is low in the repeated START: a binary
  search on the register number, so the work grows with log2 of the map's size (about 2
  instructions a level, plus one LI a byte). A controller must hold SCL low there for the
  lookup (the compiler sizes it against this description's H): at most 46 cycles, inside fast
  mode's 1.3 us (52 cycles at 40 MHz), for any map that fits. `register_map` builds the map from a monitor's run:
  the device stand-in (plan B1) is a monitor run, then a target built from what it saw. It ACKs only its own
  address, with W and then with R, in a lead block like the write's, and pushes the register
  number into RX for its host.
- The controller reads the ACK of each address in a lead block. On a NACK it
  drops what is left of the transaction from TX, pushes NACK (0x100, above any byte) into RX, and
  STOPs. Otherwise it pushes the bytes it reads into RX, ACKs each but the last, and NACKs the
  last, as the I2C spec asks.
- The target reads the controller's ACK after each byte but its last, in a lead block: on a NACK
  (an MCU reading fewer bytes than `data_bytes`) it waits for the STOP and starts over.
- The repeated START: SCL low (the target lets SDA go, isa §4.3 let-go), SCL high with SDA high,
  then SDA falls while SCL is high. The STOP: a ZERO bit (SCL low, SDA low `ldelay` later, the
  data hold; SCL high), then SDA rises. A target follows it like any bit.
- `stretch` (default on): a target may hold SCL low, and the controller waits for it to rise.

Limits: the register's ACK isn't checked (a lead block there would end where the repeated START's
SCL fall does, R3-lead). The target answers reads only (a register write, START W reg data STOP, confuses it until
the next STOP), and without `regs` it serves the same `values` whatever the register. A monitor pushes the
register number and the bytes of any device's read, unchecked; on a NACKed read address it has
pushed the register number alone, and its BUS event marks that transaction. A controller that
reads more than `data_bytes` gets 0xFF for the rest: the target waits for the STOP.
"""
from __future__ import annotations

from ..desc import MON, Description
from ..isa import INF
from . import ProtocolSpec

NACK = 0x100
DEFAULT_VALUES = (0x68, 0xA5, 0x3C, 0x01)      # 0x68: a common WHO_AM_I answer
VALUE_REGS = ("r5", "r6", "r7", "r0")


def values_for(data_bytes: int = 1, values: tuple[int, ...] | None = None, **_) -> list[int]:
    vals = list(DEFAULT_VALUES[:data_bytes] if values is None else values)
    if len(vals) != data_bytes or not 1 <= data_bytes <= len(VALUE_REGS) or any(not 0 <= v < 256 for v in vals):
        raise ValueError(f"need 1..{len(VALUE_REGS)} values, one byte each, for data_bytes = {data_bytes}")
    return vals


def check_regs(regs: dict[int, int], default: int) -> None:
    if not regs:
        raise ValueError("regs: an empty register map; leave it out to serve `values`")
    if any(not 0 <= r < 256 or not 0 <= v < 256 for r, v in regs.items()) or not 0 <= default < 256:
        raise ValueError("regs: registers and values are bytes, and so is default")


def serves(reg: int, data_bytes: int, regs: dict[int, int] | None = None, default: int = 0xFF,
           values: tuple[int, ...] | None = None, **_) -> list[int]:
    """The bytes the target sends for a read of `reg`: what a test expects on the wire."""
    if regs is None:
        return values_for(data_bytes, values)
    return [regs.get((reg + i) & 0xFF, default) for i in range(data_bytes)]


def register_map(mon_rx: list[int], data_bytes: int = 1, strict: bool = False) -> dict[int, int]:
    """The register map a monitor saw: its RX is, per read, the register then `data_bytes` bytes
    (with or without `regs`). Byte i of a read is register `reg + i`. A register read again with
    another value (a sensor's data) keeps the last, or raises with `strict`. A monitor's RX holds no
    marker between reads, so a run with a NACKed read address (a register alone, flagged by a BUS
    event) can't be parsed: check the monitor's events first."""
    step = 1 + data_bytes
    if len(mon_rx) % step or any(not 0 <= w < 256 for w in mon_rx):
        raise ValueError(f"monitor RX: {len(mon_rx)} words, not reads of 1 + {data_bytes} bytes")
    regs: dict[int, int] = {}
    for k in range(0, len(mon_rx), step):
        reg = mon_rx[k]
        for i, v in enumerate(mon_rx[k + 1:k + step]):
            r = (reg + i) & 0xFF
            if strict and regs.get(r, v) != v:
                raise ValueError(f"register {r:#04x} read as {regs[r]:#04x} and then {v:#04x}")
            regs[r] = v
    return regs


def lookup(d: Description, reg: str, tmp: str, regs: dict[int, int], data_bytes: int, default: int) -> None:
    """Load VALUE_REGS[:data_bytes] with regs[reg + i] (else `default`) by a binary search on the
    sorted registers whose reads the map changes: each level is an LT and a BR, each leaf an NE, a
    BR, an LI a byte and a BR. Registers between the keys read `default`, at the `miss` leaf."""
    keys = sorted({(r - i) & 0xFF for r in regs for i in range(data_bytes)})
    out = VALUE_REGS[:data_bytes]
    n = [0]

    def fresh(stem: str) -> str:
        n[0] += 1
        return f"lk_{stem}{n[0]}"

    def node(ks: list[int]) -> None:
        if len(ks) == 1:
            k = ks[0]
            d.alu("ne", tmp, reg, k)
            d.br("lk_miss", cond="nz", reg=tmp)
            for i, rd in enumerate(out):
                d.li(rd, regs.get((k + i) & 0xFF, default))
            d.br("lk_done")
            return
        mid = len(ks) // 2
        left = fresh("lt")
        d.alu("lt", tmp, reg, ks[mid])
        d.br(left, cond="nz", reg=tmp)
        node(ks[mid:])
        d.label(left)
        node(ks[:mid])

    node(keys)
    d.label("lk_miss")
    for rd in out:
        d.li(rd, default)
    d.label("lk_done")


def build(half_cycles: int = 20, data_bytes: int = 1, address: int = 0x5A, ldelay: int = 12,
          tolerance_ppm: int = 20000, values: tuple[int, ...] | None = None, stretch: bool = True,
          regs: dict[int, int] | None = None, default: int = 0xFF) -> Description:
    H = half_cycles
    vals = values_for(data_bytes, values)
    if regs is not None:
        if values is not None:
            raise ValueError("give values or regs, not both")
        check_regs(regs, default)
    d = Description("i2c_reg", parties=("ctl", "tgt"), tolerance_ppm=tolerance_ppm)
    sda = d.line("sda", "od", owner="shared", idle=1)
    scl = d.line("scl", "od", owner="ctl", idle=1)
    d.bus("i2c", sda, scl)
    lane = d.lane("L", sda, clk=scl, cpol=1, cpha=1, ldelay=ldelay, stretch=stretch)
    half = d.profile("HALF", nom=H, min=0, max=INF)
    wait = d.profile("WAIT", nom=H, min=0, max=INF)

    def stop() -> None:
        # a ZERO bit: SCL low, SDA low ldelay later (the lane's data hold), SCL high; then SDA rises
        d.xfer(1, lane, owner="ctl", prof=half, src="zero", abort=True)
        d.cond("stop", owner="ctl", prof=wait)

    def target_acks(want: int, label: str) -> None:
        """The target ACKs `want` (in r2): otherwise it waits for the STOP and starts over."""
        with d.lead("tgt"):
            d.alu("ne", "r3", "r2", want)
            d.br(f"{label}_no", cond="nz", reg="r3")
            d.br(label)
            d.label(f"{label}_no")
            d.cond("stop", owner="ctl", prof=wait)
            d.br("frame")
        d.label(label)
        d.xfer(1, lane, owner="tgt", prof=half, src="zero", dst="r4", abort=True)

    def controller_reads_ack(drop: int, label: str) -> None:
        """On a NACK the controller drops `drop` TX words, pushes NACK and STOPs."""
        with d.lead("ctl"):
            d.br(label, cond="z", reg="r4")
            for _ in range(drop):
                d.pop("r6")
            d.li("r6", NACK)
            d.push("r6")
            stop()
            d.br("frame")
        d.label(label)

    if regs is None:
        with d.only("tgt"):
            for reg, v in zip(VALUE_REGS, vals):
                d.li(reg, v)
    d.abort_to("frame")
    d.label("frame")
    with d.only("ctl"):
        d.pop("r1")  # the address byte with W
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="r1", dst="r2", msb_first=True, abort=True)
    target_acks(address << 1, "ack_w")
    controller_reads_ack(2, "reg")
    # the register: into RX at the target and monitor, or with `regs` into r1 (the controller's own
    # r1 is popped afresh each frame)
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", dst="fifo" if regs is None else "r1", msb_first=True,
           abort=True)
    d.xfer(1, lane, owner="tgt", prof=half, src="zero", abort=True)
    # the repeated START
    d.cond("fall", scl, owner="ctl", prof=wait)
    if regs is not None:
        # with SCL low, the longer half: I2C's SCL high may be short (0.6 us in fast mode, 24 cycles
        # at 40 MHz) where its low is 1.3 us, and an MCU's may be shorter than the H the compiler
        # checks against, so work here before SCL's fall would miss it (review 12-22)
        with d.only("tgt", MON):
            d.push("r1")
        with d.only("tgt"):
            lookup(d, "r1", "r3", regs, data_bytes, default)
    d.cond("rise", scl, owner="ctl", prof=wait)
    d.cond("start", owner="ctl", prof=wait)
    d.xfer(8, lane, owner="ctl", prof=half, src="fifo", dst="r2", msb_first=True, abort=True)
    target_acks(address << 1 | 1, "ack_r")
    controller_reads_ack(0, "data")
    for i, reg in enumerate(VALUE_REGS[:data_bytes]):
        last = i == data_bytes - 1
        d.xfer(8, lane, owner="tgt", prof=half, src=reg, dst="fifo", msb_first=True, abort=True)
        d.xfer(1, lane, owner="ctl", prof=half, src="ones" if last else "zero", dst="r4", abort=True)
        if not last:
            with d.lead("tgt"):                 # NACKed before its last byte: wait for the STOP
                d.br(f"more{i}", cond="z", reg="r4")
                d.cond("stop", owner="ctl", prof=wait)
                d.br("frame")
            d.label(f"more{i}")
    stop()
    d.br("frame")
    return d


def payload(rng, n: int, address: int = 0x5A, **_) -> dict[str, list[int]]:
    ctl: list[int] = []
    for _ in range(n):
        ctl += [address << 1, rng.randrange(256), address << 1 | 1]
    return {"ctl": ctl, "tgt": []}


SPEC = ProtocolSpec(
    name="i2c_reg",
    build=build,
    defaults=dict(half_cycles=20, data_bytes=1, address=0x5A, ldelay=12, tolerance_ppm=20000, stretch=True),
    # 200 is 100 kHz at 40 MHz and 52 is 385 kHz; ldelay 12 is 300 ns there
    space=dict(half_cycles=[20, 52, 200], data_bytes=[1, 2, 4], address=[0x08, 0x50, 0x68], ldelay=[1, 2, 12, 15],
               tolerance_ppm=[0, 20000], stretch=[False, True]),
    payload=payload,
)
