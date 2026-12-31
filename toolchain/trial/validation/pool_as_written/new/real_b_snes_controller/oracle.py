"""Oracle: Super Nintendo (SNES) controller port, latch / clock / data.

Frames are 16-bit words, one per poll: bit 15 = the first bit on `data` (button B) ...
bit 0 = the 16th. A 1 bit (button pressed) is LOW on `data`.

The wire has both parties on it: the console drives `latch` and `clock`, the pad drives `data`.
A profile gives both parties' timings. `waveform` also takes a profile as a dict.
"""

import bisect
import random

SOURCES = [
    "SNES controller protocol (J. Christy, 'Super Nintendo Entertainment System: pinouts & "
    "protocol', 1996, widely mirrored e.g. https://gamefaqs.gamespot.com/snes/916396-super-nintendo/faqs/5395): "
    "12 us positive latch pulse; 6 us after it falls, 16 clock pulses, 12 us period, 50 % duty; "
    "the pad shifts on each clock rising edge, the console samples on each falling edge; data low "
    "= pressed; order B, Y, Select, Start, Up, Down, Left, Right, A, X, L, R, then 4 unused bits",
    "Task setting (this card): console timing windows (latch 10-14 us, halves 4-8 us), pad "
    "settles within 2 us of latch rise / clock rise, polls >= 100 us apart, all 16 bits carry "
    "the host word, data returns high after the 16th clock rise.",
]

LATCH_HIGH = (10000, 14000)
LATCH_TO_CLK = (4000, 8000)     # latch fall -> first clock fall
CLK_LOW = (4000, 8000)
CLK_HIGH = (4000, 8000)         # clock rise -> next clock fall
SETTLE = 2000                   # pad: data at its new level within this after latch / clock rise
GAP_MIN = 100000                # 16th clock rise -> next latch rise
START_MIN = 50000               # wire start -> first latch rise

PROFILES = {
    "nominal": dict(start=100000, latch=12000, l2c=6000, low=6000, high=6000, gap=500000,
                    pad=500, jitter=300),
    "fast_limit": dict(start=50000, latch=10000, l2c=4000, low=4000, high=4000, gap=100000,
                       pad=100, jitter=300),
    "slow_limit": dict(start=200000, latch=14000, l2c=8000, low=8000, high=8000, gap=1000000,
                       pad=2000, jitter=300),
    "fast_console_slow_pad": dict(start=50000, latch=10000, l2c=4000, low=4000, high=4000,
                                  gap=100000, pad=2000, jitter=300),
}


def _profile(profile):
    return dict(profile) if isinstance(profile, dict) else dict(PROFILES[profile])


def waveform(frames, profile, clock_hz=40_000_000, rng_seed=None):
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter", 0)

    def j(v, lim):
        if rng is None or not jit:
            return v
        return min(lim[1], max(lim[0], v + rng.uniform(-jit, jit)))

    def pad():
        if rng is None:
            return p["pad"]
        return min(SETTLE, max(50, p["pad"] + rng.uniform(-jit, jit)))

    ev = {"latch": [], "clock": [], "data": []}
    t = p["start"]
    for f in frames:
        w = int(f) & 0xFFFF
        bits = [(w >> (15 - k)) & 1 for k in range(16)]
        ev["latch"].append((t, 1))
        ev["data"].append((t + pad(), 0 if bits[0] else 1))
        t += j(p["latch"], LATCH_HIGH)
        ev["latch"].append((t, 0))
        t += j(p["l2c"], LATCH_TO_CLK)
        for k in range(16):
            ev["clock"].append((t, 0))
            t += j(p["low"], CLK_LOW)
            ev["clock"].append((t, 1))
            nxt = (0 if bits[k + 1] else 1) if k < 15 else 1
            ev["data"].append((t + pad(), nxt))
            if k < 15:
                t += j(p["high"], CLK_HIGH)
        t += j(p["gap"], (GAP_MIN, 10 ** 9))
    k = clock_hz / 1e9
    idle = {"latch": 0, "clock": 1, "data": 1}
    out = {}
    for line, lst in ev.items():
        res = [(0, idle[line])]
        for tt, lv in sorted(lst):
            tick = int(round(tt * k))
            if lv != res[-1][1]:
                if tick == res[-1][0]:
                    res[-1] = (tick, lv)
                else:
                    res.append((tick, lv))
        out[line] = res
    return out


def _norm(edges, line, idle):
    raw = edges.get(line, []) if isinstance(edges, dict) else []
    try:
        raw = list(raw)
    except Exception:
        raw = []
    pts = {}
    for item in raw:
        try:
            t, lv = item
            t = int(t)
        except Exception:
            continue
        pts[max(0, t)] = 1 if lv else 0
    first = pts.pop(0, idle)
    res = [(0, first)]
    for t in sorted(pts):
        if pts[t] != res[-1][1]:
            res.append((t, pts[t]))
    return res


def decode(edges, clock_hz=40_000_000, **options):
    try:
        return _decode(edges, clock_hz)
    except Exception as e:  # never raise on a random wire
        return [], [(0, "decoder error: %s" % type(e).__name__)]


def _decode(edges, clock_hz):
    clock_hz = float(clock_hz) if clock_hz else 40e6
    ns = 1e9 / clock_hz
    tol = ns
    w = {"latch": _norm(edges, "latch", 0), "clock": _norm(edges, "clock", 1),
         "data": _norm(edges, "data", 1)}
    dticks = [t for t, _ in w["data"]]

    def data_at(tick):
        i = bisect.bisect_right(dticks, tick) - 1
        return w["data"][i][1]

    order = {"latch": 0, "clock": 1, "data": 2}
    events = sorted(((t, order[ln], ln, lv) for ln in w for t, lv in w[ln][1:]))
    frames, viol = [], []

    def chk(d_ticks, lim, t, msg):
        d = d_ticks * ns
        if not (lim[0] - tol <= d <= lim[1] + tol):
            viol.append((t, msg))

    state = "idle"
    win_end = None          # data may change up to this tick
    t_lr = t_lf = last_fall = last_rise = None
    nfall = nrise = 0
    bits = []
    last_end = None
    clock_level = w["clock"][0][1]
    if clock_level != 1:
        viol.append((0, "clock not idle high"))
    if w["latch"][0][1] != 0:
        viol.append((0, "latch not idle low"))
    for t, _, ln, lv in events:
        if ln == "latch":
            if lv == 1:
                if state != "idle":
                    viol.append((t, "latch rose inside a poll"))
                if last_end is None:
                    if t * ns < START_MIN - tol:
                        viol.append((t, "first poll too soon after start"))
                elif (t - last_end) * ns < GAP_MIN - tol:
                    viol.append((t, "polls too close together"))
                if clock_level != 1:
                    viol.append((t, "latch rose with clock low"))
                state, t_lr, win_end = "latched", t, t + SETTLE / ns
                bits = []
            else:
                if state != "latched":
                    viol.append((t, "latch fell outside a poll"))
                    state = "idle"
                    continue
                chk(t - t_lr, LATCH_HIGH, t, "latch pulse width out of range")
                state, t_lf, nfall, nrise = "clocking", t, 0, 0
        elif ln == "clock":
            clock_level = lv
            if state != "clocking":
                viol.append((t, "clock edge outside the clocking phase"))
                continue
            if lv == 0:
                if nfall != nrise or nfall >= 16:
                    viol.append((t, "clock edge outside the clocking phase"))
                    continue
                if nfall == 0:
                    chk(t - t_lf, LATCH_TO_CLK, t, "latch fall to first clock fall out of range")
                else:
                    chk(t - last_rise, CLK_HIGH, t, "clock high time out of range")
                bits.append(1 - data_at(t))
                nfall, last_fall = nfall + 1, t
            else:
                if nrise != nfall - 1:
                    viol.append((t, "clock edge outside the clocking phase"))
                    continue
                chk(t - last_fall, CLK_LOW, t, "clock low time out of range")
                nrise, last_rise, win_end = nrise + 1, t, t + SETTLE / ns
                if nrise == 16:
                    word = 0
                    for b in bits:
                        word = (word << 1) | b
                    frames.append(word)
                    if data_at(int(t + SETTLE / ns + 1)) != 1:
                        viol.append((t, "pad did not release data after the poll"))
                    state, last_end = "idle", t
        else:
            if win_end is None or t > win_end + 1:
                viol.append((t, "data changed outside its settle window"))
    if state != "idle":
        viol.append((events[-1][0] if events else 0, "poll cut short"))
    return frames, viol


def self_test():
    clk = 40_000_000
    frames = [0x8000, 0x0001, 0xA5C3, 0xFFFF, 0x0000, 0x7FFE, 0x5A3C]
    n = 0
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            for c in (clk, 48_000_000):
                got = decode(waveform(frames, name, c, seed), c)
                assert got == (frames, []), (name, seed, c, got)
                n += 1
    print("clean round trips:", n)

    def fires(tag, wire, text, frames_expected=None):
        f, v = decode(wire, clk)
        assert any(text in m for _, m in v), (tag, v)
        if frames_expected is not None:
            assert f == frames_expected, (tag, f)
        print("  fires:", tag, "->", text)

    nom = dict(PROFILES["nominal"], jitter=0)
    fires("short latch", waveform([0x1234], dict(nom, latch=8000), clk), "latch pulse width",
          [0x1234])
    fires("late first clock", waveform([0x1234], dict(nom, l2c=9000), clk), "first clock fall")
    fires("short low", waveform([0x1234], dict(nom, low=3000), clk), "clock low time")
    fires("long high", waveform([0x1234], dict(nom, high=9000), clk), "clock high time")
    fires("slow pad", waveform([0x1234], dict(nom, pad=2600), clk), "outside its settle window")
    fires("close polls", waveform([0x1234, 0x5678], dict(nom, gap=60000), clk), "too close")
    fires("early start", waveform([0x1234], dict(nom, start=20000), clk), "too soon")
    wv = waveform([0x0001], nom, clk)
    wv["data"] = wv["data"][:-1]                      # pad keeps data low after the 16th bit
    fires("no release", wv, "did not release", [0x0001])
    wv = waveform([0x1234], nom, clk)
    wv["clock"] = wv["clock"][:-4]                    # only 14 clock pulses
    fires("cut poll", wv, "poll cut short")
    wv = waveform([0x1234], nom, clk)
    wv["clock"] = wv["clock"] + [(wv["clock"][-1][0] + 40000, 0), (wv["clock"][-1][0] + 40400, 1)]
    fires("stray clock", wv, "outside the clocking phase", [0x1234])
    fires("latch during clocking", {"latch": [(0, 0), (4000, 1), (4480, 0), (4800, 1)],
                                    "clock": [(0, 1), (4700, 0)], "data": [(0, 1)]},
          "latch rose inside a poll")
    fires("data glitch", {"latch": [(0, 0)], "clock": [(0, 1)], "data": [(0, 1), (500, 0)]},
          "outside its settle window")
    fires("clock idle low", {"latch": [(0, 0)], "clock": [(0, 0)], "data": [(0, 1)]},
          "clock not idle high")
    fires("latch idle high", {"latch": [(0, 1), (9000, 0)], "clock": [(0, 1)], "data": [(0, 1)]},
          "latch not idle low")
    fires("stray latch fall", {"latch": [(0, 1), (9000, 0)], "clock": [(0, 1)], "data": [(0, 1)]},
          "latch fell outside a poll")
    fires("latch with clock low", {"latch": [(0, 0), (4000, 1)], "clock": [(0, 1), (1000, 0)],
                                   "data": [(0, 1)]}, "latch rose with clock low")

    rng = random.Random(11)
    for trial in range(3000):
        wire = {}
        for ln in ("latch", "clock", "data"):
            t, ed = 0, [(0, rng.randint(0, 1))]
            for _ in range(rng.randint(0, 40)):
                t += rng.choice([0, 1, 160, 240, 400, 480, rng.randint(0, 5000)])
                ed.append((t, rng.randint(0, 1)))
            wire[ln] = ed
        if trial % 100 == 0:
            wire = {"latch": [(None, 1)], "data": "xy"}
        f, v = decode(wire, clk)
        assert not any("decoder error" in m for _, m in v), (trial, v)
    print("random wires: ok")
    print("self-test passed")


if __name__ == "__main__":
    self_test()
