import random
import sys

import test_attempt as T
import t2
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, System
from emu.trial import glitches, OFFSET

import attempt

img = compile_desc(attempt.build())
rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 3)


def words_rep(n):
    out = []
    for _ in range(n):
        a = rng.randrange(16)
        b = rng.choice([a, rng.randrange(16)])
        c = rng.choice([b, rng.randrange(16)])
        e = rng.choice([c, rng.randrange(16)])
        out.append(rng.choice([a << 12 | b << 8 | c << 4 | e, rng.randrange(65536), 0, 0xFFFF, 0x1111 * rng.randrange(16)]))
    return out


def run(words, gen, **kw):
    waves = gen(words, **kw)
    got, probs = T.decode(waves)
    assert got == words and not probs, (got[:4], probs[:4])
    end = max(c[-1][0] for c in waves.values()) + OFFSET
    gl = glitches(waves, img, {n: n for n in T.LINES}, 10 * end + 2000)
    t = System([EngineSpec(img, Role.MON)], glitches=gl).run(end + 2000)
    et = t.engines[0]
    if not (et.rx == words and not et.violations):
        import pickle
        pickle.dump((words, waves), open('fail.pkl', 'wb'))
    return et.rx == words and not et.violations, et.rx


fails = 0
n = 0
for it in range(int(sys.argv[2]) if len(sys.argv) > 2 else 60):
    words = words_rep(12)
    gen = rng.choice([T.oracle_wave, t2.wave_always])
    mode = rng.choice(["fixed", "rand"])
    if "stress" in sys.argv:
        mode = "rand"
    if mode == "fixed":
        s, a, b = rng.choice([40, 41, 45, 50, 60, 100]), rng.randint(2, 30), rng.randint(2, 30)
        kw = dict(setup=s, sresp=a, kresp=b)
    else:
        lo, hi = 2, rng.choice([4, 10, 40, 200] if "stress" not in sys.argv else [2, 3, 4, 6])
        smax = 42 if "stress" in sys.argv else 60
        kw = dict(setup=lambda: rng.randint(40, smax), sresp=lambda: rng.randint(lo, hi), kresp=lambda: rng.randint(lo, hi))
    kw["data_at_fall"] = rng.random() < 0.6
    kw["start"] = 100 + rng.randrange(8)
    ok, rx = run(words, gen, **kw)
    n += 1
    if not ok:
        fails += 1
        print("FAIL", gen.__name__, {k: v for k, v in kw.items() if not callable(v)}, mode,
              [hex(w) for w in words], [hex(w) for w in rx], 'hi', hi if mode == 'rand' else None, 'it', it)
print(f"{fails}/{n} failed")
