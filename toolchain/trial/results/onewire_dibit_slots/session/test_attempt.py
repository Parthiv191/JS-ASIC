"""Compile attempt.py, run every role (nominal and each side 2% slow), measure the wire."""
import random
import sys
import importlib

sys.path.insert(0, ".")
import attempt  # noqa: E402
from emu.compiler import compile_desc  # noqa: E402
from emu.isa import Role  # noqa: E402
from emu.model.system import EngineSpec, System  # noqa: E402
from emu.trial import off_by  # noqa: E402

US = 40
rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
words = [0x1B1B, 0x0000, 0xFFFF, 0xE4E4] + [rng.randrange(65536) for _ in range(6)]

desc = attempt.build()
img = compile_desc(desc)
print("program words:", len(img.program) if hasattr(img, "program") else "?")


def run(slow=None, ppm=20000):
    roles = (Role.P0, Role.P1, Role.MON)
    specs = [EngineSpec(img, r, clock=off_by(ppm) if i == slow else (1, 1)) for i, r in enumerate(roles)]
    s = System(specs)
    s.host_push(0, words)
    return s.run(2_000_000)


def widths(t):
    e = t.wire_edges[0]
    segs = []
    for a, b in zip(e, e[1:]):
        segs.append(b - a)
    return e, segs


ok = True
for slow in (None, 0, 1, 2):
    t = run(slow)
    for i, et in enumerate(t.engines):
        v = [(ev.kind) for ev in et.violations]
        if i > 0 and et.rx != words:
            ok = False
            print(f"slow={slow} engine {i} rx {[hex(x) for x in et.rx]}")
        if i == 0 and et.rx:
            ok = False
            print("master pushed", et.rx)
        if v:
            ok = False
            print(f"slow={slow} engine {i} violations {v[:5]}")
        if et.tx_left:
            ok = False
            print(f"slow={slow} engine {i} tx_left {et.tx_left}")
    if slow is None:
        e, segs = widths(t)
        # edges alternate: first edge is a fall (after start)
        lows = [segs[k] / US for k in range(0, len(segs), 2)]
        highs = [segs[k] / US for k in range(1, len(segs), 2)]
        print("first lows:", lows[:20])
        print("first highs:", highs[:20])
        from collections import Counter
        print("low widths:", sorted(Counter(segs[k] for k in range(0, len(segs), 2)).items()))
        print("high widths:", sorted(Counter(segs[k] for k in range(1, len(segs), 2)).items()))
print("OK" if ok else "FAIL")
