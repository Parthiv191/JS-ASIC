"""Local checks: every role at once (nominal and each one 2 % slow), the wire against the card's
timing, and the monitor against independently generated waveforms."""
import random
import sys
sys.path.insert(0, ".")

import attempt
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import off_by

ALL = (Role.P0, Role.P1, Role.MON)


def expect(cmds, replies):
    host, dev, mon = [], [], []
    it = iter(replies)
    for c in cmds:
        if c >> 4 == 2:
            dev.append(c)
        mon.append(c)
        if c & 0xFC == 0x2C:
            r = next(it)
            host.append(r)
            mon.append(r)
    return host, dev, mon


def decode(edges, start=0):
    """The card's timing on one wire: (frames, problems). edges: ticks, alternating from a fall."""
    probs, frames = [], []
    pulses = [(edges[i], edges[i + 1] if i + 1 < len(edges) else None) for i in range(0, len(edges), 2)]
    i, last_rel = 0, start
    first = True

    def chk(name, v, lo, hi):
        if not lo <= v <= hi:
            probs.append(f"{name} {v} not in [{lo},{hi}] (t={t0})")

    while i < len(pulses):
        t0, t1 = pulses[i]
        if t1 is None:
            probs.append(f"line left low at {t0}")
            break
        chk("attention low", t1 - t0, 31040, 32960)
        if first:
            chk("first attention start", t0 - start, 0, 80000)
        else:
            chk("attention start after release", t0 - last_rel, 16000, 80000)
        first = False
        if i + 10 > len(pulses):
            probs.append(f"cut short at {t0}")
            break
        prev_rise = t1
        cmd = 0
        prev_fall = None
        for b in range(8):
            f, r = pulses[i + 1 + b]
            t0 = f
            if b == 0:
                chk("sync", f - prev_rise, 2520, 2680)
            else:
                chk("host cell", f - prev_fall, 3880, 4120)
            low = r - f
            if 1280 <= low <= 1520:
                bit = 1
            elif 2480 <= low <= 2720:
                bit = 0
            else:
                probs.append(f"host bit low {low} (t={f})")
                bit = 1 if low < 2000 else 0
            cmd = cmd << 1 | bit
            prev_fall = f
        f, r = pulses[i + 9]
        t0 = f
        chk("stop cell", f - prev_fall, 3880, 4120)
        chk("stop low", r - f, 2480, 2720)
        stop_end = r
        i += 10
        reply = None
        if i < len(pulses) and pulses[i][0] - stop_end < 12000:
            t0 = pulses[i][0]
            chk("stop-to-start", pulses[i][0] - stop_end, 5600, 10400)
            if i + 18 > len(pulses):
                probs.append("reply cut short")
                break
            word = 0
            prev_fall = None
            for b in range(18):
                f, r = pulses[i + b]
                t0 = f
                if prev_fall is not None:
                    chk("dev cell", f - prev_fall, 3800, 4200)
                low = r - f
                if 1200 <= low <= 1600:
                    bit = 1
                elif 2400 <= low <= 2800:
                    bit = 0
                else:
                    probs.append(f"dev bit {b} low {low} (t={f})")
                    bit = 1 if low < 2000 else 0
                if b == 0 and bit != 1:
                    probs.append("start bit not 1")
                if b == 17 and bit != 0:
                    probs.append("reply stop bit not 0")
                if 1 <= b <= 16:
                    word = word << 1 | bit
                prev_fall = f
            reply = word
            last_rel = pulses[i + 17][1]
            i += 18
        else:
            last_rel = stop_end
        frames.append((cmd, reply))
    return frames, probs


def run(img, cmds, replies, slow=None, ticks=None, phases=None):
    specs = [EngineSpec(img, r, clock=off_by(20000) if i == slow else (1, 1),
                        phase=(phases or {}).get(i, 0)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(0, cmds)
    s.host_push(1, replies)
    return s.run(ticks or 600_000 * (len(cmds) + 1))


def roles(img, cmds, replies, phases=None):
    ok = True
    want = expect(cmds, replies)
    for slow in (None, 0, 1, 2):
        t = run(img, cmds, replies, slow, phases=phases)
        for i in range(3):
            e = t.engines[i]
            if e.rx != want[i]:
                print(f"slow={slow} {ALL[i].name} pushed {[hex(x) for x in e.rx]}, want {[hex(x) for x in want[i]]}")
                ok = False
            if e.violations:
                print(f"slow={slow} {ALL[i].name} violations {sorted({v.kind for v in e.violations})}")
                ok = False
        if t.engines[0].tx_left or t.engines[1].tx_left:
            print(f"slow={slow} tx_left {t.engines[0].tx_left} {t.engines[1].tx_left}")
            ok = False
        if slow is None:
            frames, probs = decode(t.wire_edges[0], start=4)
            wantf = [(c, next(iter([None]))) for c in cmds]
            it = iter(replies)
            wantf = [(c, next(it) if c & 0xFC == 0x2C else None) for c in cmds]
            if frames != wantf:
                print("decoded", frames, "want", wantf)
                ok = False
            if probs:
                print("wire problems:", probs[:10])
                ok = False
    return ok


if __name__ == "__main__":
    img = compile_desc(attempt.build())
    print(len(img.words), "words")
    rng = random.Random(1)
    cmds = [0x2C, 0x3C, 0x2F, 0x2D, 0x5C, 0x2E, 0x2C, 0x1C, 0x7F, 0x2C]
    replies = [rng.randrange(65536) for c in cmds if c & 0xFC == 0x2C]
    replies[0] = 0xFFFF
    replies[1] = 0x0000
    print("roles ok" if roles(img, cmds, replies) else "roles FAIL")
