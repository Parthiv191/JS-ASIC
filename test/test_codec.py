"""CODEC lanes (isa §4.10) and the SE0 bus (§4.7), on a chip built with them. Without them (`make CODEC=0`) only
test_lanes_off and test_se0_off run: the CODEC fields of a lane and an SE0 bus do nothing.

`Code` is the reference, written from isa §4.10 and not from the RTL or the model: it looks for a due
stuff in the list of levels sent, where they keep a count. A `Script` is a program for the lines'
owner together with what isa makes of it: every line's drives, the registers and `tb`. Each script
runs both ways: as P0 it must make those drives, and as P1 or MON, with the drives put on the wire
by the bench, it must read the same data."""

import os
import random
import sys
from dataclasses import dataclass, replace
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles

from chip import (E_NOW, E_PC, E_TB, E_VIOL, GL, HALT, RUN, Bench, Host, eng_read, even_up, get_reg, line_byte,
                  lines_with, reset, run_program, wait_halted, wire_from, words, write_tables)
from emu.isa import CondKind, Dst, F_ABORT, F_CHK, F_MSB, F_RESYNC, BusKind, Instr, Op, Owner, RawOp, Role, Src, li
from test_bus import BUS_AB, BUS_CONFIRM, BUS_KIND
from test_capture import T_BUS, cap_read, cap_start
from test_timed import ABORT, EDGE, LEVEL, OVERRUN, TIMEOUT, cond, hold, xfer

BUILT = os.environ.get("CODEC") == "1"
ON = BUILT and not GL                           # gate level: test_accept_codec.py covers the lanes there
if ON:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "cosim"))
    from harness import cosim
    from emu.cosim import Kind, replay
    from emu.image import BusCfg, Image, LaneCfg, LineCfg, Profile
    from emu.isa import TX_DEPTH
    from emu.model.system import EngineSpec, Glitch

DBG_HALT = 0x0008
D, D2, X, E, E2 = range(5)                      # lines: two data lines with a complement each, and X
PIN = {D: 3, D2: 5, X: 0, E: 6, E2: 1}
P, LEAD = 20, 100                               # cycles: a slot; the HOLD before the first XFER
BIT, IDLE_T, GAP, EXACT = 1, 2, 3, 4            # profiles, each 2 cycles either way but EXACT
NOM = {BIT: P, IDLE_T: LEAD, GAP: 2 * P, EXACT: P}
PROFS = {i: (n - 2, n, n + 2) for i, n in NOM.items()} | {EXACT: (P, P, P)}
EDGE_LAT = 3
MID = P // 2 + EDGE_LAT                         # a follower's sample of a slot, from the slot's start


# ---------------------------------------------------------------- the reference

@dataclass(frozen=True)
class Lane:
    data: int
    data2: int | None = None     # with d2_comp, as a CODEC lane must have it
    nrzi: bool = False
    stuff_n: int = 0

    def bytes(self):
        """b0 data · b1 data2[3:1] has_d2[4] nrzi[6] · b2 stuff_n[6:4] d2_comp[7] (architecture §4)."""
        d2 = self.data2 is not None
        return [self.data, (self.data2 << 1 | 1 << 4 if d2 else 0) | self.nrzi << 6, self.stuff_n << 4 | d2 << 7, 0]


USB = dict(nrzi=True, stuff_n=7)     # isa §4.10: six 1s after a transition are seven slots at one level
CAN = dict(stuff_n=5)


class Code:
    """One lane's line code: its level, and the levels of the slots since a reset or a stuff error."""

    def __init__(self, lane, level):
        self.lane = lane
        self.reset(level)

    def reset(self, level):
        self.level, self.sent = level, []

    def due(self):
        """The last stuff_n slots are all at one level: the next one is a stuffed slot."""
        n = self.lane.stuff_n
        return n > 0 and len(self.sent) >= n and len(set(self.sent[-n:])) == 1

    def put(self, level):
        self.level = level
        self.sent.append(level)

    def encode(self, bits):
        """The slots' levels for `bits`, in wire order."""
        out = []
        for b in bits:
            self.put((self.level if b else 1 - self.level) if self.lane.nrzi else b)
            out.append(self.level)
            if self.due():
                self.put(1 - self.level)
                out.append(self.level)
        return out

    def decode(self, levels, n):
        """n data bits from the slots' levels: (the bits, the slots they took, which had a stuff error)."""
        bits, slots, errors = [], 0, []
        while len(bits) < n or self.due():
            level, due = levels[slots], self.due()
            if not due or level == self.level:
                if due:
                    errors.append(slots)
                    self.sent = []
                if len(bits) < n:
                    bits.append(int(level == self.level) if self.lane.nrzi else level)
            self.put(level)
            slots += 1
        return bits, slots, errors


def wire_bits(v, n, msb=False):
    """`v`'s low n bits in the order they go on the wire (isa §4.3)."""
    return [v >> (n - 1 - k if msb else k) & 1 for k in range(n)]


class Script:
    """Every step starts on time, so it acts at tb (isa §4.1); the first one starts at now = 2."""

    def __init__(self, lanes, idle):
        self.lanes, self.idle = lanes, {X: 1, **idle}
        self.prog, self.tb, self.regs = [], 0, {}
        self.drives = {i: [] for i in self.idle}     # line -> (cycle, level)
        self.code = {i: Code(la, idle[la.data]) for i, la in lanes.items()}
        self.last = None                             # the last step's last action: (owner's, follower's) cycle
        self.viol = 0

    def _drive(self, line, t, level):
        self.drives[line].append((t, level))

    def hold(self, line, level, prof=IDLE_T):
        self.prog.append(hold(line, level, Owner.P0, prof))
        t = max(self.tb, 2)
        self._drive(line, t, level)
        for i, la in self.lanes.items():
            if la.data == line:
                self.code[i].reset(level)
                if la.data2 is not None:
                    self._drive(la.data2, t, 1 - level)
        self.last = t, self.tb + NOM[prof] // 2 + EDGE_LAT
        self.tb += NOM[prof]

    def cond(self, line, level, prof=GAP):
        self.prog.append(cond(CondKind.RISE if level else CondKind.FALL, line, Owner.P0, prof))
        self.tb += NOM[prof]
        self._drive(line, self.tb, level)
        self.last = self.tb, self.tb + EDGE_LAT
        for i, la in self.lanes.items():
            self.code[i].reset(self.idle[la.data])

    def xfer(self, lane, v, n=8, msb=False, flags=0, **kw):
        """Sends v's low n bits from r1. Returns the slots' levels."""
        self.prog.append(li(1, v))
        levels = self.code[lane].encode(wire_bits(v, n, msb))
        self._xfer(lane, v & (1 << n) - 1, n, levels, flags | (F_MSB if msb else 0), **kw)
        return levels

    def listen(self, lane, levels, n):
        """n bits from an owner that may break the code: these are its slots' levels."""
        bits, slots, errors = self.code[lane].decode(levels, n)
        assert slots == len(levels)
        self.viol |= (1 << EDGE if errors else 0)
        self._xfer(lane, sum(b << k for k, b in enumerate(bits)), n, levels)
        return errors

    def _xfer(self, lane, value, n, levels, flags=0, slot=P, prof=BIT):
        """Every engine's dst is the next register from r2. An owner whose slots are not P long needs
        F_RESYNC: tb then counts from the last edge."""
        rd = 2 + len(self.regs)
        self.prog.append(xfer(n, lane, Owner.P0, Src.R1, Dst(8 + rd), prof, flags))
        self.regs[rd] = value
        la, a = self.lanes[lane], self.tb
        for k, level in enumerate(levels):
            t = self.tb + k * slot
            if level != wire_from(self.drives[la.data], t, self.idle[la.data]):
                a = t - k * P                        # the edge's time, less its boundary's P
            self._drive(la.data, t, level)
            if la.data2 is not None:
                self._drive(la.data2, t, 1 - level)
        self.last = t, a + (len(levels) - 1) * P + MID
        self.tb = a + len(levels) * P


# ---------------------------------------------------------------- running a script

def table(idle, p1=()):
    """The LINE table: `idle`'s lines, push-pull and P0's, or P1's if listed in `p1`."""
    free = sorted(set(range(8)) - {PIN[i] for i in idle})
    return lines_with(**{f"L{i}": line_byte(PIN[i], owner=int(i in p1), idle=v) for i, v in idle.items()},
                      **{f"L{i}": line_byte(p, od=True, owner=2) for i, p in zip(set(range(8)) - set(idle), free)})


def pins(level):
    """uio_in with these lines' levels ({line: level}); other pins read 1."""
    return 0xFF & ~sum(1 << PIN[i] for i, v in level.items() if not v)


def uio(s, t):
    """The pins during cycle t with the script's owner on the wire."""
    return pins({i: wire_from(s.drives[i], t, idle) for i, idle in s.idle.items()})


async def start(dut, prog, role, lines, lanes, uio_in, abort_pc=0, bus=(BusKind.NONE, 0, 0, 0), capture=False):
    """Reset, load and run. `bus`: kind, bus_a, bus_b, bus_confirm."""
    await reset(dut)
    dut.uio_in.value = uio_in
    host, bench = Host(dut), Bench(dut)
    await write_tables(host, PROFS, {i: la.bytes() for i, la in lanes.items()}, abort_pc)
    for addr, v in ((BUS_KIND, int(bus[0])), (BUS_AB, bus[1] | bus[2] << 3), (BUS_CONFIRM, bus[3])):
        await host.write(addr, [v])
    if capture:
        await cap_start(host)
    await run_program(host, words(prog), int(role), lines)
    return host, bench


async def play(dut, s, role):
    """Run the script as `role`, and check everything isa says about it. Returns (host, bench)."""
    follow = role != Role.P0
    host, bench = await start(dut, s.prog + [HALT], role, table(s.idle), s.lanes, uio(s, 0) if follow else 0xFF)
    if follow:
        bench.at.update({t + 1: uio(s, t + 1) for ds in s.drives.values() for t, _ in ds})
    await wait_halted(host)
    await check_end(host, s, role)
    if not follow:
        check_pins(bench, s)
    return host, bench


async def check_end(host, s, role):
    assert await eng_read(host, E_VIOL, 2) == s.viol
    got = {r: await get_reg(host, r) for r in s.regs}
    assert got == s.regs, f"registers {got}, want {s.regs}"
    assert await eng_read(host, E_TB, 3) == s.tb
    assert await eng_read(host, E_NOW, 3) == even_up(s.last[role != Role.P0] + 1)   # the HALT's start (isa §4.0)


def check_pins(bench, s):
    for i, idle in s.idle.items():
        for t in range(1, s.tb + 8):
            assert bench.pin(t, PIN[i]) == (wire_from(s.drives[i], t, idle), 1), f"line {i} at now {t}"


ROLES = [Role.P0, Role.P1, Role.MON]


# ---------------------------------------------------------------- the line code

def runs(rng, n):
    """n bits in runs of 1 to 12, which meet every stuff_n."""
    bits, b = [], rng.getrandbits(1)
    while len(bits) < n:
        bits += [b] * rng.randint(1, 12)
        b = 1 - b
    return sum(b << k for k, b in enumerate(bits[:n]))


@cocotb.test(skip=not ON)
@cocotb.parametrize(nrzi=[False, True], stuff_n=[0, 2, 5, 7], d2=[False, True], role=ROLES)
async def test_options(dut, nrzi, stuff_n, d2, role):
    """Each option alone and together, in both bit orders, 1 to 16 bits a step, back to back, so the
    level and the run carry over from step to step. Both idle levels come up."""
    rng = random.Random(f"{nrzi} {stuff_n} {d2}")
    idle = (stuff_n + d2) & 1
    s = Script({2: Lane(D, D2 if d2 else None, nrzi, stuff_n)}, {D: idle, D2: 1 - idle})
    s.hold(D, idle)
    stuffed = 0
    for n in (8, 1, 16, 5, 1, 16):
        stuffed += len(s.xfer(2, runs(rng, n), n, msb=rng.random() < 0.5)) - n
    assert (stuffed > 0) == (stuff_n > 0)
    await play(dut, s, role)


# Known frames, slot by slot, worked out by hand from the standards. USB low speed, J idle: a 0
# toggles, and after six 1s a 0 is stuffed. The ACK packet is SYNC and PID 0xD2, the pattern USB texts
# print. In the DATA0 packet, 0xC3's last two 1s and 0xFF's first four make six, so 0xFF's fifth slot is
# stuffed; its last four and 0x3F's first two make the next six
USB_ACK = [(0x80, "KJKJKJKK"), (0xD2, "JJKJJKKK")]
USB_DATA = [(0x80, "KJKJKJKK"), (0xC3, "KKJKJKKK"), (0xFF, "KKKKJJJJJ"), (0x3F, "JJKKKKKJK")]
# CAN: SOF, ID 0x014, RTR, IDE, r0, DLC 1, data 0x01 and CRC-15 (0x7753), MSB first, in steps of 16, 16 and
# 10 bits. I is a 1 stuffed after five 0s
CAN_FRAME = [(0x0140, "00000I0010100000I0"), (0x203D, "00100000I00111101"), (0x353, "1101010011")]


@cocotb.test(skip=not ON)
@cocotb.parametrize(frame=["USB_ACK", "USB_DATA", "CAN_FRAME"], role=ROLES)
async def test_known_frames(dut, frame, role):
    usb = frame != "CAN_FRAME"
    s = Script({0: Lane(D, D2, **USB) if usb else Lane(D, **CAN)}, {D: int(not usb), D2: int(usb)})
    s.hold(D, s.idle[D])
    for v, wire in globals()[frame]:
        n = 8 if usb else {18: 16, 17: 16, 10: 10}[len(wire)]
        assert s.xfer(0, v, n, msb=not usb) == [int(c in "KI1") for c in wire]
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_stuff_after_the_last_bit(dut, role):
    """A stuff due after a step's last data bit is that step's last slot, at n = 1, 8 and 16, and the
    next step's first bit is counted from it. A bit that repeats a stuff counts it too."""
    s = Script({1: Lane(D, D2, **CAN)}, {D: 1, D2: 0})
    s.hold(D, 1)
    assert len(s.xfer(1, 0b1111, 4)) == 4
    assert len(s.xfer(1, 0b1, 1)) == 2             # the fifth 1, then a stuffed 0
    assert len(s.xfer(1, 0b0000, 4)) == 5          # four 0s after it: another
    assert len(s.xfer(1, 0x07, 8)) == 9
    assert len(s.xfer(1, 0xF955, 16)) == 17
    assert len(s.xfer(1, 0x01, 8)) == 9            # 1, 0s to the fifth, a stuffed 1, two more 0s
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_most_stuffs(dut, role):
    """The most slots a step can take (isa §4.10): stuff_n 2, 16 bits, each one with a stuff after it."""
    s = Script({3: Lane(D, D2, stuff_n=2)}, {D: 1, D2: 0})
    s.hold(D, 1)
    s.xfer(3, 0b0, 1)
    assert len(s.xfer(3, 0xAAAA, 16)) == 32
    s.xfer(3, 0b0110, 4)
    await play(dut, s, role)


# ---------------------------------------------------------------- the follower's checks

@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_stuff_errors(dut, role):
    """A due stuff that keeps the level logs EDGE and is a data bit, and the run starts again at 1.
    With and without NRZI, inside a step, twice in one, and in the slot after its last bit."""
    s = Script({0: Lane(D, **CAN), 1: Lane(E, **USB)}, {D: 1, D2: 1, X: 1, E: 0})
    s.hold(D, 1)
    s.xfer(0, 0b10, 2)
    # 1, then ten 0s: the 6th is an error and a data bit, and it starts the five before the stuffed 1
    assert s.listen(0, [1] + [0] * 10 + [1, 0], 12) == [6]
    assert s.listen(1, [1] * 15 + [0], 16) == [7, 14]
    assert s.listen(0, [1, 1, 1, 1, 1, 1], 5) == [5]     # after the last bit: it ends the step
    assert s.listen(0, [1, 1, 1, 1, 0], 4) == []         # and it was the first of the next run
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(trailing=[False, True], role=[Role.P1, Role.MON])
async def test_stuff_error_aborts(dut, trailing, role):
    """With ABORT a stuff error is a fatal abort at its sample, and puts the lane back to idle."""
    lane, n = Lane(D, **CAN), 5 if trailing else 8
    t_abort = LEAD + 5 * P + MID                         # the sixth 0
    t0 = t_abort + NOM[GAP]                              # abort_pc's HOLD starts from tb = the abort
    after = [1, 1, 1, 1, 0]                              # idle 1, no run: no stuff before the 0
    d = [(LEAD, 0), (t_abort + 1, 1)] + [(t0 + k * P, v) for k, v in enumerate(after)]
    prog = [hold(D, 1, Owner.P0, IDLE_T), xfer(n, 0, Owner.P0, Src.R1, Dst.R2, BIT, F_ABORT), HALT,
            hold(X, 1, Owner.P0, GAP), xfer(5, 0, Owner.P0, Src.R1, Dst.R3, BIT), HALT]
    idle = {D: 1, D2: 1, X: 1}
    host, bench = await start(dut, prog, role, table(idle), {0: lane}, pins(idle), abort_pc=3)
    bench.at.update({t + 1: pins({D: v}) for t, v in d})
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == 1 << EDGE | 1 << ABORT
    assert (await get_reg(host, 2), await get_reg(host, 3)) == (0, 0b01111)
    assert await eng_read(host, E_TB, 3) == t0 + 5 * P


@cocotb.test(skip=not ON)
@cocotb.parametrize(slot=[P - 2, P, P + 2], role=[Role.P1, Role.MON])
async def test_resync_counts_slots(dut, slot, role):
    """CHK and RESYNC take an edge's boundary from the slots, stuffed ones too: an owner 10 % off
    either way is read right, with every edge in its window and tb from the last one. No slot is more
    than 4 from an edge, where the drift is still under half a slot."""
    rng = random.Random(slot)
    s = Script({0: Lane(D, D2, True, 4), 1: Lane(E, stuff_n=3)}, {D: 0, D2: 1, X: 1, E: 1})
    s.hold(D, 0)
    for lane, n in ((0, 16), (1, 16), (0, 11), (1, 7), (0, 16)):
        s.xfer(lane, runs(rng, n), n, flags=F_CHK | F_RESYNC, slot=slot)
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(late=[0, 1, 2], role=[Role.P1, Role.MON])
async def test_window_counts_slots(dut, late, role):
    """CHK's window at a boundary after two stuffed slots, with min = nom = max: an edge 1 cycle (the
    quantum) late is in it, one 2 late logs EDGE."""
    s = Script({0: Lane(D, stuff_n=3)}, {D: 1, D2: 1})
    s.hold(D, 1)
    s.cond(D, 0)                                         # the edge the window counts from
    s.hold(D, 0, EXACT)
    assert s.xfer(0, 0b11100011, 8, flags=F_CHK, prof=EXACT) == [1, 1, 0, 0, 0, 1, 1, 1, 0, 1]
    t, v = s.drives[D][-1]
    s.drives[D][-1] = (t + late, v)
    s.viol = 1 << EDGE if late > 1 else 0
    await play(dut, s, role)


# ---------------------------------------------------------------- the lane's state

@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_state_across_steps(dut, role):
    """The level and the run carry over between XFERs, whatever runs on the other lanes in between, and each
    lane keeps its own: two NRZI lanes and a plain one, on two data lines."""
    s = Script({0: Lane(D, D2, **USB), 1: Lane(E, None, True, 3), 3: Lane(E2)}, {D: 0, D2: 1, E: 1, E2: 0})
    s.hold(D, 0)
    s.xfer(0, 0b1110, 4)       # D at 1, four in a row
    s.xfer(1, 0b010, 3)        # E at 1 still
    s.xfer(3, 0b1, 1)
    s.xfer(0, 0b1, 1)          # D keeps 1: five
    s.xfer(1, 0b11110, 5)      # E at 0, and stuffs
    s.hold(X, 0)               # no lane's data line
    assert s.xfer(0, 0b11, 2) == [1, 1, 0]
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_hold_sets_the_level(dut, role):
    """A HOLD on the data line sets the level and ends the run, on every lane with that data line and
    no other, and drives data2 as the complement. With stuff_n 3, a run of 2 left behind would stuff."""
    s = Script({0: Lane(D, D2, True, 3), 1: Lane(E, E2, True, 3), 2: Lane(D, D2, True, 3)},
               {D: 0, D2: 1, E: 0, E2: 1})
    s.hold(D, 0)
    s.xfer(1, 0b10, 2)         # E at 1, twice
    s.xfer(0, 0b10, 2)         # so is D
    s.hold(D, 1)
    assert s.xfer(0, 0b11, 2) == [1, 1]
    assert s.xfer(2, 0b011, 3) == [1, 1, 0]
    assert s.xfer(1, 0b1, 1) == [1, 0]      # E's run went on, to 3
    s.hold(E, 1)
    assert s.xfer(1, 0b11, 2) == [1, 1]
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_cond_resets_every_lane(dut, role):
    """A COND on any line puts every lane back to its data line's idle level with no run, whatever the
    line is at: idle 0 and idle 1 lanes, both left at the other level for two slots."""
    s = Script({0: Lane(D, D2, True, 3), 3: Lane(E, None, True, 3)}, {D: 0, D2: 1, E: 1, E2: 0})
    s.hold(D, 0)
    s.xfer(0, 0b10, 2)         # D at 1
    s.xfer(3, 0b10, 2)         # E at 0
    s.cond(X, 0)
    s.hold(X, 0, GAP)          # time to fetch the next words; no lane's data line
    assert s.xfer(0, 0b11, 2) == [0, 0]      # D drops to 0, its idle level: the level the 1s keep
    assert s.xfer(3, 0b011, 3) == [1, 1, 0]
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_run_resets_every_lane(dut, role):
    """A second RUN starts from the idle level with no run: the first left D at the other one, twice,
    with no HOLD or COND after it."""
    s = Script({0: Lane(D, None, True, 3)}, {D: 0, D2: 1})
    s.hold(D2, 1)              # not D's: the lane's state comes from RUN alone
    assert s.xfer(0, 0b101, 3) == [0, 1, 1]
    host, bench = await play(dut, s, role)
    await host.write(RUN, [0])
    if role != Role.P0:
        dut.uio_in.value = uio(s, 0)
    bench.k_act = None
    await host.write(RUN, [1])
    await wait_halted(host)
    await check_end(host, s, role)
    if role == Role.P0:
        check_pins(bench, s)


@cocotb.test(skip=not ON)
@cocotb.parametrize(why=["abort", "bus", "bus_stuff_due"], role=ROLES)
async def test_exits_reset_every_lane(dut, why, role):
    """A fatal abort (a followed HOLD on X reads the wrong level) and a bus exit (X, a SELECT bus,
    rises during an XFER with ABORT) put the lane back to idle, with no run and no stuff due: D, idle
    0, was at 1 for four slots or more, or for the seven that make a stuff due. Both leave tb at the
    cycle they happen in (§4.1), so abort_pc's XFER is one GAP after it."""
    xo, bus = Owner.P1 if role == Role.P0 else Owner.P0, why != "abort"      # the engine follows X
    lanes, idle = {0: Lane(D, D2, **USB)}, {D: 0, D2: 1, X: 0}
    first, last = 0b1110, 0b0111                        # the bits sent before and after the exit
    prog = [hold(D, 0, Owner.P0, IDLE_T), li(1, first), xfer(4, 0, Owner.P0, Src.R1, Dst.R2, BIT)]
    if why == "abort":                                  # from LEAD + 4P; it samples X at the midpoint
        prog.append(hold(X, 1, xo, GAP, F_ABORT))
        t_exit = LEAD + 4 * P + NOM[GAP] // 2 + EDGE_LAT
    else:                                               # X rises on the wire in x_up: seen 2 later, confirmed
        prog.append(xfer(16, 0, Owner.P0, Src.ONES, Dst.R4, BIT, F_ABORT))   # 1 after that, the exit a cycle on
        x_up = LEAD + (6 if why == "bus_stuff_due" else 5) * P + 14    # the exit is before the next slot
        t_exit = x_up + 4
    prog += [HALT]
    pc = len(prog)
    prog += [hold(X, int(bus), xo, GAP), li(1, last), xfer(4, 0, Owner.P0, Src.R1, Dst.R3, BIT), HALT]
    d = [(LEAD, 1)]                                     # the 0: J to K. The 1s after it keep K
    t0 = t_exit + NOM[GAP]
    d += [(t0 + k * P, v) for k, v in enumerate(Code(lanes[0], idle[D]).encode(wire_bits(last, 4)))]

    host, bench = await start(dut, prog, role, table(idle, [X] if role == Role.P0 else ()), lanes, pins(idle), pc,
                              (BusKind.SELECT if bus else BusKind.NONE, X, 0, 1))
    changes = {t + 1 for t, _ in d} | ({x_up} if bus else set())
    bench.at.update({t: pins({D: wire_from(d, t, 0), D2: 1 - wire_from(d, t, 0), X: int(bus and t >= x_up)})
                     for t in changes})
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == (1 << LEVEL | 1 << ABORT if why == "abort" else 0)
    assert await get_reg(host, 3) == last
    assert await eng_read(host, E_TB, 3) == t0 + 4 * P
    if role == Role.P0:
        for t in range(3, t0 + 4 * P):
            assert bench.pin(t, PIN[D]) == (wire_from(d, t, 0), 1), f"D at now {t}"


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_cond_stop_resets_the_lanes(dut, role):
    """A COND STOP is a COND: D+ was at K, and the bit after the end of packet is read against J."""
    prog = [hold(D, 0, Owner.P0, IDLE_T), xfer(1, 0, Owner.P0, Src.ZERO, Dst.R2, BIT), stop(),
            xfer(1, 0, Owner.P0, Src.ONES, Dst.R3, BIT), HALT]
    host, bench = await start(dut, prog, role, se0_table(role), {0: Lane(D, D2, **USB)}, pins(SE0_IDLE), bus=se0_bus(3))
    put(bench, (LEAD, {D: 1, D2: 0}), (LEAD + 2 * P, {D: 0, D2: 0}), (LEAD + 2 * P + 6, {D2: 1}))
    await wait_halted(host)
    assert (await get_reg(host, 2), await get_reg(host, 3)) == (0, 1)


@cocotb.test(skip=not ON)
@cocotb.parametrize(case=[(4, 5, 3, "10111011101110"), (6, 7, 4, "1011110111101")])
async def test_stuff_n_lowered_under_dbg_halt(dut, case):
    """A resume uses the LANE table the host wrote (architecture §4). `ones` 1s are sent, then stuff_n goes from
    `old` to `new`, at or below the run so far: the next 1 is stuffed at once, and then every `new` levels.
    The second XFER starts late, so its slots go out one a cycle (isa §4.3)."""
    ones, old, new, want = case
    prog = [hold(D, 0, Owner.P0, IDLE_T), xfer(ones, 0, Owner.P0, Src.ONES, Dst.R2, BIT),
            Instr(Op.RAW, sub=int(RawOp.DELAY), operand=2000), xfer(10, 0, Owner.P0, Src.ONES, Dst.R3, BIT), HALT]
    host, bench = await start(dut, prog, Role.P0, table({D: 0}), {0: Lane(D, stuff_n=old)}, 0xFF)
    await ClockCycles(dut.clk, 300)
    await host.write(DBG_HALT, [1])
    await wait_halted(host)
    assert await eng_read(host, E_PC, 2) == 2        # stopped after the DELAY (PC: the last instruction run)
    k = len(bench.samples)
    await write_tables(host, lanes={0: Lane(D, stuff_n=new).bytes()})
    await host.write(DBG_HALT, [0])
    await ClockCycles(dut.clk, 60)
    await wait_halted(host)
    wire = "".join(str(o >> PIN[D] & 1) for _, o, _ in bench.samples[k:])
    slots = wire[wire.index("0") - 1:]
    assert slots.startswith(want), f"sent {slots[:len(want) + 4]}, want {want}"
    assert await eng_read(host, E_TB, 3) == LEAD + (ones + len(want)) * P


# ---------------------------------------------------------------- against the model

def random_image(rng):
    """Steps of every kind on two CODEC lines and their complements, not always sensible ones: the
    model says what each engine makes of them. Lanes 0 and 2 share a data line, and D and D2 may be an
    SE0 bus. It leaves out what isa doesn't settle: two data2 lines for one data line, and stuff_n 1."""
    owner = {D: Owner(rng.randrange(2)), E: Owner(rng.randrange(2)), X: Owner(rng.randrange(2))}
    owner |= {D2: owner[D], E2: owner[E]}
    lines = [LineCfg(f"l{i}", "pp", owner.get(i, Owner.P0), rng.randrange(2), pin=pin)
             for i, pin in enumerate([PIN[i] for i in range(5)] + [2, 4, 7])]
    comp = {D: rng.random() < 0.6, E: rng.random() < 0.6}
    lanes = [LaneCfg(d, data2=c if comp[d] and rng.random() < 0.8 else None, nrzi=rng.randrange(2),
                     stuff_n=rng.choice([0, 2, 3, 3, 5, 7])) for d, c in ((D, D2), (E, E2), (D, D2))]
    lanes = [replace(la, d2_comp=int(la.data2 is not None)) for la in lanes] + [LaneCfg(E)]
    p = rng.randrange(14, 34)
    tol = rng.randrange(1, 4)
    profs = [Profile(name, nom - t, nom, nom + t) for name, nom, t in (
        ("prof0", 0, 0), ("bit", p, tol), ("idle", 4 * p, 2), ("gap", 2 * p, tol), ("tight", p, 0))]
    prof = {"bit": 1, "idle": 2, "gap": 3, "tight": 4}
    bus = BusCfg(BusKind.SE0, D, D2, rng.choice([0, 1, 3, p])) if rng.random() < 0.5 else BusCfg()

    def step():
        flag = F_ABORT if rng.random() < 0.15 else 0
        k = rng.random()
        if k < 0.15:
            ln = rng.choice([D, E, X])
            return [hold(ln, rng.randrange(2), owner[ln], prof[rng.choice(["gap", "idle", "bit"])], flag)]
        if k < 0.25 and bus.kind == BusKind.SE0 and rng.random() < 0.5:
            return [cond(CondKind.STOP, 0, owner[D], prof["idle"], flags=flag)]
        if k < 0.25:
            ln = rng.choice([X, X, D, E])
            return [cond(rng.choice([CondKind.RISE, CondKind.FALL]), ln, owner[ln], prof["idle"], flags=flag)]
        i, n = rng.randrange(4), rng.choice([1, 2, 5, 8, 8, 11, 16, 16])
        src = rng.choice([Src.R1, Src.R1, Src.R1, Src.ZERO, Src.ONES, Src.FIFO])
        dst = rng.choice([Dst.FIFO] + [Dst(8 + r) for r in range(2, 8)])
        flag |= rng.choice([0, F_CHK, F_RESYNC, F_CHK | F_RESYNC]) | (F_MSB if rng.random() < 0.3 else 0)
        pr = prof[rng.choice(["bit"] * 4 + ["tight"])]
        send = xfer(n, i, owner[lanes[i].data], src, dst, pr, flag)
        return [li(1, runs(rng, n)), send] if src == Src.R1 else [send]

    first = [hold(D, lines[D].idle, owner[D], prof["idle"])]
    prog = first + [i for _ in range(rng.randrange(5, 10)) for i in step()] + [HALT]
    pc = len(prog)
    prog += [hold(X, 1, owner[X], prof["gap"])] + [i for _ in range(3) for i in step() if not i.flags & F_ABORT] + [HALT]
    return Image("codec", ("a", "b"), words(prog), profs, lines, lanes, abort_pc=pc, bus=bus)


def random_replay(seed):
    """A random image in a random role. The peers' clocks may be up to 2 % slow, and glitches hit the
    lines the RTL doesn't drive, so slots are misread, late and in error."""
    rng = random.Random(seed)
    img, role = random_image(rng), rng.choice(ROLES)
    slow = rng.choice([(1, 1), (99, 100), (197, 200)])
    specs = [EngineSpec(img, role)] + [EngineSpec(img, r, clock=slow, phase=rng.randrange(2)) for r in Role if r != role]
    glitches = [Glitch(ln, rng.randrange(20, 1500), rng.choice([1, 2, 8, 20, 60]), rng.randrange(2))
                for ln in range(5) if int(img.lines[ln].owner) != int(role) for _ in range(rng.randrange(3))]
    if int(img.lines[D].owner) != int(role):             # SE0s: D and D2 low together
        for _ in range(rng.randrange(3)):
            start, length = rng.randrange(20, 1500), rng.choice([1, 2, 4, 5, 30, 60])
            glitches += [Glitch(D, start, length, 0), Glitch(D2, start, length, 0)]
    return replay(specs, 0, glitches=glitches, tx=host_words(rng, len(specs))), role


def host_words(rng, engines):
    """A full TX FIFO each, so no owner waits for a word."""
    return {i: [runs(rng, 16) for _ in range(TX_DEPTH)] for i in range(engines)}


@cocotb.test(skip=not ON)
@cocotb.parametrize(seed=range(int(os.environ.get("CODEC_SEEDS", 24))))
async def test_against_the_model(dut, seed):
    rep, role = random_replay(seed)
    await cosim(dut, rep, role)


@cocotb.test(skip=not ON)
async def test_late_slots(dut):
    """An owner that starts late sends a slot a cycle until it has caught up, and every late slot
    overruns, a stuffed one by a single cycle too: ISSUE covers slot 0 alone (isa §4.1). Sixteen 0s
    with stuff_n 2 are 24 slots of 2 cycles, the last one a stuff. Slot 0 is 24 cycles late, the last
    one 1."""
    img = Image("late", ("a", "b"), words([hold(D, 1, Owner.P0, 1)] + [li(1, 0)] * 11 +
                                          [xfer(16, 0, Owner.P0, Src.ZERO, Dst.R2, 1), HALT]),
                [Profile("prof0", 0, 0, 0), Profile("bit", 2, 2, 2)],
                [LineCfg(f"l{i}", "pp", Owner.P0, 1, pin=i) for i in range(8)], [LaneCfg(D, stuff_n=2)])
    rep = replay([EngineSpec(img, Role.P0)], 0)
    assert [p.now for p in rep.expected if p.kind == Kind.EVT and p.fields == (OVERRUN,)] == list(range(26, 50))
    await cosim(dut, rep, Role.P0)


@cocotb.test(skip=not ON)
@cocotb.parametrize(seed=range(4))
async def test_both_engines(dut, seed):
    """Both of the chip's engines, P0 and P1, on one program, seeing only each other (LOOPBACK)."""
    rng = random.Random(1000 + seed)
    img = random_image(rng)
    specs = [EngineSpec(img, Role.P0), EngineSpec(img, Role.P1, phase=1, engine=1)]
    await cosim(dut, replay(specs, 0, engine1=1, tx=host_words(rng, 2)), Role.P0, loopback=True)


def plain_image(lines, lane, prog, bus=None):
    """A program for one lane, with an 8-cycle bit, for `cosim`."""
    return Image("one lane", ("a", "b"), words(prog + [HALT]), [Profile("prof0", 0, 0, 0xFFFF), Profile("bit", 8, 8, 8)],
                 lines, [lane], **({"bus": bus} if bus else {}))


@cocotb.test(skip=not ON)
async def test_data2_gate_is_its_own(dut):
    """data2 gated and data not: a SELECT STOP in an XFER without ABORT releases data2 alone, for the rest of the
    step (isa §2)."""
    lines = [LineCfg(f"l{i}", "pp", Owner.P1 if i == X else Owner.P0, 1, gated=i == D2, pin=i) for i in range(8)]
    img = plain_image(lines, LaneCfg(D, data2=D2, nrzi=1, d2_comp=1),
                      [hold(D, 1, Owner.P0, 1), xfer(16, 0, Owner.P0, Src.ZERO, Dst.R2, 1)], BusCfg(BusKind.SELECT, X, X, 1))
    await cosim(dut, replay([EngineSpec(img, Role.P0)], 0, glitches=[Glitch(X, 4, 50, 0)]), Role.P0)


@cocotb.test(skip=not ON)
async def test_od_data2_is_never_driven_high(dut):
    """The compiler bars an open-drain data2 (S-lane), but the host can load one: the chip only pulls it low."""
    lines = [LineCfg(f"l{i}", "od" if i == D2 else "pp", Owner.P0, 1, pin=i) for i in range(8)]
    img = plain_image(lines, LaneCfg(D, data2=D2, nrzi=1, d2_comp=1),
                      [hold(D, 0, Owner.P0, 1), xfer(4, 0, Owner.P0, Src.ZERO, Dst.R2, 1)])
    await cosim(dut, replay([EngineSpec(img, Role.P0)], 0), Role.P0)


# ---------------------------------------------------------------- SE0 (isa §4.7)

SE0_IDLE = {D: 0, D2: 1, X: 1}                 # J


def se0_bus(confirm):
    return BusKind.SE0, D, D2, confirm


def se0_table(role, idle=SE0_IDLE):
    """D+'s and D-'s owner is P0. An engine reads back what it drives, so when it is P0 the other party
    owns D-: only then can it see an SE0 made by pulling D- low."""
    return table(idle, [D2] if role == Role.P0 else ())


async def read_capture(host, bench):
    """The records and CAP_LOST. The host's read-ahead shows words never written as X."""
    bench.task.cancel()
    return await cap_read(host)


def stop(flags=0):
    """COND STOP, unbounded. Its owner field is D+'s owner, who follows it too (R1-bus)."""
    return cond(CondKind.STOP, 0, Owner.P0, 0, flags=flags)


def put(bench, *pulses):
    """Put (cycle, {line: level}) changes to J on the wire, from each cycle on."""
    level = dict(SE0_IDLE)
    for w, change in pulses:
        level |= change
        bench.at[w] = pins(level)


@cocotb.test(skip=not ON)
@cocotb.parametrize(confirm=[0, 1, 6, 33], role=ROLES)
async def test_se0_confirm(dut, confirm, role):
    """Every role takes both lines low for confirm + 1 cycles as a STOP, and none of: one line low, a
    pulse a cycle short, the rest of a long SE0. D+'s owner follows the COND STOPs too, driving
    nothing. A capture records each as BUS 2."""
    w = [60, 160, 260, 360, 500]
    host, bench = await start(dut, [stop(), stop(), HALT], role, se0_table(role), {}, pins(SE0_IDLE),
                              bus=se0_bus(confirm), capture=True)
    J, SE0 = {D: 0, D2: 1}, {D: 0, D2: 0}
    pulses = [(w[2], SE0), (w[2] + confirm + 1, J), (w[3], SE0), (w[4], J)]                  # two STOPs
    if confirm:
        pulses = [(w[1], SE0), (w[1] + confirm, J)] + pulses                                 # too short
    if role != Role.P0:
        pulses = [(w[0], {D: 1, D2: 0}), (w[0] + 50, J)] + pulses                            # K
    put(bench, *pulses)
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == 0
    assert await eng_read(host, E_TB, 3) == w[3] - 1                      # detected at w + 2 = c; tb = c - 3
    assert await eng_read(host, E_NOW, 3) == even_up(w[3] + 2 + confirm + 2)
    recs, lost = await read_capture(host, bench)
    assert [(t, v) for t, _, v in recs] == [(T_BUS, 2)] * 2 and lost == 0
    assert recs[1][1] == w[3] - w[2]
    for t in range(3, w[3] + confirm):
        if role == Role.P0:
            assert bench.pin(t, PIN[D]) == (0, 1), f"D+ left its idle level at now {t}"
        else:
            assert bench.pin(t, PIN[D])[1] == 0
        assert bench.pin(t, PIN[D2])[1] == 0


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_se0_start_is_followed(dut, role):
    """COND START on an SE0 bus is follow-only for D+'s owner too (R1-bus), and an SE0 is no START: bounded, it
    times out in every role."""
    host, _ = await start(dut, [cond(CondKind.START, 0, Owner.P0, GAP), HALT], role, se0_table(role), {}, pins(SE0_IDLE),
                          bus=se0_bus(3))
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == 1 << TIMEOUT


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_se0_needs_one_run(dut, role):
    """A cycle with either line high, just after a candidate or just before its confirm, starts the
    count again."""
    cf, w = 10, 100
    host, bench = await start(dut, [stop(), HALT], role, se0_table(role), {}, pins(SE0_IDLE), bus=se0_bus(cf))
    low = {D: 0, D2: 0}
    put(bench, (w, low), (w + cf, {D: 1}), (w + cf + 1, low), (w + cf + 2, {D2: 1}), (w + cf + 3, low),
        (w + 2 * cf + 3, {D2: 1}), (w + 2 * cf + 4, low), (w + 5 * cf, {D2: 1}))
    await wait_halted(host)
    assert await eng_read(host, E_TB, 3) == w + 2 * cf + 4 - 1
    assert await eng_read(host, E_VIOL, 2) == 0


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_se0_ends_an_xfer(dut, role):
    """A sniffer's packet: an XFER with ABORT leaves for abort_pc at the end of packet, in every
    role. The flag stays set, so a COND STOP there completes at once, from the SE0's start."""
    cf, w = 5, LEAD + 3 * P + 4
    prog = [hold(E, 1, Owner.P0, IDLE_T), xfer(16, 1, Owner.P0, Src.ONES, Dst.R2, BIT, F_ABORT), HALT, stop(), HALT]
    host, bench = await start(dut, prog, role, se0_table(role, {**SE0_IDLE, E: 1}), {1: Lane(E)}, pins(SE0_IDLE),
                              abort_pc=3, bus=se0_bus(cf))
    put(bench, (w, {D: 0, D2: 0}), (w + 40, {D2: 1}))
    await wait_halted(host)
    exit_at = w + 2 + cf + 1                                              # the flag's first cycle
    assert await eng_read(host, E_VIOL, 2) == 0
    assert await get_reg(host, 2) == 0
    assert await eng_read(host, E_TB, 3) == w - 1
    assert await eng_read(host, E_NOW, 3) == even_up(exit_at + 1) + 2 + 2  # abort_pc's start, then the HALT's


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=[Role.P1, Role.MON])
async def test_usb_packet(dut, role):
    """A low-speed ACK as a sniffer sees it (isa §4.10's users): D+ rises, the SYNC and the PID, the
    end of packet (two bits of SE0, then J), and D+ rises again for the next packet: an SE0 doesn't."""
    cf, w = P, 200                                                        # SE0: one bit
    prog = [cond(CondKind.RISE, D, Owner.P0, 0), xfer(8, 0, Owner.P0, Src.R1, Dst.R2, BIT, F_CHK | F_RESYNC),
            xfer(8, 0, Owner.P0, Src.R1, Dst.R3, BIT, F_CHK | F_RESYNC), stop(),
            cond(CondKind.RISE, D, Owner.P0, 0), HALT]
    host, bench = await start(dut, prog, role, se0_table(role), {0: Lane(D, D2, **USB)}, pins(SE0_IDLE),
                              bus=se0_bus(cf))
    levels = [int(c == "K") for _, wire in USB_ACK for c in wire]
    eop, nxt = w + 16 * P, w + 30 * P
    put(bench, *((w + k * P, {D: v, D2: 1 - v}) for k, v in enumerate(levels)),
        (eop, {D: 0, D2: 0}), (eop + 2 * P, {D2: 1}), (nxt, {D: 1, D2: 0}))
    await wait_halted(host)
    assert [await get_reg(host, r) for r in (2, 3)] == [0x80, 0xD2]
    assert await eng_read(host, E_VIOL, 2) == 0
    assert await eng_read(host, E_TB, 3) == nxt - 1


# ---------------------------------------------------------------- without the lanes

@cocotb.test(skip=BUILT)
async def test_lanes_off(dut):
    """Without the CODEC lanes their LANE bits do nothing: the lane is a plain one, data2 stays idle."""
    s = Script({1: Lane(D)}, {D: 0, D2: 1})
    s.hold(D, 0)
    s.xfer(1, 0xF0F3, 16)
    s.lanes = {1: Lane(D, D2, True)}
    await play(dut, s, Role.P0)


@cocotb.test(skip=BUILT)
@cocotb.parametrize(role=ROLES)
async def test_se0_off(dut, role):
    """Without the lanes an SE0 bus runs no detector: no flag, no exit, no BUS record."""
    prog = [xfer(8, 1, Owner.P0, Src.ONES, Dst.R2, BIT, F_ABORT), HALT, HALT]
    host, bench = await start(dut, prog, role, se0_table(role, {**SE0_IDLE, E: 1}), {1: Lane(E)}, pins(SE0_IDLE), abort_pc=2,
                              bus=se0_bus(1), capture=True)
    put(bench, (40, {D: 0, D2: 0}))
    await wait_halted(host)
    assert await get_reg(host, 2) == 0xFF and await eng_read(host, E_TB, 3) == 8 * P
    recs, _ = await read_capture(host, bench)
    assert T_BUS not in [t for t, _, _ in recs]
