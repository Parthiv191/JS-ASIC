"""Oracle: NMRA DCC baseline packets (3 bytes), logic-level track signal.

Frames are 16-bit words: high byte = address byte, low byte = instruction byte.
The error byte (XOR of the two) is made and checked here, never given by a host.

For probes, `waveform` also takes a frame as a dict
{"word": w, "xor": x (override), "preamble": n (override)} and a profile as a dict.
"""

import random

SOURCES = [
    "NMRA S-9.1 Electrical Standards for Digital Command Control (2021): bit timing, "
    "'1' half 55-61 us sent / 52-64 us read, '0' half >= 95 us sent / >= 90 us read, "
    "https://dccwiki.com/images/a/a5/NMRA_s-9.1_electrical_standards_for_digital_command_control_2021.pdf",
    "NMRA S-9.2 Communications Standards for Digital Command Control: baseline packet = "
    "preamble of >= 14 '1' bits (decoder needs >= 10), '0', address byte, '0', instruction byte, "
    "'0', error byte (XOR), '1'; bytes MSB first",
    "Task setting (this card): '0' halves capped at 200 us (no stretched zeros), every packet "
    "exactly 3 bytes, the stream ends with a >= 1 ms hold, the S-9.2 5 ms same-address rule "
    "does not apply.",
]

# Limits, ns.
S_TX = (55000, 61000)        # '1' half, sender
S_RX = (52000, 64000)        # '1' half, receiver must read
L_TX = (95000, 200000)       # '0' half, sender (task cap 200 us)
L_RX = (90000, 200000)       # '0' half, receiver must read
ONE_DIFF_TX = 3000           # halves of one '1' bit differ by at most this
PRE_TX = 14                  # sender preamble ones, minimum
PRE_RX = 10                  # receiver accepts from this many
HOLD_MIN = 1000000           # line held >= 1 ms after a stream's last edge
IDLE_MIN = 1000000           # idle low >= 1 ms before a new stream

PROFILES = {
    "nominal": dict(half1=58000, half0=100000, preamble=16, lead=100000, hold=1500000,
                    idle=1500000, jitter=1000),
    "fast_limit": dict(half1=55000, half0=95000, preamble=14, lead=50000, hold=1000000,
                       idle=1000000, jitter=1000),
    "slow_limit": dict(half1=61000, half0=200000, preamble=20, lead=100000, hold=3000000,
                       idle=3000000, jitter=1000),
    "typical_booster": dict(half1=58000, half0=116000, preamble=14, lead=200000,
                            hold=1200000, idle=1100000, jitter=1500, per_packet=True),
}

# Out-of-spec senders that a receiver must still read (receiver limits); used by PROBES.
PROBE_PROFILES = {
    "rx_limit_short": dict(half1=52000, half0=90000, preamble=16, lead=100000, hold=1500000,
                           idle=1500000, jitter=0),
    "rx_limit_long": dict(half1=64000, half0=200000, preamble=16, lead=100000, hold=1500000,
                          idle=1500000, jitter=0),
}


def _profile(profile):
    if isinstance(profile, dict):
        return dict(profile)
    if profile in PROFILES:
        return dict(PROFILES[profile])
    return dict(PROBE_PROFILES[profile])


def _frame(f):
    if isinstance(f, dict):
        w = int(f["word"]) & 0xFFFF
        x = f.get("xor")
        pre = f.get("preamble")
    else:
        w, x, pre = int(f) & 0xFFFF, None, None
    a, d = w >> 8, w & 0xFF
    if x is None:
        x = a ^ d
    return a, d, x & 0xFF, pre


def _bits8(v):
    return [(v >> (7 - k)) & 1 for k in range(8)]


def waveform(frames, profile, clock_hz=40_000_000, rng_seed=None):
    """All frames in one continuous stream: {"track": [(tick, level), ...]}."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter", 0)

    def j(v, lim):
        if rng is None or not jit:
            return v
        return int(min(lim[1], max(lim[0], v + rng.uniform(-jit, jit))))

    def packet_halves(f):
        a, d, x, pre = _frame(f)
        n = p["preamble"] if pre is None else pre
        bits = [1] * n + [0] + _bits8(a) + [0] + _bits8(d) + [0] + _bits8(x) + [1]
        hs = []
        for b in bits:
            if b:
                h1 = j(p["half1"], S_TX)
                h2 = j(p["half1"], S_TX)
                if abs(h1 - h2) > ONE_DIFF_TX:
                    h2 = h1
                hs += [h1, h2]
            else:
                hs += [j(p["half0"], L_TX), j(p["half0"], L_TX)]
        return hs

    if p.get("per_packet"):
        streams = [packet_halves(f) for f in frames]
    else:
        streams = [[h for f in frames for h in packet_halves(f)]] if frames else []
    k = clock_hz / 1e9
    out = [(0, 0)]
    t = p["lead"]
    for s_i, halves in enumerate(streams):
        if s_i:
            t += p["idle"]
        level = 1
        out.append((int(round(t * k)), 1))
        for h in halves:
            t += h
            level ^= 1
            out.append((int(round(t * k)), level))
        if level == 1:
            t += p["hold"]
            out.append((int(round(t * k)), 0))
    return {"track": out}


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
    wire = _norm(edges, "track", 0)
    segs = []
    for i, (t, lv) in enumerate(wire):
        end = wire[i + 1][0] if i + 1 < len(wire) else None
        segs.append((lv, t, end))
    frames, viol = [], []

    def inr(d, lim):
        return lim[0] - tol <= d <= lim[1] + tol

    def cls(d):
        if inr(d, S_RX):
            return "S"
        if inr(d, L_RX):
            return "L"
        return "X"

    def run_stream(halves):
        # halves: [(tick, dur_ns)]
        for t, d in halves:
            c = cls(d)
            if c == "S" and not inr(d, S_TX):
                viol.append((t, "one-half outside the sender's range"))
            elif c == "L" and not inr(d, L_TX):
                viol.append((t, "zero-half outside the sender's range"))
            elif c == "X":
                viol.append((t, "half-bit fits neither a one nor a zero"))
        i, n, pre = 0, len(halves), 0
        while i < n:
            t, d = halves[i]
            c = cls(d)
            if c == "S":
                pre += 1
                i += 1
                continue
            if c == "X":
                pre = 0
                i += 1
                continue
            if pre % 2:
                viol.append((t, "odd number of one-halves before a start bit"))
            ones = pre // 2
            pre = 0
            if i + 56 > n:
                viol.append((t, "stream ended inside a packet"))
                return
            bits, bad = [], None
            for b in range(28):
                (ta, da), (tb, db) = halves[i + 2 * b], halves[i + 2 * b + 1]
                ca, cb = cls(da), cls(db)
                if ca != cb or ca == "X":
                    bad = b
                    viol.append((tb, "the two halves of a bit differ"))
                    break
                if ca == "S" and abs(da - db) > ONE_DIFF_TX + tol:
                    viol.append((tb, "halves of a one bit differ too much"))
                bits.append(1 if ca == "S" else 0)
            if bad is not None:
                i += 2 * bad + 1
                continue
            if bits[9] != 0 or bits[18] != 0 or bits[27] != 1:
                viol.append((t, "packet is not three bytes with zero separators and a one end bit"))
                i += 2
                continue
            a = int("".join(map(str, bits[1:9])), 2)
            dd = int("".join(map(str, bits[10:18])), 2)
            x = int("".join(map(str, bits[19:27])), 2)
            if ones < PRE_TX:
                viol.append((t, "preamble shorter than the sender minimum"))
            if a ^ dd != x:
                viol.append((t, "error byte is not the XOR of the packet"))
            elif ones >= PRE_RX:
                frames.append((a << 8) | dd)
            i += 56
        if pre % 2:
            viol.append((halves[-1][0], "stream ended on half a bit"))

    state = "idle"          # idle (low), drain (held high after a stream), stream
    halves = []
    for k, (lv, t, end) in enumerate(segs):
        dur = None if end is None else (end - t) * ns
        if state == "stream":
            if dur is not None and dur <= L_RX[1] + tol:
                halves.append((t, dur))
                continue
            run_stream(halves)
            halves = []
            if dur is not None and dur < HOLD_MIN - tol:
                viol.append((t, "line held too briefly after the stream's last edge"))
            state = "drain" if lv == 1 else "idle"
            if lv == 0 and dur is not None and k + 1 < len(segs) and dur < IDLE_MIN - tol:
                viol.append((t, "idle low too short before a new stream"))
            continue
        if lv == 0:
            if state == "drain" and dur is not None and dur < IDLE_MIN - tol:
                viol.append((t, "idle low too short before a new stream"))
            state = "idle"
            continue
        if state == "drain":
            continue
        # a rising edge from idle starts a stream with this high segment as half 1
        state = "stream"
        if dur is not None and dur <= L_RX[1] + tol:
            halves.append((t, dur))
        else:
            if dur is not None and dur < HOLD_MIN - tol:
                viol.append((t, "line held too briefly after the stream's last edge"))
            state = "drain"
    if state == "stream" and halves:
        run_stream(halves)
    return frames, viol


def self_test():
    clk = 40_000_000
    frames = [0x0360, 0x0461, 0xFF00, 0x0000, 0x7F3F, 0x8001, 0xC0FF]
    n = 0
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            for c in (clk, 48_000_000):
                got = decode(waveform(frames, name, c, seed), c)
                assert got == (frames, []), (name, seed, c, got)
                n += 1
    for name in PROBE_PROFILES:
        got = decode(waveform(frames, name, clk), clk)
        assert got[0] == frames, (name, got)
        assert got[1], name                      # out of sender spec: flagged
    print("clean round trips:", n)

    def msgs(w):
        return [m for _, m in decode(w, clk)[1]]

    def fires(tag, w, text, frames_expected=None):
        f, v = decode(w, clk)
        assert any(text in m for _, m in v), (tag, v)
        if frames_expected is not None:
            assert f == frames_expected, (tag, f)
        print("  fires:", tag, "->", text)

    nom = PROFILES["nominal"]
    fires("bad xor", waveform([0x0360, {"word": 0x0461, "xor": 0}, 0x0562], "nominal", clk),
          "error byte is not the XOR", [0x0360, 0x0562])
    fires("preamble 12", waveform([{"word": 0x0123, "preamble": 12}], "nominal", clk),
          "preamble shorter than the sender minimum", [0x0123])
    fires("preamble 8", waveform([{"word": 0x0123, "preamble": 8}], "nominal", clk),
          "preamble shorter than the sender minimum", [])
    fires("short one-half", waveform([0x0102], dict(nom, half1=53000, jitter=0), clk),
          "one-half outside", [0x0102])
    fires("long zero-half", waveform([0x0102], dict(nom, half0=92000, jitter=0), clk),
          "zero-half outside", [0x0102])
    fires("dead zone", waveform([0x0102], dict(nom, half0=75000, jitter=0), clk),
          "fits neither", [])
    fires("short hold", waveform([0x0102], dict(nom, hold=500000, jitter=0), clk),
          "held too briefly")
    w = waveform([0x0102], "nominal", clk)
    tr = w["track"]
    # stretch one half of the last '1' bit of the error byte region: make halves of a one unequal
    w2 = {"track": [(t + (100 if i == len(tr) - 3 else 0), lv) for i, (t, lv) in enumerate(tr)]}
    fires("unequal one halves", w2, "differ too much")
    # cut the stream: drop the end bit and beyond
    fires("cut packet", {"track": tr[:len(tr) - 30]}, "inside a packet")
    # mixed halves: merge... make one zero-half short
    w3 = {"track": list(tr)}
    k = 1 + 2 * 16 + 1   # second half of the start bit (preamble 16 -> 32 halves)
    t_prev = w3["track"][k][0]
    w3["track"][k + 1] = (t_prev + 58000 * clk // 10**9, w3["track"][k + 1][1])
    w3["track"] = sorted(w3["track"])
    fires("mixed halves", w3, "the two halves of a bit differ")
    two = waveform([0x0102, 0x0304], "nominal", clk)
    t_last = two["track"][-1][0]
    again = waveform([0x0506], dict(nom, lead=200000, jitter=0), clk)["track"][1:]
    fires("short idle", {"track": two["track"] + [(t + t_last, lv) for t, lv in again]},
          "idle low too short")
    def from_halves(halves):
        tt, lv, ed = 100000, 1, [(0, 0), (4000, 1)]
        for h in halves:
            tt += h
            lv ^= 1
            ed.append((int(tt * clk / 1e9), lv))
        ed.append((int((tt + 2e6) * clk / 1e9), 0 if lv else 1))
        return {"track": ed}

    def halves_of(bits):
        return [h for b in bits for h in ((58000, 58000) if b else (100000, 100000))]

    # two-byte packet: address, then the error byte, then the end bit
    fires("two-byte packet", from_halves(halves_of([1] * 16 + [0] + [1] * 8 + [1])),
          "stream ended inside a packet")
    # a '1' where the separator before the error byte belongs, more bits after
    bits = [1] * 16 + [0] + _bits8(1) + [0] + _bits8(2) + [1] + _bits8(3) + [1] + [1] * 16
    fires("bad separator", from_halves(halves_of(bits)), "not three bytes")
    good = [1] * 16 + [0] + _bits8(1) + [0] + _bits8(2) + [0] + _bits8(3) + [1]
    fires("odd preamble halves", from_halves([58000] + halves_of(good)), "odd number of one-halves",
          [0x0102])
    fires("half a bit at the end", from_halves(halves_of(good) + [58000]), "half a bit", [0x0102])

    rng = random.Random(7)
    for trial in range(3000):
        m = rng.randint(0, 60)
        t, ed = 0, [(0, rng.randint(0, 1))]
        for _ in range(m):
            t += rng.choice([1, 50, 2200, 2300, 4000, 3800, 8000, 50000, rng.randint(0, 100000)])
            ed.append((t, rng.randint(0, 1)))
        junk = {"track": ed} if trial % 50 else {"track": [("x", None), (5, 2), (-3, 1)]}
        f, v = decode(junk, clk)
        assert not any("decoder error" in m for _, m in v), (trial, v)
    print("random wires: ok")
    print("self-test passed")


if __name__ == "__main__":
    self_test()
