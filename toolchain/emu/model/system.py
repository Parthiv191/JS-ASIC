"""Multi-engine system: engines on a shared bus, per-engine clock enables, host FIFOs.

One global tick: the host writes TX words while there is room and (by default) reads
every RX word; resolve the wires from every engine's registered drives (glitches
override), then run one cycle of every engine whose clock enable is high. A drive
made in tick t is therefore on the wire from tick t+1.
"""
from __future__ import annotations

from bisect import bisect_left, insort
from collections import deque
from dataclasses import dataclass, field
from enum import Enum

from ..image import Image, LineCfg
from ..fuzz.unit import FuzzUnit
from ..isa import SYNC_LAT, TX_DEPTH, Role
from .bus import resolve
from .engine import Branch, Engine, Event, Sample, StepRecord


@dataclass(frozen=True)
class EngineSpec:
    image: Image
    role: Role
    clock: tuple[int, int] = (1, 1)   # engine cycles per tick = num/den, num <= den
    phase: int = 0                    # ticks before the engine's first cycle
    engine: int = 0                   # the chip's engine 0 or 1: FZ on engine 1 is ILLEGAL (isa §4.6)
    fuzz: FuzzUnit | None = None      # engine 0's fuzz unit, set up and enabled; None: none
    regs: tuple[int, ...] | None = None   # r0-r7 an earlier RUN left (isa §1); None: 0, as after reset
    evt: int = 0                      # the sticky event register an earlier RUN left (isa §4.1); 0 after reset
    crc: int = 0                      # the CRC state an earlier RUN left (isa §4.4); 0 after reset
    crc_unit: bool = True             # built with the CRC unit (isa §4.4); without it CRC is ILLEGAL
    codec_unit: bool = True           # built with the CODEC (isa §4.10); without it CODEC lanes are plain and SE0 never confirms

    def __post_init__(self):
        if self.engine not in (0, 1):
            raise ValueError(f"engine {self.engine}: a chip has engines 0 and 1")
        if self.fuzz is not None and self.engine != 0:
            raise ValueError("the fuzz unit is attached to engine 0 (bus-fuzzer.md §2)")


@dataclass(frozen=True)
class Glitch:
    wire: int
    start: int
    length: int
    value: int


class DebugOp(Enum):
    """What the host writes for the debugger (architecture §4, §5)."""
    HALT = "DBG_HALT"    # value: the register, a bit per chip engine; seen from the next cycle
    STEP = "DBG_STEP"    # value: a bit per chip engine; acts from the next cycle
    BREAK = "BREAK_PC"   # value: the pc, or None to turn it off; seen by instruction starts from the next cycle
    EXEC = "DBG_EXEC"    # value: the instruction word; `tick` is the cycle it acts in
    LOAD = "tables"      # value: the Image whose program and tables replace the old ones, no engine running
    CHECK = "ERR_CLR"    # value: None. The host reads STATUS.host_err, then clears it


@dataclass(frozen=True)
class Debug:
    """One debugger write, landing in tick `tick`'s cycle (0 or less, HALT and BREAK only: before RUN)."""
    tick: int
    op: DebugOp
    value: int | Image | None
    engine: int = 0   # the chip's engine 0 or 1, for BREAK and EXEC


@dataclass
class EngineTrace:
    name: str
    role: Role
    records: list[StepRecord]
    events: list[Event]
    rx: list[int]  # every word the host got from the RX FIFO, during or after the run
    samples: list[Sample]
    branches: list[Branch]
    halted: bool
    idle: bool
    tx_left: int   # words the engine never popped: in its TX FIFO or still with the host
    cycle_tick: list[int]  # tick of every clock enable, also after HALT (the clock keeps running);
    #                         engine cycle c (1-based) ran in tick cycle_tick[c - 1]
    starts: list[tuple[int, int]] = field(default_factory=list)  # (pc, now) per instruction start
    bus_events: list[tuple[int, str]] = field(default_factory=list)  # detector confirmations (isa §4.7)
    evt: int = 0  # the sticky event register at the end of the run (isa §4.1)
    crc: int = 0  # the CRC state at the end of the run, right-justified in `width` bits (Engine.crc)
    halt_cycle: int | None = None  # the HALT's (or ILLEGAL's) start cycle
    drives: list[tuple[int | None, ...]] = field(default_factory=list)  # per tick, the drive that
    #     tick's wire was resolved from, then one more: the drive after the run, which holds from then on
    regs: list[int] = field(default_factory=list)  # r0-r7 at the end of the run
    tbs: list[tuple[int, int]] = field(default_factory=list)  # (ticks run, tb) from 0 and at each
    #     change: the tb a host reading TB sees once that many ticks have run (a RUN stop shows it)
    reg_log: list[tuple[int, tuple[int, ...]]] = field(default_factory=list)  # (ticks run, r0-r7), as tbs
    evt_log: list[tuple[int, int]] = field(default_factory=list)  # (ticks run, the event register), as tbs
    tx_in: list[int] = field(default_factory=list)  # the tick each host word entered the TX FIFO, in
    #     order: a POP or a FIFO-sourced step in that tick takes it
    tx_in_level: list[int] = field(default_factory=list)  # per tx_in word, the TX FIFO's count in the tick
    #     before it entered, before that tick's pops: what the RTL's push, a cycle earlier, finds (full: dropped)
    host_waits: list[int] = field(default_factory=list)  # now, each time a POP or src = FIFO step
    #     that waited for a host word takes it (Engine.host_waits)
    stops: list[tuple[int, int]] = field(default_factory=list)   # per debug stop, (NOW, PC) (Engine.stops)
    frozen: list[tuple[int, int]] = field(default_factory=list)  # per debug stop, the [first, end) ticks
    #     whose cycles its time was frozen in; `end` is the run's last + 1 if it is still stopped
    stopped: bool = False   # the run ended with the engine stopped for the debugger
    dbg_halt: bool = False  # its DBG_HALT bit at the end of the run

    def now_at(self, ticks: int) -> int:
        """NOW as the host reads it once `ticks` ticks have run; past the run's end it goes on, unless the
        engine is stopped or halted."""
        n = bisect_left(self.cycle_tick, ticks)
        if n == len(self.cycle_tick) > 0 and not self.stopped:
            n += ticks - self.cycle_tick[-1] - 1
        return n if self.halt_cycle is None else min(n, self.halt_cycle)

    @property
    def violations(self) -> list[Event]:
        return [e for e in self.events if e.violation]


@dataclass
class Trace:
    ticks: int
    quiescent: bool
    lines: list[LineCfg]
    engines: list[EngineTrace]
    wire_edges: list[list[int]]
    contention: list[tuple[int, int]] = field(default_factory=list)
    glitches: list[Glitch] = field(default_factory=list)
    host_err: bool = False   # a DBG_STEP or DBG_EXEC was refused (architecture §4)
    errs_read: list[bool] = field(default_factory=list)   # what each DebugOp.CHECK read, the oldest first


def enabled(spec: EngineSpec, tick: int) -> bool:
    """Clock enable: ceil(u*num/den) engine cycles after u ticks; the first is at `phase`."""
    u = tick - spec.phase
    if u < 0:
        return False
    num, den = spec.clock
    return -(-(u + 1) * num // den) > -(-u * num // den)


class System:
    def __init__(self, engines: list[EngineSpec], glitches: list[Glitch] | tuple = (),
                 host_reads_rx: bool = True, debug: list[Debug] | tuple = (), chip: tuple[int, ...] = (0,)):
        """`debug`: the debugger's writes, in order, to the chip whose engines 0 (and 1) are the engines
        `chip`. `host_reads_rx`: the host empties every RX FIFO each tick (it keeps up), or with False
        only after the run, as co-sim's host does, so a 9th word overflows."""
        if not engines:
            raise ValueError("need at least one engine")
        for s in engines:
            num, den = s.clock
            if not 0 < num <= den:
                raise ValueError(f"clock ratio {num}/{den} must be in (0, 1]")
        units = [id(s.fuzz) for s in engines if s.fuzz is not None]
        if len(units) != len(set(units)):
            raise ValueError("two engines share one fuzz unit: each chip's engine 0 has its own")
        self.specs = list(engines)
        self.lines = engines[0].image.lines
        self.engines = [Engine(s.image, s.role, name=f"E{i}", engine=s.engine, fuzz=s.fuzz,
                              regs=None if s.regs is None else list(s.regs), evt=s.evt, crc=s.crc,
                              crc_unit=s.crc_unit, codec_unit=s.codec_unit)
                        for i, s in enumerate(engines)]
        self.glitches = list(glitches)
        self._pushes: list[tuple[int, int, list[int]]] = []
        self._backlog: list[deque[int]] = [deque() for _ in engines]  # host words waiting for room
        self._got: list[list[int]] = [[] for _ in engines]            # RX words the host read
        self.host_reads_rx = host_reads_rx
        self._cycle_tick: list[list[int]] = [[] for _ in engines]
        self._tx_in: list[list[int]] = [[] for _ in engines]
        self._tx_in_level: list[list[int]] = [[] for _ in engines]
        self.chip = [self.engines[i] for i in chip]
        self.host_err = False
        self.errs_read: list[bool] = []
        self._debug = deque(debug)
        if [d.tick for d in debug] != sorted(d.tick for d in debug):
            raise ValueError("debug: in tick order")
        while self._debug and self._debug[0].tick <= 0:
            d = self._debug.popleft()
            if d.op not in (DebugOp.HALT, DebugOp.BREAK):
                raise ValueError(f"{d.op.value} before RUN")
            self._debug_write(d, {})

    def _debug_write(self, d: Debug, halted: dict[int, bool]) -> None:
        """`halted`: which engines read halted in this tick, by id()."""
        if d.op == DebugOp.HALT:
            for bit, e in enumerate(self.chip):
                e.set_dbg_halt(bool(d.value >> bit & 1))
        elif d.op == DebugOp.STEP:
            for bit, e in enumerate(self.chip):
                if d.value >> bit & 1:
                    if halted[id(e)]:
                        e.step()
                    else:
                        self.host_err = True
        elif d.op == DebugOp.BREAK:
            self.chip[d.engine].break_pc = d.value
        elif d.op == DebugOp.EXEC:
            e = self.chip[d.engine]
            if not (halted[id(e)] and e.execute(d.value)):
                self.host_err = True
        elif d.op == DebugOp.CHECK:
            self.errs_read.append(self.host_err)
            self.host_err = False
        else:
            if not all(halted[id(e)] for e in self.chip):
                raise ValueError(f"tick {d.tick}: the tables are written while an engine runs")
            for e in self.chip:
                e.load(d.value)

    def host_push(self, idx: int, words: list[int], at_tick: int = 0) -> None:
        self._pushes.append((at_tick, idx, list(words)))

    def run(self, max_ticks: int, stop_when_quiescent: bool = True) -> Trace:
        n = len(self.lines)
        edges: list[list[int]] = [[] for _ in range(n)]
        contention: list[tuple[int, int]] = []
        prev: list[int] | None = None
        started = [False] * len(self.engines)
        quiescent = False
        last_glitch = max((g.start + g.length for g in self.glitches), default=0)
        # An idle follower may still have an edge crossing its synchronizer: only stop once
        # every engine has had SYNC_LAT + 1 cycles since the last wire edge.
        gap = max(-(-s.clock[1] // s.clock[0]) for s in self.specs)
        settle = (SYNC_LAT + 1) * gap
        last_edge = -settle - 1
        drives: list[list[tuple[int | None, ...]]] = [[] for _ in self.engines]
        tick = 0
        tbs = [[(0, e.tb)] for e in self.engines]
        reg_log = [[(0, tuple(e.regs))] for e in self.engines]
        evt_log = [[(0, e.evt)] for e in self.engines]
        frozen: list[list[tuple[int, int]]] = [[] for _ in self.engines]
        level = [0] * len(self.engines)   # each TX FIFO's count after the host's writes, last tick
        # The glitches in force each tick, kept in list order (a later one wins where two overlap):
        # each enters at its start and leaves at start + length, so a tick touches only those
        glitches = self.glitches
        order = sorted(range(len(glitches)), key=lambda k: glitches[k].start)
        nxt = 0
        active: list[int] = []
        while tick < max_ticks:
            if self._pushes:
                due = [p for p in self._pushes if p[0] <= tick]
                for p in due:
                    self._backlog[p[1]].extend(p[2])
                    self._pushes.remove(p)
            # the host writes TX only while there is room (it polls the FIFO counts)
            for i, (e, b, tin) in enumerate(zip(self.engines, self._backlog, self._tx_in)):
                while b and len(e.tx) < TX_DEPTH:
                    e.tx.append(b.popleft())
                    tin.append(tick)
                    self._tx_in_level[i].append(level[i] if tick else 0)
                level[i] = len(e.tx)
            if self.host_reads_rx:
                for e, got in zip(self.engines, self._got):
                    got.extend(e.rx)
                    e.rx.clear()
            for log, e in zip(drives, self.engines):
                log.append(tuple(e.drv))
            wire, cont = resolve(self.lines, [e.drv for e in self.engines])
            while nxt < len(order) and glitches[order[nxt]].start <= tick:
                insort(active, order[nxt])
                nxt += 1
            if active:
                active = [k for k in active if tick < glitches[k].start + glitches[k].length]
                for k in active:
                    wire[glitches[k].wire] = glitches[k].value
            for w in cont:
                contention.append((tick, w))
            if prev is not None:
                for i in range(n):
                    if wire[i] != prev[i]:
                        edges[i].append(tick)
                        last_edge = tick
            prev = wire
            halted = {id(e): e.halted or e.dbg_stopped for e in self.chip} if self._debug else {}
            for i, (e, s) in enumerate(zip(self.engines, self.specs)):
                if enabled(s, tick):
                    if e.dbg_stopped:
                        first = frozen[i].pop()[0] if frozen[i] and frozen[i][-1][1] == tick else tick
                        frozen[i].append((first, tick + 1))
                    else:
                        self._cycle_tick[i].append(tick)
                    e.cycle(wire)
                    started[i] = True
            while self._debug and self._debug[0].tick == tick:
                self._debug_write(self._debug.popleft(), halted)
            tick += 1
            for i, e in enumerate(self.engines):
                if e.tb != tbs[i][-1][1]:
                    tbs[i].append((tick, e.tb))
                if tuple(e.regs) != reg_log[i][-1][1]:
                    reg_log[i].append((tick, tuple(e.regs)))
                if e.evt != evt_log[i][-1][1]:
                    evt_log[i].append((tick, e.evt))
            # `>`: the tick a glitch ends puts the line back, and the engines must see it
            if (stop_when_quiescent and all(started) and not self._pushes and not self._debug and tick > last_glitch
                    and tick - last_edge > settle
                    and all(e.idle and not (e.host_wait and e.tx) for e in self.engines)):
                quiescent = True
                break
        for log, e in zip(drives, self.engines):
            log.append(tuple(e.drv))
        return Trace(
            ticks=tick,
            quiescent=quiescent,
            lines=list(self.lines),
            engines=[
                EngineTrace(e.name, e.role, e.records, e.events, self._got[i] + e.rx, e.samples, e.branches,
                            e.halted, e.idle,
                            len(e.tx) + len(self._backlog[i]) + sum(len(p[2]) for p in self._pushes if p[1] == i),
                            self._cycle_tick[i], e.starts, bus_events=e.bus_events, evt=e.evt, crc=e.crc,
                            halt_cycle=e.halt_cycle, drives=drives[i], regs=list(e.regs), tbs=tbs[i],
                            reg_log=reg_log[i], evt_log=evt_log[i], tx_in=self._tx_in[i], tx_in_level=self._tx_in_level[i],
                            host_waits=list(e.host_waits), stops=e.stops, frozen=frozen[i], stopped=e.dbg_stopped,
                            dbg_halt=e.dbg_halt)
                for i, e in enumerate(self.engines)
            ],
            wire_edges=edges,
            contention=contention,
            glitches=list(self.glitches),
            host_err=self.host_err,
            errs_read=list(self.errs_read),
        )
