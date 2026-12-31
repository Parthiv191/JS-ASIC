"""Drive rx and mon alone from a sender of my own with legal timings, forced onto `ir`."""
import random
import sys

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import off_by
import attempt

US = 40
RANGES = dict(lead=(1650, 1950), lsp=(800, 1000), rsp=(380, 520), mark=(120, 180), zero=(120, 180),
              one=(390, 510))


def pick(rng, mode, key):
    lo, hi = RANGES[key]
    if mode == "min":
        return lo
    if mode == "max":
        return hi
    if mode == "nom":
        return (lo + hi) / 2
    if mode == "corner":
        return rng.choice([lo, hi])
    return rng.uniform(lo, hi)


def waveform(words, mode, rng, gap_us=2000, scale=1.0):
    """List of (level, duration_cycles), starting low."""
    out = [(0, 400)]
    last = None
    for i, w in enumerate(words):
        if i > 0:
            out.append((0, gap_us * US * scale + (0 if mode in ("min", "max", "corner") else rng.uniform(0, 3000) * US)))
        out.append((1, pick(rng, mode, "lead") * US * scale))
        if last is not None and w == last:
            out.append((0, pick(rng, mode, "rsp") * US * scale))
        else:
            out.append((0, pick(rng, mode, "lsp") * US * scale))
            for b in range(15, -1, -1):
                out.append((1, pick(rng, mode, "mark") * US * scale))
                out.append((0, pick(rng, mode, "one" if w >> b & 1 else "zero") * US * scale))
        out.append((1, pick(rng, mode, "mark") * US * scale))
        last = w
    out.append((0, 200000))
    return out


def run(img, wave, clock=(1, 1)):
    t, gl = 0, []
    for lvl, dur in wave:
        n = max(1, round(dur))
        if lvl == 0:
            gl.append(Glitch(0, t, n, 0))
        t += n
    s = System([EngineSpec(img, Role.P1, clock=clock), EngineSpec(img, Role.MON, clock=clock)], glitches=gl)
    return s.run(t + 1000)


def main():
    img = compile_desc(attempt.build())
    rng = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 5)
    bad = 0
    for trial in range(int(sys.argv[2]) if len(sys.argv) > 2 else 12):
        words = []
        for _ in range(6):
            words.append(words[-1] if words and rng.random() < 0.4 else rng.choice([0, 0xFFFF, rng.randrange(65536)]))
        mode = ["min", "max", "nom", "corner", "rand", "rand"][trial % 6]
        for scale, clock in ((1.0, (1, 1)), (1.0, off_by(20000)), (0.98, (1, 1)), (1.02, (1, 1))):
            wave = waveform(words, mode, rng, scale=scale)
            t = run(img, wave, clock)
            print(f"trial {trial} {mode} scale {scale} clock {clock}: rx {t.engines[0].rx == words} "
                  f"mon {t.engines[1].rx == words}", flush=True)
            for i, r in enumerate((Role.P1, Role.MON)):
                et = t.engines[i]
                v = sorted({ev.kind for ev in et.violations})
                if et.rx != words or v:
                    bad += 1
                    print(f"FAIL trial {trial} {mode} scale {scale} clock {clock} {r.name}: rx {[hex(x) for x in et.rx]} "
                          f"want {[hex(x) for x in words]} viol {v}")
    print("failures:", bad)


if __name__ == "__main__":
    main()
