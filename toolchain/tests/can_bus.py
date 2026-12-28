"""A CAN bus of model engines behind transceivers, which System's wires can't show: every node's D
pulls the bus dominant, and every node's R is the whole bus `loop` ticks later, its own bits
included. An outside node's bits come as a waveform, (tick, level) changes from (0, 1)."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from emu.isa import TX_DEPTH, Role
from emu.model.engine import Engine
from emu.model.system import EngineSpec, Glitch, enabled
from emu.protocols import can

FRAME, ACK = 0, 1       # the description's lines
WRITE = 400             # ticks a TXDATA write takes a host that starts after RUN (co-sim's: 334)


def frame(ident, data=(), rtr=0, dlc=None) -> dict:
    """A frame as can_oracle.py has it."""
    return dict(id=ident, rtr=rtr, dlc=len(data) if dlc is None else dlc, data=list(data))


def words(*frames) -> list[int]:
    """The sender's host words."""
    return [w for f in frames for w in can.words(f["id"], f["data"], f["rtr"], f["dlc"])]


def pushes(*frames, acked=True) -> list[int]:
    """What a receiver or a monitor pushes."""
    return [w for f in frames for w in can.pushes(f["id"], f["data"], f["rtr"], f["dlc"], acked)]


def heard(*frames, acked=True) -> tuple[list[dict], list]:
    """What can_oracle.decode returns for them: the frames, and no errors."""
    return [dict(f, ack=acked) for f in frames], []


@dataclass
class Node:
    role: Role
    tx: list[int] = field(default_factory=list)
    clock: tuple[int, int] = (1, 1)
    start: int = 0                                   # the tick RUN rises
    at: int = 0                                      # the tick its host starts to write `tx` (0: before RUN)
    rx: list[int] = field(default_factory=list)      # what it pushed, and the tick of each word
    rx_at: list[int] = field(default_factory=list)
    d: list[tuple[int, int]] = field(default_factory=lambda: [(0, 1)])    # its D's changes
    late: list[tuple[int, int]] = field(default_factory=list)   # host words written after RUN, (tick, word)
    engine: Engine | None = None

    @property
    def kinds(self) -> list[str]:
        return [e.kind for e in self.engine.events]


def level(changes, tick: int) -> int:
    out = 1
    for t, v in changes:
        if t > tick:
            break
        out = v
    return out


def run(img, nodes: list[Node], ticks: int, outside=(), loop: int = 4, noise=()) -> list[tuple[int, int]]:
    """Run the nodes for `ticks`; returns R's changes. `outside`: waveforms of other nodes' D.
    `noise`: (tick, length, level) forced on the bus. `loop` counts from a D pin to an R pin."""
    drives = {Role.P0: FRAME, Role.P1: ACK, Role.MON: None}
    specs = [EngineSpec(img, n.role, clock=n.clock, phase=n.start) for n in nodes]
    for n in nodes:
        n.engine = Engine(img, n.role, name=n.role.name)
    pending = [deque(n.tx) for n in nodes]
    due = [n.at for n in nodes]                      # when each host can write its next word
    others = [deque(w) for w in outside]
    now = [1] * len(others)
    line = deque([1] * (loop + 1), maxlen=loop + 1)
    seen = [(0, 1)]
    for t in range(ticks):
        for k, w in enumerate(others):
            while w and w[0][0] <= t:
                now[k] = w.popleft()[1]
        bus = min(now, default=1)
        own = []
        for n in nodes:
            mine = drives[n.role]
            v = n.engine.drv[mine] if mine is not None else None
            own.append(v)
            v = 1 if v is None else v
            bus &= v
            if v != n.d[-1][1]:
                n.d.append((t, v))
        for start, length, v in noise:
            if start <= t < start + length:
                bus = v
        line.append(bus)
        r = line[0]
        if r != seen[-1][1]:
            seen.append((t, r))
        for k, (n, spec, v, more) in enumerate(zip(nodes, specs, own, pending)):
            while more and t >= due[k] and len(n.engine.tx) < (TX_DEPTH - 1 if t else TX_DEPTH):
                if t:                                # never a full FIFO: isa's host polls the count
                    n.late.append((t, more[0]))
                n.engine.tx.append(more.popleft())
                due[k] = t + (WRITE if n.at else 0)
            wire = [r] * len(img.lines)
            if v is not None:
                wire[drives[n.role]] = v             # its own pin
            if enabled(spec, t):
                n.engine.cycle(wire)
            for w in n.engine.rx:
                n.rx.append(w)
                n.rx_at.append(t)
            n.engine.rx.clear()
    return seen


def first_sof(img, at: int = 0) -> int:
    """The tick a sender's first SOF is on D, on a quiet bus, when its host queues a frame at tick `at`."""
    node = Node(Role.P0, words(frame(0x123)), at=at)
    run(img, [node], at + 6000)
    return node.d[1][0]


def lows(changes, line: int, end: int) -> list[Glitch]:
    """A waveform as forced lows on `line`, for System and for co-sim's replay."""
    out = []
    for (t0, v), (t1, _) in zip(changes, [*changes[1:], (end, 1)]):
        if v == 0 and t1 > t0:
            out.append(Glitch(line, t0, t1 - t0, 0))
    return out
