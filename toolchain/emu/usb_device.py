"""A USB low-speed device as firmware for engine 0: it enumerates, then sends 2-byte mouse reports
(study draft, plan C2). A raw image, not a description: the compiler has one owner per line (isa
R1-owner), and a device has to turn D+ and D- around. The chip decides who drives by the owner field of
each step, so this program receives with steps the PC owns (P0), sends with its own (P1), and lets go
with RAW REL. T1 to T5 say nothing about it: tests/test_usb_device.py is its check.

Lines: L0 D+ and L1 D- (the PC's, so RUN drives neither), L2 the top of the 1.5 kohm pull-up on D-
(high from RUN, so RUN is the plug and a RUN stop the unplug), L3 an unused pin that must sit still.

Reports: the host writes two words per report into engine 0's TX FIFO, any word and then the report
(`report`). The first is a doorbell. POP would stall on an empty FIFO and a silent device is an error,
so the program tries the doorbell with an XFER that can't stall (`probe`), answers NAK, and POPs the
report at the next poll. Two reports fit in the FIFO.

Registers: r7 the 16-bit field of a token for this address, endpoint 0, CRC5 included, so one compare
checks all three; r6 the state: [6:0] the next endpoint 0 packet (0: STALL), [7] the doorbell was taken,
[8] r5 holds an unacknowledged report, [9] endpoint 1's toggle, a carry out of [8]; r5 the report, or
the address SET_ADDRESS gave until its status stage ends; r0-r4 scratch."""
from __future__ import annotations

from .image import IDLE, BusCfg, CrcCfg, Image, LaneCfg, LineCfg, Profile
from .isa import (F_ABORT, F_REG, F_RESYNC, INF, AluOp, BrCond, BusKind, CondKind, CrcOp, Dst, Instr, Op, Owner,
                  RawOp, Src, cond_operand, encode, li, xfer_operand)

DP, DM, PULLUP, SPARE = range(4)
PC, ME = Owner.P0, Owner.P1             # step owners; run the engine as Role.P1
USB, PROBE = 0, 1                       # lanes
P_IDLE, P_BIT, P_TURN, P_EOP, P_PROBE = range(5)
OUT, IN, SETUP, DATA0, DATA1, ACK, NAK, STALL = 0xE1, 0x69, 0x2D, 0xC3, 0x4B, 0xD2, 0x5A, 0x1E
ARMED, HELD, TOGGLE = 0x80, 0x100, 0x200   # r6's flags
RESIDUE = 0xB001                        # CRC-16/USB's register after a good packet and its CRC

DEVICE = bytes([18, 1, 0x10, 0x01, 0, 0, 0, 8, 0x09, 0x12, 0x01, 0x00, 0, 1, 0, 0, 0, 1])  # 1209:0001, pid.codes' test id
REPORT = bytes([
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x09, 0x01, 0xA1, 0x00,                       # a mouse, a pointer:
    0x05, 0x09, 0x19, 0x01, 0x29, 0x03, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x03, 0x81, 0x02,  # 3 buttons,
    0x95, 0x05, 0x81, 0x01,                                                           # 5 bits of padding,
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x15, 0xF9, 0x25, 0x07, 0x75, 0x04, 0x95, 0x02, 0x81, 0x06,  # X and Y, 4 bits
    0xC0, 0xC0])
CONFIG = bytes([9, 2, 34, 0, 1, 1, 0, 0xC0, 0,             # one interface, self-powered
                9, 4, 0, 0, 1, 3, 0, 0, 0,                 # HID, no boot protocol
                9, 0x21, 0x11, 0x01, 0, 1, 0x22, len(REPORT), 0,
                7, 5, 0x81, 3, 8, 0, 10])                  # endpoint 1 IN, interrupt, every 10 ms


def token(addr: int, endpoint: int) -> int:
    """A token's 16 bits after the PID, sent LSB first: address, endpoint, CRC5."""
    v = addr | endpoint << 7
    x = v ^ 0x1F
    for _ in range(11):
        x = x >> 1 ^ (0x14 if x & 1 else 0)
    return v | (x ^ 0x1F) << 11


def report(dx: int, dy: int, buttons: int = 0) -> list[int]:
    """The host's TX words for one report; dx and dy from -7 to 7."""
    return [1, buttons & 7 | (dx & 0xF) << 8 | (dy & 0xF) << 12]


class _Asm:
    def __init__(self):
        self.code: list[tuple[Instr, str | None]] = []
        self.labels: dict[str, int] = {}

    def label(self, name: str) -> None:
        assert name not in self.labels, name
        self.labels[name] = len(self.code)

    def op(self, op: Op, to: str | None = None, **f) -> None:
        self.code.append((Instr(op, **f), to))

    def words(self) -> list[int]:
        return [encode(i if to is None else Instr(**{**vars(i), "operand": i.operand | self.labels[to]}))
                for i, to in self.code]

    def li(self, rd, v): self.code.append((li(rd, v), None))
    def alu(self, op, rd, ra, imm): self.op(Op.ALU, rd=rd, ra=ra, sub=AluOp[op], operand=imm)
    def alur(self, op, rd, ra, rb): self.op(Op.ALU, rd=rd, ra=ra, sub=AluOp[op], operand=rb, flags=F_REG)
    def br(self, to): self.op(Op.BR, to, sub=BrCond.ALWAYS)
    def bz(self, r, to): self.op(Op.BR, to, ra=r, sub=BrCond.Z)
    def bnz(self, r, to): self.op(Op.BR, to, ra=r, sub=BrCond.NZ)
    def raw(self, op, line=0, **f): self.op(Op.RAW, ra=line, sub=op, **f)
    def jump_if_high(self, line, to): self.op(Op.RAW, to, ra=line, sub=RawOp.JPIN, operand=1 << 11)

    def crc(self, op, r=0): self.op(Op.CRC, sub=op, **{"rd" if op == CrcOp.GET else "ra": r}, operand=15 if op == CrcOp.FEED else 0)

    def cond(self, kind, line, owner, prof, flags=0):
        self.op(Op.COND, owner=owner, line=line, prof=prof, operand=cond_operand(kind), flags=flags)

    def recv(self, n, r=None):
        dst = Dst.DISCARD if r is None else Dst(8 + r)
        self.op(Op.XFER, owner=PC, line=USB, prof=P_BIT, operand=xfer_operand(n, Src.ZERO, dst), flags=F_RESYNC)

    def send(self, n, r):
        self.op(Op.XFER, owner=ME, line=USB, prof=P_BIT, operand=xfer_operand(n, Src(8 + r), Dst.DISCARD))


def _le(b: bytes) -> list[int]:
    return [b[i] | (b[i + 1] << 8 if i + 1 < len(b) else 0) for i in range(0, len(b), 2)]


def _header(pid: int) -> int:
    return 0x80 | pid << 8              # SYNC and the PID, LSB first


# Endpoint 0's packets, in the order an ACK steps through them. A code with no packet answers STALL.
ZLP, ADDR = 1, 2                        # status stages; ADDR's ACK moves to the new address (code 3)
def _packets() -> tuple[dict[int, tuple[int, bytes]], dict[str, int]]:
    out: dict[int, tuple[int, bytes]] = {ZLP: (DATA1, b""), ADDR: (DATA1, b"")}
    first: dict[str, int] = {}
    code = ADDR + 2
    for name, data, short in (("device", DEVICE, False), ("config", CONFIG, False), ("config9", CONFIG[:9], False),
                              ("report", REPORT, True)):
        first[name] = code
        chunks = [data[i:i + 8] for i in range(0, len(data), 8)] + ([b""] if short else [])
        for k, c in enumerate(chunks):  # `short`: a full last packet needs an empty one after it (USB 2.0 §8.5.3.2)
            out[code] = (DATA0 if k & 1 else DATA1, c)
            code += 1
        code += 1
    return out, first


def build(bit_cycles: int = 27, turn: int = 110) -> Image:
    """`bit_cycles`: 27 at 40 MHz (1.23 % slow; ±1.5 % is allowed), 26 at 39 MHz (exact). `turn`: cycles
    from the PC's SE0 to the J the chip drives a bit before its SYNC."""
    a, (pkts, first) = _Asm(), _packets()
    A = AluOp

    def packet():                       # the next packet's PID into r0; an SE0 while waiting goes to `se0`
        a.cond(CondKind.RISE, DP, PC, P_IDLE, F_ABORT)
        a.recv(8)
        a.recv(8, 0)

    def eop():
        a.cond(CondKind.STOP, 0, PC, P_IDLE)

    def drive():                        # J for a bit, then SYNC and the PID from r4
        a.cond(CondKind.FALL, DP, ME, P_TURN)
        a.op(Op.HOLD, owner=ME, line=DP, prof=P_BIT, operand=0)
        a.send(16, 4)

    a.label("reset")
    a.li(7, token(0, 0))
    a.alu("AND", 6, 6, ARMED)
    a.label("in_reset")
    a.jump_if_high(DM, "main")
    a.br("in_reset")

    a.label("main")
    a.raw(RawOp.EVT, rd=4, operand=3)
    packet()
    a.label("pid")                      # r0 is a PID: a token's low bits are 01
    a.alu("AND", 4, 0, 3)
    a.alu("EQ", 4, 4, 1)
    a.bz(4, "skip")
    a.recv(16, 1)
    eop()
    a.alur("XOR", 4, 1, 7)
    a.bz(4, "ep0")
    a.li(3, token(0, 1) ^ token(0, 0))  # the same for every address: CRC5 is linear
    a.alur("EQ", 4, 4, 3)
    a.bz(4, "se0")
    a.alu("EQ", 4, 0, IN)
    a.bnz(4, "ep1")
    a.br("se0")
    a.label("skip")
    eop()
    a.label("se0")                      # abort_pc. An SE0 began 20 to 40 cycles ago: an EOP, which hubs may
                                        # stretch to 1.8 us, or a bus reset (2.5 us or more)
    for wait in 60, 76:                 # twice: a keep-alive may follow the EOP at once
        a.raw(RawOp.DELAY, operand=wait)
        a.jump_if_high(DM, "main")
    a.br("reset")

    # ---- endpoint 0
    a.label("ep0")
    a.alu("EQ", 4, 0, IN)
    a.bnz(4, "in0")
    a.alu("EQ", 4, 0, SETUP)
    a.bnz(4, "setup")
    packet()                            # OUT: only an empty status stage is taken
    a.alu("AND", 4, 0, 3)
    a.alu("EQ", 4, 4, 3)
    a.bz(4, "pid")
    a.recv(16, 1)
    eop()
    a.alu("AND", 4, 6, 0x7F)
    a.bz(4, "stall")
    a.bnz(1, "se0")
    a.label("ack")
    a.li(4, _header(ACK))
    a.br("handshake")
    a.label("nak")
    a.li(4, _header(NAK))
    a.br("handshake")
    a.label("stall")
    a.li(4, _header(STALL))
    a.label("handshake")
    a.li(3, 0)
    drive()
    a.br("end")

    a.label("setup")
    packet()
    a.alu("EQ", 4, 0, DATA0)
    a.bz(4, "pid")
    a.crc(CrcOp.RESET)
    for r in range(5):
        a.recv(16, r)
        if r < 4:
            a.crc(CrcOp.FEED, r)
    eop()
    a.crc(CrcOp.FEED, 4)
    a.crc(CrcOp.GET, 4)
    a.bnz(4, "se0")
    # decoded before the ACK: the turnaround has room, and a repeated SETUP decodes the same again
    a.alu("AND", 6, 6, ARMED | HELD | TOGGLE)
    def is_request(r0, to, branch):
        a.li(4, r0)
        a.alur("EQ", 4, 0, 4)
        branch(4, to)
    is_request(0x0680, "get_descriptor", a.bnz)
    is_request(0x0681, "get_hid", a.bnz)
    a.alu("AND", 4, 0, 0x80)
    a.alur("OR", 4, 4, 3)
    a.bnz(4, "ack")                     # a data stage we don't have: STALL there
    is_request(0x0500, "set_address", a.bnz)
    is_request(0x0900, "no_data", a.bz)
    a.alu("AND", 6, 6, ARMED)           # SET_CONFIGURATION: endpoint 1 starts at DATA0
    a.label("no_data")
    a.alu("ADD", 6, 6, ZLP)
    a.br("ack")
    a.label("set_address")
    a.alu("ADD", 5, 1, 0)
    a.alu("AND", 6, 6, ARMED)
    a.alu("ADD", 6, 6, ADDR)
    a.br("ack")
    a.label("get_hid")
    a.alu("SHR", 4, 1, 8)
    a.alu("EQ", 4, 4, 0x22)
    a.bz(4, "ack")
    a.alu("ADD", 6, 6, first["report"])
    a.br("ack")
    a.label("get_descriptor")
    a.alu("SHR", 4, 1, 8)
    a.alu("SUB", 4, 4, 1)
    a.bz(4, "get_device")
    a.alu("SUB", 4, 4, 1)
    a.bnz(4, "ack")
    a.alu("ADD", 6, 6, first["config"])
    a.alu("EQ", 4, 3, 9)                # every host asks for the first 9 bytes, then for all
    a.bz(4, "ack")
    a.alu("ADD", 6, 6, first["config9"] - first["config"])
    a.br("ack")
    a.label("get_device")
    a.alu("ADD", 6, 6, first["device"])
    a.br("ack")

    a.label("in0")
    a.alu("AND", 4, 6, 0x7F)
    blocks: dict[tuple[int, bytes], str] = {}
    at = 0
    for code, p in pkts.items():
        a.alu("SUB", 4, 4, code - at)
        a.bz(4, blocks.setdefault(p, f"packet{code}"))
        at = code
    a.br("stall")
    for (pid, data), name in blocks.items():
        a.label(name)
        for r, w in enumerate(_le(data)):
            a.li(r, w)
        a.li(4, _header(pid))
        if len(data) < 8:
            a.li(3, 1)
        a.br(f"send{len(data)}")

    # ---- endpoint 1
    a.label("ep1")
    a.alu("AND", 4, 6, HELD)
    a.bnz(4, "send_report")
    a.alu("AND", 4, 6, ARMED)
    a.bz(4, "probe")
    a.op(Op.POP, rd=5)
    a.alu("XOR", 6, 6, ARMED | HELD)
    a.label("send_report")
    a.alu("ADD", 0, 5, 0)
    a.li(3, HELD)                       # its ACK carries HELD into TOGGLE
    a.li(4, _header(DATA0))
    a.alu("AND", 1, 6, TOGGLE)
    a.bz(1, "send2")
    a.li(4, _header(DATA1))
    a.br("send2")
    a.label("probe")                    # a clocked XFER whose clock never comes: with the FIFO empty it logs
    a.raw(RawOp.EVT, rd=4, operand=0x20)   # UNDERRUN and takes nothing, else it takes the word; it then times out
    a.op(Op.XFER, owner=ME, line=PROBE, prof=P_PROBE, operand=xfer_operand(1, Src.FIFO, Dst.DISCARD))
    a.raw(RawOp.EVT, rd=4, operand=0x24)
    a.alu("AND", 4, 4, 0x20)
    a.bnz(4, "nak")
    a.alu("OR", 6, 6, ARMED)
    a.br("nak")

    # ---- a data packet: r4 the header, r0-r3 the data, r3 what its ACK adds to r6
    a.label("send8")
    a.crc(CrcOp.RESET)
    for r in range(4):
        a.crc(CrcOp.FEED, r)
    drive()
    for r in range(4):
        a.send(16, r)
    a.li(3, 1)
    a.br("send_crc")
    a.label("send2")
    a.crc(CrcOp.RESET)
    a.crc(CrcOp.FEED, 0)
    drive()
    a.send(16, 0)
    a.br("send_crc")
    a.label("send1")
    a.crc(CrcOp.RESET)
    a.op(Op.CRC, sub=CrcOp.FEED, ra=0, operand=7)
    drive()
    a.send(8, 0)
    a.br("send_crc")
    a.label("send0")
    a.crc(CrcOp.RESET)
    drive()
    a.label("send_crc")
    a.crc(CrcOp.GET, 4)
    a.li(0, RESIDUE ^ 0xFFFF)
    a.alur("XOR", 4, 4, 0)
    a.send(16, 4)
    a.label("end")                      # SE0 for 2 bits, J for one, let go. Only one line is high in the last
    a.raw(RawOp.DELAY, operand=4)       # bit: dropping that one makes the SE0, on time to the cycle
    a.jump_if_high(DP, "end_k")
    a.cond(CondKind.FALL, DM, ME, P_IDLE)
    a.br("end_se0")
    a.label("end_k")
    a.cond(CondKind.FALL, DP, ME, P_IDLE)
    a.label("end_se0")
    a.cond(CondKind.RISE, DM, ME, P_EOP)
    a.raw(RawOp.DELAY, operand=bit_cycles - 3)
    a.raw(RawOp.REL, DP)
    a.raw(RawOp.REL, DM)
    a.raw(RawOp.EVT, rd=4, operand=3)   # the chip's own EOP
    a.bz(3, "main")
    packet()
    a.alu("EQ", 4, 0, ACK)
    a.bz(4, "pid")
    a.alur("ADD", 6, 6, 3)
    eop()
    a.alu("AND", 4, 6, 0x7F)
    a.alu("EQ", 4, 4, ADDR + 1)
    a.bz(4, "se0")
    a.alu("AND", 6, 6, ARMED)           # the new address: the host waits 2 ms (USB 2.0 §9.2.6.3)
    a.alu("XOR", 0, 5, 0x1F)
    a.li(2, 11)
    a.label("crc5")
    a.alu("AND", 1, 0, 1)
    a.alu("SHR", 0, 0, 1)
    a.bz(1, "crc5_next")
    a.alu("XOR", 0, 0, 0x14)
    a.label("crc5_next")
    a.alu("SUB", 2, 2, 1)
    a.bnz(2, "crc5")
    a.alu("XOR", 0, 0, 0x1F)
    a.alu("SHL", 0, 0, 11)
    a.alur("OR", 7, 5, 0)
    a.br("main")

    pcs: dict[int, str] = {v: k for k, v in a.labels.items()}
    return Image(
        name="usb_device", parties=("pc", "device"), words=a.words(),
        profiles=[IDLE, Profile("BIT", bit_cycles - 2, bit_cycles, bit_cycles + 1), Profile("TURN", 0, turn, INF),
                  Profile("EOP", 0, 2 * bit_cycles, INF), Profile("PROBE", 0, 2, 2)],
        lines=[LineCfg("dp", "pp", PC, idle=0), LineCfg("dm", "pp", PC, idle=1), LineCfg("pullup", "pp", ME, idle=1),
               LineCfg("spare", "pp", PC, idle=1)],
        lanes=[LaneCfg(DP, data2=DM, nrzi=1, stuff_n=7, d2_comp=1), LaneCfg(SPARE, clk=SPARE, cpol=1, cpha=1)],
        abort_pc=a.labels["se0"], debug=pcs, crc=CrcCfg(16, 0x8005, 0xFFFF, RESIDUE, True),
        bus=BusCfg(BusKind.SE0, DP, DM, confirm=14))
