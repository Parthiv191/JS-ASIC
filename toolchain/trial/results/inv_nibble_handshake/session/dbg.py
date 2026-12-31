import pickle

import test_attempt as T
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, System
from emu.trial import glitches, OFFSET

import attempt

desc = attempt.build()
img = compile_desc(desc)
words, waves = pickle.load(open("fail.pkl", "rb"))
# label of each pc
labels = {}
from emu.compiler import compile_desc as cd  # noqa
end = max(c[-1][0] for c in waves.values()) + OFFSET
gl = glitches(waves, img, {n: n for n in T.LINES}, 10 * end + 2000)
t = System([EngineSpec(img, Role.MON)], glitches=gl).run(end + 2000)
et = t.engines[0]
print([hex(x) for x in et.rx])
# the 7th word's (index 6) stb rises
ev = sorted((tt + OFFSET, n, v) for n, ch in waves.items() for tt, v in ch[1:])
nib = 0
start_nib = 6 * 4
rises = [tt for tt, n, v in ev if n == "stb" and v == 1]
t0, t1 = rises[start_nib - 1] - 10, rises[start_nib + 4] + 10
for tt, n, v in ev:
    if t0 <= tt <= t1:
        print("wire", tt, n, v)
for pc, now in et.starts:
    tick = et.cycle_tick[now - 1] if 0 < now <= len(et.cycle_tick) else now
    if t0 <= tick <= t1:
        print("  pc", pc, "tick", tick)
