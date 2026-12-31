"""Oracle for inv_quad_ppm: a 4-position pulse-position code, 2 bits per symbol.

Standard library only. Times are in ns inside the oracle; wires are in ticks of clock_hz.
"""
import random

SOURCES = "invented for this trial; card.md is the whole spec"

LINE = "line"
IDLE = 0

# Nominal timings (ns).
NOM = dict(
    start_ns=6000,    # start pulse high time
    lead_ns=10000,    # start pulse rise -> first reference pulse rise
    pw_ns=1000,       # reference and data pulse high time
    sym_ns=16000,     # reference rise -> next reference rise
    d0_ns=4000,       # reference rise -> data rise for value 0
    dstep_ns=3000,    # extra delay per value step
    gap_ns=30000,     # low time after a frame's last pulse, before the next start pulse
)
TOL = 0.04            # a sender's durations are within +-4 % of nominal
SLACK_NS = 250        # plus +-250 ns for edge jitter and tick rounding
START_MIN_NS = 3000   # a high pulse of 3 us or more is a start pulse
TIMEOUT_NS = 20000    # a low of more than 20 us inside a frame cuts it short
D_LO_NS, D_HI_NS = 2500, 14500        # legal data-delay range
D_EDGES_NS = (5500, 8500, 11500)      # value boundaries
GAP_MIN_NS = NOM["gap_ns"] * (1 - TOL) - SLACK_NS


def _scaled(f, jitter_ns):
    p = {k: int(round(v * f)) for k, v in NOM.items()}
    p["jitter_ns"] = jitter_ns
    return p


PROFILES = {
    "nominal": _scaled(1.00, 100),
    "fast_limit": _scaled(0.96, 100),     # every duration 4 % short, +-100 ns jitter
    "slow_limit": _scaled(1.04, 100),     # every duration 4 % long, +-100 ns jitter
    "chip_fast_2pct": _scaled(0.98, 25),  # a chip sender whose clock runs 2 % fast
}


def _profile(profile):
    if isinstance(profile, dict):
        p = dict(PROFILES["nominal"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def _symbols(word):
    return [(word >> (14 - 2 * k)) & 3 for k in range(8)]


def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: 16-bit words, one per frame. Returns {"line": [(tick, level), ...]}."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0)

    def j():
        return rng.uniform(-jit, jit) if rng else 0.0

    ev = []
    t = float(p["gap_ns"])
    for word in frames:
        ev.append((t + j(), 1))
        ev.append((t + p["start_ns"] + j(), 0))
        ref = t + p["lead_ns"]
        last_fall = ref
        for k, v in enumerate(_symbols(word & 0xFFFF)):
            if k:
                ref += p["sym_ns"]
            ev.append((ref + j(), 1))
            ev.append((ref + p["pw_ns"] + j(), 0))
            d = ref + p["d0_ns"] + v * p["dstep_ns"]
            ev.append((d + j(), 1))
            ev.append((d + p["pw_ns"] + j(), 0))
            last_fall = d + p["pw_ns"]
        t = last_fall + p["gap_ns"]
    k = clock_hz / 1e9
    out = [(0, IDLE)]
    for ns, lvl in ev:
        out.append((max(1, int(round(ns * k))), lvl))
    return {LINE: out}


def _transitions(seq, idle):
    pts = sorted(((max(0, int(t)), 1 if l else 0) for t, l in seq), key=lambda e: e[0])
    col = []
    for t, l in pts:
        if col and col[-1][0] == t:
            col[-1] = (t, l)
        else:
            col.append((t, l))
    init = col[0][1] if col and col[0][0] == 0 else idle
    level, trans = init, []
    for t, l in col:
        if t == 0:
            continue
        if l != level:
            trans.append((t, l))
            level = l
    return init, trans


def decode(edges, clock_hz=40_000_000, **options):
    """Returns (words, [(tick, message), ...])."""
    tick_ns = 1e9 / clock_hz
    init, trans = _transitions(edges.get(LINE, []), IDLE)
    viol = []

    def V(tick, msg):
        viol.append((int(tick), msg))

    def check(val_ns, nom_ns, msg, tick):
        if abs(val_ns - nom_ns) > nom_ns * TOL + SLACK_NS:
            V(tick, msg)

    # High pulses as (rise, fall); fall None if the record ends high.
    pulses = []
    rise = None
    if init == 1:
        V(0, "line not idle at start")
        rise = 0
    for t, l in trans:
        if l == 1:
            rise = t
        else:
            pulses.append((rise, t))
            rise = None
    if rise is not None:
        pulses.append((rise, None))

    frames = []
    fr = None            # frame in progress
    last_fall = None     # last fall of any pulse
    to_ticks = TIMEOUT_NS / tick_ns
    for r, f in pulses:
        if fr is not None and r - fr["last_fall"] > to_ticks:
            V(fr["last_fall"] + to_ticks, "frame cut short")
            fr = None
        if f is None:
            if fr is not None:
                V(r, "frame cut short")
                fr = None
            V(r, "line left high at end")
            break
        w = (f - r) * tick_ns
        if w >= START_MIN_NS:
            if fr is not None:
                V(r, "frame cut short")
            check(w, NOM["start_ns"], "start pulse width out of tolerance", r)
            if last_fall is not None and (r - last_fall) * tick_ns < GAP_MIN_NS:
                V(r, "gap before frame too short")
            fr = dict(start=r, last_fall=f, rises=[], word=0, bad=False)
            last_fall = f
            continue
        check(w, NOM["pw_ns"], "short pulse width out of tolerance", r)
        last_fall = f
        if fr is None:
            V(r, "pulse outside a frame")
            continue
        idx = len(fr["rises"])
        fr["rises"].append(r)
        fr["last_fall"] = f
        if idx % 2 == 0:
            if idx == 0:
                check((r - fr["start"]) * tick_ns, NOM["lead_ns"],
                      "start-to-first-symbol out of tolerance", r)
            else:
                check((r - fr["rises"][idx - 2]) * tick_ns, NOM["sym_ns"],
                      "symbol period out of tolerance", r)
            continue
        d = (r - fr["rises"][idx - 1]) * tick_ns
        if d < D_LO_NS or d >= D_HI_NS:
            V(r, "data delay out of range")
            fr["bad"] = True
            v = 0
        else:
            v = sum(1 for e in D_EDGES_NS if d >= e)
            check(d, NOM["d0_ns"] + v * NOM["dstep_ns"], "data delay out of tolerance", r)
        fr["word"] = (fr["word"] << 2) | v
        if idx == 15:
            if not fr["bad"]:
                frames.append(fr["word"])
            fr = None
    if fr is not None:
        V(fr["last_fall"], "frame cut short")
    return frames, viol


# ---------------------------------------------------------------- self-test

def _msgs(res):
    return [m for _, m in res[1]]


def self_test():
    words = [0x0000, 0xFFFF, 0x1B1B, 0xE4E4, 0xA55A, 0x0123, 0xFEDC]
    n = 0
    for name in PROFILES:
        for seed in [None] + list(range(25)):
            got = decode(waveform(words, name, 40_000_000, seed), 40_000_000)
            assert got == (words, []), (name, seed, got)
            n += 1
    # Another clock rate round-trips too.
    assert decode(waveform(words, "nominal", 50_000_000, 3), 50_000_000) == (words, [])

    def planted(msg, frames, prof=None, edit=None, expect_frames=None):
        w = waveform(frames, prof or "nominal", 40_000_000)
        if edit:
            w = {LINE: edit(w[LINE])}
        res = decode(w, 40_000_000)
        assert msg in _msgs(res), (msg, res)
        if expect_frames is not None:
            assert res[0] == expect_frames, (msg, res)

    planted("start pulse width out of tolerance", [0x1234], dict(start_ns=7000))
    planted("short pulse width out of tolerance", [0x1234], dict(pw_ns=1500))
    planted("start-to-first-symbol out of tolerance", [0x1234], dict(lead_ns=11500))
    planted("symbol period out of tolerance", [0x1234], dict(sym_ns=17500))
    planted("data delay out of tolerance", [0x0000], dict(d0_ns=5000), expect_frames=[0x0000])
    planted("data delay out of range", [0x0000], dict(d0_ns=2000), expect_frames=[])
    planted("frame cut short", [0x1234, 0x5678], edit=lambda e: e[:-6], expect_frames=[0x1234])
    planted("frame cut short", [0xFFFF], edit=lambda e: e[:20] + [(e[-1][0] + 4000, 1), (e[-1][0] + 4040, 0)],
            expect_frames=[])
    planted("pulse outside a frame", [0x1234],
            edit=lambda e: [e[0], (100, 1), (140, 0)] + e[1:], expect_frames=[0x1234])
    planted("gap before frame too short", [0x1234, 0x4321], dict(gap_ns=20000),
            expect_frames=[0x1234, 0x4321])
    planted("line not idle at start", [0x1234], edit=lambda e: [(0, 1), (40, 0)] + e[1:])
    planted("line left high at end", [0x1234], edit=lambda e: e + [(e[-1][0] + 4000, 1)],
            expect_frames=[0x1234])

    rng = random.Random(7)
    for _ in range(3000):
        k = rng.randint(0, 60)
        t = 0
        seq = [(0, rng.randint(0, 1))]
        for _ in range(k):
            t += rng.choice([0, 1, 5, 40, 160, 400, 600, 1000, 3000, 9000])
            seq.append((t, rng.randint(0, 1)))
        if rng.random() < 0.2:
            rng.shuffle(seq)
        decode({LINE: seq}, rng.choice([40_000_000, 10_000_000]))
        decode({}, 40_000_000)
    print("inv_quad_ppm self-test: %d round trips, 12 planted checks, 3000 random wires: PASS" % n)


if __name__ == "__main__":
    self_test()
