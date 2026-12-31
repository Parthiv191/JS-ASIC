import random
import sys
sys.path.insert(0, ".")
import t_mon
import attempt
from emu.compiler import compile_desc

img = compile_desc(attempt.build())
rng = random.Random(5)
frames = [(c, rng.randrange(65536)) for c in (0x2C, 0x2D, 0x2E, 0x2F, 0x2C)]
for name, p in [("reply_gap400", dict(t_mon.NOMINAL, gap=400)),
                ("reply_gap400_long", dict(t_mon.PROFILES["long"], gap=400)),
                ("reply_gap400_short", dict(t_mon.PROFILES["short"], gap=400))]:
    t = t_mon.run_mon(img, frames, p)
    e = t.engines[0]
    print(name, e.rx == t_mon.want_mon(frames) and not e.violations, sorted({v.kind for v in e.violations}))
for gap in (1100, 1150, 1200, 1250):
    fr = [(0x3C, None), (0x2C, 0x1234)]
    t = t_mon.run_mon(img, fr, dict(t_mon.NOMINAL, gap=gap))
    e = t.engines[0]
    print("noreply gap", gap, e.rx == t_mon.want_mon(fr) and not e.violations)
