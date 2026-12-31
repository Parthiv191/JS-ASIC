"""Oracle for inv_nibble_handshake: a 4-bit parallel bus with a four-phase strobe/ack handshake.

The source puts a nibble on d3..d0 (and fst on a word's first nibble), raises stb; the sink
raises ack; the source drops stb; the sink drops ack. Four nibbles make a 16-bit word, high
nibble first. The oracle's wire holds both parties' lines, so its profiles time both sides.
Standard library only. Times are in ns inside the oracle; wires are in ticks of clock_hz.
"""
import random

SOURCES = "invented for this trial; card.md is the whole spec"

DATA = ("d0", "d1", "d2", "d3")
SRC_LINES = DATA + ("fst", "stb")
LINES = SRC_LINES + ("ack",)
IDLE = 0

SETUP_MIN_NS = 1000          # data and fst stable this long before stb rises
RESP_MAX_NS = 1_000_000      # every response (ack up, stb down, ack down) within 1 ms

# Profiles (ns). Every step gets a random extra delay in [0, jitter_ns] when rng_seed is given,
# so jitter only ever lengthens a step and never breaks a minimum.
PROFILES = {
    "nominal": dict(lead_ns=2000, su_ns=2000, ack_rise_ns=1000, stb_fall_ns=1000,
                    ack_fall_ns=1000, next_ns=500, word_gap_ns=5000, jitter_ns=200),
    # Fastest legal pair: minimum setup, the sink and source answer within 2 ticks.
    "fast_limit": dict(lead_ns=1000, su_ns=1000, ack_rise_ns=50, stb_fall_ns=50,
                       ack_fall_ns=50, next_ns=0, word_gap_ns=0, jitter_ns=50),
    # Slowest legal pair: every response close to the 1 ms limit or long.
    "slow_limit": dict(lead_ns=20000, su_ns=20000, ack_rise_ns=900_000, stb_fall_ns=100_000,
                       ack_fall_ns=100_000, next_ns=20000, word_gap_ns=100_000, jitter_ns=50_000),
    # A typical pair of chips: 1.25 us setup, answers in about 0.2 us.
    "chip_typical": dict(lead_ns=1000, su_ns=1250, ack_rise_ns=200, stb_fall_ns=200,
                         ack_fall_ns=200, next_ns=100, word_gap_ns=1000, jitter_ns=100),
}


def _profile(profile):
    if isinstance(profile, dict):
        p = dict(PROFILES["nominal"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: 16-bit words. Returns {line: [(tick, level), ...]} for all 7 lines."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0)

    def j():
        return rng.uniform(0, jit) if rng else 0.0

    ev = {n: [] for n in LINES}
    cur = {n: 0 for n in SRC_LINES}
    t = float(p["lead_ns"])
    for wi, word in enumerate(frames):
        if wi:
            t += p["word_gap_ns"] + j()
        for i in range(4):
            nib = (word >> (12 - 4 * i)) & 0xF
            new = {"d0": nib & 1, "d1": (nib >> 1) & 1, "d2": (nib >> 2) & 1,
                   "d3": (nib >> 3) & 1, "fst": 1 if i == 0 else 0}
            for name, v in new.items():
                if cur[name] != v:
                    ev[name].append((t, v))
                    cur[name] = v
            t += p["su_ns"] + j()
            ev["stb"].append((t, 1))
            t += p["ack_rise_ns"] + j()
            ev["ack"].append((t, 1))
            t += p["stb_fall_ns"] + j()
            ev["stb"].append((t, 0))
            t += p["ack_fall_ns"] + j()
            ev["ack"].append((t, 0))
            t += p["next_ns"] + j()
    k = clock_hz / 1e9
    out = {}
    for n in LINES:
        # ceil keeps every minimum after rounding to ticks
        out[n] = [(0, IDLE)] + [(max(1, -int(-ns * k // 1)), lvl) for ns, lvl in ev[n]]
    return out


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
    """Returns (words the sink accepts, [(tick, message), ...])."""
    tick_ns = 1e9 / clock_hz
    lv = {}
    by_tick = {}
    viol = []

    def V(tick, msg):
        viol.append((int(tick), msg))

    for n in LINES:
        init, trans = _transitions(edges.get(n, []), IDLE)
        lv[n] = init
        if init != IDLE:
            V(0, "line not idle at start")
        for t, l in trans:
            by_tick.setdefault(t, {})[n] = l

    frames = []
    last_change = None
    stb_rise = stb_fall = ack_rise = None
    pending = None        # nibble latched at stb rise, waiting for ack
    word, count = 0, 0
    setup_min = SETUP_MIN_NS - tick_ns
    resp_max = RESP_MAX_NS + tick_ns
    for t in sorted(by_tick):
        ch = by_tick[t]
        stb_before = lv["stb"]
        stb_after = ch.get("stb", stb_before)
        data_changed = False
        for n in DATA + ("fst",):
            if n in ch and ch[n] != lv[n]:
                lv[n] = ch[n]
                data_changed = True
        if data_changed:
            if stb_before == 1 and stb_after == 1:
                V(t, "data changed while strobe high")
            last_change = t
        if "stb" in ch and ch["stb"] != lv["stb"]:
            lv["stb"] = ch["stb"]
            if ch["stb"] == 1:
                if lv["ack"] == 1:
                    V(t, "strobe raised before ack fell")
                if last_change is not None and (t - last_change) * tick_ns < setup_min:
                    V(t, "data setup too short")
                nib = lv["d0"] | lv["d1"] << 1 | lv["d2"] << 2 | lv["d3"] << 3
                pending = (nib, lv["fst"])
                stb_rise = t
            else:
                if lv["ack"] == 0:
                    V(t, "strobe dropped before ack")
                    pending = None
                elif ack_rise is not None and (t - ack_rise) * tick_ns > resp_max:
                    V(t, "strobe held too long")
                stb_fall = t
        if "ack" in ch and ch["ack"] != lv["ack"]:
            lv["ack"] = ch["ack"]
            if ch["ack"] == 1:
                ack_rise = t
                if lv["stb"] == 0:
                    V(t, "ack raised without strobe")
                else:
                    if stb_rise is not None and (t - stb_rise) * tick_ns > resp_max:
                        V(t, "ack late")
                    if pending is not None:
                        nib, f = pending
                        pending = None
                        if f:
                            if count:
                                V(t, "word cut short")
                            word, count = nib, 1
                        elif count == 0:
                            V(t, "nibble outside a word")
                        else:
                            word, count = (word << 4) | nib, count + 1
                        if count == 4:
                            frames.append(word)
                            word, count = 0, 0
            else:
                if lv["stb"] == 1:
                    V(t, "ack dropped while strobe high")
                elif stb_fall is not None and (t - stb_fall) * tick_ns > resp_max:
                    V(t, "ack late")
    end = max(by_tick) if by_tick else 0
    if count:
        V(end, "word cut short")
    if lv["stb"] or lv["ack"]:
        V(end, "handshake left unfinished")
    return frames, viol


# ---------------------------------------------------------------- self-test

def _msgs(res):
    return [m for _, m in res[1]]


def self_test():
    words = [0xBEEF, 0x7777, 0x0000, 0x1234, 0xFEDC, 0xFFFF, 0x8001]
    n = 0
    for name in PROFILES:
        for seed in [None] + list(range(25)):
            got = decode(waveform(words, name, 40_000_000, seed), 40_000_000)
            assert got == (words, []), (name, seed, got)
            n += 1
    assert decode(waveform(words, "fast_limit", 25_000_000, 1), 25_000_000) == (words, [])

    def planted(msg, frames, prof=None, edit=None, expect_frames=None):
        w = waveform(frames, prof or "nominal", 40_000_000)
        if edit:
            edit(w)
        res = decode(w, 40_000_000)
        assert msg in _msgs(res), (msg, res)
        if expect_frames is not None:
            assert res[0] == expect_frames, (msg, res)

    def move(line, idx, tick):
        def f(w):
            t, l = w[line][idx]
            w[line][idx] = (tick(w), l)
        return f

    planted("data setup too short", [0x1234], dict(su_ns=500), expect_frames=[0x1234])
    planted("ack late", [0x1234], dict(ack_rise_ns=1_200_000), expect_frames=[0x1234])
    planted("ack late", [0x1234], dict(ack_fall_ns=1_200_000), expect_frames=[0x1234])
    planted("strobe held too long", [0x1234], dict(stb_fall_ns=1_200_000), expect_frames=[0x1234])

    def glitch_data(w):     # d0 toggles while the first strobe is high
        r = w["stb"][1][0]
        w["d0"] += [(r + 4, 1), (r + 8, 0)]
    planted("data changed while strobe high", [0x2222], edit=glitch_data)

    def early_strobe(w):    # second stb rise before the first ack falls
        w["stb"][3] = (w["ack"][2][0] - 4, 1)
    planted("strobe raised before ack fell", [0x1234], edit=early_strobe)

    def early_drop(w):      # first stb falls before ack rises
        w["stb"][2] = (w["ack"][1][0] - 4, 0)
    planted("strobe dropped before ack", [0x1234], edit=early_drop, expect_frames=[])

    def stray_ack(w):
        w["ack"] = [w["ack"][0], (2, 1), (6, 0)] + w["ack"][1:]
    planted("ack raised without strobe", [0x1234], edit=stray_ack, expect_frames=[0x1234])

    def ack_drop_early(w):  # first ack falls while stb is still high
        w["ack"][2] = (w["stb"][2][0] - 4, 0)
    planted("ack dropped while strobe high", [0x1234], edit=ack_drop_early)

    def lose_fst(w):        # second word's fst never rises: its nibbles are outside a word
        w["fst"] = w["fst"][:3]
    planted("nibble outside a word", [0x1234, 0x5678], edit=lose_fst, expect_frames=[0x1234])

    def cut(w):             # only 2 nibbles of the first word, then a full word
        w2 = waveform([0x9999], "nominal", 40_000_000)
        off = w["ack"][4][0] + 400
        for name in LINES:
            mine = [e for e in w[name] if e[0] <= w["ack"][4][0]] + [(off - 100, 0)]
            w[name] = mine + [(t + off, l) for t, l in w2[name][1:]]
    planted("word cut short", [0x1234], edit=cut, expect_frames=[0x9999])
    planted("word cut short", [0x1234], edit=lambda w: [w.__setitem__(n, [e for e in w[n] if e[0] <= w["ack"][4][0]]) for n in LINES],
            expect_frames=[])
    planted("handshake left unfinished", [0x1234], edit=lambda w: w["ack"].pop())
    planted("line not idle at start", [0x1234], edit=lambda w: w["ack"].__setitem__(0, (0, 1)))

    rng = random.Random(5)
    for _ in range(2000):
        wire = {}
        for name in LINES:
            if rng.random() < 0.15:
                continue
            t = 0
            seq = [(0, rng.randint(0, 1))]
            for _ in range(rng.randint(0, 30)):
                t += rng.choice([0, 1, 3, 40, 80, 400, 50_000])
                seq.append((t, rng.randint(0, 1)))
            if rng.random() < 0.2:
                rng.shuffle(seq)
            wire[name] = seq
        decode(wire, rng.choice([40_000_000, 10_000_000]))
    decode({}, 40_000_000)
    print("inv_nibble_handshake self-test: %d round trips, 15 planted checks, 2000 random wires: PASS" % n)


if __name__ == "__main__":
    self_test()
