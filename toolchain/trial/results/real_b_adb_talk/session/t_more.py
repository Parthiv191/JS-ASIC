import random
import sys
sys.path.insert(0, ".")

import attempt
import t_run
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, System
from emu.trial import off_by

ALL = (Role.P0, Role.P1, Role.MON)
img = compile_desc(attempt.build())


def go(cmds, replies, clocks, phases):
    specs = [EngineSpec(img, r, clock=clocks.get(i, (1, 1)), phase=phases.get(i, 0)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(0, cmds)
    s.host_push(1, replies)
    t = s.run(200_000 * (len(cmds) + 2))
    want = t_run.expect(cmds, replies)
    bad = []
    for i in range(3):
        e = t.engines[i]
        if e.rx != want[i]:
            bad.append(f"{ALL[i].name} rx {[hex(x) for x in e.rx]} want {[hex(x) for x in want[i]]}")
        if e.violations:
            bad.append(f"{ALL[i].name} viol {sorted({v.kind for v in e.violations})}")
    if t.engines[0].tx_left or t.engines[1].tx_left:
        bad.append("tx_left")
    return bad, t


rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 11)
cmds = [(rng.choice([2, 2, 2, rng.randrange(16)]) << 4) | 0xC | rng.randrange(4) for _ in range(12)]
replies = [rng.randrange(65536) for c in cmds if c & 0xFC == 0x2C]
print([hex(c) for c in cmds])
cases = [
    ("nominal", {}, {}),
    ("phase 1/2", {}, {1: 1, 2: 2}),
    ("phase big", {}, {0: 37, 1: 5, 2: 101}),
    ("host 3% slow", {0: off_by(30000)}, {}),
    ("dev 3% slow", {1: off_by(30000)}, {}),
    ("mon 3% slow", {2: off_by(30000)}, {}),
    ("host+mon 2% slow", {0: off_by(20000), 2: off_by(20000)}, {}),
    ("dev+mon 2% slow", {1: off_by(20000), 2: off_by(20000)}, {}),
]
for name, clocks, phases in cases:
    bad, t = go(cmds, replies, clocks, phases)
    if name == "nominal":
        frames, probs = t_run.decode(t.wire_edges[0], start=4)
        it = iter(replies)
        wantf = [(c, next(it) if c & 0xFC == 0x2C else None) for c in cmds]
        if frames != wantf:
            bad.append(f"decoded {frames}")
        bad += probs
    print(name, "OK" if not bad else bad)
