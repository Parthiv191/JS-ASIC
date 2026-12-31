"""Oracle for onewire_dibit_slots.

A 1-Wire-style open-drain line, changed so that each time slot carries two bits in the width of
its low pulse (four widths), a word is 16 bits in 8 slots, most significant pair first, and
each word starts with a reset pulse that no slave answers.
"""
import bisect
import random

SOURCES = (
    "Invented variant of 1-Wire (Maxim/Analog Devices AN126 '1-Wire Communication Through "
    "Software', standard-speed reset and write slots): no presence pulse, 16-bit words, and two "
    "bits per slot coded in one of four low-pulse widths. Spec: card.md in this folder."
)

LINE = "dq"
IDLE = 1
SLOTS = 8

# ns
RESET_MIN, RESET_NOM, RESET_MAX = 200_000, 240_000, 300_000
RECOV_MIN, RECOV_MAX = 50_000, 100_000          # reset release -> first slot
SYM_NOM = (6_000, 16_000, 26_000, 36_000)       # low width of symbols 0..3
SYM_TOL = 2_000
SYM_EDGES = (11_000, 21_000, 31_000)            # receiver thresholds
SLOT_MAX_LOW = 41_000                           # below: a slot; 100 us and up: a reset
RESET_DETECT = 100_000
HIGH_MIN, HIGH_MAX = 12_000, 60_000             # high between slots of a word
END_HIGH_MIN = 20_000                           # high after slot 8 before the next reset

PROFILES = {
    # reset_ns, recov_ns: reset low and high after it; low_offset_ns: added to every slot's
    # nominal low; period_ns (slot fall to next fall) or high_ns (fixed high between slots);
    # end_ns: high after slot 8 before the next reset; jitter_ns per pulse.
    "nominal": dict(reset_ns=240_000, recov_ns=60_000, low_offset_ns=0, period_ns=50_000,
                    end_ns=50_000, jitter_ns=0),
    "fast_limit": dict(reset_ns=200_000, recov_ns=50_000, low_offset_ns=-2_000, high_ns=12_000,
                       end_ns=20_000, jitter_ns=300),
    "slow_limit": dict(reset_ns=300_000, recov_ns=100_000, low_offset_ns=2_000, high_ns=60_000,
                       end_ns=100_000, jitter_ns=300),
    "slow_rise_master": dict(reset_ns=250_000, recov_ns=70_000, low_offset_ns=700,
                             period_ns=52_000, end_ns=30_000, jitter_ns=300),
}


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


def symbols(word):
    """The 8 two-bit symbols of a word, in wire order (bits 15-14 first)."""
    return [(word >> (14 - 2 * i)) & 3 for i in range(SLOTS)]


# ---------------------------------------------------------------- waveform

def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: 16-bit words."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0

    def j(nominal, lo, hi):
        v = nominal + (rng.uniform(-jit, jit) if jit else 0.0)
        return min(max(v, min(lo, nominal)), max(hi, nominal))

    w = _Wire(IDLE, clock_hz)
    t = 50_000.0
    for word in frames:
        word = int(word) & 0xFFFF
        w.set(t, 0)
        t += j(p["reset_ns"], RESET_MIN, RESET_MAX)
        w.set(t, 1)
        t += j(p["recov_ns"], RECOV_MIN, RECOV_MAX)
        for i, s in enumerate(symbols(word)):
            nom = SYM_NOM[s]
            low = j(nom + p["low_offset_ns"], nom - SYM_TOL, nom + SYM_TOL)
            w.set(t, 0)
            w.set(t + low, 1)
            if i < SLOTS - 1:
                high = p["high_ns"] if "high_ns" in p else p["period_ns"] - low
                t += low + j(high, HIGH_MIN, HIGH_MAX)
            else:
                t += low + j(p["end_ns"], END_HIGH_MIN, 1e12)
    return {LINE: w.ev}


# ---------------------------------------------------------------- decode

def decode(edges, clock_hz=40_000_000, **options):
    """Return ([word, ...], violations)."""
    viol = []
    k = clock_hz / 1e9
    slack = 1.0
    ns = lambda v: v * k
    ticks, levels = _norm((edges or {}).get(LINE, []), IDLE)
    if levels[0] != IDLE:
        viol.append((0, "line not idle high at start"))
    pulses = []                                   # (fall, rise or None)
    for i in range(len(ticks)):
        if levels[i] == 0:
            pulses.append((ticks[i], ticks[i + 1] if i + 1 < len(ticks) else None))
    frames = []
    syms = None                                   # None: no reset seen yet
    last_rise = None
    after_full = False                            # last thing was slot 8
    for fall, rise in pulses:
        if rise is None:
            viol.append((fall, "line low at end of wire"))
            break
        width = rise - fall
        high = fall - last_rise if last_rise is not None else None
        if width >= ns(RESET_DETECT):
            if not ns(RESET_MIN) - slack <= width <= ns(RESET_MAX) + slack:
                viol.append((fall, "reset low time outside 200-300 us"))
            if syms is not None and 0 < len(syms) < SLOTS:
                viol.append((fall, "reset after only %d slots" % len(syms)))
            if after_full and high is not None and high < ns(END_HIGH_MIN) - slack:
                viol.append((fall, "line high less than 20 us before a reset"))
            syms = []
            after_full = False
        elif width < ns(SLOT_MAX_LOW):
            s = sum(1 for th in SYM_EDGES if width >= ns(th))
            if not ns(SYM_NOM[s] - SYM_TOL) - slack <= width <= ns(SYM_NOM[s] + SYM_TOL) + slack:
                viol.append((fall, "slot low time outside its +-2 us band"))
            if syms is None:
                viol.append((fall, "slot with no reset before it"))
            elif len(syms) >= SLOTS:
                viol.append((fall, "more than 8 slots after a reset"))
                syms = None
                after_full = False
            else:
                if len(syms) == 0:
                    if not ns(RECOV_MIN) - slack <= high <= ns(RECOV_MAX) + slack:
                        viol.append((fall, "reset release to first slot outside 50-100 us"))
                elif not ns(HIGH_MIN) - slack <= high <= ns(HIGH_MAX) + slack:
                    viol.append((fall, "high between slots outside 12-60 us"))
                syms.append(s)
                if len(syms) == SLOTS:
                    word = 0
                    for v in syms:
                        word = (word << 2) | v
                    frames.append(word)
                    after_full = True
        else:
            viol.append((fall, "low pulse of 41-100 us is neither a slot nor a reset"))
            syms = None
            after_full = False
        last_rise = rise
    if syms is not None and 0 < len(syms) < SLOTS:
        viol.append((ticks[-1], "wire ended after only %d slots" % len(syms)))
    return frames, viol


# ---------------------------------------------------------------- self-test

def _fires(viol, text):
    return any(text in m for _, m in viol)


def self_test():
    rng = random.Random(5)
    base = [0x0000, 0xFFFF, 0x1B1B, 0xE4E4, 0x0123, 0xA5C3, 0x8001]
    base += [rng.randrange(65536) for _ in range(6)]
    n = 0
    for name in PROFILES:
        for seed in [None, 1, 2, 3, 4, 5]:
            got = decode(waveform(base, name, rng_seed=seed))
            assert got == (base, []), (name, seed, got)
            n += 1
    got = decode(waveform(base, "slow_limit", clock_hz=50_000_000, rng_seed=2), 50_000_000)
    assert got == (base, []), got

    def planted(frames=(0x1B1B, 0x8001), **chg):
        return decode(waveform(list(frames), dict(PROFILES["nominal"], **chg)))[1]

    assert _fires(planted(reset_ns=150_000), "reset low time")
    assert _fires(planted(reset_ns=350_000), "reset low time")
    assert _fires(planted(recov_ns=30_000), "first slot")
    assert _fires(planted(recov_ns=130_000), "first slot")
    assert _fires(planted(low_offset_ns=3_000), "+-2 us band")
    assert _fires(planted(low_offset_ns=-3_000), "+-2 us band")
    assert _fires(planted(period_ns=None, high_ns=8_000), "between slots")
    assert _fires(planted(period_ns=None, high_ns=70_000), "between slots")
    assert _fires(planted(end_ns=10_000), "before a reset")

    ev = waveform([0x1234], "nominal")[LINE]
    # a 60 us low pulse
    bad = ev + [(ev[-1][0] + 4000, 0), (ev[-1][0] + 4000 + 2400, 1)]
    assert _fires(decode({LINE: bad})[1], "neither a slot nor a reset")
    # a ninth slot
    bad = ev + [(ev[-1][0] + 2000, 0), (ev[-1][0] + 2000 + 240, 1)]
    assert _fires(decode({LINE: bad})[1], "more than 8 slots")
    # a slot before any reset
    bad = [(0, 1), (100, 0), (340, 1)] + [(t + 2000, l) for t, l in ev[1:]]
    assert _fires(decode({LINE: bad})[1], "no reset before it")
    # reset after 5 slots, then the wire ends after 3
    cut = ev[:1 + 2 + 2 * 5]
    two = cut + [(t + cut[-1][0] + 4000, l) for t, l in ev[1:1 + 2 + 2 * 3]]
    f, v = decode({LINE: two})
    assert f == [] and _fires(v, "after only 5 slots") and _fires(v, "wire ended"), v
    assert _fires(decode({LINE: ev + [(ev[-1][0] + 100, 0)]})[1], "line low at end")
    assert _fires(decode({LINE: [(0, 0)]})[1], "not idle high")

    for i in range(300):
        r = random.Random(i)
        evs = [(r.randrange(-5, 400000), r.choice([0, 1, 2, None])) for _ in range(r.randrange(80))]
        decode({LINE: evs}, clock_hz=r.choice([40_000_000, 39_200_000, 40_800_000]))
        decode({"x": evs})
    decode({LINE: [("x", 1), (5,), None]})
    print("onewire_dibit_slots oracle: %d clean decodes and every planted violation fired" % n)
    print("self-test passed")


if __name__ == "__main__":
    self_test()
