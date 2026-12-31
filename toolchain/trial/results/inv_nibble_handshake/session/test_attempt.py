"""Local checks for attempt.py: roles (as trial.check_roles), a wire decoder of my own, and
recorded fast/slow sources replayed into the monitor (as trial.check_from_oracle)."""
import random
import sys
import time

sys.path.insert(0, ".")
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, System
from emu.trial import off_by, glitches, wire, OFFSET

import attempt

ALL = (Role.P0, Role.P1, Role.MON)
LINES = ["d0", "d1", "d2", "d3", "fst", "stb", "ack"]


def decode(waves):
    """waves: name -> [(t, level)] changes. Returns (words, problems)."""
    ev = sorted(((t, n, lv) for n, ch in waves.items() for t, lv in ch[1:]),
                key=lambda e: (e[0], 0 if e[1] == "stb" and e[2] == 0 else 1, e[1]))
    lv = {n: ch[0][1] for n, ch in waves.items()}
    last_data = 0
    probs, words, nib, cur, at_rise = [], [], 0, None, None
    for t, n, v in ev:
        if n in ("d0", "d1", "d2", "d3", "fst"):
            if lv["stb"] == 1:
                probs.append(f"{t}: {n} changed with stb high")
            last_data = t
        elif n == "stb":
            if v == 1:
                if lv["ack"]:
                    probs.append(f"{t}: stb rose with ack high")
                if t - last_data < 40:
                    probs.append(f"{t}: setup {t - last_data}")
                at_rise = dict(lv)
            else:
                if not lv["ack"]:
                    probs.append(f"{t}: stb fell with ack low")
        elif n == "ack":
            if v == 1:
                if not lv["stb"]:
                    probs.append(f"{t}: ack rose with stb low")
                else:
                    x = at_rise
                    val = x["d3"] * 8 + x["d2"] * 4 + x["d1"] * 2 + x["d0"]
                    if x["fst"]:
                        cur, nib = val, 1
                    elif cur is not None:
                        cur, nib = cur * 16 + val, nib + 1
                    if nib == 4:
                        words.append(cur)
                        cur, nib = None, 0
            else:
                if lv["stb"]:
                    probs.append(f"{t}: ack fell with stb high")
        lv[n] = v
    return words, probs


def run_roles(desc, words, slow=None, max_ticks=None):
    img = compile_desc(desc)
    specs = [EngineSpec(img, r, clock=off_by(20000) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(0, words)
    return img, s.run(max_ticks or (len(words) * 2500 + 5000))


def check_roles(words):
    desc = attempt.build()
    ok = True
    for slow in (None, 0, 1, 2):
        img, t = run_roles(desc, words, slow)
        for i in ALL:
            et = t.engines[i]
            want = [] if i == Role.P0 else words
            if et.rx != want or et.violations:
                ok = False
                print(f"slow={slow} {i.name}: rx={[hex(x) for x in et.rx]} viol={et.violations}")
        if t.engines[0].tx_left:
            ok = False
            print(f"slow={slow}: tx_left {t.engines[0].tx_left}")
        if slow is None:
            w = wire(t, img, {n: n for n in LINES})
            got, probs = decode(w)
            if got != words or probs:
                ok = False
                print("decode:", [hex(x) for x in got], probs[:10])
            e = t.wire_edges[img.lines.index(next(l for l in img.lines if l.name == "stb"))] if False else None
    print("roles", "OK" if ok else "FAIL")
    return ok


def oracle_wave(words, setup=40, sresp=2, kresp=2, data_at_fall=True, rng=None, start=100):
    """A source + sink pair: changes per line. sresp/kresp: callables or ints (cycles)."""
    f = lambda x: x() if callable(x) else x  # noqa: E731
    ch = {n: [(0, 0)] for n in LINES}
    lv = {n: 0 for n in LINES}
    t = start

    def set_(n, v, tt):
        if lv[n] != v:
            ch[n].append((tt, v))
            lv[n] = v
    last_change = -10**9
    pending = None
    for w in words:
        for k in range(4):
            nib = (w >> (12 - 4 * k)) & 0xF
            vals = {"d0": nib & 1, "d1": nib >> 1 & 1, "d2": nib >> 2 & 1, "d3": nib >> 3 & 1, "fst": int(k == 0)}
            # data set at t (after stb fell, maybe before ack fell)
            if any(lv[n] != v for n, v in vals.items()):
                for n, v in vals.items():
                    set_(n, v, t)
                last_change = t
            t_ackdown = pending if pending is not None else t
            t_rise = max(last_change + f(setup), t_ackdown + f(sresp))
            set_("stb", 1, t_rise)
            t_ack = t_rise + f(kresp)
            set_("ack", 1, t_ack)
            t_fall = t_ack + f(sresp)
            set_("stb", 0, t_fall)
            pending = t_fall + f(kresp)
            set_("ack", 0, pending)
            t = t_fall if data_at_fall else pending + f(sresp)
    return ch


def check_monitor(words, **kw):
    desc = attempt.build()
    img = compile_desc(desc)
    waves = oracle_wave(words, **kw)
    end = max(c[-1][0] for c in waves.values()) + OFFSET
    got, probs = decode(waves)
    assert got == words and not probs, (got, probs)
    gl = glitches(waves, img, {n: n for n in LINES}, 10 * end + 2000)
    s = System([EngineSpec(img, Role.MON)], glitches=gl)
    t = s.run(end + 2000)
    et = t.engines[0]
    ok = et.rx == words and not et.violations
    print("monitor", kw if not kw.get("rng") else "", "OK" if ok else f"FAIL rx={[hex(x) for x in et.rx][:8]} viol={et.violations}")
    return ok


if __name__ == "__main__":
    rng = random.Random(1)
    words = [0xBEEF, 0x0000, 0xFFFF, 0x1234, 0x1111, 0x8421] + [rng.randrange(65536) for _ in range(14)]
    t0 = time.time()
    check_roles(words)
    print(f"{time.time() - t0:.1f}s")
    check_monitor(words)
    check_monitor(words, setup=40, sresp=2, kresp=2, data_at_fall=True)
    check_monitor(words, setup=41, sresp=3, kresp=3, data_at_fall=False)
    check_monitor(words, setup=60, sresp=40, kresp=400)
    check_monitor(words, setup=40, sresp=2, kresp=36000)
    check_monitor(words, setup=40, sresp=36000, kresp=2)
    r = random.Random(5)
    check_monitor(words, setup=lambda: r.randint(40, 200), sresp=lambda: r.randint(2, 300), kresp=lambda: r.randint(2, 300), rng=1)
