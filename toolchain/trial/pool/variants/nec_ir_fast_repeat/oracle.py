"""Oracle for nec_ir_fast_repeat.

NEC-style pulse-distance coding on a demodulated line, changed: active high (idle low), every
time about 1/5 of NEC's (1.8 ms leader), one 16-bit word MSB first with no address or inverted
copy, and a short repeat code that the sender must use whenever a word equals the one before.
"""
import bisect
import random

SOURCES = (
    "Invented variant of the NEC infrared protocol (NEC uPD6121 / pulse-distance coding with "
    "leader, data and repeat code), demodulated (no carrier), active high, shortened timings, "
    "16 data bits MSB first. Spec: card.md in this folder."
)

LINE = "ir"
IDLE = 0
BITS = 16

# (min, nominal, max) in ns, sender limits on the wire
LEAD_MARK = (1_650_000, 1_800_000, 1_950_000)
LEAD_SPACE = (800_000, 900_000, 1_000_000)      # before data
REP_SPACE = (380_000, 450_000, 520_000)         # before a repeat's stop mark
MARK = (120_000, 150_000, 180_000)              # bit marks and stop mark
SPACE0 = (120_000, 150_000, 180_000)
SPACE1 = (390_000, 450_000, 510_000)
GAP_MIN = 2_000_000                             # low after a stop mark

# receiver classification thresholds, ns
LEADER_MIN = 1_000_000                          # a mark this long is a leader
SHORT_MARK = (60_000, 400_000)
LEAD_SPACE_DATA = (650_000, 1_500_000)
LEAD_SPACE_REP = (250_000, 650_000)
BIT_SPLIT = 300_000                             # space below: 0; from here to END_SPACE: 1
END_SPACE = 1_000_000

PROFILES = {
    "nominal": dict(lead_mark=1_800_000, lead_space=900_000, rep_space=450_000, mark=150_000,
                    space0=150_000, space1=450_000, gap=2_500_000, jitter_ns=0),
    "fast_limit": dict(lead_mark=1_650_000, lead_space=800_000, rep_space=380_000, mark=120_000,
                       space0=120_000, space1=390_000, gap=2_000_000, jitter_ns=10_000),
    "slow_limit": dict(lead_mark=1_950_000, lead_space=1_000_000, rep_space=520_000,
                       mark=180_000, space0=180_000, space1=510_000, gap=3_000_000,
                       jitter_ns=10_000),
    # an IR receiver module stretches marks and shortens spaces by ~25 us
    "ir_module_like": dict(lead_mark=1_825_000, lead_space=875_000, rep_space=425_000,
                           mark=175_000, space0=125_000, space1=425_000, gap=2_800_000,
                           jitter_ns=5_000),
}

_LIMITS = dict(lead_mark=LEAD_MARK, lead_space=LEAD_SPACE, rep_space=REP_SPACE, mark=MARK,
               space0=SPACE0, space1=SPACE1, gap=(GAP_MIN, GAP_MIN, 1e12))


# ---------------------------------------------------------------- helpers

def _norm(seq, idle):
    clean = []
    try:
        items = list(seq or [])
    except TypeError:
        items = []
    for item in items:
        try:
            t = int(item[0])
            lv = 1 if item[1] else 0
        except Exception:
            continue
        clean.append((max(t, 0), lv))
    clean.sort(key=lambda x: x[0])
    ticks, levels = [0], [idle]
    for t, lv in clean:
        if t == ticks[-1]:
            levels[-1] = lv
            if len(levels) > 1 and levels[-1] == levels[-2]:
                ticks.pop()
                levels.pop()
        elif lv != levels[-1]:
            ticks.append(t)
            levels.append(lv)
    return ticks, levels


class _Wire:
    def __init__(self, idle, clock_hz):
        self.ev = [(0, idle)]
        self.level = idle
        self.k = clock_hz / 1e9

    def set(self, t_ns, level):
        if level == self.level:
            return
        tick = max(int(round(t_ns * self.k)), self.ev[-1][0] + 1)
        self.ev.append((tick, level))
        self.level = level


def _profile(profile):
    return dict(profile) if isinstance(profile, dict) else dict(PROFILES[profile])


# ---------------------------------------------------------------- waveform

def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None, force_full=False):
    """frames: 16-bit words. A word equal to the one before goes out as a repeat code (unless
    force_full, which plants the sender violation of a full frame instead). A frame given as
    ("repeat",) sends a repeat code whatever came before."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0

    def j(key):
        nominal = p[key]
        lo, _, hi = _LIMITS[key]
        v = nominal + (rng.uniform(-jit, jit) if jit else 0.0)
        return min(max(v, min(lo, nominal)), max(hi, nominal))

    w = _Wire(IDLE, clock_hz)
    t = 1_000_000.0
    prev = None
    for fr in frames:
        repeat = isinstance(fr, tuple) and fr and fr[0] == "repeat"
        word = None if repeat else int(fr) & 0xFFFF
        if word is not None and word == prev and not force_full:
            repeat = True
        w.set(t, 1)
        t += j("lead_mark")
        w.set(t, 0)
        if repeat:
            t += j("rep_space")
        else:
            t += j("lead_space")
            for b in range(BITS):
                w.set(t, 1)
                t += j("mark")
                w.set(t, 0)
                t += j("space1") if (word >> (BITS - 1 - b)) & 1 else j("space0")
            prev = word
        w.set(t, 1)
        t += j("mark")
        w.set(t, 0)
        t += j("gap")
    return {LINE: w.ev}


# ---------------------------------------------------------------- decode

def decode(edges, clock_hz=40_000_000, **options):
    """Return ([word, ...], violations); a repeat code decodes to the last full frame's word."""
    viol = []
    k = clock_hz / 1e9
    slack = 1.0
    ns = lambda v: v * k
    ticks, levels = _norm((edges or {}).get(LINE, []), IDLE)
    if levels[0] != IDLE:
        viol.append((0, "line not idle low at start"))
    marks = []
    for i in range(len(ticks)):
        if levels[i] == 1:
            marks.append((ticks[i], ticks[i + 1] if i + 1 < len(ticks) else None))
    if marks and marks[-1][1] is None:
        viol.append((marks[-1][0], "line high at end of wire"))
        marks.pop()

    def space_after(i):
        return marks[i + 1][0] - marks[i][1] if i + 1 < len(marks) else float("inf")

    def legal(width, lim):
        return ns(lim[0]) - slack <= width <= ns(lim[2]) + slack

    def short_mark(i):
        width = marks[i][1] - marks[i][0]
        if not ns(SHORT_MARK[0]) <= width < ns(SHORT_MARK[1]):
            return False
        if not legal(width, MARK):
            viol.append((marks[i][0], "mark outside 120-180 us"))
        return True

    frames = []
    last = None
    i = 0
    while i < len(marks):
        r, f = marks[i]
        width = f - r
        if width < ns(LEADER_MIN):
            viol.append((r, "mark outside a frame"))
            i += 1
            continue
        if not legal(width, LEAD_MARK):
            viol.append((r, "leader mark outside 1.65-1.95 ms"))
        s = space_after(i)
        if ns(LEAD_SPACE_DATA[0]) <= s < ns(LEAD_SPACE_DATA[1]):
            if not legal(s, LEAD_SPACE):
                viol.append((f, "leader space outside 0.8-1.0 ms"))
            word, j = 0, i + 1
            ok = True
            for b in range(BITS):
                if j >= len(marks) or not short_mark(j):
                    viol.append((marks[j][0] if j < len(marks) else f,
                                 "frame broken after %d bits" % b))
                    ok = False
                    break
                sp = space_after(j)
                if sp < ns(BIT_SPLIT):
                    if not legal(sp, SPACE0):
                        viol.append((marks[j][1], "0 space outside 120-180 us"))
                    word = word << 1
                elif sp < ns(END_SPACE):
                    if not legal(sp, SPACE1):
                        viol.append((marks[j][1], "1 space outside 390-510 us"))
                    word = (word << 1) | 1
                else:
                    viol.append((marks[j][1], "frame broken after %d bits" % b))
                    ok = False
                    j += 1                      # this mark is used up; resume after it
                    break
                j += 1
            if ok and (j >= len(marks) or not short_mark(j)):
                viol.append((marks[j][0] if j < len(marks) else f, "no stop mark"))
                ok = False
            if not ok:
                i = max(j, i + 1)
                continue
            if space_after(j) < ns(GAP_MIN) - slack:
                viol.append((marks[j][1], "less than 2 ms low after a stop mark"))
            if word == last:
                viol.append((r, "full frame repeats the previous word (repeat code required)"))
            frames.append(word)
            last = word
            i = j + 1
        elif ns(LEAD_SPACE_REP[0]) <= s < ns(LEAD_SPACE_REP[1]):
            if not legal(s, REP_SPACE):
                viol.append((f, "repeat space outside 380-520 us"))
            if i + 1 >= len(marks) or not short_mark(i + 1):
                viol.append((f, "repeat code without its stop mark"))
                i += 1
                continue
            if space_after(i + 1) < ns(GAP_MIN) - slack:
                viol.append((marks[i + 1][1], "less than 2 ms low after a stop mark"))
            if last is None:
                viol.append((r, "repeat code with no full frame before it"))
            else:
                frames.append(last)
            i += 2
        else:
            viol.append((f, "space after leader is neither data nor repeat"))
            i += 1
    return frames, viol


# ---------------------------------------------------------------- self-test

def _fires(viol, text):
    return any(text in m for _, m in viol)


def self_test():
    rng = random.Random(3)
    base = [0x1234, 0x1234, 0x1234, 0xFFFF, 0x0000, 0x0000, 0x8001, 0x7FFE]
    base += [rng.randrange(65536) for _ in range(3)]
    n = 0
    for name in PROFILES:
        for seed in [None, 1, 2, 3, 4, 5]:
            got = decode(waveform(base, name, rng_seed=seed))
            assert got == (base, []), (name, seed, got)
            n += 1
    got = decode(waveform(base, "slow_limit", clock_hz=50_000_000, rng_seed=2), 50_000_000)
    assert got == (base, []), got

    def planted(frames=(0xA5C3, 0xA5C3, 0x0F0F), **chg):
        return decode(waveform(list(frames), dict(PROFILES["nominal"], **chg)))[1]

    assert _fires(planted(lead_mark=1_500_000), "leader mark")
    assert _fires(planted(lead_mark=2_100_000), "leader mark")
    assert _fires(planted(lead_space=700_000), "leader space")
    assert _fires(planted(rep_space=560_000), "repeat space")
    assert _fires(planted(mark=100_000), "mark outside 120-180")
    assert _fires(planted(mark=200_000), "mark outside 120-180")
    assert _fires(planted(space0=200_000), "0 space")
    assert _fires(planted(space1=550_000), "1 space")
    assert _fires(planted(space1=360_000), "1 space")
    assert _fires(planted(gap=1_500_000), "less than 2 ms")
    f, v = decode(waveform([0x1111, 0x1111], "nominal", force_full=True))
    assert f == [0x1111, 0x1111] and _fires(v, "repeat code required"), v
    f, v = decode(waveform([("repeat",), 0x2222], "nominal"))
    assert f == [0x2222] and _fires(v, "no full frame before it"), v

    ev = waveform([0x00FF], "nominal")[LINE]
    # cut after the 10th bit mark: its space never ends, so 9 bits arrived
    cut = ev[:1 + 2 + 2 * 10]
    f, v = decode({LINE: cut})
    assert f == [] and _fires(v, "frame broken after 9 bits") and len(v) == 1, v
    # stop mark 800 us long instead of 150 us
    f, v = decode({LINE: ev[:-1] + [(ev[-1][0] + 32000, 0)]})
    assert f == [] and _fires(v, "no stop mark"), v
    # stop mark missing: the 16th bit's space never ends
    f, v = decode({LINE: ev[:-2]})
    assert f == [] and _fires(v, "frame broken after 15 bits"), v
    # a lone short mark
    assert _fires(decode({LINE: [(0, 0), (4000, 1), (10000, 0)]})[1], "mark outside a frame")
    # leader then a 2 ms space
    assert _fires(decode({LINE: [(0, 0), (4000, 1), (76000, 0), (156000, 1), (162000, 0)]})[1],
                  "neither data nor repeat")
    assert _fires(decode({LINE: ev + [(ev[-1][0] + 4000, 1)]})[1], "high at end")
    assert _fires(decode({LINE: [(0, 1), (10, 0)]})[1], "not idle low")

    for i in range(300):
        r = random.Random(i)
        evs = [(r.randrange(-5, 2_000_000), r.choice([0, 1, 2, None]))
               for _ in range(r.randrange(80))]
        decode({LINE: evs}, clock_hz=r.choice([40_000_000, 39_200_000, 40_800_000]))
        decode({"x": evs})
    decode({LINE: [("x", 1), (5,), None]})
    print("nec_ir_fast_repeat oracle: %d clean decodes and every planted violation fired" % n)
    print("self-test passed")


if __name__ == "__main__":
    self_test()
