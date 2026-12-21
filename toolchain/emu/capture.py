"""The capture log as the model predicts it (isa §7; architecture §7): the records the capture
writer puts in column 2 for one engine's run, from the model's trace.

The writer's choices (decisions.md, 12-02):
- DATA for a completed XFER with a value whose data lines the engine doesn't all drive;
- per cycle, in order: TIME_EXT (when Δt >= 4096), BUS, EVENT by kind, DATA / MEAS / MARK;
- the 2-entry queue takes two a cycle when its second entry is empty, else one, and a TIME_EXT
  only with its record; the rest are counted in CAP_LOST and leave p alone;
- column 2 holds 512 records; later ones are dropped and counted.
The first record's Δt counts from the CAP_CTRL write, so it is None here.

A copy of test/test_capture.py's `reference`, which that file checks against the RTL, so the
host's bring-up layer (host/bringup.py `debug`) can check the board against the same records.
`fpga/sim`'s debug-layer test checks this copy against the RTL. Making test_capture.py import it
instead is a follow-up: any test/ change reruns gds.
"""
from __future__ import annotations

from collections import defaultdict

from .cosim import EVENT_CODES
from .image import Image
from .isa import BusKind, Role, unpack_cond
from .model.system import Trace

T_DATA, T_BUS, T_EVENT, T_MARK, T_MEAS, T_TIME_EXT = 0, 1, 2, 3, 4, 15
CAP_RECORDS = 512


def follows_data2(img: Image, ins, role: Role) -> bool:
    """A duplex XFER's data2, which the engine doesn't own (isa §4.3)."""
    lane = img.lanes[ins.line]
    return (lane.clk is not None and lane.data2 is not None and
            (role == Role.MON or int(img.lines[lane.data2].owner) != int(role)))


def records(trace: Trace, engine: int, img: Image, role: Role, shift: int = 0):
    """(records, CAP_LOST) for `engine`'s run in `trace`: records as (type, Δt, value), Δt None
    for the first, with the Δt prescale exponent `shift` (CAP_CTRL bits [5:2])."""
    et, ins = trace.engines[engine], img.instrs()
    by = defaultdict(list)   # cycle -> (order, type, value)
    for t, kind in et.bus_events:
        # isa §7: 0 START, 1 STOP, 2 an SE0 end of packet
        by[t].append((0, T_BUS, 2 if img.bus.kind == BusKind.SE0 else int(kind == "STOP")))
    for ev in et.events:
        if ev.kind == "MARK":
            by[ev.cycle].append((20, T_MARK, ev.measured))
        elif ev.kind != "BUS":            # a bus exit makes no record
            k = EVENT_CODES[ev.kind]
            by[ev.cycle].append((1 + k, T_EVENT, ev.pc << 4 | k))
    for r in et.records:
        i = ins[r.pc]
        if r.op == "XFER" and r.value is not None and (r.mode == "follow" or follows_data2(img, i, role)):
            by[r.cycle].append((20, T_DATA, r.value))
        elif r.op == "COND" and unpack_cond(i.operand)[1]:
            by[r.cycle].append((20, T_MEAS, r.value))
    out, lost, p, queued, hv, last = [], 0, None, 0, False, None
    for t in sorted(by):
        if p is None and t >= 3000:
            raise ValueError("the first record would need a TIME_EXT")
        hv = hv and t == last + 1           # the second entry moves on in the next cycle
        dt = None if p is None else (t - p) >> shift
        cands = [(ty, v) for _, ty, v in sorted(by[t])]
        if dt is not None and dt >= 4096:
            cands.insert(0, (T_TIME_EXT, min(dt >> 12, 0xFFFF)))
        slots = min(1 if hv else 2, CAP_RECORDS - queued)
        if cands[0][0] == T_TIME_EXT and slots < 2:
            slots = 0
        acc = cands[:slots]
        lost += len(cands) - len(acc)
        first = True
        for ty, v in acc:
            if ty == T_TIME_EXT:
                out.append((ty, 0, v))
            else:
                out.append((ty, (None if dt is None else dt & 0xFFF) if first else 0, v))
                first = False
        if acc:
            p, queued = t, queued + len(acc)
        hv, last = len(acc) == 2 or (hv and len(acc) == 1), t
    return out, lost


def same(got, want) -> bool:
    """Records equal, a None Δt in `want` matching any."""
    return len(got) == len(want) and all(
        g[0] == w[0] and g[2] == w[2] and (w[1] is None or g[1] == w[1]) for g, w in zip(got, want))


def parse(words) -> list[tuple[int, int, int]]:
    """Column 2's record words as (type, Δt, value): type [31:28], Δt [27:16], value [15:0]."""
    return [(w >> 28, w >> 16 & 0xFFF, w & 0xFFFF) for w in words]


__all__ = ["records", "same", "parse", "follows_data2", "T_DATA", "T_BUS", "T_EVENT", "T_MARK", "T_MEAS",
           "T_TIME_EXT", "CAP_RECORDS"]
