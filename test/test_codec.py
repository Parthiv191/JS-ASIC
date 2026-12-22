"""CODEC lanes (isa §4.10), on a chip built with them (`make CODEC=1`). Without them only
test_lanes_off runs: the CODEC fields of a lane do nothing.

`Code` is the reference, written from isa §4.10 and not from the RTL or the model: it keeps a lane's levels
since its last reset. A `Script` is a program for the lines' owner together with what isa makes of it:
every line's drives, the registers and `tb`. Each script runs both ways: as P0 it must make those
drives, and as P1 or MON, with the drives put on the wire by the bench, it must read the same data."""

import os
import random
from dataclasses import dataclass

import cocotb

from chip import (E_NOW, E_TB, E_VIOL, GL, HALT, RUN, Bench, Host, eng_read, even_up, get_reg, line_byte,
                  lines_with, reset, run_program, wait_halted, words, write_tables)
from emu.isa import CondKind, Dst, F_ABORT, F_MSB, BusKind, Owner, Role, Src, li
from test_bus import BUS_AB, BUS_CONFIRM, BUS_KIND
from test_timed import ABORT, LEVEL, cond, hold, wire_from, xfer

ON = os.environ.get("CODEC") == "1" and not GL

D, D2, X, E, E2 = range(5)                      # lines: two data lines with a complement each, and X
PIN = {D: 3, D2: 5, X: 0, E: 6, E2: 1}
P, LEAD = 20, 100                               # cycles: a slot; the HOLD before the first XFER
BIT, IDLE_T, GAP = 1, 2, 3                      # profiles
NOM = {BIT: P, IDLE_T: LEAD, GAP: 2 * P}
PROFS = {i: (n - 2, n, n + 2) for i, n in NOM.items()}
EDGE_LAT = 3


# ---------------------------------------------------------------- the reference

@dataclass(frozen=True)
class Lane:
    data: int
    data2: int | None = None     # with d2_comp, as a CODEC lane must have it
    nrzi: bool = False

    def bytes(self):
        """b0 data · b1 data2[3:1] has_d2[4] nrzi[6] · b2 stuff_n[6:4] d2_comp[7] (architecture §4)."""
        d2 = self.data2 is not None
        return [self.data, (self.data2 << 1 | 1 << 4 if d2 else 0) | self.nrzi << 6, d2 << 7, 0]


class Code:
    """One lane's line code: its level, from which each data bit makes the next slot's."""

    def __init__(self, lane, level):
        self.lane, self.level = lane, level

    def reset(self, level):
        self.level = level

    def encode(self, bits):
        """The slots' levels for `bits`, in wire order."""
        out = []
        for b in bits:
            self.level = (self.level if b else 1 - self.level) if self.lane.nrzi else b
            out.append(self.level)
        return out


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

    def xfer(self, lane, v, n=8, msb=False):
        """Sends v's low n bits from r1; every engine's dst is the next register from r2."""
        rd = 2 + len(self.regs)
        self.prog += [li(1, v), xfer(n, lane, Owner.P0, Src.R1, Dst(8 + rd), BIT, F_MSB if msb else 0)]
        self.regs[rd] = v & (1 << n) - 1
        la = self.lanes[lane]
        for level in self.code[lane].encode(wire_bits(v, n, msb)):
            self._drive(la.data, self.tb, level)
            if la.data2 is not None:
                self._drive(la.data2, self.tb, 1 - level)
            self.last = self.tb, self.tb + P // 2 + EDGE_LAT
            self.tb += P


# ---------------------------------------------------------------- running a script

def table(idle, x_owner=Owner.P0):
    """The LINE table: `idle`'s lines, push-pull and P0's (X: `x_owner`'s)."""
    free = sorted(set(range(8)) - {PIN[i] for i in idle})
    return lines_with(**{f"L{i}": line_byte(PIN[i], owner=int(x_owner) if i == X else 0, idle=v) for i, v in idle.items()},
                      **{f"L{i}": line_byte(p, od=True, owner=2) for i, p in zip(set(range(8)) - set(idle), free)})


def pins(level):
    """uio_in with these lines' levels ({line: level}); other pins read 1."""
    return 0xFF & ~sum(1 << PIN[i] for i, v in level.items() if not v)


def uio(s, t):
    """The pins during cycle t with the script's owner on the wire."""
    return pins({i: wire_from(s.drives[i], t, idle) for i, idle in s.idle.items()})


async def start(dut, prog, role, lines, lanes, uio_in, abort_pc=0, bus=(BusKind.NONE, 0, 0, 0)):
    """Reset, load and run. `bus`: kind, bus_a, bus_b, bus_confirm."""
    await reset(dut)
    dut.uio_in.value = uio_in
    host, bench = Host(dut), Bench(dut)
    await write_tables(host, PROFS, {i: la.bytes() for i, la in lanes.items()}, abort_pc)
    for addr, v in ((BUS_KIND, int(bus[0])), (BUS_AB, bus[1] | bus[2] << 3), (BUS_CONFIRM, bus[3])):
        await host.write(addr, [v])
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
    assert await eng_read(host, E_VIOL, 2) == 0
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

@cocotb.test(skip=not ON)
@cocotb.parametrize(nrzi=[False, True], d2=[False, True], role=ROLES)
async def test_options(dut, nrzi, d2, role):
    """Each option alone and together, from both idle levels, in both bit orders, 1 to 16 bits."""
    for idle in (0, 1):
        rng = random.Random(f"{nrzi} {d2} {idle}")
        s = Script({2: Lane(D, D2 if d2 else None, nrzi)}, {D: idle, D2: 1 - idle})
        s.hold(D, idle)
        for n in (8, 1, 16, 5, 1, 11):
            s.xfer(2, rng.getrandbits(16), n, msb=rng.random() < 0.5)
        await play(dut, s, role)


# ---------------------------------------------------------------- the lane's state

@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_state_across_steps(dut, role):
    """The level carries over between XFERs, whatever runs on the other lanes in between, and each
    lane keeps its own: two NRZI lanes and a plain one, on two data lines."""
    s = Script({0: Lane(D, D2, True), 1: Lane(E, None, True), 3: Lane(E2)}, {D: 0, D2: 1, E: 1, E2: 0})
    s.hold(D, 0)
    s.xfer(0, 0b0, 1)          # D at 1
    s.xfer(1, 0b010, 3)        # E at 1 still
    s.xfer(3, 0b1, 1)
    s.xfer(0, 0b1, 1)          # D keeps 1
    s.xfer(1, 0b11110, 5)      # E at 0
    s.xfer(0, 0b1, 1)
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_hold_sets_the_level(dut, role):
    """A HOLD on the data line sets the level, on every lane with that data line and no other, and
    drives data2 as its complement."""
    s = Script({0: Lane(D, D2, True), 1: Lane(E, E2, True), 2: Lane(D, D2, True)}, {D: 0, D2: 1, E: 0, E2: 1})
    s.hold(D, 0)
    s.xfer(1, 0b0, 1)          # E at 1
    s.hold(D, 1)
    s.xfer(0, 0b11, 2)         # D stays at 1
    s.xfer(2, 0b01, 2)         # so does lane 2's first slot; then 0
    s.hold(E, 1)
    s.xfer(1, 0b1, 1)          # E stays at 1
    s.hold(D, 1)
    s.xfer(0, 0b0, 1)
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_cond_resets_every_lane(dut, role):
    """A COND on any line puts every lane's level back to its data line's idle level, whatever the
    line is at: idle 0 and idle 1 lanes, both left at the other level."""
    s = Script({0: Lane(D, D2, True), 3: Lane(E, None, True)}, {D: 0, D2: 1, E: 1, E2: 0})
    s.hold(D, 0)
    s.xfer(0, 0b0, 1)          # D at 1
    s.xfer(3, 0b0, 1)          # E at 0
    s.cond(X, 0)
    s.hold(X, 0, GAP)          # time to fetch the next words; no lane's data line
    s.xfer(0, 0b11, 2)         # D drops to 0, its idle level: the level the 1s keep
    s.xfer(3, 0b01, 2)         # E rises to 1, then 0
    await play(dut, s, role)


@cocotb.test(skip=not ON)
@cocotb.parametrize(role=ROLES)
async def test_run_resets_every_lane(dut, role):
    """A second RUN starts from the idle level: the first left D at the other one, on a run that
    ends in its XFER, with no HOLD or COND after it."""
    s = Script({0: Lane(D, None, True)}, {D: 0, D2: 1})
    s.hold(D2, 1)              # not D's: the lane's level comes from RUN alone
    s.xfer(0, 0b110, 3)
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
@cocotb.parametrize(why=["abort", "bus"], role=ROLES)
async def test_exits_reset_every_lane(dut, why, role):
    """A fatal abort (a followed HOLD on X reads the wrong level) and a bus exit (X, a SELECT bus,
    rises during an XFER with ABORT) put the level back to idle: D, idle 0, was left at 1. Both
    leave tb at the cycle they happen in (§4.1), so abort_pc's XFER is one GAP after it."""
    xo = Owner.P1 if role == Role.P0 else Owner.P0      # the engine follows X
    lanes, idle = {0: Lane(D, D2, True)}, {D: 0, D2: 1, X: 0}
    first, last = 0b0, 0b1011                           # the bits sent before and after the exit
    prog = [hold(D, 0, Owner.P0, IDLE_T), xfer(1, 0, Owner.P0, Src.R1, Dst.R2, BIT)]
    if why == "abort":                                  # from LEAD + P; it samples X at the midpoint
        prog.append(hold(X, 1, xo, GAP, F_ABORT))
        t_exit = LEAD + P + NOM[GAP] // 2 + EDGE_LAT
    else:                                               # X rises on the wire in x_up: seen 2 later, confirmed
        prog.append(xfer(16, 0, Owner.P0, Src.ONES, Dst.R4, BIT, F_ABORT))   # 1 after that, the exit a cycle on
        x_up = LEAD + 3 * P
        t_exit = x_up + 4
    prog += [HALT]
    pc = len(prog)
    prog += [hold(X, int(why == "bus"), xo, GAP), li(1, last), xfer(4, 0, Owner.P0, Src.R1, Dst.R3, BIT), HALT]
    d = [(LEAD, 1)]                                     # the 0: J to K. The ones after it keep K
    t0 = t_exit + NOM[GAP]
    d += [(t0 + k * P, v) for k, v in enumerate(Code(lanes[0], idle[D]).encode(wire_bits(last, 4)))]

    host, bench = await start(dut, prog, role, table(idle, xo), lanes, pins(idle), pc,
                              (BusKind.SELECT if why == "bus" else BusKind.NONE, X, 0, 1))
    changes = {t + 1 for t, _ in d} | ({x_up} if why == "bus" else set())
    bench.at.update({t: pins({D: wire_from(d, t, 0), D2: 1 - wire_from(d, t, 0), X: int(why == "bus" and t >= x_up)})
                     for t in changes})
    await wait_halted(host)
    assert await eng_read(host, E_VIOL, 2) == (1 << LEVEL | 1 << ABORT if why == "abort" else 0)
    assert await get_reg(host, 3) == last
    assert await eng_read(host, E_TB, 3) == t0 + 4 * P
    if role == Role.P0:
        for t in range(3, t0 + 4 * P):
            assert bench.pin(t, PIN[D]) == (wire_from(d, t, 0), 1), f"D at now {t}"


# ---------------------------------------------------------------- without the lanes

@cocotb.test(skip=ON)
async def test_lanes_off(dut):
    """Without the CODEC lanes their LANE bits do nothing: the lane is a plain one, data2 stays idle."""
    s = Script({1: Lane(D)}, {D: 0, D2: 1})
    s.hold(D, 0)
    s.xfer(1, 0xF0F3, 16)
    s.lanes = {1: Lane(D, D2, True)}
    await play(dut, s, Role.P0)
