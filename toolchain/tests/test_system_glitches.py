"""System.run applies the glitches in force at each tick, a later one in the list winning where two
overlap, as a scan of the whole list each tick would. The run keeps only the glitches whose span
covers the tick: random lists, overlapping, out of order, some of length 0, against that scan."""
import random

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.bus import PULL
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get

TICKS = 600


def scanned_edges(n_lines, glitches, ticks):
    """Each tick, every glitch in list order over undriven lines: the wire's edges."""
    edges = [[] for _ in range(n_lines)]
    prev = None
    for t in range(ticks):
        wire = [PULL] * n_lines
        for g in glitches:
            if g.start <= t < g.start + g.length:
                wire[g.wire] = g.value
        if prev is not None:
            for i in range(n_lines):
                if wire[i] != prev[i]:
                    edges[i].append(t)
        prev = wire
    return edges


def test_the_glitches_in_force_match_a_scan_of_the_list():
    img = compile_desc(get("uart").build())          # a monitor drives no line
    n = len(img.lines)
    rng = random.Random(7)
    for case in range(60):
        gl = [Glitch(rng.randrange(n), rng.randrange(-20, TICKS + 20), rng.randrange(0, 80), rng.randrange(2))
              for _ in range(rng.randrange(1, 30))]
        s = System([EngineSpec(img, Role.MON)], glitches=gl)
        want = scanned_edges(n, gl, TICKS)
        assert s.run(TICKS, stop_when_quiescent=False).wire_edges == want, case
        if case < 5:                                 # a second run starts the glitches over
            assert s.run(TICKS, stop_when_quiescent=False).wire_edges == want, case
