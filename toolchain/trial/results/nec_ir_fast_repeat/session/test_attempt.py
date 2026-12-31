import random
import sys

sys.path.insert(0, ".")
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import off_by
import attempt

ALL = (Role.P0, Role.P1, Role.MON)


def expect(words):
    return list(words)   # every word comes out once, repeat or not


def run(img, words, slow=None, ppm=20000, max_ticks=20_000_000):
    specs = [EngineSpec(img, r, clock=off_by(ppm) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(0, words)
    return s.run(max_ticks)


def wire_runs(t, idx=0, start=4):
    edges = [e for e in t.wire_edges[idx] if e > start]
    lvl, prev, out = 0, start, []
    for e in edges:
        out.append((lvl, e - prev))
        lvl ^= 1
        prev = e
    return out


def decode(runs):
    """Strict decoder against the card's Legal (sender) column; returns words, problems."""
    us = lambda c: c / 40
    words, probs, last = [], [], None
    i = 0
    # runs alternate low, high, ...
    while i < len(runs):
        lvl, dur = runs[i]
        if lvl == 1:
            if not 1650 <= us(dur) <= 1950:
                probs.append(f"leader mark {us(dur)}")
            gap_before = runs[i - 1][1] if i > 0 else None
            if gap_before is not None and len(words) and us(gap_before) < 2000:
                probs.append(f"gap {us(gap_before)}")
            sp = us(runs[i + 1][1])
            if 380 <= sp <= 520:
                m = us(runs[i + 2][1])
                if not 120 <= m <= 180:
                    probs.append(f"stop mark {m}")
                words.append(("R", last))
                i += 3
                continue
            if not 800 <= sp <= 1000:
                probs.append(f"leader space {sp}")
            w = 0
            j = i + 2
            for b in range(16):
                m, s = us(runs[j][1]), us(runs[j + 1][1])
                if not 120 <= m <= 180:
                    probs.append(f"bit mark {m}")
                if 120 <= s <= 180:
                    bit = 0
                elif 390 <= s <= 510:
                    bit = 1
                else:
                    probs.append(f"bit space {s}")
                    bit = 1 if s > 300 else 0
                w = (w << 1) | bit
                j += 2
            m = us(runs[j][1])
            if not 120 <= m <= 180:
                probs.append(f"stop mark {m}")
            words.append(("F", w))
            last = w
            i = j + 1
        else:
            i += 1
    return words, probs


def main():
    img = compile_desc(attempt.build())
    print("compiled", len(img.words), "words")
    rng = random.Random(1)
    words = [0x8001, 0x8001, 0x8001, 0x1234, 0x0000, 0x0000, 0xFFFF, 0xFFFF, 0x1234, 0xA5A5, 0xA5A5]
    words += [rng.choice([0, 0xFFFF, rng.randrange(65536)]) for _ in range(6)]
    words += [words[-1]]
    for slow in (None, 0, 1, 2):
        t = run(img, words, slow)
        for i, r in enumerate(ALL):
            et = t.engines[i]
            want = [] if r == Role.P0 else expect(words)
            ok = et.rx == want
            v = sorted({ev.kind for ev in et.violations})
            print(f"slow={slow} {r.name}: rx ok={ok} viol={v} tx_left={et.tx_left}")
            if not ok:
                print("   got ", [hex(x) for x in et.rx])
                print("   want", [hex(x) for x in want])
        if slow in (None, 0):
            got, probs = decode(wire_runs(t))
            kinds = [k for k, _ in got]
            exp_kinds = ["F" if i == 0 or words[i] != words[i - 1] else "R" for i in range(len(words))]
            print("  wire frames:", "".join(kinds), "expected", "".join(exp_kinds), "match", kinds == exp_kinds)
            print("  wire words ok:", [w for _, w in got] == words, "problems:", probs[:5])
            print("  quiescent", t.quiescent, "ticks", t.ticks)
    if "-v" in sys.argv:
        t = run(img, words[:3])
        print(sorted(set((l, d) for l, d in wire_runs(t))))


if __name__ == "__main__":
    main()
