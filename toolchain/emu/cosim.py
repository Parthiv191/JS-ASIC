"""Co-simulation's model side (test/cosim/README.md): one model engine's records as trace-port
pulses (architecture §5), the comparator that finds the first difference, and the replay of the
other engines' wire into the RTL's uio_in. The RTL plays one model engine, or two: the chip's
engines 0 and 1 together, as LOOPBACK runs them."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum

from .image import Image
from .isa import F_IRQ, Op, TX_DEPTH
from .model.bus import resolve
from .model.system import Debug, DebugOp, EngineSpec, Glitch, System, Trace

MASK24 = (1 << 24) - 1  # times compare modulo 2^24 (architecture §5)

# isa §7 event kind codes, the bit numbers of tr_evt
EVENT_CODES = {
    "OVERRUN": 0, "EARLY": 1, "TIMEOUT": 2, "LEVEL": 3, "EDGE": 4, "CLK_PHASE": 5, "ABORT": 6,
    "OVERFLOW": 7, "UNDERRUN": 8, "BUS": 9, "ILLEGAL": 10,
}
STEP_OPS = {"COND": 1, "HOLD": 2, "XFER": 3}  # tr_op codes


class Kind(IntEnum):
    """Pulse kinds, in their sort order within one cycle."""
    ISSUE = 0
    STEP = 1
    EVT = 2
    MARK = 3
    BR = 4
    SAMPLE = 5
    HALT = 6


@dataclass(frozen=True, order=True)
class Pulse:
    """One trace-port pulse. Fields: STEP (op, do, value, tb), EVT (code,), MARK (id,),
    BR (taken,), SAMPLE (line,); ISSUE and HALT have none."""
    now: int
    kind: Kind
    pc: int
    fields: tuple[int, ...] = ()

    def __str__(self) -> str:
        return f"now {self.now:>6}  {self.kind.name:<6} pc {self.pc:>3}  {self.fields if self.fields else ''}"


def pulse(now: int, kind: Kind, pc: int, *fields: int) -> Pulse:
    return Pulse(now & MASK24, Kind(kind), pc, tuple(fields))


def expected(trace: Trace, e: int) -> list[Pulse]:
    """Model engine `e`'s records as the pulses its RTL trace port must show, sorted."""
    et = trace.engines[e]
    out = [pulse(now, Kind.ISSUE, pc) for pc, now in et.starts]
    for r in et.records:
        out.append(pulse(r.cycle, Kind.STEP, r.pc, STEP_OPS[r.op], int(r.mode == "do"),
                         0 if r.value is None else r.value, r.tb & MASK24))
    for ev in et.events:
        if ev.kind == "MARK":
            out.append(pulse(ev.cycle, Kind.MARK, ev.pc, ev.measured))
        elif ev.kind in EVENT_CODES:
            out.append(pulse(ev.cycle, Kind.EVT, ev.pc, EVENT_CODES[ev.kind]))
        else:
            raise ValueError(f"model event {ev.kind!r} has no trace-port code")
    out += [pulse(b.cycle, Kind.BR, b.pc, int(b.taken)) for b in et.branches]
    out += [pulse(s.cycle, Kind.SAMPLE, s.pc, s.line) for s in et.samples]
    if et.halt_cycle is not None:
        out.append(pulse(et.halt_cycle, Kind.HALT, et.starts[-1][0] if et.starts else 0))
    out += [pulse(now, Kind.HALT, pc) for now, pc in et.stops]
    return sorted(out)


@dataclass
class Mismatch:
    index: int
    expected: Pulse | None
    observed: Pulse | None
    matched: list[Pulse] = field(default_factory=list)  # the last pulses that agreed

    def __str__(self) -> str:
        lines = [f"co-sim mismatch at pulse {self.index}:",
                 f"  expected  {self.expected if self.expected else '(nothing more)'}",
                 f"  observed  {self.observed if self.observed else '(nothing more)'}"]
        if self.matched:
            lines.append("  last matched:")
            lines += [f"            {p}" for p in self.matched]
        return "\n".join(lines)


def compare(expected: list[Pulse], observed: list[Pulse], context: int = 5) -> Mismatch | None:
    """The first pulse where the two runs differ, or None. Both are sorted first, so pulses in
    one cycle may come in any order."""
    exp, obs = sorted(expected), sorted(observed)
    for i in range(max(len(exp), len(obs))):
        a = exp[i] if i < len(exp) else None
        b = obs[i] if i < len(obs) else None
        if a != b:
            return Mismatch(i, a, b, exp[max(0, i - context):i])
    return None


def _chip(e: int | tuple[int, ...]) -> tuple[int, ...]:
    """The model engines the RTL plays: one, or the chip's engines 0 and 1 in that order."""
    return (e,) if isinstance(e, int) else tuple(e)


def stimulus(trace: Trace, e: int | tuple[int, ...]) -> list[int]:
    """Per tick, the `uio_in` byte the RTL must see while it plays engine `e` (or the engines in
    `e`): the wire of every other engine (undriven reads 1), with the run's glitches, line i on
    pin LINE[i].pin."""
    chip = _chip(e)
    others = [et.drives for i, et in enumerate(trace.engines) if i not in chip]
    pins = _pin_map(trace)
    out = []
    for t in range(trace.ticks):
        wire, _ = resolve(trace.lines, [d[t] for d in others])
        for g in trace.glitches:
            if g.start <= t < g.start + g.length:
                wire[g.wire] = g.value
        byte = 0xFF  # pins with no line read 1
        for i, v in enumerate(wire):
            if not v:
                byte &= ~(1 << pins[i])
        out.append(byte)
    return out


def _pin_map(trace: Trace) -> list[int]:
    return [i if ln.pin is None else ln.pin for i, ln in enumerate(trace.lines)]


def _drive(ds: tuple[tuple[int | None, ...], ...]) -> tuple[int | None, ...]:
    """The chip's engines' drives as its pins make them (architecture §2): a line is driven where
    any engine drives it, to 0 where any drives 0 (uio_out is the NOR of the pull-low flops)."""
    if len(ds) == 1:
        return ds[0]
    return tuple(0 if 0 in vs else None if all(v is None for v in vs) else 1 for vs in zip(*ds))


def pins(trace: Trace, e: int | tuple[int, ...], ticks: range) -> list[tuple[int, int]]:
    """Per tick, the (uio_oe, uio_out) bytes model engine `e` (or the engines in `e`, together)
    puts on the pins: a driven line sets its pin's oe bit and its out bit to the level; out is 0
    where oe is 0 (it never reaches the wire). Before RUN (tick < 0) every pin is an input; past
    the run the last drive holds. Equal entries share one tuple, so a run of millions of ticks
    stays small."""
    per = [trace.engines[i].drives for i in _chip(e)]
    n = min(len(d) for d in per)
    drives, pin = [_drive(tuple(d[t] for d in per)) for t in range(n)], _pin_map(trace)
    seen: dict[tuple[int | None, ...], tuple[int, int]] = {}

    def byte(d: tuple[int | None, ...]) -> tuple[int, int]:
        if d not in seen:
            oe = lvl = 0
            for i, v in enumerate(d):
                if v is not None:
                    oe |= 1 << pin[i]
                    lvl |= (v & 1) << pin[i]
            seen[d] = (oe, lvl)
        return seen[d]

    return [(0, 0) if t < 0 else byte(drives[min(t, len(drives) - 1)]) for t in ticks]


ACT_FROM = 2  # ACT first reads 1 in the cycle with now = 2 (architecture §8)

# isa §7: the event kinds' codes, as VIOL bits, EVENT records and FIRST_VIOL kinds
FIRST_VIOL_KINDS = frozenset({0, 1, 2, 3, 4, 5, 6, 10})   # fatal or timing


@dataclass(frozen=True)
class Status:
    """What the host reads of engine `e` after a run (isa §7, architecture §4), with no host clears."""
    viol: int                         # VIOL: a sticky bit per kind logged, but BUS (a bus exit is normal)
    first: tuple[int, int] | None     # FIRST_VIOL (pc, kind): the first fatal or timing kind; the lowest
    #                                   code among those logged in its cycle
    irq: bool                         # a MARK with IRQ ran
    irq_id: int                       # the last one's id

    @property
    def err(self) -> bool:            # the ERR pin: any VIOL bit (ERR_MASK: all)
        return self.viol != 0


def status(trace: Trace, e: int, image: Image) -> Status:
    events = trace.engines[e].events
    viol = 0
    for ev in events:
        code = EVENT_CODES.get(ev.kind)
        if code is not None and code != EVENT_CODES["BUS"]:
            viol |= 1 << code
    timing = [(ev.cycle, EVENT_CODES[ev.kind], ev.pc) for ev in events
              if EVENT_CODES.get(ev.kind) in FIRST_VIOL_KINDS]
    first = None
    if timing:
        c = min(t[0] for t in timing)
        _, kind, pc = min(t for t in timing if t[0] == c)
        first = (pc, kind)
    instrs = image.instrs()
    # a MARK with IRQ (isa §4.5 logs it as IRQ(id); the model logs MARK with the instruction's flag)
    irqs = [ev.measured & 0xFFF for ev in events if ev.kind == "IRQ" or ev.kind == "MARK" and (
            ev.irq if ev.irq is not None else ev.pc < len(instrs)
            and instrs[ev.pc].op == Op.MARK and instrs[ev.pc].flags & F_IRQ)]
    return Status(viol, first, bool(irqs), irqs[-1] if irqs else 0)


def act(trace: Trace, e: int | tuple[int, ...], ticks: range) -> list[int]:
    """Per tick, the ACT pin (uo_out[7]) for model engine `e` (or the engines in `e`: any one
    running): its running state through one flop (architecture §8). It runs from now = 1 through
    its HALT's start cycle, so ACT reads 1 from now = 2 through that cycle + 1, and stays 1 if it
    never halts. An engine's `now` is the tick less its phase (engine 1's is 1, isa §4.0). While it is
    stopped for the debugger it doesn't run."""
    out = [0] * len(ticks)
    for i in _chip(e):
        et = trace.engines[i]
        phase = et.cycle_tick[0] if et.cycle_tick else 0
        last = None if et.halt_cycle is None else et.cycle_tick[et.halt_cycle] + 1
        stopped = {t + 1 for a, b in et.frozen for t in range(a, b)}
        if et.stopped:
            stopped.update(range(trace.ticks + 1, ticks.stop))
        for k, t in enumerate(ticks):
            out[k] |= int(t - phase >= ACT_FROM and (last is None or t <= last) and t not in stopped)
    return out


def _pin_state(oe: int, out: int, p: int) -> str:
    return f"driven {out >> p & 1}" if oe >> p & 1 else "released"


@dataclass
class PinMismatch:
    tick: int
    pins: list[int]               # the pins that differ
    expected: tuple[int, int]     # (uio_oe, uio_out)
    observed: tuple[int, int]

    def __str__(self) -> str:
        lines = [f"pin mismatch at tick {self.tick}:"]
        lines += [f"  pin {p}: expected {_pin_state(*self.expected, p)}, observed {_pin_state(*self.observed, p)}"
                  for p in self.pins]
        return "\n".join(lines)


def compare_pins(expected: list[tuple[int, int]], observed: list[tuple[int, int]],
                 first: int) -> PinMismatch | None:
    """The first tick where the pins differ, or None. Entry k of both lists is tick `first` + k.
    A pin differs when its oe differs, or when both drive it to different levels."""
    for k, ((eo, ev), (oo, ov)) in enumerate(zip(expected, observed, strict=True)):
        bad = (eo ^ oo) | (eo & oo & (ev ^ ov))
        if bad:
            return PinMismatch(first + k, [p for p in range(8) if bad >> p & 1], (eo, ev), (oo, ov))
    return None


@dataclass
class Replay:
    """One model run, ready to replay into the RTL playing engine `engine` (and with `engine1`,
    the chip's engine 1 playing that one)."""
    image: Image
    trace: Trace
    engine: int
    expected: list[Pulse]
    stimulus: list[int]  # uio_in per tick
    tx: list[int] = field(default_factory=list)  # the RTL engine's host words, written before RUN
    engine1: int | None = None                   # the model engine the chip's engine 1 plays, or None
    expected1: list[Pulse] = field(default_factory=list)
    tx1: list[int] = field(default_factory=list)
    specs: list[EngineSpec] = field(default_factory=list)       # to run the model again (`cut`)
    glitches: list[Glitch] = field(default_factory=list)
    host_tx: dict[int, list[int]] = field(default_factory=dict)  # every engine's host words
    settled: bool = True   # the run went quiescent; False only from replay(settle=False): stop it (stop_at)
    late: list[tuple[int, int]] = field(default_factory=list)  # the RTL engine's host words written
    #     during the run, (tick, word): each enters the TX FIFO in that tick (EngineTrace.tx_in)
    host_late: dict[int, list[tuple[int, int]]] = field(default_factory=dict)  # every engine's, as `late`
    debug: list[Debug] = field(default_factory=list)   # the debugger's writes

    @property
    def chip(self) -> tuple[int, ...]:
        """The model engines the RTL's engines play, engine 0's first."""
        return (self.engine,) if self.engine1 is None else (self.engine, self.engine1)


HOST_BYTE = 64   # clk per byte of the co-sim's SPI host (the harness checks it)


def _byte_by_byte(debug: list[Debug]) -> list[Debug]:
    """BREAK_PC is two bytes, each acting as it lands. The low one turns the breakpoint off until the
    high one, with the enable bit, comes (devOps's reading: the map doesn't say)."""
    lows = [Debug(d.tick - HOST_BYTE, d.op, None, d.engine) for d in debug
            if d.op == DebugOp.BREAK and d.value is not None and d.tick > 0]
    return sorted(lows + list(debug), key=lambda d: d.tick)


def _push_late(s: System, late: dict[int, list[tuple[int, int]]]) -> None:
    for i, words in late.items():
        for t, w in words:
            s.host_push(i, [w], at_tick=t)


def replay(specs: list[EngineSpec], engine: int, glitches: list[Glitch] | tuple = (),
           tx: dict[int, list[int]] | None = None, max_ticks: int = 50_000,
           engine1: int | None = None, late: dict[int, list[tuple[int, int]]] | None = None,
           settle: bool = True, debug: list[Debug] | tuple = ()) -> Replay:
    """Run every party on the model; the RTL's engine 0 will play `specs[engine]`, and with
    `engine1` its engine 1 `specs[engine1]` (both on the chip: the others are the stimulus).
    `tx`: each engine's host words, in its TX FIFO at tick 0. `late`: more, written during the run,
    (tick, word) each, in tick order; the RTL engine's must find room in its FIFO at that tick (a
    host that polled the counts would wait). Raises ValueError when the run can't be replayed
    exactly (test/cosim/README.md §1). `debug`: the debugger's writes to the RTL's engines, in tick
    order; the RTL is stopped and resumed, the others run on. `settle=False` drops the check that the run ends quiescent,
    for a run the host stops first (co-sim's `stop_at`): a receiver that polls never goes idle."""
    me = specs[engine]
    if me.clock != (1, 1) or me.phase != 0 or me.engine != 0:
        raise ValueError(f"the RTL's engine 0 must run at clock (1, 1) and phase 0, not {me.clock}, {me.phase} "
                         f"(engine {me.engine})")
    if engine1 is not None:
        if not 0 <= engine1 < len(specs):
            raise ValueError(f"engine1 = {engine1}: no such spec")
        e1 = specs[engine1]
        if engine1 == engine or e1.clock != (1, 1) or e1.phase != 1 or e1.engine != 1:
            raise ValueError(f"the RTL's engine 1 must be another spec at clock (1, 1), phase 1 and engine 1 "
                             f"(isa §4.0), not {e1.clock}, {e1.phase}, engine {e1.engine}")
    if any(s.image != me.image for s in specs):
        raise ValueError("every engine must run the same image")
    chip = (engine,) if engine1 is None else (engine, engine1)
    mine = {i: list((tx or {}).get(i, [])) for i in chip}
    for i, w in mine.items():
        if len(w) > TX_DEPTH:
            raise ValueError(f"the harness writes the RTL's host words before RUN: at most TX_DEPTH = {TX_DEPTH}, "
                             f"got {len(w)} for engine {chip.index(i)}")
    late = {i: list(w) for i, w in (late or {}).items() if w}
    for i, w in late.items():
        if [t for t, _ in w] != sorted({t for t, _ in w}) or w[0][0] < 1:
            raise ValueError(f"engine {i}'s late host words: one per tick, in tick order, from tick 1: {w}")
    if engine1 is not None and engine1 in late:
        raise ValueError("late host words: the RTL's engine 0 only")
    s = System(list(specs), glitches=glitches, host_reads_rx=False, debug=_byte_by_byte(debug), chip=chip)  # the harness reads RX after the run
    for i, words in (tx or {}).items():
        s.host_push(i, words)
    _push_late(s, late)
    trace = s.run(max_ticks)
    if engine in late:
        got = trace.engines[engine].tx_in[len(mine[engine]):]
        want = [t for t, _ in late[engine]]
        if got != want:
            raise ValueError(f"the RTL engine's late host words entered its TX FIFO at ticks {got}, not {want}: "
                             f"it was full, and a host polling the counts would have waited")
        full = [t for t, n in zip(want, trace.engines[engine].tx_in_level[len(mine[engine]):]) if n >= TX_DEPTH]
        if full:
            raise ValueError(f"the RTL engine's late host words at ticks {full} entered its TX FIFO as a word left it: "
                             f"the RTL's push, a cycle earlier, finds it full and drops the word")
    if settle and not trace.quiescent:
        raise ValueError(f"the model run didn't settle within {max_ticks} ticks")
    if trace.contention:
        raise ValueError(f"push-pull contention in the model run: (tick, line) {trace.contention[:4]}")
    for i in chip:
        own = trace.engines[i].drives
        for g in glitches:
            od_pull = trace.lines[g.wire].kind == "od" and g.value == 0
            for t in range(g.start, min(g.start + g.length, trace.ticks)):
                if own[t][g.wire] is not None and not od_pull:
                    raise ValueError(f"glitch on line {g.wire} at tick {t} is over the RTL's own drive")
    rep = Replay(me.image, trace, engine, expected(trace, engine), stimulus(trace, chip), mine[engine],
                 specs=list(specs), glitches=list(glitches),
                 host_tx={i: list(w) for i, w in (tx or {}).items()}, late=late.get(engine, []), host_late=late,
                 settled=trace.quiescent, debug=list(debug))
    if engine1 is not None:
        rep.engine1, rep.expected1, rep.tx1 = engine1, expected(trace, engine1), mine[engine1]
    return rep


@dataclass
class Cut:
    """Engine `engine` of a model run cut after `ticks` ticks: what a RUN stop leaves when the last
    cycle that ran was in tick `ticks - 1` (architecture §4's RUN row: all that cycle does lands,
    and nothing after it runs)."""
    trace: Trace
    pc: int
    now: int
    tb: int


def cut(rep: Replay, ticks: int) -> Cut:
    """Run `rep`'s engines again, the same way, for `ticks` ticks only."""
    if any(s.fuzz is not None for s in rep.specs):
        raise ValueError("cut: a fuzz unit keeps its state from the first run; set up a fresh one")
    if rep.debug:
        raise ValueError("cut: not with the debugger's writes")
    if not 0 < ticks <= rep.trace.ticks:
        raise ValueError(f"cut at {ticks}: the run has {rep.trace.ticks} ticks")
    s = System(list(rep.specs), glitches=rep.glitches, host_reads_rx=False)
    for i, words in rep.host_tx.items():
        s.host_push(i, words)
    _push_late(s, rep.host_late)
    trace = s.run(ticks, stop_when_quiescent=False)
    e = s.engines[rep.engine]
    return Cut(trace, e.pc, e.now, e.tb)
