"""References for the blind acceptance tests of the CRC unit, the CODEC lanes and the SE0 bus.

Everything here comes from docs/design (isa §1-4, §7, architecture §3-5) and public standards, not
from the model (`toolchain/emu/model`) or the RTL. No cocotb: test_accept_crc.py and
test_accept_codec.py run the cases on the chip, `python accept_ref.py` checks the references
against each other and the statement table against the tests.

- `Crc`: polynomial division one bit at a time, checked against the public catalogue.
- `Codec`: §4.10's encode and decode. `usb_wire` and `can_wire` build the same wire the way the two
  standards describe it (stuff the bits, then NRZI; a complement after five equal bits).
- `Ref`: what one engine does with a program, cycle by cycle, for the instructions the cases use.
- `Case`: a program with its tables, stimulus and hand-written slot strings.
"""

import random
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from emu.isa import (BrCond, CondKind, CrcOp, Dst, F_ABORT, F_CHK, F_MSB, F_RESYNC, Instr, Op, Owner,  # noqa: E402
                     RawOp, Role, Src, cond_operand, li, role_if_operand, xfer_operand)

SYNC_LAT, EDGE_LAT, QUANT, ISSUE = 2, 3, 1, 2                        # isa §1
INF = 0xFFFF
OVERRUN, LEVEL, EDGE, ABORT, ILLEGAL = 0, 3, 4, 6, 10                # isa §7
STOP_BIT = 1 << 1                                                    # evt (isa §4.1)
COND, HOLD, XFER = 1, 2, 3                                           # tr_op (architecture §5)
SE0 = 3                                                              # BUS_KIND (architecture §4)
P0, P1, MON = int(Role.P0), int(Role.P1), int(Role.MON)
HALT, NOP = Instr(Op.HALT), Instr(Op.NOP)


# ---------------------------------------------------------------- CRC (isa §4.4)

def rev(v, n):
    return int(f"{v:0{n}b}"[::-1], 2)


@dataclass(frozen=True)
class Crc:
    """A catalogue entry (width, poly, init, refin = refout, xorout) and its value for "123456789"."""
    name: str
    width: int
    poly: int
    init: int = 0
    refl: bool = False
    xorout: int = 0
    check: int | None = None

    def table(self):
        """0x044C-0x0453 (architecture §4)."""
        b = [self.width, int(self.refl)]
        for v in (self.poly, self.init, self.xorout):
            b += [v & 0xFF, v >> 8]
        return bytes(b)

    def order(self, value, n):
        """FEED's low n bits in the order they are shifted in."""
        return [value >> (k if self.refl else n - 1 - k) & 1 for k in range(n)]

    def bits(self, reg, bits):
        """The remainder, unreflected, after shifting `bits` in."""
        for b in bits:
            top = reg >> (self.width - 1) & 1
            reg = (reg << 1) & ((1 << self.width) - 1)
            if top ^ b:
                reg ^= self.poly
        return reg

    def get(self, reg):
        """GET: the state (held reflected with lsb_first) ^ xorout."""
        return (rev(reg, self.width) if self.refl else reg) ^ self.xorout

    def message(self, data):
        return self.get(self.bits(self.init, [b for c in data for b in self.order(c, 8)]))


CHECK = b"123456789"
CATALOGUE = [
    # the three isa §4.4 names; every init and xorout in them reads the same in both bit orders
    Crc("CCITT-FALSE", 16, 0x1021, 0xFFFF, check=0x29B1),
    Crc("MODBUS", 16, 0x8005, 0xFFFF, True, check=0x4B37),
    Crc("CRC-5/USB", 5, 0x05, 0x1F, True, 0x1F, check=0x19),
    # init not a palindrome, reflected: RESET must reflect it
    Crc("CRC-16/RIELLO", 16, 0x1021, 0xB2AA, True, check=0x63D0),
    Crc("CRC-16/TMS37157", 16, 0x1021, 0x89EC, True, check=0x26B1),
    # init not a palindrome, not reflected: RESET must not reflect it
    Crc("CRC-11/FLEXRAY", 11, 0x385, 0x01A, check=0x5A3),
    # xorout not a palindrome
    Crc("CRC-16/DECT-R", 16, 0x0589, 0, False, 0x0001, check=0x007E),
    Crc("CRC-15/MPT1327", 15, 0x6815, 0, False, 0x0001, check=0x2566),
    # the narrow widths and the protocols the chip targets
    Crc("CRC-15/CAN", 15, 0x4599, check=0x059E),
    Crc("CRC-3/GSM", 3, 0x3, 0, False, 0x7, check=0x4),
    Crc("CRC-3/ROHC", 3, 0x3, 0x7, True, check=0x6),
    Crc("CRC-4/G-704", 4, 0x3, 0, True, check=0x7),
    Crc("CRC-6/DARC", 6, 0x19, 0, True, check=0x26),
    Crc("CRC-7/MMC", 7, 0x09, check=0x75),
    Crc("CRC-8/SMBUS", 8, 0x07, check=0xF4),
    Crc("CRC-8/MAXIM-DOW", 8, 0x31, 0, True, check=0xA1),
    Crc("CRC-10/ATM", 10, 0x233, check=0x199),
    Crc("CRC-12/DECT", 12, 0x80F, check=0xF5B),
    Crc("CRC-13/BBC", 13, 0x1CF5, check=0x04FA),
    Crc("CRC-14/DARC", 14, 0x0805, 0, True, check=0x082D),
]
# Width 1 with poly 1 is parity: "123456789" holds 3+3+4+3+4+4+5+3+4 = 33 ones, odd.
PARITY = [Crc("parity", 1, 1, 0, r, 0, check=1) for r in (False, True)]
# Widths no catalogue entry covers, and init and xorout unequal to their own reflection.
ODD = [Crc("w2", 2, 0x3, 0x1, True, 0x2), Crc("w9", 9, 0x119, 0x0B3, True, 0x01D),
       Crc("w9n", 9, 0x0D2, 0x135, False, 0x0E1), Crc("w16", 16, 0xA6BC, 0x1234, True, 0xFEC1)]

# The message in feeds of every length 1-16: each list adds up to 72 bits.
CHUNKS = ([1, 16, 15, 2, 14, 3, 13, 8], [4, 5, 6, 7, 9, 10, 11, 12, 8])


def crc_op(sub, reg=0, n=1, junk=0):
    """RESET, FEED reg n, GET reg. `junk` fills the bits FEED ignores: operand [11:4]."""
    if sub == CrcOp.FEED:
        return Instr(Op.CRC, sub=int(sub), ra=reg, operand=(n - 1) | junk << 4)
    return Instr(Op.CRC, sub=int(sub), rd=reg if sub == CrcOp.GET else 0)


def message_program(refl):
    """The check message through each of CHUNKS, PUSHing the CRC after each: no gap between a FEED
    and the next instruction, and junk above each chunk in its register."""
    c = Crc("order", 1, 1, refl=refl)
    stream = [b for ch in CHECK for b in c.order(ch, 8)]
    prog, rng = [], random.Random(1)
    for chunks in CHUNKS:
        prog.append(crc_op(CrcOp.RESET))
        at = 0
        for n in chunks:
            bits = stream[at:at + n]
            at += n
            v = sum(b << (k if refl else n - 1 - k) for k, b in enumerate(bits))
            prog += [li(1, v | (rng.getrandbits(16) << n & 0xFFFF)), crc_op(CrcOp.FEED, 1, n)]
        prog += [crc_op(CrcOp.GET, 2), Instr(Op.PUSH, ra=2)]
    return prog + [HALT]


LIFE = Crc("life", 16, 0x1021, 0xFFFF, False, 0x0F0F)
LIFE_FED = (0x9BD6, 0x03E7)          # each engine's 13 bits


def lifetime_program():
    """No RESET: PUSH the CRC as RUN finds it, then after 13 more bits, then r5, which only FEED's
    unused rd field names. FEED's other unused bits (operand [11:4], flags) are junk too."""
    return [*only(P0, li(1, LIFE_FED[0])), *only(P1, li(1, LIFE_FED[1])),
            crc_op(CrcOp.GET, 2), Instr(Op.PUSH, ra=2),
            Instr(Op.CRC, sub=int(CrcOp.FEED), rd=5, ra=1, operand=12 | 0xA5 << 4, flags=0x1F),
            crc_op(CrcOp.GET, 2), crc_op(CrcOp.GET, 3), Instr(Op.PUSH, ra=3), Instr(Op.PUSH, ra=5), HALT]


GET_PUSH = [crc_op(CrcOp.GET, 5), Instr(Op.PUSH, ra=5), HALT]
STOP = Crc("stop", 16, 0x8005, 0xFFFF, True, 0x0000)
STOP_DATA = ((0x1D2C, 0xFFFE, 0x0B7A), (0xE091, 0x7001, 0x1555))
STOP_LENS = (16, 16, 13)


def stop_program():
    """P0 and P1 feed their own words in a loop without a gap; MON PUSHes the CRC. The first FEED
    starts at 16: ROLE_IF (MON) 2, ROLE_IF (P0) 4, the LIs and the other ROLE_IF 6-12, RESET 14."""
    prog = [*only(MON, *GET_PUSH), *only(P0, *(li(1 + k, v) for k, v in enumerate(STOP_DATA[0]))),
            *only(P1, *(li(1 + k, v) for k, v in enumerate(STOP_DATA[1]))), crc_op(CrcOp.RESET)]
    loop = Instr(Op.BR, sub=int(BrCond.ALWAYS), operand=len(prog))
    return prog + [crc_op(CrcOp.FEED, 1 + k, n) for k, n in enumerate(STOP_LENS)] + [loop]


def stop_state(eng, now):
    """The unreflected state of stop_program stopped with NOW = `now`: every FEED that started."""
    reg = STOP.init
    for k in range((now - 1 - 16) // 2 + 1):
        if k % 4 < 3:
            reg = STOP.bits(reg, STOP.order(STOP_DATA[eng][k % 4], STOP_LENS[k % 4]))
    return reg


# USB tokens and their CRC5, bits in wire order, as printed in the USB-IF paper "Cyclic Redundancy
# Checks in USB": SETUP addr 15h endp Eh, OUT addr 3Ah endp Ah, IN addr 70h endp 4h.
USB_TOKENS = [(0x15, 0xE, "10111"), (0x3A, 0xA, "11100"), (0x70, 0x4, "01110")]


def token(addr, endp, crc):
    """The 16 bits after the PID, sent LSB first: address, endpoint, CRC5."""
    return addr | endp << 7 | int(crc[::-1], 2) << 11


def tokens_program():
    """Per token: PUSH the CRC of its 11 bits (one FEED, wider than the state), then of all 16."""
    prog = []
    for addr, endp, crc in USB_TOKENS:
        for n in (11, 16):
            prog += [crc_op(CrcOp.RESET), li(1, token(addr, endp, crc)), crc_op(CrcOp.FEED, 1, n),
                     crc_op(CrcOp.GET, 2), Instr(Op.PUSH, ra=2)]
    return prog + [HALT]


def tokens_want():
    """The paper's CRC5s, and USB 2.0's residual 01100 (section 8.3.5.1), which GET shows reflected
    (the state is) and inverted (xorout)."""
    residual = int("01100"[::-1], 2) ^ 0x1F
    return [v for _, _, crc in USB_TOKENS for v in (int(crc[::-1], 2), residual)]


# ---------------------------------------------------------------- CODEC lanes (isa §4.10)

@dataclass(frozen=True)
class Line:
    pin: int
    owner: int = P0
    idle: int = 1

    def byte(self):
        """pin[2:0] od[3] owner[5:4] idle[6] gated[7] (architecture §4); push-pull only here."""
        return self.pin | self.owner << 4 | self.idle << 6


@dataclass(frozen=True)
class Lane:
    data: int
    data2: int | None = None
    nrzi: int = 0
    stuff: int = 0

    def bytes(self):
        """b0 data[2:0] clk[5:3] has_clk cpol, b1 cpha data2[3:1] has_d2 stretch nrzi,
        b2 ldelay[3:0] stuff_n[6:4] d2_comp, b3 0 (architecture §4)."""
        d2 = 0 if self.data2 is None else self.data2 << 1 | 1 << 4
        return bytes([self.data, d2 | self.nrzi << 6, self.stuff << 4 | int(self.data2 is not None) << 7, 0])


class Codec:
    """One engine's line state on one lane: the last slot's level and the run at that level."""

    def __init__(self, lane, lv):
        self.lane, self.lv, self.r = lane, lv, 0

    def reset(self, lv):
        self.lv, self.r = lv, 0

    @property
    def due(self):
        return self.lane.stuff >= 2 and self.r == self.lane.stuff

    def slot(self, level):
        """A slot at `level` goes by; the run follows it."""
        self.r = self.r + 1 if level == self.lv else 1
        self.lv = level

    def encode(self, bits):
        """[(level, stuffed)] for the data bits, and any stuff due after the last."""
        out = []
        for b in bits:
            level = (self.lv if b else 1 - self.lv) if self.lane.nrzi else b
            self.slot(level)
            out.append((level, False))
            if self.due:
                self.slot(1 - self.lv)
                out.append((self.lv, True))
        return out

    def decode(self, level):
        """(mark, bit) for one slot: "" and its bit, "|" for a dropped stuff, "!" for a stuff error."""
        bit = int(level == self.lv) if self.lane.nrzi else level
        if self.due:
            if level != self.lv:
                self.slot(level)
                return "|", None
            self.r = 1
            return "!", bit
        self.slot(level)
        return "", bit


def usb_wire(bits, level=0):
    """USB 2.0 §7.1.8-7.1.9: a 0 goes in after six 1s, then NRZI (a 0 is a transition)."""
    out, ones = [], 0
    for b in bits:
        for d in ([b, 0] if b and ones == 5 else [b]):
            ones = ones + 1 if d else 0
            level ^= 1 - d
            out.append(level)
    return out


def can_wire(bits):
    """CAN 2.0 §5: a complement after five equal bits, itself counted in the next five."""
    out = []
    for b in bits:
        out.append(b)
        if len(out) >= 5 and len(set(out[-5:])) == 1:
            out.append(1 - b)
    return out


# ---------------------------------------------------------------- one engine, cycle by cycle

def even_up(t):
    return t + (t & 1)


def nxt(start, done):
    """isa §4.0: the successor of a step started at `start` and done at `done`."""
    return even_up(max(done + 1, start + 2))


class Ref:
    """Runs `case` as engine `eng` in `role`. Cycles are the engine's own `now`; engine 1's is the
    clk count (engine 0's now) less 1. `others`: the Refs whose drives this one can see."""

    def __init__(self, case, eng, role, others=()):
        self.case, self.eng, self.role, self.others = case, eng, role, others
        self.regs, self.pushes = [0] * 8, []
        self.drives = []          # (cycle, line, level)
        self.samples = []         # (cycle, line)
        self.events = []          # (cycle, kind)
        self.steps = []           # (cycle, pc, op, do, value, tb)
        self.slots = {}           # pc -> the slots of the XFER there, "|" before a stuff, "!" an error
        self.bus = []             # stop_e of each STOP confirmed
        self.pc, self.start, self.tb, self.halt = 0, 2, 0, None
        self.win, self.acc = 0, (0, 0)          # CHK window: anchor, accumulated (min, max)
        self.stop, self.stop_e, self.cand, self.det = False, 0, None, 2
        self.codecs = [Codec(la, case.lines[la.data].idle) if la else None for la in case.lanes]
        for i, ln in enumerate(case.lines):     # s0 drives every line the role owns to idle (isa §2)
            if ln and ln.owner == role:
                self.drives.append((0, i, ln.idle))
        while self.halt is None:
            self._run_one(case.prog[self.pc])

    # ---- the wire
    def driven(self, line, tick):
        """The level this engine puts on `line`'s wire in clk `tick`, or None."""
        v = None
        for c, ln, lv in self.drives:
            if ln == line and c + self.eng < tick:
                v = lv
        return v

    def seen(self, line, c):
        """`line` as the engine sees it in its cycle c (idle until the wire of now = 0 arrives)."""
        if c < SYNC_LAT:
            return self.case.lines[line].idle
        tick = c - SYNC_LAT + self.eng
        for e in (self, *self.others):
            v = e.driven(line, tick)
            if v is not None:
                return v
        return self.case.outside(line, tick)

    def _detect(self, upto):
        """The SE0 detector (isa §4.7) through cycle `upto` - 1."""
        bus = self.case.bus
        while self.det < upto:
            c, self.det = self.det, self.det + 1
            if not bus:
                continue
            low = lambda t: self.seen(bus[0], t) == 0 and self.seen(bus[1], t) == 0  # noqa: E731
            if not low(c):
                self.cand = None
            elif not low(c - 1):
                self.cand = c
            if self.cand is not None and c == self.cand + bus[2]:
                self.stop, self.stop_e, self.cand = True, self.cand - EDGE_LAT, None
                self.bus.append(self.stop_e)

    # ---- instructions
    def _run_one(self, i):
        t = self.start
        self._detect(t)
        if i.op in (Op.COND, Op.HOLD, Op.XFER):
            return self._timed(i, t)
        cost, self.pc = 2, self.pc + 1
        if i.op == Op.LI:
            self.regs[i.rd] = i.sub << 12 | i.operand
        elif i.op == Op.ROLE_IF:
            self.pc += 0 if i.operand >> self.role & 1 else i.operand >> 3
        elif i.op == Op.PUSH:
            self.pushes.append(self.regs[i.ra])
        elif i.op == Op.RAW and i.sub == RawOp.DELAY:
            cost = even_up(i.operand)
        elif i.op == Op.RAW and i.sub == RawOp.SET:
            self.drives.append((t, i.ra, i.operand & 1))
        elif i.op == Op.RAW and i.sub == RawOp.EVT:
            assert not self.events, "EVT: only the STOP flag is modelled here"
            self.regs[i.rd] = STOP_BIT * self.stop
            self.stop = self.stop and not i.operand & STOP_BIT
        elif i.op == Op.HALT:
            self.halt = t
        else:
            assert i.op == Op.NOP, i
        self.start = t + cost

    def _timed(self, i, t0):
        lo, nom, hi = self.case.profs[i.prof] if i.prof else (0, 0, INF)
        do = self.role == int(i.owner)
        kind = CondKind(i.operand & 3) if i.op == Op.COND else None
        cycle = {Op.XFER: self._xfer, Op.HOLD: self._hold, Op.COND: self._cond}[i.op](i, do, t0, lo, nom, hi)
        c = t0
        while True:
            assert c < 60000, f"{self.case.name}: pc {self.pc} never completes"
            self._detect(c)
            if self.stop and i.flags & F_ABORT and kind != CondKind.STOP:
                return self._abort(c)                         # a bus exit: no event of its own
            r = cycle(c)
            if r == "abort":
                self.events.append((c, ABORT))
                return self._abort(c)
            if r is not None:
                break
            c += 1
        self.steps.append((c, self.pc, {Op.COND: COND, Op.HOLD: HOLD, Op.XFER: XFER}[i.op], int(do), r, self.tb))
        self.pc, self.start = self.pc + 1, nxt(t0, c)

    def _abort(self, c):
        self.tb, self.win, self.acc = c, c, (0, 0)
        self._idle_lanes()
        self.pc, self.start = self.case.abort_pc, even_up(c + 1) + 2

    def _idle_lanes(self):
        for k in filter(None, self.codecs):
            k.reset(self.case.lines[k.lane.data].idle)

    def _late(self, c, plan, slack, prof):
        if c - plan > slack and prof:
            self.events.append((c, OVERRUN))

    def _hold(self, i, do, t0, lo, nom, hi):
        line, level = i.line, i.operand & 1
        plan = self.tb if do else self.tb + nom // 2 + EDGE_LAT

        def cycle(c):
            if c < plan:
                return None
            self._late(c, plan, ISSUE if do else 0, i.prof)
            if do:
                self.drives.append((c, line, level))
            else:
                self.samples.append((c, line))
                if self.seen(line, c) != level:
                    self.events.append((c, LEVEL))
                    if i.flags & F_ABORT:
                        return "abort"
            for k in filter(None, self.codecs):
                if k.lane.data == line:
                    k.reset(level)
                    if do and k.lane.data2 is not None:
                        self.drives.append((c, k.lane.data2, 1 - level))
            self.tb += nom
            self.acc = (self.acc[0] + lo, self.acc[1] + hi)
            return level
        return cycle

    def _cond(self, i, do, t0, lo, nom, hi):
        kind, line, tb0 = CondKind(i.operand & 3), i.line, self.tb

        def cycle(c):
            if kind == CondKind.STOP:
                if not self.stop:
                    return None
                self.stop, at = False, self.stop_e
            elif do:
                if c < tb0 + nom:
                    return None
                self._late(c, tb0 + nom, 0 if nom else ISSUE, i.prof)
                self.drives.append((c, line, int(kind)))
                at = c
            else:
                if not (self.seen(line, c) == int(kind) and self.seen(line, c - 1) == 1 - int(kind)):
                    return None
                at = c - EDGE_LAT
            self.tb, self.win, self.acc = at, at, (0, 0)
            self._idle_lanes()
            if not i.operand & 4:
                return 0
            m = self.regs[i.operand >> 3 & 7] = min(max(at - tb0, 0), 0xFFFF)
            return m
        return cycle

    def _xfer(self, i, do, t0, lo, nom, hi):
        n, src, dst = (i.operand & 15) + 1, i.operand >> 4 & 15, i.operand >> 8 & 15
        codec = self.codecs[i.line]
        data, data2 = codec.lane.data, codec.lane.data2
        self.slots[self.pc] = ""

        def place(k):
            return n - 1 - k if i.flags & F_MSB else k

        def finish(tb, value):
            self.tb = tb
            if dst >= 8:
                self.regs[dst - 8] = value
            elif dst == Dst.FIFO and not do:
                self.pushes.append(value)
            return value

        if do:
            v = {Src.ZERO: 0, Src.ONES: 0xFFFF}[src] if src < 8 else self.regs[src - 8]
            wire = codec.encode([v >> place(k) & 1 for k in range(n)])
            at = 0

            def cycle(c):
                nonlocal at
                if c < self.tb + at * nom:
                    return None
                self._late(c, self.tb + at * nom, 0 if at else ISSUE, i.prof)
                level, stuffed = wire[at]
                self.slots[self.pc] += ("|" if stuffed else "") + str(level)
                self.drives.append((c, data, level))
                if data2 is not None:
                    self.drives.append((c, data2, 1 - level))
                at += 1
                if at < len(wire):
                    return None
                return finish(self.tb + at * nom, v & ((1 << n) - 1))
            return cycle

        a, ak, s, bits = self.tb, 0, 0, []

        def cycle(c):
            nonlocal a, ak, s
            due = a + (s - ak) * nom + nom // 2 + EDGE_LAT
            if i.flags & (F_CHK | F_RESYNC) and self.seen(data, c) != self.seen(data, c - 1):
                assert c != due, "an edge in a sample's cycle: the case is ambiguous"
                m = c - EDGE_LAT - self.win
                if self.acc[0] + s * lo - QUANT <= m <= self.acc[1] + s * hi + QUANT:
                    if i.flags & F_RESYNC:
                        a, ak = c - EDGE_LAT, s
                elif i.flags & F_CHK:
                    self.events.append((c, EDGE))
            if c < due:
                return None
            self._late(c, due, 0, i.prof)
            self.samples.append((c, data))
            level = self.seen(data, c)
            mark, bit = codec.decode(level)
            self.slots[self.pc] += mark + str(level)
            s += 1
            if mark == "!":
                self.events.append((c, EDGE))
                if i.flags & F_ABORT:
                    return "abort"
            if mark != "|" and len(bits) < n:
                bits.append(bit)
            if len(bits) < n or codec.due:
                return None
            self.acc = (self.acc[0] + s * lo, self.acc[1] + s * hi)
            return finish(a + (s - ak) * nom, sum(b << place(k) for k, b in enumerate(bits)))
        return cycle


# ---------------------------------------------------------------- programs

def xfer(n, lane, src=Src.ZERO, dst=Dst.DISCARD, prof=1, flags=0, owner=Owner.P0):
    return Instr(Op.XFER, owner=owner, line=lane, prof=prof, operand=xfer_operand(n, src, dst), flags=flags)


def hold(line, level, prof=1, flags=0, owner=Owner.P0):
    return Instr(Op.HOLD, owner=owner, line=line, prof=prof, operand=level, flags=flags)


def cond(kind, line=0, prof=0, meas=None, owner=Owner.P0):
    return Instr(Op.COND, owner=owner, line=line, prof=prof, operand=cond_operand(kind, meas))


def raw(sub, line=0, rd=0, operand=0):
    return Instr(Op.RAW, sub=int(sub), ra=line, rd=rd, operand=operand)


def delay(n):
    return raw(RawOp.DELAY, operand=n)


def only(role, *block):
    return [Instr(Op.ROLE_IF, operand=role_if_operand(1 << role, len(block))), *block]


# Lines sit on pins other than their own index, so a mixed-up line and pin shows.
DP, CAN, AUX, OTHER, DM = 0, 1, 2, 3, 4
LINES = (Line(3, idle=0), Line(5), Line(0), Line(1, owner=P1), Line(6))
USB_LANE = Lane(DP, data2=DM, nrzi=1, stuff=7)
CAN_LANE = Lane(CAN, stuff=5)


@dataclass
class Case:
    name: str
    prog: list
    lanes: tuple
    roles: tuple = (P0, MON)           # engine 0's, then engine 1's if it runs
    profs: dict = field(default_factory=lambda: {1: (7, 8, 9)})
    lines: tuple = LINES
    abort_pc: int = 0
    bus: tuple | None = None           # SE0: (bus_a, bus_b, bus_confirm)
    wire: dict = field(default_factory=dict)   # line -> [(from clk, level)] from outside, first at 0
    want: dict = field(default_factory=dict)   # (engine, pc) -> hand-written slots

    def outside(self, line, tick):
        """An undriven line's level: the stimulus, else its idle level."""
        v = self.lines[line].idle
        for t, lv in self.wire.get(line, ()):
            if t <= tick:
                v = lv
        return v

    def refs(self):
        """One Ref per engine; engine 1 sees engine 0's drives. (No case has engine 0 watch engine 1.)"""
        out = []
        for e, role in enumerate(self.roles):
            out.append(Ref(self, e, role, tuple(out)))
        for (e, pc), s in self.want.items():
            got = out[e].slots.get(pc)
            assert got == s.replace(" ", ""), f"{self.name}: engine {e} pc {pc}: ref {got}, by hand {s}"
        return out

    def sections(self):
        """[(address, bytes)] of the shared tables (architecture §4), changed blocks only."""
        prof = b"".join(v.to_bytes(2, "little") for i in range(1, max(self.profs) + 1)
                        for v in self.profs.get(i, (0, 1, INF)))
        free = iter(sorted(set(range(8)) - {ln.pin for ln in self.lines}))
        line = [ln.byte() for ln in self.lines] + [0x68 | next(free) for _ in range(8 - len(self.lines))]
        lane = b"".join(la.bytes() if la else bytes(4) for la in (*self.lanes, *[None] * (4 - len(self.lanes))))
        a, b, confirm = self.bus or (0, 0, 0)
        bus = bytes([SE0 if self.bus else 0, a | b << 3, confirm])
        return [(0x0406, prof), (0x0430, bytes(line) + lane),
                (0x044A, self.abort_pc.to_bytes(2, "little")), (0x0454, bus)]


def slots_at(start, period, text, idle_after=None):
    """Stimulus [(clk, level)] for slots written as "0011 1": slot k from start + k * period."""
    levels = [int(ch) for ch in text if ch in "01"]
    out = [(start + k * period, lv) for k, lv in enumerate(levels)]
    return out if idle_after is None else out + [(start + len(levels) * period, idle_after)]


def number(prog, marks):
    """(prog, {pc: slots}) from a list whose entries may be (instr, "slots")."""
    want, out = {}, []
    for i in prog:
        if isinstance(i, tuple):
            want[len(out)], i = i[1], i[0]
        out.append(i)
    return out, {(e, pc): s for pc, s in want.items() for e in marks}


FIFO = Dst.FIFO
R = [Src.R0, Src.R1, Src.R2, Src.R3, Src.R4, Src.R5, Src.R6, Src.R7]


def case_vectors():
    """CAN, USB and the longest XFER, by hand. Engine 0 sends, engine 1 decodes, at once.

    Three lanes interleave, so each keeps its own level and run. Runs cross XFERs, stuffs fall on the
    last bit, n is 1 and 16, and a stuff_n of 2 entered at r = 1 stuffs after each of 16 bits (S = 32)."""
    prog, want = number([
        (xfer(16, 1, Src.ZERO, FIFO), "00000|1 00000|1 00000|1 0"),
        (xfer(4, 1, Src.ZERO, FIFO), "0000|1"),          # the run began in the XFER before
        (xfer(4, 1, Src.ONES, FIFO), "1111|0"),          # the stuffed 1 counts in this run
        (xfer(4, 1, Src.ZERO), "0000|1"),
        li(1, 0x80), (xfer(8, 3, R[1], FIFO), "10101011"),        # SYNC: K J K J K J K K
        (xfer(3, 1, Src.ONES, Dst.R3), "111"),
        li(1, 0xD2), (xfer(8, 3, R[1], FIFO), "00100111"),        # ACK's PID: J J K J J K K K
        (xfer(1, 1, Src.ONES, Dst.R4), "1|0"),           # n = 1, a stuff due; USB slots in between
        (xfer(16, 3, Src.ONES, FIFO), "1111|0 000000|1 111111|0"),
        hold(DP, 1),                                     # D- goes low with it
        (xfer(1, 3, Src.ONES, Dst.R5), "1"),             # from the held level, not idle
        hold(DP, 0),
        (xfer(6, 3, Src.ONES), "000000"),                # r = 0 after a HOLD: seven slots, not six
        (xfer(1, 3, Src.ONES), "0|1"),
        (xfer(1, 0, Src.ZERO), "0"),
        li(1, 0xAAAA), (xfer(16, 0, R[1], FIFO), "0|1 1|0" * 8),
        li(6, 0x07C1), (xfer(16, 1, R[6], FIFO, flags=F_MSB), "0000|1 0 11111|0 0000|1 0 1"),
        hold(CAN, 1), hold(DP, 0), HALT], (0, 1))
    return Case("vectors", prog, (Lane(AUX, stuff=2), CAN_LANE, None, USB_LANE), want=want)


def case_resets():
    """What resets a lane's level and run, and what doesn't (isa §4.10, Line state).

    Each probe sends a 1 on an NRZI lane with stuff_n 3 left at level 1 with r = 2: "1|0" if the
    state survived, "0" if it went back to idle, "1" after a HOLD at 1. The run ends with the lane
    at level 1, r = 2, so running it twice shows RUN's reset."""
    prime = (xfer(2, 0, R[1]), "11")
    kept = (xfer(1, 0, Src.ONES, FIFO), "1|0")
    prog, want = number([
        li(1, 0b10),
        prime, NOP, kept,
        prime, (xfer(5, 1, Src.ZERO), "00000|1"), kept,              # another lane's XFER
        prime, hold(CAN, 0), kept,                                   # a HOLD on another line
        prime, hold(DP, 1), (xfer(1, 0, Src.ONES, FIFO), "1"),       # its data line's HOLD: r = 0,
        (xfer(1, 0, Src.ONES), "1"), (xfer(1, 0, Src.ONES), "1|0"),  # so the third 1 stuffs
        prime, cond(CondKind.FALL, AUX, prof=1), (xfer(1, 0, Src.ONES, FIFO), "0"),   # any COND
        prime, hold(OTHER, 0, flags=F_ABORT, owner=Owner.P1), HALT,  # OTHER reads 1: a fatal abort
        (xfer(1, 0, Src.ONES, FIFO), "0"), prime, HALT], (0, 1))
    abort_pc = len(prog) - 3
    return Case("resets", prog, (Lane(DP, data2=DM, nrzi=1, stuff=3), CAN_LANE),
                profs={1: (9, 10, 11)}, abort_pc=abort_pc, want=want)


def case_stuff_errors():
    """Stuff errors without ABORT or CHK, on slots from outside: in mid-step the slot is a data bit
    and r := 1 (four more 0s bring the next stuff); in the stuff slot after the last bit the step
    ends there. D- is junk throughout: a follower ignores data2."""
    can = "000000 0000 1 10" + "111111" + "1111 0"
    t1 = 30 + 8 * 24 + 24
    prog, want = number([
        cond(CondKind.FALL, CAN),
        (xfer(12, 1, dst=FIFO), "00000 !0 0000 |1 1 0"),
        (xfer(5, 1, dst=FIFO), "11111 !1"),
        (xfer(4, 1, dst=FIFO), "1111 |0"),               # r = 1 after the error, and in step with S = 6
        cond(CondKind.RISE, DP),
        (xfer(6, 3, dst=FIFO), "111 !1 1 0"),            # NRZI: the error slot is a 1
        HALT], (0,))
    noise = [(5 + 3 * k, k & 1) for k in range(130)]
    return Case("stuff_err", prog, (None, CAN_LANE, None, Lane(DP, data2=DM, nrzi=1, stuff=3)), roles=(MON,),
                wire={CAN: slots_at(30, 8, can, 1), DP: slots_at(t1, 8, "111110", 0), DM: noise}, want=want)


def case_stuff_abort():
    """The same with ABORT: engine 0 hits the error in mid-step, engine 1 in the slot after its last
    bit, on one wire. Neither writes dst (r3 keeps 0x5555) and both go to abort_pc."""
    prog, want = number([
        li(3, 0x5555), cond(CondKind.FALL, CAN),
        *only(MON, xfer(8, 1, dst=Dst.R3, flags=F_ABORT)),
        *only(P1, xfer(5, 1, dst=Dst.R3, flags=F_ABORT)),
        HALT, Instr(Op.PUSH, ra=3), li(4, 0xAB), Instr(Op.PUSH, ra=4), HALT], ())
    want = {(0, 3): "00000 !0", (1, 5): "00000 !0"}
    return Case("stuff_abt", prog, (None, CAN_LANE), roles=(MON, P1), abort_pc=7, profs={1: (15, 16, 17)},
                wire={CAN: slots_at(30, 16, "0000000", 1)}, want=want)


def case_windows():
    """CHK and RESYNC count slots, not bits: a sender 5% slow over 39 slots, 7 of them stuffed, with
    the window's edge (21 a slot) touched at every boundary. One edge is 1 late (QUANT covers it),
    one 2 late (EDGE, and it doesn't re-anchor)."""
    first, second = "00000 1 1111 0 0000 1 111", "1 0 0000 1 1111 0 0000 1 101"
    wire = slots_at(30, 21, first + second, 1)
    wire[15] = (wire[15][0] + 1, wire[15][1])
    wire[19 + 16] = (wire[19 + 16][0] + 2, wire[19 + 16][1])
    prog, want = number([
        cond(CondKind.FALL, CAN),
        (xfer(16, 1, dst=FIFO, flags=F_CHK | F_RESYNC), "00000|1 1111|0 0000|1 111"),
        (xfer(16, 1, dst=FIFO, flags=F_CHK | F_RESYNC | F_MSB), "1|0 0000|1 1111|0 0000|1 101"),
        HALT], (0,))
    return Case("windows", prog, (None, CAN_LANE), roles=(MON,), profs={1: (19, 20, 21)},
                wire={CAN: wire}, want=want)


def case_burst():
    """One slot per clk: the steps start after all their slots were due, so the sender drives a slot a
    cycle and the follower, one instruction behind it, samples a slot a cycle (isa §4.3)."""
    prog, want = number([
        li(1, 0xE1E0), li(2, 0xFF7F), delay(700),
        *only(MON, NOP),
        (xfer(16, 1, R[1], FIFO), "00000|1 1111|0 0000|1 111"),
        (xfer(16, 3, R[2], FIFO), "0000000|1 0 000000|1 11"),
        (xfer(1, 1, Src.ONES, FIFO), "1|0"),
        HALT], (0, 1))
    return Case("burst", prog, (None, CAN_LANE, None, USB_LANE), want=want)


def case_two_senders():
    """Both engines send at once: different lanes, codes, lengths and data."""
    a = [li(1, 0x1F0F), xfer(16, 1, R[1]), xfer(1, 1, Src.ZERO), xfer(9, 1, Src.ONES), HALT]
    b = [li(1, 0x3BFD), xfer(3, 2, Src.ONES, owner=Owner.P1), xfer(16, 2, R[1], flags=F_MSB, owner=Owner.P1),
         xfer(7, 2, Src.ZERO, owner=Owner.P1), HALT]
    return Case("two_send", [hold(CAN, 1, prof=2), *only(P0, *a), *b],
                (None, CAN_LANE, Lane(OTHER, nrzi=1, stuff=4)), roles=(P0, P1), profs={1: (7, 8, 9), 2: (36, 40, 44)})


def case_random(seed):
    """Random lanes (every stuff_n, NRZI or not, complement or not, none at all) and XFERs."""
    rng = random.Random(seed)
    stuff = [[0, 2, 7], [3, 4, 6], [5, 2, 0], [7, 3, 6]][seed % 4]
    lanes = (Lane(CAN, nrzi=rng.randrange(2), stuff=stuff[0]),
             Lane(DP, data2=DM, nrzi=rng.randrange(2), stuff=stuff[1]),
             Lane(AUX, nrzi=1, stuff=stuff[2]))
    prog = [hold(CAN, 1)]
    for k in range(8):
        n = rng.choice([1, 2, 7, 8, 11, 15, 16, 16])
        v = rng.choice([rng.getrandbits(16), rng.getrandbits(16) & rng.getrandbits(16) & rng.getrandbits(16),
                        rng.getrandbits(16) | rng.getrandbits(16) | rng.getrandbits(16)])
        prog += [li(1, v), xfer(n, rng.randrange(3), R[1], FIFO, flags=rng.choice([0, F_MSB]))]
    return Case(f"random{seed}", prog + [HALT], lanes)


def case_se0(confirm):
    """SE0 (isa §4.7) in the lines' own driver (P0) and in MON at once. D+ idles low, so D- low is an
    SE0. The first one lasts 34 clk: 33 + 1 confirms with bus_confirm 33 and is one short with 34.
    Then a long one, read and cleared halfway, sets no second STOP; two of 20 clk with D- high for 2
    between them set none; and a COND STOP waits one out, its tb the first low cycle."""
    low, high = raw(RawOp.SET, DM, operand=0), raw(RawOp.SET, DM, operand=1)
    read = [raw(RawOp.EVT, rd=2, operand=0x3F), Instr(Op.PUSH, ra=2)]
    prog = [*only(P0, low, delay(32), high), *only(MON, delay(36)), delay(10), *read,
            *only(P0, low), *only(MON, NOP), delay(60), *read, delay(60), *read,
            *only(P0, high, delay(8), low, delay(18), high, low, delay(18), high),
            *only(MON, delay(52)), delay(40), *read,
            *only(P0, low), *only(MON, NOP), cond(CondKind.STOP, meas=3, owner=Owner.P1),
            Instr(Op.PUSH, ra=3), HALT]
    return Case(f"se0_{confirm}", prog, (None, None, None, USB_LANE), bus=(DP, DM, confirm))


def case_usb_packet():
    """A SETUP token on the wire, sniffed: SYNC, PID, address, endpoint and CRC5 (the USB-IF paper's),
    then an SE0 that ends the sniffer's next XFER by a bus exit 12 clk in, before that XFER's first
    sample. The lane was left at K, so the 1 read at J after the exit shows the exit's reset."""
    tok = token(*USB_TOKENS[0])
    prog, want = number([
        hold(DP, 0, prof=2), li(1, 0x80), li(2, 0x2D), li(3, tok), li(5, 0x5A5A),
        *only(MON, cond(CondKind.RISE, DP)),
        (xfer(8, 3, R[1], FIFO), "10101011"),               # K J K J K J K K
        (xfer(8, 3, R[2], FIFO), "10001101"),               # SETUP: K J J J K K J K
        (xfer(16, 3, R[3], FIFO), "1001101 0000 01111"),    # 15h, Eh, 10111
        *only(P0, delay(20), raw(RawOp.SET, DP, operand=0), raw(RawOp.SET, DM, operand=0), delay(46),
              raw(RawOp.SET, DM, operand=1), HALT),
        xfer(16, 3, Src.ZERO, Dst.R5, flags=F_ABORT), HALT,
        xfer(1, 3, Src.ZERO, FIFO),
        raw(RawOp.EVT, rd=6, operand=0x3F), Instr(Op.PUSH, ra=6), Instr(Op.PUSH, ra=5), HALT], (0, 1))
    return Case("usb_packet", prog, (None, None, None, USB_LANE), profs={1: (22, 24, 26), 2: (60, 64, 68)},
                abort_pc=len(prog) - 5, bus=(DP, DM, 8), want=want)


def cases():
    return [case_vectors(), case_resets(), case_stuff_errors(), case_stuff_abort(), case_windows(), case_burst(),
            case_two_senders(), *(case_random(s) for s in range(4)), case_se0(33), case_se0(34), case_usb_packet()]


# ---------------------------------------------------------------- what the spec says, and which test asks

# section | statement | tests or cases | status. Status: tested; reading X (the text can be read two
# ways, X is below and the test asks for its reading A); compiler (not visible on the chip); open (X).
STATEMENTS = """
4.4 | table 0x4C-0x53 holds width 1-16, poly, init, xorout, lsb_first, catalogue form | test_crc_catalogue | tested
4.4 | RESET: state := init, reflected if lsb_first | test_crc_catalogue | tested
4.4 | FEED shifts in ra's low n bits, MSB first, or LSB first with lsb_first | test_crc_catalogue | tested
4.4 | FEED takes n = 1-16, also with n > width | test_crc_catalogue test_crc_usb_tokens | tested
4.4 | GET: rd := state ^ xorout, `width` bits, and the state stays | test_crc_catalogue test_crc_state_lifetime | tested
4.4 | check values 29B1, 4B37, 19 | test_crc_catalogue | tested
4.4 | each op costs U, and the next instruction sees its effect | test_crc_catalogue | tested
1 | reset and SOFT_RESET clear the state to 0 (not init); RUN keeps it | test_crc_state_lifetime | tested
1 | each engine has its own state | test_crc_state_lifetime test_crc_stopped_mid_feed | tested
4.0 arch4 | a FEED acts in its start cycle, so a RUN stop right after it keeps all n bits | test_crc_stopped_mid_feed | reading a
arch5 | a debug halt between ops loses and repeats none | test_crc_stopped_mid_feed | tested
3 | CRC sub 3-15 is ILLEGAL, in its start cycle | test_crc_declared | tested
3 | unused bits are ignored | test_crc_state_lifetime | tested
4.4 | without the unit every CRC op is ILLEGAL | test_crc_declared | tested
4.4 | the default is CCITT-FALSE | | open b
4.4 | the state is `width` bits, held reflected (seen only if the config changes under a kept state) | | open c
4.4 | poly, init and xorout fit in `width` bits | | compiler
arch4 | lane bytes: nrzi b1[6], stuff_n b2[6:4], d2_comp b2[7], data2 b1[3:1] | vectors random0 random1 random2 random3 | tested
4.10 | the owner drives slot s at the later of tb + s P and a cycle after slot s - 1 | vectors burst | tested
4.10 | a follower samples slot s at a + (s - as) P + P//2 + EDGE_LAT, one a cycle when late | vectors burst | tested
4.10 | every sampled slot pulses tr_sample, a stuffed one too | vectors stuff_err | tested
4.10 | tb moves by S slots | vectors random0 random1 random2 random3 | tested
4.10 | CHK windows count slots, over two steps too | windows | tested
4.10 | RESYNC re-anchors at a slot | windows | tested
4.10 | bit k is the k-th slot that isn't stuffed, LSB or MSB first, n = 1-16 | vectors windows random0 random1 random2 random3 | tested
4.10 | tr_value, dst, the FIFO and DATA records hold the decoded bits | vectors usb_packet | reading d
4.10 | the level and run persist across XFERs, per lane and per engine | vectors resets two_send | tested
4.10 | an untimed op, another lane's XFER or a HOLD on another line leaves them | resets | tested
4.10 | RUN, any COND, an abort and a bus exit reset them to idle, r = 0 | resets usb_packet | tested
4.10 | a HOLD on the data line sets the held level, r = 0 | vectors resets | tested
4.10 | after a followed HOLD that read the wrong level, the held level is the instruction's | | open e
4.10 | NRZI: 1 keeps the level, 0 changes it; without it the level is the bit | vectors random0 random1 random2 random3 | tested
4.10 | after stuff_n slots at one level the next is forced, and counts in the next run | vectors random0 random1 random2 random3 | tested
4.10 | a stuff due after the last bit goes in the same step: S = n + 1, n = 1 included | vectors burst | tested
4.10 | S reaches n + 1 + (n - 1) // (stuff_n - 1): 32 slots for stuff_n = 2 | vectors | tested
4.10 | USB: a 0 after six 1s, the SYNC's last 1 counted; CAN: after five equal bits | vectors usb_packet | tested
4.10 | a followed stuff slot at the other level is dropped | vectors stuff_err | tested
4.10 | a stuff error logs EDGE, is a data bit, and r := 1 | stuff_err | reading f
4.10 | in the slot after the last bit it ends the step there | stuff_err | reading g
4.10 | with ABORT it is a fatal abort, and dst stays | stuff_abt | reading g
4.10 | d2_comp: data2 = not data in every slot and in a HOLD, in the same cycle, and both stay after | vectors random0 random1 random2 random3 | tested
4.10 | data2 after a COND or RAW SET on the data line | | open h
4.10 | followers ignore data2 | stuff_err | tested
4.3 | src = FIFO on an empty FIFO waits and re-bases; the line state survives the wait | test_codec_fifo_wait | tested
4.3 | dst = FIFO pushes in follow mode only, one n-bit word with d2_comp too | vectors | tested
4.10 | both engines run different lanes at once | two_send | tested
4.10 | a plain lane's XFER on a CODEC lane's data line | | open i
3 | opcode 19 is ILLEGAL | test_codec_declared | tested
4.10 | a chip without CODEC lanes or SE0 | test_codec_declared | open j
4.10 | the T1 credit, the slot bound in the rules, S-lane, R2-edge | | compiler
4.7 | SE0: a candidate where both lines first read 0, confirmed if both stay 0 for bus_confirm more | se0_33 se0_34 | tested
4.7 | it runs in every role, the lines' owner too | se0_33 se0_34 | tested
4.7 | it sets STOP, with stop_e = c - EDGE_LAT, seen from the next cycle | se0_33 se0_34 | tested
4.7 | a break in either line drops the candidate | se0_33 se0_34 | tested
4.7 | an SE0 that lasts sets STOP once | se0_33 se0_34 | reading k
4.7 | with ABORT it is a bus exit: no VIOL, no dst, the flag stays | usb_packet | tested
7 | its capture record is BUS 2, and the cut XFER leaves none | usb_packet | tested
""".strip().splitlines()

# Statements that can be read two ways: A, which the tests (if any) ask for, and B.
READINGS = {
    "a": ("A: the whole FEED lands (isa 4.0 Effects, architecture 4 RUN row). "
          "B: with 8 bits a cycle, a stop after the first cycle keeps only the first 8 (4.4's hardware note)"),
    "b": "A: only an image's default, the host always writes it. B: also the registers' reset value",
    "c": "A: the kept value is read again under the new width and order. B: it depends on how the RTL justifies it",
    "d": "A: the decoded data bits. B: 'the wire value' (architecture 5, isa 7) is the slots' levels",
    "e": "A: the HOLD's operand. B: the level sampled",
    "f": "A: always logged (4.10). B: only with CHK, as 4.1's failure table has EDGE ('an unclocked XFER with CHK')",
    "g": ("A: the error slot counts in S, so tb moves past it; dst is written without ABORT and not with it "
          "(4.1). B: S = n + the stuffed slots, and an error slot isn't one; or all n bits are in, so dst is written"),
    "h": "A: data2 moves only in slots and HOLDs, so a COND leaves both lines equal. B: it follows data always",
    "i": "A: the CODEC lane keeps its own last slot's level. B: its level follows the line",
    "j": "A: it sends and reads plain bits and never sets STOP, silently. B: ILLEGAL, as CRC without its unit",
    "k": "A: once ('first cycle'). B: again bus_confirm + 1 cycles after the flag is cleared",
}


def check_statements():
    here = Path(__file__).resolve().parent
    tests = {w.split("(")[0] for f in ("test_accept_crc.py", "test_accept_codec.py")
             for w in (here / f).read_text().split() if w.startswith("test_")}
    known, asked, count = tests | {c.name for c in cases()}, set(), {}
    for row in STATEMENTS:
        _, what, names, status = (c.strip() for c in row.split("|"))
        assert set(names.split()) <= known, f"no such test: {row}"
        assert bool(names) or status.split()[0] in ("open", "compiler"), row
        asked |= set(names.split())
        kind, *key = status.split()
        assert all(k in READINGS for k in key), row
        count[kind] = count.get(kind, 0) + 1
    assert {c.name for c in cases()} <= asked, {c.name for c in cases()} - asked
    print(f"{len(STATEMENTS)} statements: {count}; {len(READINGS)} with two readings")


# ---------------------------------------------------------------- the references against each other

def self_check():
    for c in CATALOGUE + PARITY:
        assert c.message(CHECK) == c.check, f"{c.name}: {c.message(CHECK):#x}"
    usb5 = CATALOGUE[2]
    for addr, endp, crc in USB_TOKENS:
        got = usb5.get(usb5.bits(usb5.init, usb5.order(addr | endp << 7, 11)))
        assert f"{got:05b}"[::-1] == crc, (addr, endp, f"{got:05b}")
    assert all(sum(c) == 8 * len(CHECK) for c in CHUNKS)
    assert set(CHUNKS[0]) | set(CHUNKS[1]) == set(range(1, 17))

    rng = random.Random(3)
    for _ in range(300):
        bits = [int(rng.random() < 0.8) for _ in range(rng.randrange(1, 60))]
        # USB: with the SYNC in front the level rule and the standard's 1s rule agree
        sync = [0] * 7 + [1]
        assert [lv for lv, _ in Codec(USB_LANE, 0).encode(sync + bits)] == usb_wire(sync + bits)
        assert [lv for lv, _ in Codec(CAN_LANE, 1).encode([0] + bits)] == can_wire([0] + bits)
        for lane in (USB_LANE, CAN_LANE, Lane(0, stuff=2), Lane(0, nrzi=1, stuff=3), Lane(0, nrzi=1)):
            tx, rx = Codec(lane, 1), Codec(lane, 1)
            slots = [rx.decode(lv) for lv, _ in tx.encode(bits)]
            assert [b for m, b in slots if m == ""] == bits and (rx.lv, rx.r) == (tx.lv, tx.r)
    # They part for 1s sent with no transition first: the level rule waits one more (seven slots)
    assert usb_wire([1] * 7) != [lv for lv, _ in Codec(USB_LANE, 0).encode([1] * 7)]

    # Event cycles by hand: slot s of a frame whose start edge is on the wire from clk w is sampled at
    # (w - 1) + 8 s + 4 + 3, and an edge on the wire from w is seen at w + 2
    kinds = {c.name: [r.events for r in c.refs()] for c in cases()}
    assert kinds["stuff_err"] == [[(36 + 8 * 5, EDGE), (36 + 8 * 18, EDGE), (252 + 8 * 3, EDGE)]]
    assert kinds["stuff_abt"] == [[(40 + 16 * 5, k) for k in (EDGE, ABORT)], [(39 + 16 * 5, k) for k in (EDGE, ABORT)]]
    assert kinds["windows"] == [[(30 + 21 * 35 + 2 + 2, EDGE)]]
    # The first of se0_33's: D- driven low in cycle 4 is seen from 7, confirmed at the end of 40
    assert {len(r.bus) for c in cases() for r in c.refs() if c.name == "se0_33"} == {3}
    assert {len(r.bus) for c in cases() for r in c.refs() if c.name == "se0_34"} == {2}

    for case in cases():
        refs = case.refs()
        if len(refs) == 2 and case.name not in ("two_send", "stuff_abt", "resets"):
            tx = [s for s in refs[0].slots.items()]
            assert tx == [s for s in refs[1].slots.items()][:len(tx)], f"{case.name}: engine 1 decodes other slots"
        for r in refs:
            print(f"{case.name:13} engine {r.eng} role {r.role}: halt {r.halt}, tb {r.tb}, {len(r.steps)} steps, "
                  f"{len(r.samples)} samples, events {sorted({k for _, k in r.events})}, "
                  f"pushes {[hex(p) for p in r.pushes]}, stop_e {r.bus}")


if __name__ == "__main__":
    self_check()
    check_statements()
