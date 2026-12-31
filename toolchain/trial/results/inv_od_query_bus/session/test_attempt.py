import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, System
from emu.trial import off_by, violations
import attempt

ALL = (Role.P0, Role.P1, Role.MON)


def run(req, rep, slow=None, ppm=20000, ticks=2_000_000):
    img = compile_desc(attempt.build())
    specs = [EngineSpec(img, r, clock=off_by(ppm) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(Role.P0, list(req))
    s.host_push(Role.P1, list(rep))
    return img, s.run(ticks)


def pulses(t, line=0):
    e = t.wire_edges[line]
    lows = [(e[i], e[i + 1] - e[i]) for i in range(0, len(e) - 1, 2)]
    highs = [e[i + 1] - e[i] for i in range(1, len(e) - 1, 2)]
    return lows, highs


def main():
    rng = random.Random(1)
    n = 4
    req = [rng.randrange(65536) for _ in range(n)]
    req[0] = 0xA55A
    rep = [rng.randrange(65536) for _ in range(n)]
    rep[0] = 0xFFFF
    mon = [w for p in zip(req, rep) for w in p]
    ok = True
    for slow, what in ((None, "nominal"), (0, "host slow"), (1, "dev slow"), (2, "mon slow")):
        img, t = run(req, rep, slow)
        want = {0: rep, 1: req, 2: mon}
        for i in range(3):
            et = t.engines[i]
            bad = et.rx != want[i] or violations(et) or (i < 2 and et.tx_left)
            if bad:
                ok = False
            print(what, ALL[i].name, "OK" if not bad else f"BAD rx={[hex(x) for x in et.rx]} want={[hex(x) for x in want[i]]} viol={violations(et)} left={et.tx_left}")
        if slow is None:
            lows, highs = pulses(t)
            print("words", len(img.words), "quiescent", t.quiescent, "ticks", t.ticks)
            print("low widths", sorted(set(w for _, w in lows)))
            print("high widths", sorted(set(highs)))
    print("ALL OK" if ok else "FAIL")


if __name__ == "__main__":
    main()
