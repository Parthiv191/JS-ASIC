"""Cycle-level engine interpreter for ISA v1 (docs/design/isa.md §4).

Each engine runs one Python generator. Every `yield` ends one engine cycle; on
resume `self.now` has advanced by one and `self.inp`/`self.prev_inp` hold this
cycle's synchronized inputs. Code between two yields is that cycle's work.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from typing import Iterator

from ..fuzz.unit import FuzzUnit, bucket
from ..image import Image
from ..isa import (
    EDGE_LAT, F_ABORT, F_CHK, F_IRQ, F_MSB, F_REG, F_RESYNC, INF, ISSUE, MEAS_MAX, NUM_REGS, QUANT, REG_MASK, RX_DEPTH,
    SYNC_LAT, FZ_END_CYCLES, FZ_HANG_CYCLES, FZ_NEXT_CYCLES, FZ_TOK_CYCLES,
    TIME_CLAMP, U, AluOp,
    BrCond, BusKind, CondKind, CrcOp, Dst, FzOp, Instr, Op, Owner, RawOp, Role, Src, decode, li_imm, reg_of, reserved,
    unpack_cond,
    unpack_role_if, unpack_xfer,
)

# the kinds that set a VIOL bit (isa §7: every kind but a bus exit)
VIOLATIONS = frozenset({"OVERRUN", "EARLY", "TIMEOUT", "LEVEL", "EDGE", "CLK_PHASE", "ABORT", "OVERFLOW", "UNDERRUN",
                        "ILLEGAL"})
SATURATING = frozenset({"OVERRUN", "EARLY", "TIMEOUT", "EDGE", "CLK_PHASE"})  # measured in cycles
# the sticky event register's bits (isa §4.1); 0 START and 1 STOP are the bus flags (§4.7)
EVT_BIT = {"TIMEOUT": 1 << 2, "LEVEL": 1 << 3, "EDGE": 1 << 3, "CLK_PHASE": 1 << 3,
           "OVERFLOW": 1 << 4, "UNDERRUN": 1 << 5}
EVT_MASK = 0x3F
FZ_COST = {FzOp.NEXT: FZ_NEXT_CYCLES, FzOp.TOK: FZ_TOK_CYCLES, FzOp.END: FZ_END_CYCLES}  # isa §4.6
UNBUILT = frozenset({Op.PROF})   # halts as ILLEGAL on the model and the chip until built
BIG = 1 << 40  # upper edge of an accumulated window that contains an unbounded step
START_BIT, STOP_BIT = 1 << 0, 1 << 1



def _span(k: int, mx: int) -> int:
    """k·max, the window's growth over k slots of this step (isa §4.3): with max = INF unbounded
    from slot 1 on, and 0 at slot 0, where the window is the accumulated one (devOps, 12-22: the
    RTL took 0·INF = 0, the model BIG)."""
    return 0 if k == 0 else BIG if mx == INF else k * mx

class _BusExit(Exception):
    """A timed step with ABORT found a bus flag set when it started (isa §4.7)."""


@dataclass(frozen=True)
class StepRecord:
    pc: int
    op: str
    mode: str          # "do" | "follow"
    value: int | None
    cycle: int         # completion cycle
    tb: int            # timeline register after the step


@dataclass(frozen=True)
class Event:
    kind: str
    pc: int
    cycle: int
    measured: int | None = None
    lo: int | None = None
    hi: int | None = None
    irq: bool | None = None   # a DBG_EXEC'd MARK's IRQ flag: `pc` names another instruction then

    @property
    def violation(self) -> bool:
        return self.kind in VIOLATIONS


@dataclass(frozen=True)
class Sample:
    pc: int
    line: int
    cycle: int
    slot: int          # nominal slot length in cycles (for margin coverage)


@dataclass(frozen=True)
class Branch:
    """A conditional decision: BR Z/NZ/TO/ROLE, RAW JPIN or ROLE_IF (architecture §5 `tr_br`).
    `taken`: the pc left the fall-through path (for ROLE_IF, the block was skipped)."""
    pc: int
    taken: bool
    cycle: int


Gen = Iterator[None]


def _decode(w: int) -> Instr | None:
    try:
        return decode(w)
    except ValueError:  # a free opcode (20-31): ILLEGAL when it runs
        return None


def _reflect(v: int, w: int) -> int:
    return int(format(v, f"0{w}b")[::-1], 2)


class Engine:
    def __init__(self, image: Image, role: Role, name: str = "", regs: list[int] | None = None,
                 evt: int = 0, engine: int = 0, fuzz: FuzzUnit | None = None, crc: int = 0,
                 crc_unit: bool = True, codec_unit: bool = True):
        self.image = image
        self.engine = engine  # FZ ops are ILLEGAL on engine 1 (isa §4.6)
        self.fuzz = fuzz      # engine 0's fuzz unit (bus-fuzzer.md), None if not enabled
        self._hang = False    # a fatal abort while the unit was armed adds FZ_HANG_CYCLES
        self._tb0 = 0         # tb when the instruction started: a followed COND's m for its token
        self.role = Role(role)
        self.name = name or self.role.name
        self.instrs: list[Instr | None] = [_decode(w) for w in image.words]  # None: a free opcode
        self.lines = image.lines
        # the bus detector (isa §4.7) runs in every role except the master line's owner
        bus = image.bus
        self._bus_kind = BusKind(bus.kind)
        self._bus_a, self._bus_b, self._confirm = bus.a, bus.b, bus.confirm_cycles
        if self._bus_kind == BusKind.SE0:
            # isa §4.7: for SE0 the detector runs in every role; a chip built without the CODEC
            # has none, so it never confirms (§4.10)
            self._detects = codec_unit
        elif self._bus_kind != BusKind.NONE:
            master = self.lines[bus.b if self._bus_kind == BusKind.I2C else bus.a].owner
            self._detects = self.role == Role.MON or int(master) != int(self.role)
        else:
            self._detects = False
        self._se0 = self._bus_kind == BusKind.SE0 and codec_unit   # R1-bus's follow-only rule needs the CODEC
        self._cand: tuple[int, int, int] | None = None   # (cycle seen, flag bit, bus_a level)
        # CODEC lanes (isa §4.10): per lane, the last slot's level and the run at it. A chip built
        # without the CODEC runs them as plain unclocked lanes: no NRZI, stuffing or data2
        self._codec_unit = codec_unit
        self._codec = {i: [0, 0] for i, la in enumerate(image.lanes)
                       if codec_unit and (la.nrzi or la.stuff_n or la.d2_comp)}
        self._codec_reset()
        self.start_e = self.stop_e = 0
        self.bus_events: list[tuple[int, str]] = []     # (cycle confirmed, START/STOP)
        self._step: Instr | None = None                   # the timed step a bus flag may exit
        # gated lines (isa §2): shut at RUN and after a SELECT STOP, an abort, a bus exit or HALT
        # released them; drives to them do nothing until the next timed step starts
        self._gate_shut = True
        # clocks the owner stretch-waits on (isa §4.3): those of lanes with `stretch`
        self._stretch_clocks = {la.clk for la in image.lanes if la.stretch and la.clk is not None}
        self.pc = 0
        # r0-r7 keep their values across RUN; reset clears them (isa §1)
        self.regs = [0] * NUM_REGS if regs is None else [v & REG_MASK for v in regs]
        if len(self.regs) != NUM_REGS:
            raise ValueError(f"need {NUM_REGS} registers, got {len(self.regs)}")
        self.evt = evt & EVT_MASK  # sticky; survives RUN like r0-r7 (reset and SOFT_RESET clear it)
        # the CRC unit (isa §4.4): a build parameter; the state survives RUN like r0-r7. The model
        # keeps it right-justified in `width` bits, reflected when lsb_first, as the RTL does
        self.crc_unit = crc_unit
        self._crc_mask = (1 << image.crc.width) - 1
        self.crc = crc & self._crc_mask
        self.tb = 0
        self.to = False            # timeout flag (isa-v0 §4)
        self.anchor = 0            # cycle of the last re-anchoring event (COND, clocked XFER, abort)
        self.acc = (0, 0, 0)       # accumulated (nom, min, max) of HOLD/XFER bits since the anchor
        self.now = -1
        self.drv: list[int | None] = [None] * len(self.lines)  # before RUN every pin is an input
        # The synchronizer is preloaded with each line's idle level when RUN rises (isa §4.1):
        # the engine sees idle at now 0-1 and the wire from now 2 (as it was at now 0).
        idle = [ln.idle for ln in self.lines]
        self._pipe: list[list[int]] = [idle] * SYNC_LAT
        self.inp: list[int] = idle
        self.prev_inp: list[int] | None = None
        self.tx: deque[int] = deque()
        self.rx: list[int] = []
        self.records: list[StepRecord] = []
        self.events: list[Event] = []
        self.samples: list[Sample] = []
        self.branches: list[Branch] = []
        self.starts: list[tuple[int, int]] = []  # (pc, now) per instruction start: the tr_issue trace
        self.host_waits: list[int] = []  # now, each time a POP or src = FIFO step that waited takes its word
        self.host_wait = False   # a POP or src = FIFO step is waiting on the host: not quiescent once a word is in
        self._abort_at: int | None = None        # decision cycle of an abort, until abort_pc starts
        self._stalled = False                    # POP waited since the last timed step (isa §4.1)
        # OD let-go (isa §4.3), one tracker per engine: OD data line -> (lane, owns the clock,
        # ldelay, release cycle or None, the cycle its XFER armed it)
        self._letgo: dict[int, tuple] = {}
        self.halted = False
        self.halt_cycle: int | None = None
        self.idle = False
        # debug (architecture §5): the engine's DBG_HALT bit and BREAK_PC (None: off), and whether it is
        # stopped for the debugger: at an instruction boundary, its time frozen
        self.dbg_halt = False
        self.break_pc: int | None = None
        self.dbg_stopped = False
        self.stops: list[tuple[int, int]] = []   # per stop, (NOW, PC) as the host reads them
        self._stop_cycles = 0                     # cycles since the boundary it stopped at
        self._broke = False                       # BREAK_PC stopped it
        self._go = False                          # a resume or a step: the next instruction starts
        self._proc = self._run()

    # ------------------------------------------------------------------ clocking
    def cycle(self, wire: list[int]) -> None:
        """Advance one engine cycle with the current (unsynchronized) wire values."""
        self._pipe.insert(0, list(wire[: len(self.lines)]))
        self.prev_inp = self.inp
        self.inp = self._pipe.pop()
        if self.halted:
            self.idle = True   # its last drive (the HALT's release) was on the wire a cycle ago
            return
        if self.dbg_stopped:
            self._stopped_cycle()
            return
        self.now += 1
        # 24-bit time (isa §4.1): tb and the anchor never trail now by more than 2^22
        floor = self.now - TIME_CLAMP
        self.tb = max(self.tb, floor)
        self.anchor = max(self.anchor, floor)
        self.start_e = max(self.start_e, floor)
        self.stop_e = max(self.stop_e, floor)
        self.idle = False
        drv0 = list(self.drv)
        pre = drv0 if self._letgo else None
        if self._step is not None and self._exit_due(self._step):
            self._bus_exit()  # a flag set during a timed step with ABORT (isa §4.7)
        else:
            try:
                next(self._proc)
            except _BusExit:  # at the step's start
                self._bus_exit()
        if pre is not None:  # a let-go armed this cycle is taken the next one
            self._track_letgo(pre)
        if self.idle and (self.drv != drv0 or self._letgo_due()):
            # a drive made this cycle is on the wire only from the next one, and a let-go that
            # releases on its own is an edge to come: neither waits on anyone else
            self.idle = False
        if self._detects and (self._detect() or self._cand is not None):
            # a candidate being confirmed, or a flag just set, keeps the run going; but an engine
            # that halted this cycle never confirms one (it detects nothing more), so it is idle
            # once its HALT's release, if it made one, is on the wire
            self.idle = self.halted and self.drv == drv0

    # ------------------------------------------------------------------ debug (architecture §5)
    @property
    def host_now(self) -> int:
        """NOW as the host reads it: the cycles run (architecture §4), or a HALT's start cycle."""
        return self.now if self.halted else self.now + 1

    @property
    def last_pc(self) -> int:
        """PC as the host reads it: the last instruction that started."""
        return self.starts[-1][0] if self.starts else 0

    def _stops_here(self) -> bool:
        """At an instruction boundary: the engine stops before the instruction at `pc`. A break sets the
        DBG_HALT bit; the instruction a resume or a step refetched starts whatever would stop it."""
        self._broke = self.break_pc == self.pc
        if self._go or not (self.dbg_halt or self._broke):
            return False
        self.dbg_halt = True
        return True

    def _stop(self) -> Gen:
        """Stop at this boundary. The boundary's cycle runs; then cycle() freezes the engine, and comes back
        here in the second cycle of the resume's fetch slot."""
        self.dbg_stopped, self._stop_cycles = True, 0
        self.stops.append((self.host_now, self.last_pc))
        yield
        yield

    def _stopped_cycle(self) -> None:
        """A cycle stopped for the debugger: `now`, `tb`, the detector, the let-go tracker and the drives
        stay as they were; only the synchronizer runs. A resume or a step refetches the PC in the first
        own cycle (isa §4.0; the stop was in one), and the instruction starts two cycles later."""
        self._stop_cycles += 1
        self.idle = self.dbg_halt and not self._go
        if not self.idle and self._stop_cycles % 2 == 0:
            self.dbg_stopped, self._go = False, True
            self.crc &= self._crc_mask   # isa §4.4: cut to the width at a resume

    def set_dbg_halt(self, bit: bool) -> None:
        """The host writes the engine's DBG_HALT bit."""
        if not bit and self.dbg_stopped and self._broke and self._stop_cycles < 2:
            raise ValueError("DBG_HALT cleared as a break sets it: the spec doesn't say which wins")
        self.dbg_halt = bit
        self.idle = False

    def step(self) -> None:
        """DBG_STEP of a halted engine: one instruction. One that HALT or ILLEGAL halted has none to run."""
        self._go = self.dbg_stopped
        self.idle = False

    def execute(self, word: int) -> bool:
        """DBG_EXEC on a halted engine: the word's effects, in this cycle, at the frozen NOW; the PC, the
        prefetch and time stay. False: an instruction it doesn't run (host_err)."""
        ins = _decode(word)
        if (ins is None or reserved(ins) or ins.op in UNBUILT or (ins.op == Op.CRC and not self.crc_unit)
                or (ins.op == Op.FZ and self.engine != 0)
                or ins.op in (Op.COND, Op.HOLD, Op.XFER, Op.BR, Op.ROLE_IF, Op.HALT)
                or (ins.op == Op.RAW and ins.sub in (RawOp.JPIN, RawOp.DELAY))
                or (ins.op == Op.POP and not self.tx)):
            return False
        kept, drv0, n = (self.pc, self.now, self.fuzz), list(self.drv), len(self.events)
        self.pc, self.now, self.fuzz = self.last_pc, self.host_now, None   # an FZ op only writes rd := 0
        if ins.op == Op.CRC:
            self.crc &= self._crc_mask   # a CRC op reads the state's low `width` bits (isa §4.4)
        next(getattr(self, f"_op_{ins.op.name.lower()}")(ins))
        self.pc, self.now, self.fuzz = kept
        if ins.op == Op.MARK:
            self.events[n] = replace(self.events[n], irq=bool(ins.flags & F_IRQ))
        self.idle = self.idle and self.drv == drv0
        return True

    def load(self, image: Image) -> None:
        """The host rewrote the program and the tables while no engine ran (architecture §4). The LINE
        table under DBG_HALT is unspecified (§5), so it stays. A CODEC lane keeps its state."""
        if image.lines != self.lines or image.bus != self.image.bus:
            raise ValueError("load: the lines and the bus must stay as they are")
        self.image = image
        self.instrs = [_decode(w) for w in image.words]
        self._crc_mask = (1 << image.crc.width) - 1
        self._stretch_clocks = {la.clk for la in image.lanes if la.stretch and la.clk is not None}
        self._codec = {i: self._codec.get(i, [self.lines[la.data].idle, 0]) for i, la in enumerate(image.lanes)
                       if self._codec_unit and (la.nrzi or la.stuff_n or la.d2_comp)}

    def _detect(self) -> bool:
        """The START/STOP detector (isa §4.7), at the end of the cycle, so a flag set now is
        visible from the next cycle. A new candidate replaces the old; a failed confirm drops it.
        True when it confirmed one this cycle."""
        a, b, i2c = self._bus_a, self._bus_b, self._bus_kind == BusKind.I2C
        se0 = self._bus_kind == BusKind.SE0
        confirmed = False
        # the pending candidate first: a new edge in its confirm cycle doesn't undo a full window
        if self._cand is not None and self.now > self._cand[0]:
            if se0:
                holds = self.inp[a] == 0 and self.inp[b] == 0
            else:
                holds = self.inp[b] == 1 if i2c else self.inp[a] == self._cand[2]
            if not holds:
                self._cand = None
            elif self.now >= self._cand[0] + self._confirm:
                confirmed = self._confirm_candidate()
        if se0:  # both lines 0 in their first cycle: an end of packet, STOP (isa §4.7)
            new = (self.inp[a] == 0 and self.inp[b] == 0
                   and not (self.prev_inp[a] == 0 and self.prev_inp[b] == 0))
        else:
            new = (self.edge(a) and self.inp[b] == 1 and self.prev_inp[b] == 1) if i2c else self.edge(a)
        if new:
            bit = STOP_BIT if se0 or self.inp[a] == 1 else START_BIT
            self._cand = (self.now, bit, self.inp[a])
            if self._confirm == 0:
                confirmed = self._confirm_candidate() or confirmed
        return confirmed

    def _confirm_candidate(self) -> bool:
        c, bit, _ = self._cand
        self._cand = None
        self.evt |= bit
        if bit == START_BIT:
            self.start_e = c - EDGE_LAT
        else:
            self.stop_e = c - EDGE_LAT
            if self._bus_kind == BusKind.SELECT:
                self._close_gates()  # CS rising releases the gated lines (isa §4.7)
        self.bus_events.append((self.now, "START" if bit == START_BIT else "STOP"))
        return True

    def _bus_step(self, ins: Instr) -> bool:
        """A followed COND START/STOP handles the flags itself (isa §4.2)."""
        return (ins.op == Op.COND and unpack_cond(ins.operand)[0] in (CondKind.START, CondKind.STOP)
                and not self.does(ins))

    def _exit_due(self, ins: Instr) -> bool:
        return bool(ins.flags & F_ABORT) and bool(self.evt & (START_BIT | STOP_BIT)) and not self._bus_step(ins)

    def _bus_exit(self) -> None:
        """A bus exit (isa §4.1, §4.7): normal, not a fault: a BUS record, no ABORT, no VIOL; the
        flag stays set. It releases OD lines, sets tb := now and goes to abort_pc."""
        self.log("BUS")
        self._letgo.clear()
        for i, ln in enumerate(self.lines):
            if ln.kind == "od":
                self.drv[i] = None
        self._close_gates()
        self._codec_reset()
        self.tb = self.now
        self._reanchor(self.now)
        self.pc = self.image.abort_pc
        self._abort_at = self.now
        self._step = None
        if self._proc is not None:
            self._proc.close()
        self._proc = self._resume_after_exit()

    def _resume_after_exit(self) -> Gen:
        t, self._abort_at = self._abort_at, None
        yield from self.wait_until(t + 1 + ((t + 1) & 1) + 2)  # as an abort (isa §4.0)
        yield from self._loop()

    def edge(self, line: int) -> bool:
        return self.prev_inp[line] != self.inp[line]

    def _track_letgo(self, pre: list[int | None]) -> None:
        """OD let-go (isa §4.3): after a clocked XFER in which it drove OD data line D, the engine
        keeps the last bit until the lane's next launching edge as it sees it (the clock owner:
        the cycle it drives that edge; others: the cycle they detect it), then releases D at the
        launch time, edge + ldelay or max(detect, e + ldelay). The launching edge is the leading
        one with cpha 1 and the trailing one with cpha 0 (whose next leading edge captures the
        next step's bit 0). Any drive of D cancels it (drive()), and it runs whatever instruction
        is running. One tracker per engine: a let-go is taken the cycle after its XFER completes,
        so it releases no earlier than that, and taking it releases at once every line the old one
        held that it doesn't."""
        def level(v: int | None) -> int:
            return 1 if v is None else v
        new = {d for d, v in self._letgo.items() if v[4] == self.now}
        for d, (lane, own, ld, at, armed) in list(self._letgo.items()):
            if armed == self.now:
                continue  # taken next cycle
            if at is None:
                clk = lane.clk
                launching = 1 - lane.cpol if lane.cpha == 1 else lane.cpol  # the level it goes to
                if own:
                    if level(pre[clk]) != launching and level(self.drv[clk]) == launching:
                        at = self.now + ld
                elif self.edge(clk) and self.inp[clk] == launching:
                    at = max(self.now, self.now - EDGE_LAT + ld)
                if at is None:
                    if new:  # replaced: it goes when the new let-go is taken
                        self._letgo[d] = (lane, own, ld, self.now + 1, armed)
                    continue
                self._letgo[d] = (lane, own, ld, at, armed)
            if self.now >= at:
                self.drv[d] = None
                del self._letgo[d]
            elif new:
                self._letgo[d] = (lane, own, ld, min(at, self.now + 1), armed)

    def _letgo_due(self) -> bool:
        """A let-go that will release its line without anyone else's edge: one taken next cycle,
        or one whose release cycle is set. One still waiting for a clock edge waits on others."""
        return any(at is not None or armed >= self.now for (_, _, _, at, armed) in self._letgo.values())

    # ------------------------------------------------------------------ helpers
    def _close_gates(self) -> None:
        """Release the gated lines (isa §2) until the next timed step starts."""
        for i, ln in enumerate(self.lines):
            if ln.gated:
                self.drv[i] = None
        self._gate_shut = True

    def drive(self, line: int, value: int) -> None:
        self._letgo.pop(line, None)  # an explicit drive cancels a pending let-go (isa §4.3)
        if self.lines[line].gated and self._gate_shut:
            return  # released by a SELECT STOP or an abort earlier in this step
        if self.lines[line].kind == "pp":
            self.drv[line] = value & 1
        else:
            self.drv[line] = 0 if value == 0 else None

    def does(self, ins: Instr) -> bool:
        if (ins.op == Op.COND and self._se0
                and unpack_cond(ins.operand)[0] in (CondKind.START, CondKind.STOP)):
            return False   # isa §5 R1-bus: follow-only on SE0, its owner too (with the CODEC, §4.10)
        return self.role != Role.MON and (ins.owner == Owner.SHARED or int(ins.owner) == int(self.role))

    def _step_start(self, ins: Instr, rebase: bool = True) -> None:
        """A timed step starts: clear `to`, and end any stall. If the owner stalled since its last
        timed step, an owned step starts on its own time: tb := max(tb, start) (the stall
        re-base, isa §4.1). A followed step takes its timing from the other party instead, and a
        clock owner's clocked XFER re-bases by its own rule (`rebase` False)."""
        self.to = False
        self._gate_shut = False  # a timed step opens the gated lines again (isa §2)
        stalled, self._stalled = self._stalled, False
        if stalled and rebase and self.does(ins):
            self.tb = max(self.tb, self.now)
        self._step = None if self._bus_step(ins) else ins
        if self._step is not None and self._exit_due(ins):
            raise _BusExit

    def _push_rx(self, v: int) -> None:
        """Into the RX FIFO; when it is full the word is dropped with OVERFLOW (isa §4.9)."""
        if len(self.rx) >= RX_DEPTH:
            self.log("OVERFLOW")
        else:
            self.rx.append(v & REG_MASK)

    def log(self, kind: str, measured=None, lo=None, hi=None) -> None:
        if kind in SATURATING and measured is not None:
            measured = min(measured, MEAS_MAX)
        self.evt |= EVT_BIT.get(kind, 0)
        self.events.append(Event(kind, self.pc, self.now, measured, lo, hi))
        if self.fuzz is not None:
            self.fuzz.event(kind)  # the event mask, while armed (bus-fuzzer.md §3)

    def wait_until(self, t: int) -> Gen:
        while self.now < t:
            yield

    def _await_release(self, line: int, t: int, p, ref: int) -> Gen:
        """Clock stretching (isa §4.3): after releasing `line` in cycle t, wait until it reads 1,
        at the earliest EDGE_LAT later; return e = that cycle - EDGE_LAT. Bounded by the profile's
        max, counted from `ref` as the followers count: TIMEOUT when now - EDGE_LAT - ref >
        max + QUANT; then returns None. The caller continues in the cycle it returns."""
        while True:
            if self.now >= t + EDGE_LAT and self.inp[line] == 1:
                return self.now - EDGE_LAT
            if p.max != INF and self.now - EDGE_LAT - ref > p.max + QUANT:
                self.log("TIMEOUT", measured=self.now - EDGE_LAT - ref, lo=p.min, hi=p.max)
                return None
            yield

    def _stretch_timeout(self, ins: Instr, value: int | None = None) -> Gen:
        """A stretch wait timed out: abort with ABORT, else to := 1, tb := now and the step ends."""
        if ins.flags & F_ABORT:
            self._abort()
            yield
            return
        self.to = True
        self.tb = self.now
        self._reanchor(self.now)
        self._record(ins, "do", value)
        self.pc += 1
        yield

    def _record(self, ins: Instr, mode: str, value: int | None = None) -> None:
        self._step = None
        self.records.append(StepRecord(self.pc, ins.op.name, mode, value, self.now, self.tb))
        if self.fuzz is not None and self.fuzz.armed:
            self._auto_tokens(ins, mode, value)

    def _auto_tokens(self, ins: Instr, mode: str, value: int | None) -> None:
        """A completed step's data tokens (isa §4.6): what this engine received from another party.
        An XFER gives the byte(s) of each data line it followed: value[7:0], then value[15:8] if
        n > 8; on a duplex lane the data line's bits, then data2's (dst = (v2 << n) | v1), so its
        owner gets the reply and the data2 owner gets the request. None if it has no value (a
        timeout). A followed COND gives 0x40 + bucket(m), m = tb after - tb before clamped to
        0..0xFFFF, or 0xFFFF on a timeout."""
        if ins.op == Op.XFER:
            if value is None:
                return
            n = unpack_xfer(ins.operand)[0]
            lane = self.image.lanes[ins.line]
            follows1 = mode == "follow"
            if lane.data2 is None:
                if follows1:
                    self.fuzz.tok(value & 0xFF)
                    if n > 8:
                        self.fuzz.tok(value >> 8 & 0xFF)
                return
            owner2 = self.lines[lane.data2].owner
            follows2 = self.role == Role.MON or int(owner2) != int(self.role)
            mask = (1 << n) - 1
            if follows1:
                self.fuzz.tok(value & mask)
            if follows2:
                self.fuzz.tok(value >> n & mask)
        elif ins.op == Op.COND and mode == "follow":
            timeout = any(e.kind == "TIMEOUT" and e.pc == self.pc and e.cycle == self.now
                          for e in self.events[-3:])
            m = MEAS_MAX if timeout else min(max(self.tb - self._tb0, 0), MEAS_MAX)
            self.fuzz.tok(0x40 + bucket(m))

    def _reanchor(self, at: int) -> None:
        self.anchor = at
        self.acc = (0, 0, 0)

    def _accumulate(self, prof, n: int) -> None:
        nom, lo, hi = self.acc
        self.acc = (nom + n * prof.nom, lo + n * prof.min,
                    min(BIG, hi + (BIG if prof.max == INF else n * prof.max)))

    def _late(self, planned: int, slot0: bool) -> None:
        """OVERRUN for an owner action after its planned cycle. The issue slot lets an action
        planned at a step's start (offset 0) happen up to ISSUE cycles late (isa §4.1)."""
        late = self.now - planned
        if late > (ISSUE if slot0 else 0):
            self.log("OVERRUN", measured=late)

    def _abort(self) -> None:
        """Fatal follow failure on a step with ABORT: log, release OD lines, restart the
        timeline at `now`, jump to the abort vector. The step still ends in this cycle."""
        self.log("ABORT", measured=self.pc)
        if self.fuzz is not None and self.fuzz.armed:  # a hang (bus-fuzzer.md §3)
            self.fuzz.abort()
            self._hang = True
        self._step = None
        self._letgo.clear()
        for i, ln in enumerate(self.lines):
            if ln.kind == "od":
                self.drv[i] = None
        self._close_gates()
        self._codec_reset()
        self.tb = self.now
        self._reanchor(self.now)
        self.pc = self.image.abort_pc
        self._abort_at = self.now

    # ------------------------------------------------------------------ interpreter
    @staticmethod
    def _next_start(start: int, done: int) -> int:
        """The successor's start: the first own cycle (even `now`) >= max(done + 1, start + U),
        for an instruction that started at `start` and completed at `done` (isa §4.0)."""
        t = max(done + 1, start + U)
        return t + (t & 1)

    def _run(self) -> Gen:
        # s0 (now = 0) drives each non-gated PP line the role owns to idle, on the wire from
        # now = 1 (isa §2), and presents address 0; the word lands two cycles later, so
        # instruction 0 starts at now = 2 (isa §4.0).
        if self.role != Role.MON:
            for i, ln in enumerate(self.lines):
                if ln.kind == "pp" and not ln.gated and int(ln.owner) == int(self.role):
                    self.drv[i] = ln.idle
        yield
        yield
        yield from self._loop()

    def _loop(self) -> Gen:
        while True:
            while self._stops_here():
                yield from self._stop()
            self._go = False
            if self.pc >= len(self.instrs):
                yield from self._halt()
            ins = self.instrs[self.pc]
            start = self.now
            self._tb0 = self.tb
            self.starts.append((self.pc, start))
            # isa §3: halts in its start cycle, as HALT does; PROF isn't built (isa status), and CRC
            # only with the CRC unit (isa §4.4)
            if ins is None or reserved(ins) or ins.op in UNBUILT or (ins.op == Op.CRC and not self.crc_unit):
                self.log("ILLEGAL")
                yield from self._halt()
            handler = getattr(self, f"_op_{ins.op.name.lower()}", None)
            if handler is None:
                raise NotImplementedError(f"{ins.op.name} is not in the model yet (pc {self.pc})")
            yield from handler(ins)  # its last yield ends its completion cycle
            if self._abort_at is not None:
                # abort_pc is fetched on the first own cycle >= t + 1 and starts 2 later (isa §4.0)
                t, self._abort_at = self._abort_at, None
                hang, self._hang = self._hang, False
                yield from self.wait_until(t + 1 + ((t + 1) & 1) + 2 + (FZ_HANG_CYCLES if hang else 0))
            else:
                yield from self.wait_until(self._next_start(start, self.now - 1))

    def _halt(self) -> Gen:
        # isa §4.1: PP lines keep their level, OD and gated lines are released (a halted engine
        # runs no detector, so it would never see the STOP that releases a gated line)
        self._letgo.clear()
        for i, ln in enumerate(self.lines):
            if ln.kind == "od":
                self.drv[i] = None
        self._close_gates()
        self.halted = True
        self.halt_cycle = self.now
        self.idle = True
        yield  # cycle() never resumes a halted engine

    def _op_halt(self, ins: Instr) -> Gen:
        yield from self._halt()

    def _op_nop(self, ins: Instr) -> Gen:
        self.pc += 1
        yield

    def _op_li(self, ins: Instr) -> Gen:
        self.regs[ins.rd] = li_imm(ins)
        self.pc += 1
        yield

    def _op_alu(self, ins: Instr) -> Gen:
        a = self.regs[ins.ra]
        b = self.regs[ins.operand & 7] if ins.flags & F_REG else ins.operand
        op = AluOp(ins.sub)
        r = {
            AluOp.ADD: lambda: a + b, AluOp.SUB: lambda: a - b, AluOp.AND: lambda: a & b,
            AluOp.OR: lambda: a | b, AluOp.XOR: lambda: a ^ b, AluOp.SHL: lambda: a << (b & 15),
            AluOp.SHR: lambda: a >> (b & 15), AluOp.EQ: lambda: int(a == b),
            AluOp.NE: lambda: int(a != b), AluOp.LT: lambda: int(a < b),
        }[op]()
        self.regs[ins.rd] = r & REG_MASK
        self.pc += 1
        yield

    def _op_br(self, ins: Instr) -> Gen:
        cond = BrCond(ins.sub)
        if cond == BrCond.ALWAYS:
            taken = True
        else:
            if cond == BrCond.ROLE:
                taken = bool(ins.ra >> int(self.role) & 1)
            elif cond == BrCond.TO:
                taken = self.to
            else:
                zero = self.regs[ins.ra] == 0
                taken = zero if cond == BrCond.Z else not zero
            self.branches.append(Branch(self.pc, taken, self.now))
        self.pc = ins.operand if taken else self.pc + 1
        yield

    def _op_role_if(self, ins: Instr) -> Gen:
        mask, count = unpack_role_if(ins.operand)
        skip = not mask >> int(self.role) & 1
        self.branches.append(Branch(self.pc, skip, self.now))
        self.pc += 1 + count if skip else 1
        yield

    def _fz_byte(self) -> int:
        """src = FZ: the next staged byte, one per XFER (isa §4.6); 0 without a fuzz unit."""
        return self.fuzz.read_byte() if self.fuzz is not None else 0

    def _op_fz(self, ins: Instr) -> Gen:
        """fz.next, fz.tok, fz.end (isa §4.6, bus-fuzzer.md §3): fixed totals whatever the outcome.
        ILLEGAL on engine 1. On engine 0 with no fuzz unit enabled, the cost and rd := 0 only."""
        if self.engine != 0:
            self.log("ILLEGAL")
            yield from self._halt()
        op = FzOp(ins.sub)
        u = self.fuzz
        if op == FzOp.NEXT:
            self.regs[ins.rd] = u.next() if u is not None else 0
        elif op == FzOp.TOK:
            if u is not None:
                u.tok(self.regs[ins.ra])
        else:
            self.regs[ins.rd] = u.end() if u is not None else 0
        self.pc += 1
        for _ in range(FZ_COST[op]):
            yield

    def _op_crc(self, ins: Instr) -> Gen:
        """RESET, FEED ra n, GET rd (isa §4.4): untimed, U cycles like ALU."""
        c = self.image.crc
        w, mask = c.width, self._crc_mask
        op = CrcOp(ins.sub)
        if op == CrcOp.RESET:
            self.crc = _reflect(c.init & mask, w) if c.lsb_first else c.init & mask
        elif op == CrcOp.FEED:
            n = (ins.operand & 15) + 1
            v = self.regs[ins.ra]
            if c.lsb_first:  # a reflected register: shift right, low bit of ra first
                poly = _reflect(c.poly & mask, w)
                for i in range(n):
                    fb = (self.crc ^ v >> i) & 1
                    self.crc >>= 1
                    if fb:
                        self.crc ^= poly
            else:
                for i in reversed(range(n)):
                    fb = (self.crc >> (w - 1) ^ v >> i) & 1
                    self.crc = self.crc << 1 & mask
                    if fb:
                        self.crc ^= c.poly & mask
        else:
            self.regs[ins.rd] = (self.crc ^ c.xorout) & mask
        self.pc += 1
        yield

    def _op_push(self, ins: Instr) -> Gen:
        self._push_rx(self.regs[ins.ra])
        self.pc += 1
        yield

    def _op_pop(self, ins: Instr) -> Gen:
        if not self.tx:
            self.host_wait = True
            while not self.tx:  # retried only on own cycles; idle (waiting on the host) until a word comes
                self._stalled = True
                self.idle = True
                yield
                self.idle = not self.tx   # a word that came this cycle is taken in the next, own, one
                yield
            self.host_wait = False
            self.host_waits.append(self.now)
        self.regs[ins.rd] = self.tx.popleft() & REG_MASK
        self.pc += 1
        yield

    def _op_mark(self, ins: Instr) -> Gen:
        self.log("MARK", measured=ins.operand)
        self.pc += 1
        yield

    def _op_raw(self, ins: Instr) -> Gen:
        op = RawOp(ins.sub)
        line = ins.ra
        nxt = self.pc + 1
        if op == RawOp.EVT:
            self.regs[ins.rd] = self.evt
            self.evt &= ~ins.operand & EVT_MASK
        elif op == RawOp.SET:
            self.drive(line, ins.operand & 1)
        elif op == RawOp.REL:
            self.drv[line] = None
        elif op == RawOp.GET:
            self.regs[ins.rd] = self.inp[line]
        elif op == RawOp.JPIN:
            taken = self.inp[line] == ins.operand >> 11 & 1
            self.branches.append(Branch(self.pc, taken, self.now))
            if taken:
                nxt = ins.operand & 0x7FF
        elif op == RawOp.DELAY:  # n cycles, rounded up to a multiple of U
            self.pc = nxt
            for _ in range(-(-max(1, ins.operand) // U) * U):
                yield
            return
        self.pc = nxt
        yield

    # ------------------------------------------------------------------ timed steps (isa-v0 §4.1-4.3)
    def _codec_reset(self) -> None:
        """isa §4.10: every CODEC lane's level to its data line's idle level (J), its run to 0, at
        RUN, any COND, an abort and a bus exit."""
        for i, st in self._codec.items():
            st[:] = [self.lines[self.image.lanes[i].data].idle, 0]

    def _op_cond(self, ins: Instr) -> Gen:
        self._codec_reset()
        p = self.image.profiles[ins.prof]
        kind, meas, rd = unpack_cond(ins.operand)
        bus = kind in (CondKind.START, CondKind.STOP)
        line = self._bus_a if bus else ins.line   # START = FALL on bus_a, STOP = RISE (isa §4.2)
        level = 1 if kind in (CondKind.RISE, CondKind.STOP) else 0

        mv: list[int | None] = [None]   # the step's trace value (architecture §5): what MEAS wrote

        def measure(m: int) -> None:  # isa §4.2: rd := min(max(m, 0), 0xFFFF)
            if meas:
                mv[0] = self.regs[rd] = min(max(m, 0), 0xFFFF)

        self._step_start(ins)
        if bus and not self.does(ins):
            yield from self._follow_bus(ins, p, kind, measure, mv)
            return
        if self.does(ins):
            planned = self.tb + p.nom
            yield from self.wait_until(planned)
            if p.bounded:
                self._late(planned, slot0=p.nom == 0)
            self.drive(line, level)
            act = self.now
            if level == 1 and line in self._stretch_clocks:
                # timed from tb, as its followers time the edge (isa §4.2)
                e = yield from self._await_release(line, act, p, ref=self.tb)
                if e is None:
                    if not ins.flags & F_ABORT:
                        measure(0xFFFF)  # a TIMEOUT writes 0xFFFF (isa §4.2)
                    yield from self._stretch_timeout(ins, mv[0])
                    return
                act = max(act, e)  # the edge is when the clock really rose
            measure(act - self.tb)
            self.tb = act
            self._reanchor(act)
            self._record(ins, "do", mv[0])
            self.pc += 1
            yield
            return
        while True:
            if self.edge(ins.line) and self.inp[ins.line] == level:
                e = self.now - EDGE_LAT
                m = e - self.tb
                if p.min > 0 and m < p.min - QUANT:
                    self.log("EARLY", measured=m, lo=p.min, hi=p.max)
                measure(m)
                self.tb = e
                self._reanchor(e)
                break
            if p.bounded and self.now - EDGE_LAT > self.tb + p.max + QUANT:
                self.log("TIMEOUT", measured=self.now - EDGE_LAT - self.tb, lo=p.min, hi=p.max)
                if ins.flags & F_ABORT:
                    self._abort()
                    yield
                    return
                measure(0xFFFF)
                self.to = True
                self.tb += p.nom
                self._reanchor(self.tb)
                break
            self.idle = not p.bounded  # waiting forever on the other party
            yield
        self._record(ins, "follow", mv[0])
        self.pc += 1
        yield

    def _follow_bus(self, ins: Instr, p, kind: CondKind, measure, mv: list) -> Gen:
        """A followed COND START/STOP (isa §4.2): completes when its flag is set, also before the
        step. m = start_e - tb (or stop_e), the EARLY check, then tb := that anchor. START and STOP
        each clear both flags. The timeout check uses now - EDGE_LAT - bus_confirm. A followed
        START ignores STOP; a followed STOP that sees START is a bus event: a bus exit with ABORT,
        otherwise it keeps waiting."""
        want = START_BIT if kind == CondKind.START else STOP_BIT
        while True:
            if self.evt & want:
                anchor = self.start_e if kind == CondKind.START else self.stop_e
                m = anchor - self.tb
                if p.min > 0 and m < p.min - QUANT:
                    self.log("EARLY", measured=m, lo=p.min, hi=p.max)
                measure(m)
                self.evt &= ~(START_BIT | STOP_BIT)
                self.tb = anchor
                self._reanchor(anchor)
                break
            if kind == CondKind.STOP and self.evt & START_BIT and ins.flags & F_ABORT:
                raise _BusExit  # a bus event (isa §4.2); cycle() makes the exit
            if p.bounded and self.now - EDGE_LAT - self._confirm > self.tb + p.max + QUANT:
                self.log("TIMEOUT", measured=self.now - EDGE_LAT - self._confirm - self.tb, lo=p.min, hi=p.max)
                if ins.flags & F_ABORT:
                    self._abort()
                    yield
                    return
                measure(0xFFFF)
                self.to = True
                self.tb += p.nom
                self._reanchor(self.tb)
                break
            self.idle = not p.bounded
            yield
        self._record(ins, "follow", mv[0])
        self.pc += 1
        yield

    def _op_hold(self, ins: Instr) -> Gen:
        p = self.image.profiles[ins.prof]
        level = ins.operand & 1
        self._step_start(ins)
        # isa §4.10: a HOLD on a CODEC lane's data line sets its level, in every engine
        codec = [self.image.lanes[i] for i in self._codec if self.image.lanes[i].data == ins.line]
        for i in self._codec:
            if self.image.lanes[i].data == ins.line:
                self._codec[i][:] = [level, 0]
        planned = self.tb
        if self.does(ins):
            yield from self.wait_until(planned)
            if ins.prof != 0:  # IDLE steps never overrun
                self._late(planned, slot0=True)
            self.drive(ins.line, level)
            for la in codec:  # d2_comp: data2 is driven as the complement during the HOLD too
                if la.d2_comp:
                    self.drive(la.data2, 1 - level)
            self.tb = planned + p.nom
            self._accumulate(p, 1)
            self._record(ins, "do", level)
            self.pc += 1
            yield
            return
        at = planned + p.nom // 2 + EDGE_LAT  # the midpoint of the owner's slot
        if self.now > at:
            self.log("OVERRUN", measured=self.now - at)
        yield from self.wait_until(at)
        v = self.inp[ins.line]
        self.samples.append(Sample(self.pc, ins.line, self.now, p.nom))
        if v != level:
            self.log("LEVEL", measured=v)
            if ins.flags & F_ABORT:
                self._abort()
                yield
                return
        self.tb = planned + p.nom
        self._accumulate(p, 1)
        self._record(ins, "follow", v)
        self.pc += 1
        yield

    def _op_xfer(self, ins: Instr) -> Gen:
        p = self.image.profiles[ins.prof]
        lane = self.image.lanes[ins.line]
        n, src, dst = unpack_xfer(ins.operand)
        msb = bool(ins.flags & F_MSB)
        if lane.clk is not None:
            yield from self._xfer_clocked(ins, p, lane, n, src, dst, msb)
            return
        self._step_start(ins)
        if ins.line in self._codec:
            yield from self._xfer_codec(ins, p, lane, n, src, dst, msb)
            return
        line, P, mask = lane.data, p.nom, (1 << n) - 1

        def pos(k: int) -> int:  # value bit carried by wire slot k
            return n - 1 - k if msb else k

        if self.does(ins):
            if src == Src.FIFO:
                if not self.tx:
                    self.host_wait = True
                    while not self.tx:  # checked every cycle: a step isn't tied to own cycles
                        self.idle = True
                        yield
                    self.host_wait = False
                    self.tb = max(self.tb, self.now)  # the stall re-base: the step starts now
                    self.host_waits.append(self.now)
                v = self.tx.popleft()
            elif src == Src.ZERO:
                v = 0
            elif src == Src.ONES:
                v = mask
            elif src == Src.FZ:
                v = self._fz_byte()
            else:
                v = self.regs[reg_of(src)]
            v &= mask
            base = self.tb
            if self.lines[line].kind == "pp":  # dst = src; complete on the last bit
                for k in range(n):
                    planned = base + k * P
                    yield from self.wait_until(planned)
                    self._late(planned, slot0=k == 0)
                    self.drive(line, v >> pos(k) & 1)
                    if k < n - 1:
                        yield
            else:
                # an OD owner reads each bit back where a follower samples it (a 0 from someone
                # else shows up), at most one per cycle, and completes on the last one
                got, k, j = 0, 0, 0
                while True:
                    if k < n and self.now >= base + k * P:
                        self._late(base + k * P, slot0=k == 0)
                        self.drive(line, v >> pos(k) & 1)
                        k += 1
                    if self.now >= base + j * P + P // 2 + EDGE_LAT:
                        got |= self.inp[line] << pos(j)
                        j += 1
                        if j == n:
                            break
                    yield
                v = got
            self.tb = base + n * P
            mode = "do"
        else:
            _, acc_lo, acc_hi = self.acc
            a, ak, v, k = self.tb, 0, 0, 0
            fresh = True  # this cycle's edge has not been looked at yet
            while True:
                if fresh and self.edge(line):
                    # an edge seen before sample k sits at boundary k
                    e = self.now - EDGE_LAT
                    m = e - self.anchor
                    lo = acc_lo + k * p.min - QUANT
                    hi = min(BIG, acc_hi + _span(k, p.max)) + QUANT
                    inside = lo <= m <= hi
                    if ins.flags & F_CHK and not inside:
                        self.log("EDGE", measured=m, lo=lo, hi=hi)
                        if ins.flags & F_ABORT:
                            self._abort()
                            yield
                            return
                    if ins.flags & F_RESYNC and inside:
                        a, ak = e, k
                fresh = False
                at = a + (k - ak) * P + P // 2 + EDGE_LAT
                if self.now >= at:
                    if self.now > at:
                        self.log("OVERRUN", measured=self.now - at)
                    self.samples.append(Sample(self.pc, line, self.now, P))
                    v |= self.inp[line] << pos(k)
                    k += 1
                    if k == n:
                        break
                # at most one sample per cycle: an overdue one waits for the next (isa §4.3)
                yield
                fresh = True
            self.tb = a + (n - ak) * P
            mode = "follow"
            if dst == Dst.FIFO:
                self._push_rx(v)
        if dst >= Dst.R0:
            self.regs[reg_of(dst)] = v & REG_MASK
        self._accumulate(p, n)
        self._record(ins, mode, v)
        self.pc += 1
        yield

    def _xfer_src(self, src: Src, mask: int) -> Gen:
        """The owner's value for an unclocked XFER: an empty src = FIFO waits for a word, checking
        every cycle, then re-bases (isa §4.3). Returns it through StopIteration."""
        if src == Src.FIFO:
            if not self.tx:
                self.host_wait = True
                while not self.tx:
                    self.idle = True
                    yield
                self.host_wait = False
                self.tb = max(self.tb, self.now)
                self.host_waits.append(self.now)
            v = self.tx.popleft()
        elif src == Src.ZERO:
            v = 0
        elif src == Src.ONES:
            v = mask
        elif src == Src.FZ:
            v = self._fz_byte()
        else:
            v = self.regs[reg_of(src)]
        return v & mask

    def _xfer_codec(self, ins: Instr, p, lane, n: int, src: Src, dst: Dst, msb: bool) -> Gen:
        """An XFER on a CODEC lane (isa §4.10): it times slots, data bits and stuffed bits alike;
        NRZI and stuffing work on line levels, from the lane's state, which persists."""
        line, P, mask = lane.data, p.nom, (1 << n) - 1
        st = self._codec[ins.line]
        stuff_n = lane.stuff_n if lane.stuff_n >= 2 else 0   # 1 is off, as on the chip (isa §4.10)

        def pos(k: int) -> int:
            return n - 1 - k if msb else k

        if self.does(ins):
            v = yield from self._xfer_src(src, mask)
            slots = []  # the line level of each slot
            lv, r = st
            for k in range(n):
                b = v >> pos(k) & 1
                level = (lv if b else 1 - lv) if lane.nrzi else b
                r = r + 1 if level == lv else 1
                lv = level
                slots.append(level)
                if stuff_n and r == stuff_n:  # a stuffed slot at the other level
                    lv, r = 1 - lv, 1
                    slots.append(lv)
            st[:] = [lv, r]
            base = self.tb
            for s_, level in enumerate(slots):
                planned = base + s_ * P
                yield from self.wait_until(planned)
                self._late(planned, slot0=s_ == 0)
                self.drive(line, level)
                if lane.d2_comp:
                    self.drive(lane.data2, 1 - level)
                if s_ < len(slots) - 1:
                    yield
            self.tb = base + len(slots) * P
            S, mode = len(slots), "do"
        else:
            _, acc_lo, acc_hi = self.acc
            a, aslot, v, k, slot = self.tb, 0, 0, 0, 0
            edge_at = -1   # the cycle an EDGE was last logged: one a cycle, as the chip's event bit
            fresh = True
            while True:
                if fresh and self.edge(line):
                    # an edge seen before the sample of slot `slot` sits at boundary `slot`
                    e = self.now - EDGE_LAT
                    m = e - self.anchor
                    lo = acc_lo + slot * p.min - QUANT
                    hi = min(BIG, acc_hi + _span(slot, p.max)) + QUANT
                    inside = lo <= m <= hi
                    if ins.flags & F_CHK and not inside:
                        self.log("EDGE", measured=m, lo=lo, hi=hi)
                        edge_at = self.now
                        if ins.flags & F_ABORT:
                            self._abort()
                            yield
                            return
                    if ins.flags & F_RESYNC and inside:
                        a, aslot = e, slot
                fresh = False
                at = a + (slot - aslot) * P + P // 2 + EDGE_LAT
                if self.now >= at:
                    if self.now > at:
                        self.log("OVERRUN", measured=self.now - at)
                    self.samples.append(Sample(self.pc, line, self.now, P))
                    level = self.inp[line]
                    lv, r = st
                    slot += 1
                    if stuff_n and r == stuff_n:  # a stuff is due here
                        if level != lv:
                            st[:] = [level, 1]   # dropped
                            if k == n:
                                break
                            yield
                            fresh = True
                            continue
                        if edge_at != self.now:   # with a CHK edge this cycle, one EDGE (devOps, 12-22)
                            self.log("EDGE", measured=0)   # a stuff error (isa §4.10)
                        if ins.flags & F_ABORT:
                            self._abort()
                            yield
                            return
                        if k == n:   # the stuff after the last data bit: no bit left, the step ends
                            st[:] = [level, 1]
                            break
                        b, r = (1 if lane.nrzi else level), 1
                    else:
                        b = (1 if level == lv else 0) if lane.nrzi else level
                        r = r + 1 if level == lv else 1
                    st[:] = [level, r]
                    v |= b << pos(k)
                    k += 1
                    if k == n and not (stuff_n and st[1] == stuff_n):
                        break
                yield
                fresh = True
            self.tb = a + (slot - aslot) * P
            S, mode = slot, "follow"
            if dst == Dst.FIFO:
                self._push_rx(v)
        if dst >= Dst.R0:
            self.regs[reg_of(dst)] = v & REG_MASK
        self._accumulate(p, S)
        self._record(ins, mode, v)
        self.pc += 1
        yield

    def _xfer_clocked(self, ins: Instr, p, lane, n: int, src: Src, dst: Dst, msb: bool) -> Gen:
        """Clocked XFER (isa §4.1, §4.3), with H = nom, on one data line or two (duplex).

        The clock owner (the clk line's party, never MON) drives leading edge k (the clock goes to
        1 - cpol) at base + (2k+1)H and trailing edge k (to cpol) at base + (2k+2)H, and at
        completion tb := base + 2nH (the base: isa §4.1). Data is captured on the leading edges
        with cpha 0 and on the trailing ones with cpha 1, and launched on the others; with cpha 0,
        bit 0 goes out at the step start.
        Every other engine follows the clock, telling the edges apart by level. Each data line
        has its own owner: an engine drives the lines it owns with its `src` and samples the
        others, and dst := (v2 << n) | v1."""
        dl = [lane.data] + ([lane.data2] if lane.data2 is not None else [])
        H, cpol, cpha, ld = p.nom, lane.cpol, lane.cpha, lane.ldelay
        clk, mask = lane.clk, (1 << n) - 1
        own_clk = self.role != Role.MON and int(self.lines[clk].owner) == int(self.role)
        do = self.does(ins)
        mine = [do] + [self.role != Role.MON and int(self.lines[x].owner) == int(self.role) for x in dl[1:]]
        drives = any(mine)
        follows = [i for i, m in enumerate(mine) if not m]  # the lines this engine samples
        # an OD line it drives it reads back where a follower samples (no tr_sample, isa §4.3)
        readback = [i for i, m in enumerate(mine) if m and self.lines[dl[i]].kind == "od"]
        reads = follows + readback
        pop = self._stalled and do       # a POP stall: the clock owner's re-base is below
        self._step_start(ins, rebase=not own_clk)
        # the clock owner's re-bases move tb as they happen (what a RUN stop reads); its edges are
        # timed from tb as it was before its start cycle's (isa §4.1), as the RTL reads tb's age
        ref = self.tb
        if own_clk and pop:
            self.tb = max(self.tb, self.now)   # in the step's first cycle
        waited = False

        def pos(k: int) -> int:  # value bit carried by bit slot k
            return n - 1 - k if msb else k

        v = 0
        if drives:
            if src == Src.FIFO:
                if own_clk:
                    while not self.tx:  # checked every cycle; the step starts when it takes the word
                        waited = self.host_wait = True
                        self.idle = True
                        yield
                    self.host_wait = False
                    if waited:   # the take is the start cycle, after the first cycle's re-base
                        ref = self.tb
                        self.host_waits.append(self.now)
                    v = self.tx.popleft()
                elif self.tx:
                    v = self.tx.popleft()
                else:
                    self.log("UNDERRUN")  # without the clock it cannot wait: ONES, nothing consumed
                    v = mask
            elif src == Src.ONES:
                v = mask
            elif src == Src.FZ:
                v = self._fz_byte()
            elif src != Src.ZERO:
                v = self.regs[reg_of(src)]
            v &= mask
        start = self.now
        vals = [v if m and i not in readback else 0 for i, m in enumerate(mine)]  # PP: what it sends

        drove = [False] * len(dl)

        def launch_bit(k: int) -> None:
            for i, m in enumerate(mine):
                if m:
                    self.drive(dl[i], v >> pos(k) & 1)
                    drove[i] = True

        def sample_bit(k: int) -> None:
            for i in reads:
                if i in follows:
                    self.samples.append(Sample(self.pc, dl[i], self.now, H))
                vals[i] |= self.inp[dl[i]] << pos(k)

        if own_clk:
            # never overruns (isa §4.1): bit 0 (cpha 0) or the first edge (cpha 1) is never late.
            # tb itself moves at completion (decisions 12-14), earlier only by a stall re-base
            base = max(ref, start) if cpha == 0 else max(ref, start - H)
            if waited:
                self.tb = max(self.tb, start)
            edges = [(base + j * H, cpol ^ (j & 1)) for j in range(1, 2 * n + 1)]
            # bit k's launching edge (an index into edges): cpha 0, the trailing edge of bit k-1
            # (bit 0 goes out at base); cpha 1, the leading edge of bit k. A launch is at that
            # edge's real drive cycle + ldelay, so a stretch delays it with its edge.
            launch_edge = [2 * k - 1 if cpha == 0 else 2 * k for k in range(n)] if drives else []
            driven_at: list[int] = []
            samp = [base + (2 * k + 1 + cpha) * H + EDGE_LAT for k in range(n)] if reads else []
            end = max([base + 2 * n * H] + samp)  # the later of the last edge and the last sample
            ei = li = si = 0
            # Stretching (isa §4.3): after each release (an edge to 1) the owner waits to read the
            # clock 1; until then it makes no later edge and takes no sample, and when it sees it
            # at c the rest of the step shifts by max(0, c - EDGE_LAT - t). Launches go on at their
            # planned time plus the shift so far.
            shift, wait = 0, None
            while True:
                if wait is not None:
                    if self.now >= wait + EDGE_LAT and self.inp[clk] == 1:
                        shift += max(0, self.now - EDGE_LAT - wait)
                        wait = None
                    elif p.max != INF and self.now - EDGE_LAT - (wait - H) > p.max + QUANT:
                        # counted from the previous edge (t - H), as a clock follower counts
                        self.log("TIMEOUT", measured=self.now - EDGE_LAT - (wait - H), lo=p.min, hi=p.max)
                        if ins.flags & F_ABORT:
                            self._abort()
                            yield
                            return
                        for i in readback:
                            if drove[i]:
                                self._letgo[dl[i]] = (lane, own_clk, ld, None, self.now)
                        self.to = True
                        self.tb = self.now
                        self._reanchor(self.now)
                        self._record(ins, "do" if do else "follow")
                        self.pc += 1
                        yield
                        return
                while wait is None and ei < len(edges) and edges[ei][0] + shift <= self.now:
                    self.drive(clk, edges[ei][1])
                    driven_at.append(self.now)
                    if lane.stretch and edges[ei][1] == 1:
                        wait = self.now
                    ei += 1
                while li < len(launch_edge):
                    j = launch_edge[li]
                    at = base if j < 0 else (driven_at[j] + ld if j < len(driven_at) else None)
                    if at is None or at > self.now:
                        break
                    launch_bit(li)
                    li += 1
                if wait is None and si < len(samp) and self.now >= samp[si] + shift:
                    sample_bit(si)
                    si += 1
                if wait is None and self.now >= end + shift:
                    break
                yield
            self.tb = base + 2 * n * H + shift
        else:
            # cpha 0: bit 0 at max(start, tb); edge launches at max(detect, e + ldelay)
            pending = [(max(start, self.tb), 0)] if drives and cpha == 0 else []
            nlead = ntrail = kc = 0
            last: int | None = None     # detect cycle of this step's last edge
            ref = start                 # the timeout counts from the start, then from each edge
            while True:
                # counting starts at the first leading edge: an edge to cpol before it is the
                # clock settling to its idle level (an idle-0 clock's start-up drive, isa §2)
                if self.edge(clk) and (nlead or self.inp[clk] != cpol):
                    if (last is not None and ins.flags & F_CHK and self.now - last < p.min - QUANT):
                        self.log("CLK_PHASE", measured=self.now - last, lo=p.min, hi=p.max)
                        if ins.flags & F_ABORT:
                            self._abort()
                            yield
                            return
                    last = ref = self.now
                    e = self.now - EDGE_LAT
                    leading = self.inp[clk] != cpol
                    if leading == (cpha == 0) and reads:  # a capture edge
                        sample_bit(kc)
                        kc += 1
                    if leading:
                        if drives and cpha == 1:
                            pending.append((max(self.now, e + ld), nlead))
                        nlead += 1
                    else:
                        ntrail += 1
                        if drives and cpha == 0 and ntrail < n:
                            pending.append((max(self.now, e + ld), ntrail))
                elif p.max != INF and self.now - ref > p.max + QUANT:  # an edge wins (isa §4.1)
                    self.log("TIMEOUT", measured=self.now - ref, lo=p.min, hi=p.max)
                    if ins.flags & F_ABORT:
                        self._abort()
                        yield
                        return
                    # no dst, no push; the step ends here, and what it drove is let go as usual
                    for i in readback:
                        if drove[i]:
                            self._letgo[dl[i]] = (lane, own_clk, ld, None, self.now)
                    self.to = True
                    self.tb = self.now
                    self._reanchor(self.now)
                    self._record(ins, "do" if do else "follow")
                    self.pc += 1
                    yield
                    return
                while pending and pending[0][0] <= self.now:
                    launch_bit(pending[0][1])
                    pending.pop(0)
                if ntrail == n:
                    break
                # with no maximum and nothing left to launch, it waits for ever on the clock
                # owner, as an unbounded followed COND does (cycle() keeps it busy in a cycle it
                # drives, or while a let-go of its own is due)
                self.idle = not pending and p.max == INF
                yield
            self.tb = self.now - EDGE_LAT
        v = vals[0] if len(dl) == 1 else vals[1] << n | vals[0]
        # it keeps its last bit until the lane's next launching edge; with cpha 0 that is the
        # trailing edge that just ended the step: release at it + ldelay (as a launch would)
        at = None if cpha == 1 else (self.tb + ld if own_clk else max(self.now, self.now - EDGE_LAT + ld))
        for i in readback:
            if drove[i]:
                self._letgo[dl[i]] = (lane, own_clk, ld, at, self.now)
        if follows and dst == Dst.FIFO:  # it drives fewer than all of the step's data lines
            self._push_rx(v)
        if dst >= Dst.R0:
            self.regs[reg_of(dst)] = v & REG_MASK
        self._reanchor(self.tb)  # a clocked XFER is an anchor (isa §4.3, §6)
        self._record(ins, "do" if do else "follow", v)
        self.pc += 1
        yield
