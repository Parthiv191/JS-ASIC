"""The monitor (and, with --dev, the device) against generated waveforms: the card's ranges."""
import random
import sys
sys.path.insert(0, ".")

import attempt
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System

US = 40


def wave(frames, p, rng):
    """frames: [(cmd, reply or None)]. p: timing dict (us). Returns lows [(start, len)] in ticks."""
    lows = []
    t = 400 + int(p["first"] * US)

    def pick(v):
        return v(rng) if callable(v) else v

    for cmd, reply in frames:
        a = pick(p["att"]) * US
        lows.append((t, int(a)))
        t += int(a) + int(pick(p["sync"]) * US)
        for b in range(8):
            bit = cmd >> (7 - b) & 1
            low = pick(p["h1"] if bit else p["h0"]) * US
            lows.append((t, int(low)))
            t += int(pick(p["hcell"]) * US)
        low = pick(p["hstop"]) * US
        lows.append((t, int(low)))
        t += int(low)
        if reply is not None:
            t += int(pick(p["s2s"]) * US)
            bits = [1] + [reply >> (15 - k) & 1 for k in range(16)] + [0]
            for k, bit in enumerate(bits):
                if k == 17:
                    low = pick(p["dstop"]) * US
                    lows.append((t, int(low)))
                    t += int(low)
                else:
                    low = pick(p["d1"] if bit else p["d0"]) * US
                    lows.append((t, int(low)))
                    t += int(pick(p["dcell"]) * US)
        t += int(pick(p["gap"]) * US)
    return lows, t


def u(a, b):
    return lambda rng: rng.uniform(a, b)


NOMINAL = dict(first=1000, att=800, sync=65, h1=35, h0=65, hcell=100, hstop=65, s2s=200, d1=35, d0=65,
               dcell=100, dstop=65, gap=1000)
PROFILES = {
    "nominal": NOMINAL,
    "short": dict(NOMINAL, att=776, sync=63, h1=32, h0=62, hcell=97, hstop=62, s2s=140, d1=30, d0=60, dcell=95,
                  dstop=60, gap=2000),
    "long": dict(NOMINAL, att=824, sync=67, h1=38, h0=68, hcell=103, hstop=68, s2s=260, d1=40, d0=70, dcell=105,
                 dstop=70, gap=2000),
    "late_dev": dict(NOMINAL, hstop=68, s2s=260, d1=40, d0=60, dcell=105, gap=1990),
    "early_dev": dict(NOMINAL, hstop=62, s2s=140, d1=30, d0=70, dcell=95, gap=1990),
    "jitter": dict(NOMINAL, att=u(776, 824), sync=u(63, 67), h1=u(32, 38), h0=u(62, 68), hcell=u(97, 103),
                   hstop=u(62, 68), s2s=u(140, 260), d1=u(30, 40), d0=u(60, 70), dcell=u(95, 105),
                   dstop=u(60, 70), gap=u(1300, 2000)),
}


def run_mon(img, frames, p, seed=7, roles=(Role.MON,)):
    rng = random.Random(seed)
    lows, end = wave(frames, p, rng)
    gl = [Glitch(0, s, n, 0) for s, n in lows]
    s = System([EngineSpec(img, r) for r in roles], glitches=gl)
    t = s.run(end + 200_000)
    return t


def want_mon(frames):
    out = []
    for c, r in frames:
        out.append(c)
        if r is not None:
            out.append(r)
    return out


if __name__ == "__main__":
    img = compile_desc(attempt.build())
    rng = random.Random(3)
    cmds = [0x2C, 0x3C, 0x2F, 0x2D, 0x5C, 0x2E, 0x2C, 0x1C, 0x7F, 0x2C, 0x2D]
    frames = [(c, rng.randrange(65536) if c & 0xFC == 0x2C else None) for c in cmds]
    names = sys.argv[1:] or list(PROFILES)
    for name in names:
        p = PROFILES[name]
        t = run_mon(img, frames, p)
        e = t.engines[0]
        ok = e.rx == want_mon(frames) and not e.violations
        print(name, "OK" if ok else "FAIL", "" if ok else
              f"got {[hex(x) for x in e.rx]} want {[hex(x) for x in want_mon(frames)]} viol {sorted({v.kind for v in e.violations})}")
