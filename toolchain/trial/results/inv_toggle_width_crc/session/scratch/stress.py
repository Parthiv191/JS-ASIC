import random
import sys
sys.path.insert(0, "scratch")
import harness as h
from emu.compiler import compile_desc

img = compile_desc(h.attempt.build())
rng = random.Random(11)
fails = 0


def frame_edges(t, w, T, c=None, sync=3, mod=None):
    c = h.crc16(w) if c is None else c
    bits = [(w >> (15 - i)) & 1 for i in range(16)] + [(c >> (15 - i)) & 1 for i in range(16)]
    fe = [t, t + sync * T]
    tt = fe[-1]
    for b in bits:
        tt += (2 if b else 1) * T
        fe.append(tt)
    if mod:
        fe = mod(fe)
    return fe, tt


def build(frames_mods, T=4e-6, gap=24e-6, jitter=100e-9, seed=0):
    r = random.Random(seed)
    t, edges = 30e-6, []
    for w, mod in frames_mods:
        fe, tt = frame_edges(t, w, T, mod=mod)
        edges += fe
        t = max(fe[-1], tt) + gap
    return [e + r.uniform(-jitter, jitter) for e in edges]


def check(name, fm, want, allow_viol, **kw):
    global fails
    edges = build(fm, **kw)
    if len(edges) % 2:
        edges.append(edges[-1] + 1)     # unreachable guard
    t = h.replay(img, edges)
    for et in t.engines:
        v = h.viol(et)
        bad = et.rx != want or (v and not allow_viol)
        if bad:
            fails += 1
        print(("FAIL " if bad else "ok   ") + f"{name} {et.role.name}: rx={[hex(x) for x in et.rx]} viol={v}")


W = [rng.randrange(65536) for _ in range(5)]
# extremes of rate and jitter, clean
for T in (4e-6 * 0.97, 4e-6 * 1.03):
    for gap in (24e-6 * 0.97, 200e-6):
        check(f"T={T*1e6:.2f} gap={gap*1e6:.1f}", [(w, None) for w in W + [0xFFFF, 0]], W + [0xFFFF, 0], False,
              T=T, gap=gap, seed=int(T * 1e9))
# systematic worst-case edge errors: all longs +, all shorts -
for T in (4e-6 * 0.97, 4e-6 * 1.03):
    def skew(fe, s=1):
        out = [fe[0]]
        for i in range(1, len(fe)):
            out.append(fe[i] + (100e-9 if i % 2 else -100e-9) * s)
        return out
    check(f"skew T={T*1e6:.2f}", [(w, skew) for w in W], W, False, T=T, jitter=0)
    check(f"skew- T={T*1e6:.2f}", [(w, lambda fe: skew(fe, -1)) for w in W], W, False, T=T, jitter=0)


# glitch at each run of frame 1 (a 1 us pulse 1.2 us into the run)
def glitch_at(k):
    def m(fe):
        a = fe[k] + 1.2e-6
        return fe[:k + 1] + [a, a + 1e-6] + fe[k + 1:]
    return m


for k in range(0, 33, 3):
    check(f"glitch run {k}", [(W[0], None), (W[1], glitch_at(k)), (W[2], None), (W[3], None)],
          [W[0], W[2], W[3]], True)
# cut short: frame 1 loses its last 2*j edges (ends high)
for j in (1, 5, 12):
    check(f"cut {j}", [(W[0], None), (W[1], lambda fe, j=j: fe[:-2 * j]), (W[2], None), (W[3], None), (W[4], None)],
          [W[0], W[2], W[3], W[4]], True)
# sync 2T, sync 4T
for s in (2, 4):
    def ms(fe, s=s):
        d = (s - 3) * 4e-6
        return [fe[0]] + [e + d for e in fe[1:]]
    check(f"sync {s}T", [(W[0], None), (W[1], ms), (W[2], None)], [W[0], W[2]], True)
# a 3T run at run 5
def m3(fe):
    return fe[:6] + [e + 4e-6 for e in fe[6:]]
check("3T run", [(W[0], None), (W[1], m3), (W[2], None)], [W[0], W[2]], True)
# bad CRCs, every bit
for b in (0, 7, 15):
    def mc(fe, b=b):
        return fe
    edges_frames = [(W[0], None)]
check_frames = None
print("FAILS", fails)
