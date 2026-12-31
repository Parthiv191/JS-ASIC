"""Oracle for spi_ddr_exchange.

SPI changed to double data rate: a bit moves on every clock edge, rising and falling, in both
directions. One 16-bit word each way per chip-select, MSB first, 8 clock periods per word.
"""
import bisect
import random

SOURCES = (
    "Invented variant of SPI (Motorola SPI block guide / any mode-0 SPI): chip select framing "
    "as in SPI, but data is sampled on both clock edges (double data rate) on MOSI and MISO, "
    "16 bits each way per select. Spec: card.md in this folder."
)

CS, SCK, MOSI, MISO = "cs", "sck", "mosi", "miso"
IDLE = {CS: 1, SCK: 0, MOSI: 0, MISO: 0}
BITS = 16

# limits, ns
LEAD_MIN, LEAD_MAX = 2500, 10000      # cs fall -> first sck edge
HALF_MIN, HALF_MAX = 2500, 6000       # sck edge -> next sck edge
TAIL_MIN, TAIL_MAX = 1000, 10000      # 16th sck edge -> cs rise
GAP_MIN = 5000                        # cs high between frames
MOSI_KEEP = 1000                      # mosi stable this long either side of every edge
MISO_HOLD, MISO_LATE = 50, 1000       # miso changes in [edge + 50, edge + 1000]
MISO_IDLE_BY = 1000                   # miso low within 1 us of cs rising

PROFILES = {
    # lead/half/tail/gap: as above; mosi_at: when ctl changes MOSI after an edge;
    # miso_ns: the target's answer delay after cs falls and after each edge; jitter_ns per event.
    "nominal": dict(lead_ns=3000, half_ns=3000, mosi_at_ns=1500, miso_ns=300, tail_ns=3000,
                    gap_ns=10000, jitter_ns=0),
    "fast_limit": dict(lead_ns=2500, half_ns=2500, mosi_at_ns=1250, miso_ns=1000, tail_ns=1000,
                       gap_ns=5000, jitter_ns=50),
    "slow_limit": dict(lead_ns=10000, half_ns=6000, mosi_at_ns=1000, miso_ns=50, tail_ns=10000,
                       gap_ns=40000, jitter_ns=50),
    "mcu_bitbang": dict(lead_ns=4000, half_ns=4000, mosi_at_ns=1200, miso_ns=400, tail_ns=2000,
                        gap_ns=20000, jitter_ns=100),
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


def _level_before(ticks, levels, t):
    """Level in effect just before tick t (what a sampler sees at an edge at t)."""
    i = bisect.bisect_left(ticks, t) - 1
    return levels[max(i, 0)]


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


def _bit(word, i):
    """Bit carried at sck edge i (1..16): MSB first."""
    return (word >> (BITS - i)) & 1


# ---------------------------------------------------------------- waveform

def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: (W, R) pairs: W goes ctl -> tgt on MOSI, R goes tgt -> ctl on MISO."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0

    def j(nominal, lo, hi):
        """Jitter stays inside the legal range; a profile that is itself out of range (to
        plant a violation) is left where it is."""
        v = nominal + (rng.uniform(-jit, jit) if jit else 0.0)
        return min(max(v, min(lo, nominal)), max(hi, nominal))

    w = {name: _Wire(IDLE[name], clock_hz) for name in IDLE}
    t = 5000.0
    for frame in frames:
        W, R = int(frame[0]) & 0xFFFF, int(frame[1]) & 0xFFFF
        f = t
        w[CS].set(f, 0)
        w[MOSI].set(f, _bit(W, 1))
        w[MISO].set(f + j(p["miso_ns"], MISO_HOLD, MISO_LATE), _bit(R, 1))
        e = f + j(p["lead_ns"], LEAD_MIN, LEAD_MAX)
        for i in range(1, BITS + 1):
            w[SCK].set(e, i % 2)
            if i < BITS:
                h = j(p["half_ns"], HALF_MIN, HALF_MAX)
                w[MOSI].set(e + j(p["mosi_at_ns"], MOSI_KEEP, h - MOSI_KEEP), _bit(W, i + 1))
                w[MISO].set(e + j(p["miso_ns"], MISO_HOLD, MISO_LATE), _bit(R, i + 1))
                e += h
        r = e + j(p["tail_ns"], TAIL_MIN, TAIL_MAX)
        w[CS].set(r, 1)
        w[MOSI].set(r, 0)
        w[MISO].set(r + j(p["miso_ns"], MISO_HOLD, MISO_IDLE_BY), 0)
        t = r + max(j(p["gap_ns"], GAP_MIN, 1e12), MISO_IDLE_BY + 100)
    return {name: w[name].ev for name in IDLE}


def respond(edges, replies, clock_hz=40_000_000, delay_ns=MISO_LATE):
    """MISO edges of a target that answers `replies` (one per cs-low) delay_ns after cs falls,
    after each of its first 15 sck edges, and (to low) after cs rises. For a probe where the
    chip plays ctl: feed the chip's cs and sck in, drive the result onto miso."""
    k = clock_hz / 1e9
    d = int(round(delay_ns * k))
    cst, csl = _norm((edges or {}).get(CS, []), IDLE[CS])
    skt, _ = _norm((edges or {}).get(SCK, []), IDLE[SCK])
    out = [(0, 0)]
    level = 0
    replies = list(replies)
    n = 0

    def put(tick, lv):
        nonlocal level
        if lv != level:
            tick = max(tick, out[-1][0] + 1)
            out.append((tick, lv))
            level = lv

    for i in range(1, len(cst)):
        if csl[i] != 0:
            continue
        f = cst[i]
        r = cst[i + 1] if i + 1 < len(cst) else None
        R = replies[n] if n < len(replies) else 0
        n += 1
        put(f + d, _bit(R, 1))
        lo = bisect.bisect_right(skt, f)
        hi = bisect.bisect_left(skt, r) if r is not None else len(skt)
        for idx, e in enumerate(skt[lo:hi][:BITS - 1], start=1):
            put(e + d, _bit(R, idx + 1))
        if r is not None:
            put(r + d, 0)
    return out


# ---------------------------------------------------------------- decode

def decode(edges, clock_hz=40_000_000, **options):
    """Return ([(W, R), ...], violations)."""
    viol = []
    k = clock_hz / 1e9
    slack = 1.0                                     # one tick of rounding
    ns = lambda v: v * k
    L = {name: _norm((edges or {}).get(name, []), IDLE[name]) for name in IDLE}
    for name in IDLE:
        if L[name][1][0] != IDLE[name]:
            viol.append((0, "%s not idle at start" % name))
    cst, csl = L[CS]
    skt, skl = L[SCK]
    mot, _ = L[MOSI]
    mit, mil = L[MISO]

    falls = [cst[i] for i in range(1, len(cst)) if csl[i] == 0]
    rises = [cst[i] for i in range(1, len(cst)) if csl[i] == 1]
    frames = []
    prev_r = None
    allowed_miso = []                               # (lo, hi) tick windows where miso may move
    low_spans = []                                  # (f, r) cs-low spans
    for f in falls:
        ri = bisect.bisect_right(rises, f)
        r = rises[ri] if ri < len(rises) else None
        low_spans.append((f, r))
        if prev_r is not None and f - prev_r < ns(GAP_MIN) - slack:
            viol.append((f, "cs high for less than 5 us between frames"))
        if _level_before(skt, skl, f + 1) != 0:
            viol.append((f, "sck not low when cs fell"))
        end = r if r is not None else float("inf")
        lo = bisect.bisect_right(skt, f)
        hi = bisect.bisect_left(skt, end) if r is not None else len(skt)
        es = skt[lo:hi]
        allowed_miso.append((f, f + ns(MISO_LATE) + slack))
        for e in es[:BITS - 1]:
            allowed_miso.append((e + ns(MISO_HOLD) - slack, e + ns(MISO_LATE) + slack))
        if len(es) >= BITS:
            allowed_miso.append((es[BITS - 1] + ns(MISO_HOLD) - slack,
                                 (r if r is not None else float("inf")) + ns(MISO_IDLE_BY) + slack))
        if r is None:
            viol.append((f, "cs still low at end of wire"))
            break
        allowed_miso.append((r, r + ns(MISO_IDLE_BY) + slack))
        prev_r = r
        if len(es) != BITS:
            viol.append((f, "%d sck edges in a frame, expected 16" % len(es)))
            continue
        ok = True
        if not ns(LEAD_MIN) - slack <= es[0] - f <= ns(LEAD_MAX) + slack:
            viol.append((f, "cs fall to first sck edge outside 2.5-10 us"))
            ok = False
        for a, b in zip(es, es[1:]):
            if not ns(HALF_MIN) - slack <= b - a <= ns(HALF_MAX) + slack:
                viol.append((b, "sck half-period outside 2.5-6 us"))
                ok = False
                break
        if not ns(TAIL_MIN) - slack <= r - es[-1] <= ns(TAIL_MAX) + slack:
            viol.append((r, "last sck edge to cs rise outside 1-10 us"))
        # mosi stable around every edge
        for e in es:
            a = bisect.bisect_right(mot, e - ns(MOSI_KEEP) + slack)
            b = bisect.bisect_left(mot, e + ns(MOSI_KEEP) - slack)
            if a < b:
                viol.append((mot[a], "mosi changed within 1 us of an sck edge"))
                ok = False
                break
        W = R = 0
        for e in es:
            W = (W << 1) | _level_before(mot, L[MOSI][1], e)
            R = (R << 1) | _level_before(mit, mil, e)
        frames.append((W, R))
    # sck must not move while cs is high
    for i in range(1, len(skt)):
        e = skt[i]
        if not any(f < e and (r is None or e < r) for f, r in low_spans):
            viol.append((e, "sck moved while cs was high"))
            break
    # miso moves only in its windows
    allowed_miso.sort()
    for i in range(1, len(mit)):
        m = mit[i]
        if not any(a <= m <= b for a, b in allowed_miso):
            viol.append((m, "miso changed outside its window"))
            break
    if mil[-1] != 0 and (not low_spans or low_spans[-1][1] is not None):
        viol.append((mit[-1], "miso not low after the last frame"))
    viol.sort(key=lambda x: x[0])
    return frames, viol


# ---------------------------------------------------------------- self-test

def _fires(viol, text):
    return any(text in m for _, m in viol)


def self_test():
    rng = random.Random(11)
    base = [(0xA55A, 0x3CC3), (0x0000, 0xFFFF), (0xFFFF, 0x0000), (0x8001, 0x7FFE),
            (0x1234, 0xFEDC)]
    base += [(rng.randrange(65536), rng.randrange(65536)) for _ in range(6)]
    n = 0
    for name in PROFILES:
        for seed in [None, 1, 2, 3, 4, 5]:
            got = decode(waveform(base, name, rng_seed=seed))
            assert got == (base, []), (name, seed, got)
            n += 1

    # respond(): a target model built from the controller's lines decodes clean
    for name in PROFILES:
        wire = waveform(base, name, rng_seed=8)
        ctl = {CS: wire[CS], SCK: wire[SCK], MOSI: wire[MOSI]}
        for d in (MISO_HOLD, 300, MISO_LATE):
            got = decode(dict(ctl, miso=respond(ctl, [r for _, r in base], delay_ns=d)))
            assert got == (base, []), (name, d, got)

    one = [(0xA55A, 0x3CC3), (0x1234, 0x5678)]

    def planted(**chg):
        return decode(waveform(one, dict(PROFILES["nominal"], **chg)))[1]

    assert _fires(planted(half_ns=2000), "half-period")
    assert _fires(planted(half_ns=7000), "half-period")
    assert _fires(planted(lead_ns=1000), "first sck edge")
    assert _fires(planted(tail_ns=500), "cs rise")
    assert _fires(planted(gap_ns=2000), "less than 5 us")

    wire = waveform(one, "nominal")
    # mosi changes 0.5 us after an edge
    e5 = wire[SCK][5][0]
    bad = dict(wire, mosi=wire[MOSI] + [(e5 + 20, 1), (e5 + 25, 0)])
    assert _fires(decode(bad)[1], "mosi changed")
    # miso changes too late (1.5 us after an edge)
    bad = dict(wire, miso=respond(wire, [0x3CC3, 0x5678], delay_ns=1500))
    assert _fires(decode(bad)[1], "miso changed outside")
    # miso changes at the very edge (no hold)
    bad = dict(wire, miso=respond(wire, [0x3CC3, 0x5678], delay_ns=0))
    assert _fires(decode(bad)[1], "miso changed outside")
    # 15 edges
    bad = dict(wire, sck=wire[SCK][:16])
    assert _fires(decode(bad)[1], "15 sck edges")
    # sck while cs high
    bad = dict(wire, sck=[(0, 0), (40, 1), (60, 0)] + wire[SCK][1:])
    assert _fires(decode(bad)[1], "sck moved while cs was high")
    # cs never rises
    bad = dict(wire, cs=wire[CS][:2])
    assert _fires(decode(bad)[1], "cs still low")
    # miso left high
    bad = dict(wire, miso=wire[MISO][:-1])
    assert _fires(decode(bad)[1], "miso")
    assert _fires(decode({CS: [(0, 0)]})[1], "cs not idle")

    for i in range(300):
        r = random.Random(i)
        wire = {nm: [(r.randrange(-5, 40000), r.choice([0, 1, 3, None]))
                     for _ in range(r.randrange(50))] for nm in IDLE if r.random() < 0.9}
        decode(wire, clock_hz=r.choice([40_000_000, 39_200_000, 40_800_000]))
        respond(wire, [1, 2, 3])
    decode({CS: [("x", 1), (5,), None]})
    print("spi_ddr_exchange oracle: %d clean decodes, respond() checked, every planted "
          "violation fired" % n)
    print("self-test passed")


if __name__ == "__main__":
    self_test()
