"""Foreign sender at +-3 % (jitter +-100 ns, bad CRCs mixed in) into receivers whose own clock is 2 % slow."""
import random
import sys
sys.path.insert(0, "scratch")
import harness as h
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System

img = compile_desc(h.attempt.build())
fails = 0
for T in (4.0 * 0.97, 4.0 * 1.03):
    for slow in (False, True):
        rng = random.Random(int(T * 1000) + slow)
        frames = [rng.randrange(65536) for _ in range(10)] + [0xFFFF, 0, 0x8000, 0x0001]
        bad = {2, 7}
        edges = h.waveform(frames, T_us=T, jitter_ns=100, seed=3, bad_crc=bad, gap_us=24 * 0.97)
        ticks = [round(e * h.CLK) + 400 for e in edges]
        gl = [Glitch(0, a, b - a, 0) for a, b in zip(ticks[0::2], ticks[1::2])]
        clk = h.off_by(20000) if slow else (1, 1)
        s = System([EngineSpec(img, r, clock=clk) for r in (Role.P1, Role.MON)], glitches=gl)
        t = s.run(ticks[-1] + 100_000)
        want = [w for i, w in enumerate(frames) if i not in bad]
        for et in t.engines:
            ok = et.rx == want and not h.viol(et)
            fails += not ok
            print("ok  " if ok else "FAIL", f"T={T:.2f} slow={slow} {et.role.name} n={len(et.rx)} viol={h.viol(et)}")
# roles with phases and many random words
rng = random.Random(9)
words = [rng.randrange(65536) for _ in range(20)]
for slow in (None, 0, 1, 2):
    t, _ = h.run_roles(h.attempt.build(), words, slow, max_ticks=6_000_000)
    for i, et in enumerate(t.engines):
        want = [] if i == 0 else words
        ok = et.rx == want and not h.viol(et) and not et.tx_left
        fails += not ok
        print("ok  " if ok else "FAIL", f"roles slow={slow} engine {i} n={len(et.rx)} viol={h.viol(et)}")
    if slow is None:
        fr, probs, runs = h.decode(t.wire_edges[0])
        print("wire", fr == words, probs, sorted({x for r in runs for x in r}))
print("FAILS", fails)
