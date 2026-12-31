"""Force random legal (and some illegal) waveforms onto dq; run slave + monitor alone."""
import random
import sys

sys.path.insert(0, ".")
import attempt  # noqa: E402
from emu.compiler import compile_desc  # noqa: E402
from emu.isa import Role  # noqa: E402
from emu.model.system import EngineSpec, Glitch, System  # noqa: E402
from emu.trial import off_by  # noqa: E402

US = 40
img = compile_desc(attempt.build())
BANDS = [(4, 8), (14, 18), (24, 28), (34, 38)]


def u(rng, lo, hi, mode):
    if mode == "min":
        return lo
    if mode == "max":
        return hi
    return rng.uniform(lo, hi)


def wave(rng, items, mode):
    """items: list of ('word', w) | ('cut', w, k) | ('bad', w) | ('stray',) | ('ninth', w).
    Returns lows [(start_us, len_us)] and the words a receiver must push."""
    t = 30.0
    lows, want = [], []
    for it in items:
        kind = it[0]
        if kind == "stray":
            lows.append((t, 16)); t += 16 + 40
            t += 30
            continue
        w = it[1]
        r = u(rng, 200, 300, mode)
        lows.append((t, r)); t += r + u(rng, 50, 100, mode)
        nslots = 8
        if kind == "cut":
            nslots = it[2]
        if kind == "ninth":
            nslots = 9
        for i in range(nslots):
            s = (w >> (14 - 2 * (i % 8))) & 3
            lo = u(rng, *BANDS[s], mode)
            if kind == "bad" and i == 3:
                lo = rng.uniform(42, 98)
            lows.append((t, lo))
            t += lo + u(rng, 12, 60, mode)
        t += u(rng, 20, 80, mode)
        if kind in ("word", "ninth"):
            want.append(w)
    return lows, want, t


def run(lows, end, clocks):
    gl = [Glitch(0, int(round((s) * US)), max(1, int(round(ln * US))), 0) for s, ln in lows]
    specs = [EngineSpec(img, r, clock=c) for r, c in zip((Role.P1, Role.MON), clocks)]
    s = System(specs, glitches=gl)
    return s.run(int(end * US) + 20000)


def main():
    rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 3)
    fails = 0
    for trial in range(40):
        mode = ("min", "max", "rand", "rand")[trial % 4]
        items = []
        for _ in range(6):
            k = rng.random()
            w = rng.randrange(65536)
            if trial < 8 or k < 0.6:
                items.append(("word", w))
            elif k < 0.7:
                items.append(("cut", w, rng.randrange(0, 8)))
            elif k < 0.8:
                items.append(("bad", w))
            elif k < 0.9:
                items.append(("stray",))
            else:
                items.append(("ninth", w))
        lows, want, end = wave(rng, items, mode)
        ppm = (0, 20000, -20000)[trial % 3]
        clk = (1, 1) if ppm == 0 else off_by(ppm) if ppm > 0 else (1, 1)
        # a fast receiver: model clocks are num/den <= 1, so make the sender "slow" instead by
        # stretching the wave 2%
        if ppm < 0:
            lows = [(s * 1.02, ln * 1.02) for s, ln in lows]
            end *= 1.02
        t = run(lows, end, (clk, clk))
        for i, et in enumerate(t.engines):
            v = [ev.kind for ev in et.violations]
            # a ninth slot's word is pushed at slot 8: acceptable; compare
            if et.rx != want or v:
                fails += 1
                print(f"trial {trial} mode {mode} ppm {ppm} eng {i}: rx {[hex(x) for x in et.rx]} "
                      f"want {[hex(x) for x in want]} viol {v[:4]} items {items}")
    print("fails", fails)


main()
