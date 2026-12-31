"""Oracle: access-control reader "clock-and-data" output (magnetic stripe ABA Track 2 format).

Three active-low lines from the reader: cls (card present), clk (strobe), dat (data, low = 1).
Track 2 (ISO/IEC 7811-2, 7813): 5-bit characters, 4 data bits LSB first then an odd parity bit;
leading zeros, start sentinel 0xB, 8 digits, end sentinel 0xF, LRC, trailing zeros.
Frames are tuples (w0, w1): 8 BCD digits, first digit in w0's top nibble.
waveform() also takes dicts for planted faults (see _norm).
"""
import bisect
import random

SOURCES = [
    "ISO/IEC 7811-2 and ISO/IEC 7813 Track 2 encoding as summarised in Silicon Labs AN148 "
    "(5-bit characters: 4 data bits LSB first + odd parity; start sentinel ';' = 0xB, end sentinel "
    "'?' = 0xF, LRC = XOR of the data bits of all characters with its own odd parity)",
    "MagTek TTL magnetic stripe reader technical reference: Card Present, Strobe and Data are active low, "
    "data low = 1, data valid 1.0 us before the strobe's falling edge, strobe low 25-50 % of a bit",
    "BALTECH magstripe (clock-and-data) emulation for access-control readers (docs.baltech.de): "
    "clock period 400-700 us with about one third low, data read at the clock's falling edge, 16 clocks "
    "of zeros before and after the data, Track 2 4-bit numeric format B ... F + LRC",
]

SS, ES = 0xB, 0xF
DIGITS = 8
PER_MIN, PER_MAX = 100_000, 600_000
STEP_MAX = 1.25              # adjacent periods differ by at most 25 %
LOWF_MIN, LOWF_MAX = 0.20, 0.50
LOW_MIN_NS = 20_000
SETUP_NS = 1_000
ZEROS_MIN, ZEROS_MAX = 10, 40
CLS_MIN, CLS_MAX = 500_000, 5_000_000
GAP_MIN_NS = 2_000_000
SLACK = 0.02

PROFILES = {
    "nominal_200us": dict(period=(200_000, 200_000), lowf=(0.32, 0.32), zeros=(16, 16),
                          cls_lead=(1_000_000, 1_000_000), cls_lag=(1_000_000, 1_000_000),
                          gap=(3_000_000, 3_000_000), walk=0.0),
    "fast_limit": dict(period=(104_000, 110_000), lowf=(0.21, 0.24), zeros=(10, 10),
                       cls_lead=(520_000, 560_000), cls_lag=(520_000, 560_000), gap=(2_060_000, 2_100_000),
                       walk=0.05),
    "slow_limit": dict(period=(560_000, 585_000), lowf=(0.46, 0.48), zeros=(40, 40),
                       cls_lead=(4_700_000, 4_850_000), cls_lag=(4_700_000, 4_850_000),
                       gap=(4_000_000, 5_000_000), walk=0.03),
    "hand_swipe": dict(period=(150_000, 500_000), lowf=(0.25, 0.45), zeros=(12, 25),
                       cls_lead=(800_000, 3_000_000), cls_lag=(800_000, 3_000_000),
                       gap=(2_500_000, 8_000_000), walk=0.18),
}


def digits_of(w0, w1):
    return [(w0 >> s) & 0xF for s in (12, 8, 4, 0)] + [(w1 >> s) & 0xF for s in (12, 8, 4, 0)]


def char_bits(v, bad_parity=False):
    b = [(v >> k) & 1 for k in range(4)]
    p = 1 - (sum(b) & 1)          # odd parity over 5 bits
    if bad_parity:
        p ^= 1
    return b + [p]


def lrc_of(vals):
    x = 0
    for v in vals:
        x ^= v
    return x & 0xF


def _norm(f):
    if isinstance(f, dict):
        d = dict(f)
    else:
        d = dict(w0=f[0], w1=f[1])
    for k, v in dict(digits=None, bad_parity=None, bad_lrc=False, no_es=False, lead_zeros=None,
                     trail_zeros=None, period_ns=None, lowf=None, setup_ns=None, cls_lead_ns=None,
                     gap_ns=None, jump_at=None, clk_outside=False, change_while_low=None,
                     trail_one=False).items():
        d.setdefault(k, v)
    return d


def _ticks(ns, clock_hz):
    return int(round(ns * clock_hz / 1e9))


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else dict(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def pick(r):
        lo, hi = r
        return rng.uniform(lo, hi) if rng else (lo + hi) / 2

    def pick_int(r):
        lo, hi = r
        return rng.randint(lo, hi) if rng else (lo + hi) // 2

    cls, clk, dat = [], [], []
    t = 100_000.0
    first = True
    for f in frames:
        d = _norm(f)
        if not first:
            t += d["gap_ns"] if d["gap_ns"] is not None else pick(p["gap"])
        first = False
        vals = [SS] + (d["digits"] if d["digits"] is not None else digits_of(d["w0"], d["w1"]))
        if not d["no_es"]:
            vals.append(ES)
        lrc = lrc_of(vals) ^ (1 if d["bad_lrc"] else 0)
        bits = [0] * (d["lead_zeros"] if d["lead_zeros"] is not None else pick_int(p["zeros"]))
        for i, v in enumerate(vals + [lrc]):
            bits += char_bits(v, d["bad_parity"] == i)
        bits += [0] * (d["trail_zeros"] if d["trail_zeros"] is not None else pick_int(p["zeros"]))
        if d["trail_one"]:
            bits[-3] = 1
        if d["clk_outside"]:
            clk.append((t - 300_000, 0))
            clk.append((t - 250_000, 1))
        cls.append((t, 0))
        t += d["cls_lead_ns"] if d["cls_lead_ns"] is not None else pick(p["cls_lead"])
        per = d["period_ns"] or pick(p["period"])
        lo_r, hi_r = p["period"]
        prev = 0
        for i, b in enumerate(bits):
            if i and rng and not d["period_ns"]:
                per = min(max(per * rng.uniform(1 - p["walk"], 1 + p["walk"]), lo_r), hi_r)
            if d["jump_at"] == i:
                per *= 1.6
            lowf = d["lowf"] or pick(p["lowf"])
            low = per * lowf
            high = per - low
            # data changes in the middle of the high phase before this bit's falling edge
            if b != prev:
                setup = d["setup_ns"] if d["setup_ns"] is not None else high / 2
                dat.append((t - setup, 0 if b else 1))
                prev = b
            clk.append((t, 0))
            if d["change_while_low"] == i:
                dat.append((t + low / 2, prev))      # flip and restore during the strobe
                dat.append((t + low / 2 + 2_000, 0 if prev else 1))
            clk.append((t + low, 1))
            last_rise = t + low
            t += per
        if prev:
            dat.append((last_rise + high / 2, 1))
        t = last_rise + pick(p["cls_lag"])
        cls.append((t, 1))
    out = {}
    for name, ev in (("cls", cls), ("clk", clk), ("dat", dat)):
        lst = [(0, 1)]
        for tn, lv in sorted(ev, key=lambda x: x[0]):
            tk = max(_ticks(tn, clock_hz), lst[-1][0])
            if lv != lst[-1][1]:
                lst.append((tk, lv))
        out[name] = lst
    return out


# ---------------------------------------------------------------- decode

class _Line:
    def __init__(self, edges, ns_per_tick):
        pts = []
        for e in sorted(edges or [(0, 1)], key=lambda x: x[0]):
            lv = 1 if e[1] else 0
            if not pts or lv != pts[-1][1]:
                pts.append((e[0] * ns_per_tick, lv))
        if not pts or pts[0][0] > 0:
            pts.insert(0, (0.0, 1))
        self.t = [x[0] for x in pts]
        self.v = [x[1] for x in pts]

    def at(self, t):
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[max(i, 0)]

    def edges_in(self, a, b, level=None):
        i = bisect.bisect_right(self.t, a)
        j = bisect.bisect_right(self.t, b)
        return [(x, v) for x, v in zip(self.t[i:j], self.v[i:j]) if level is None or v == level]

    def lows(self):
        """Low intervals (start, end or inf)."""
        out = []
        for i, (x, v) in enumerate(zip(self.t, self.v)):
            if v == 0:
                out.append((x, self.t[i + 1] if i + 1 < len(self.t) else float("inf")))
        return out


def _parse(bits, viol, t0):
    """Return (w0, w1) or None."""
    try:
        lead = bits.index(1)
    except ValueError:
        viol.append((t0, "no start sentinel (no 1 bit in the swipe)"))
        return None
    ok = True
    if lead < ZEROS_MIN or lead > ZEROS_MAX:
        viol.append((t0, "leading zeros not 10-40"))
    pos = lead
    vals = []
    es_at = None
    while pos + 5 <= len(bits) and len(vals) < 40:
        c = bits[pos:pos + 5]
        v = c[0] | c[1] << 1 | c[2] << 2 | c[3] << 3
        if sum(c) % 2 != 1:
            viol.append((t0, f"parity error in character {len(vals)}"))
            ok = False
        vals.append(v)
        pos += 5
        if len(vals) == 1 and v != SS:
            viol.append((t0, "first character is not the start sentinel"))
            return None
        if v == ES and len(vals) > 1:
            es_at = len(vals) - 1
            break
    if es_at is None:
        viol.append((t0, "no end sentinel"))
        return None
    if pos + 5 > len(bits):
        viol.append((t0, "no LRC character"))
        return None
    c = bits[pos:pos + 5]
    lrc = c[0] | c[1] << 1 | c[2] << 2 | c[3] << 3
    if sum(c) % 2 != 1:
        viol.append((t0, "parity error in the LRC character"))
        ok = False
    pos += 5
    if lrc != lrc_of(vals):
        viol.append((t0, "LRC mismatch"))
        ok = False
    trail = bits[pos:]
    if any(trail):
        viol.append((t0, "non-zero bit after the LRC"))
    elif len(trail) < ZEROS_MIN or len(trail) > ZEROS_MAX:
        viol.append((t0, "trailing zeros not 10-40"))
    digs = vals[1:-1]
    if any(x > 9 for x in digs):
        viol.append((t0, "non-digit character in the data"))
        ok = False
    if len(digs) != DIGITS:
        viol.append((t0, "swipe does not carry 8 digits"))
        ok = False
    if not ok:
        return None
    w0 = digs[0] << 12 | digs[1] << 8 | digs[2] << 4 | digs[3]
    w1 = digs[4] << 12 | digs[5] << 8 | digs[6] << 4 | digs[7]
    return (w0, w1)


def decode(edges, clock_hz, **options):
    nspt = 1e9 / clock_hz
    viol = []
    frames = []
    try:
        cls = _Line(edges.get("cls"), nspt)
        clk = _Line(edges.get("clk"), nspt)
        dat = _Line(edges.get("dat"), nspt)
        for ln, nm in ((cls, "cls"), (clk, "clk"), (dat, "dat")):
            if ln.v[0] != 1:
                viol.append((0.0, f"{nm} does not start high (idle)"))
        wins = cls.lows()
        prev_b = None
        covered = []
        for a, b in wins:
            if prev_b is not None and a - prev_b < GAP_MIN_NS * (1 - SLACK):
                viol.append((a, "card-present high for less than 2 ms between swipes"))
            prev_b = b
            covered.append((a, b))
            falls = [x for x, _ in clk.edges_in(a, b, 0)]
            rises = [x for x, _ in clk.edges_in(a, b, 1)]
            if not falls:
                viol.append((a, "card present without strobes"))
                continue
            if clk.at(a) != 1:
                viol.append((a, "strobe low when card-present fell"))
            lead = falls[0] - a
            if lead < CLS_MIN * (1 - SLACK) or lead > CLS_MAX * (1 + SLACK):
                viol.append((falls[0], "first strobe not 0.5-5 ms after card-present fell"))
            if b == float("inf"):
                viol.append((a, "card-present never released"))
            else:
                last_rise = rises[-1] if rises else falls[-1]
                if dat.at(b) != 1:
                    viol.append((b, "data low when card-present rose"))
                if clk.at(b) != 1:
                    viol.append((b, "strobe low when card-present rose"))
                elif b - last_rise < CLS_MIN * (1 - SLACK) or b - last_rise > CLS_MAX * (1 + SLACK):
                    viol.append((b, "card-present not released 0.5-5 ms after the last strobe"))
            pers = [y - x for x, y in zip(falls, falls[1:])]
            for i, pr in enumerate(pers):
                if pr < PER_MIN * (1 - SLACK) or pr > PER_MAX * (1 + SLACK):
                    viol.append((falls[i + 1], "bit period outside 100-600 us"))
                    break
            for i in range(1, len(pers)):
                r = pers[i] / pers[i - 1]
                if r > STEP_MAX * (1 + SLACK) or r < 1 / (STEP_MAX * (1 + SLACK)):
                    viol.append((falls[i + 1], "bit period changed by more than 25 % from the previous bit"))
                    break
            bits = []
            for i, fa in enumerate(falls):
                j = bisect.bisect_right(rises, fa)
                r = rises[j] if j < len(rises) else None
                if r is None:
                    viol.append((fa, "strobe never rose"))
                    break
                pr = pers[i] if i < len(pers) else (pers[i - 1] if pers else None)
                low = r - fa
                if pr:
                    lf = low / pr
                    if low < LOW_MIN_NS * (1 - SLACK) or lf < LOWF_MIN * (1 - SLACK) or lf > LOWF_MAX * (1 + SLACK):
                        viol.append((fa, "strobe low time not 20-50 % of the bit (and >= 20 us)"))
                if dat.edges_in(fa - SETUP_NS, r + SETUP_NS):
                    viol.append((fa, "data changed within 1 us of a strobe or while it was low"))
                bits.append(1 - dat.at(fa))
            fr = _parse(bits, viol, a)
            if fr is not None:
                frames.append(fr)
        # strobes and data outside card-present
        def inside(x):
            return any(a <= x <= b for a, b in covered)
        for x, _ in clk.edges_in(-1.0, float("inf"), 0):
            if not inside(x):
                viol.append((x, "strobe while card-present inactive"))
                break
        for x, _ in dat.edges_in(-1.0, float("inf"), 0):
            if not inside(x):
                viol.append((x, "data low while card-present inactive"))
                break
    except Exception as exc:  # random wires must never raise
        viol.append((0.0, f"undecodable wire: {type(exc).__name__}"))
    tick = lambda x: int(round(x / nspt))
    return frames, [(tick(x), m) for x, m in sorted(viol, key=lambda v: v[0])]


# ---------------------------------------------------------------- self-test

def self_test():
    clk = 40_000_000
    assert lrc_of([SS, 1, 2, 3, 4, 5, 6, 7, 8, ES]) == (0xB ^ 1 ^ 2 ^ 3 ^ 4 ^ 5 ^ 6 ^ 7 ^ 8 ^ 0xF)
    assert char_bits(SS) == [1, 1, 0, 1, 0] and char_bits(ES) == [1, 1, 1, 1, 1] and char_bits(0) == [0, 0, 0, 0, 1]
    base = [(0x1234, 0x5678), (0x0000, 0x0000), (0x9999, 0x9999), (0x0420, 0x1975)]
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            got = decode(waveform(base, name, clk, seed), clk)
            assert got == (base, []), (name, seed, got)
    print("clean: all profiles decode with no violations")

    def viol(frames, expect, profile="nominal_200us"):
        fr, v = decode(waveform(frames, profile, clk, 13), clk)
        msgs = [m for _, m in v]
        assert any(expect in m for m in msgs), (expect, msgs)
        return fr, msgs

    g = (0x2468, 0x1357)
    fr, _ = viol([dict(w0=0x1234, w1=0x5678, bad_parity=3), g], "parity error in character 3")
    assert fr == [g], fr
    fr, _ = viol([dict(w0=0x1234, w1=0x5678, bad_parity=10), g], "parity error in the LRC")
    assert fr == [g], fr
    fr, _ = viol([dict(w0=0x1234, w1=0x5678, bad_lrc=True), g], "LRC mismatch")
    assert fr == [g], fr
    viol([dict(w0=0, w1=0, digits=[1, 2, 3, 4, 5, 6, 7]), g], "does not carry 8 digits")
    viol([dict(w0=0, w1=0, digits=[1, 2, 3, 0xA, 5, 6, 7, 8]), g], "non-digit")
    viol([dict(w0=0x1234, w1=0x5678, no_es=True), g], "no end sentinel")
    viol([dict(w0=0x1234, w1=0x5678, lead_zeros=5), g], "leading zeros")
    viol([dict(w0=0x1234, w1=0x5678, trail_zeros=50), g], "trailing zeros")
    viol([dict(w0=0x1234, w1=0x5678, trail_one=True), g], "non-zero bit after the LRC")
    viol([dict(w0=0x1234, w1=0x5678, period_ns=80_000), g], "bit period outside")
    viol([dict(w0=0x1234, w1=0x5678, period_ns=700_000), g], "bit period outside")
    viol([dict(w0=0x1234, w1=0x5678, jump_at=30), g], "changed by more than 25 %")
    viol([dict(w0=0x1234, w1=0x5678, lowf=0.1), g], "strobe low time")
    viol([dict(w0=0x1234, w1=0x5678, lowf=0.7), g], "strobe low time")
    viol([dict(w0=0x1234, w1=0x1234, setup_ns=300), g], "within 1 us")
    viol([dict(w0=0x1234, w1=0x5678, change_while_low=40), g], "while it was low")
    viol([dict(w0=0x1234, w1=0x5678, cls_lead_ns=100_000), g], "first strobe not 0.5-5 ms")
    viol([g, dict(w0=0x1234, w1=0x5678, gap_ns=1_000_000)], "less than 2 ms")
    viol([g, dict(w0=0x1234, w1=0x5678, clk_outside=True)], "strobe while card-present inactive")
    w = waveform([g], "nominal_200us", clk)
    w["dat"].append((w["dat"][-1][0] + 400_000 * 40, 0))
    assert any("data low while card-present inactive" in m for _, m in decode(w, clk)[1])
    w = waveform([g], "nominal_200us", clk)
    t_end = w["cls"][-1][0]
    w["dat"] = w["dat"] + [(t_end - 4000, 0), (t_end + 4000, 1)]
    assert any("data low when card-present rose" in m for _, m in decode(w, clk)[1])
    w = waveform([g], "nominal_200us", clk)
    w["clk"] = w["clk"] + [(t_end - 4000, 0), (t_end + 4000, 1)]
    assert any("strobe low when card-present rose" in m for _, m in decode(w, clk)[1])
    w = waveform([g], "nominal_200us", clk)
    w["cls"] = w["cls"][:-1]
    assert any("never released" in m for _, m in decode(w, clk)[1])
    assert any("cls does not start high" in m for _, m in decode({"cls": [(0, 0)]}, clk)[1])
    w = {"cls": [(0, 1), (40_000, 0), (200_000, 1)], "clk": [(0, 1)], "dat": [(0, 1)]}
    assert any("without strobes" in m for _, m in decode(w, clk)[1])
    w = {"cls": [(0, 1), (40_000, 0), (400_000, 1)], "clk": [(0, 1), (30_000, 0), (100_000, 1), (150_000, 0)],
         "dat": [(0, 1)]}
    msgs = [m for _, m in decode(w, clk)[1]]
    assert any("strobe low when card-present fell" in m for m in msgs) and any("never rose" in m for m in msgs), msgs
    w = waveform([dict(w0=0x1234, w1=0x5678)], "nominal_200us", clk)
    bits_only_zero = {"cls": w["cls"], "clk": w["clk"], "dat": [(0, 1)]}
    assert any("no start sentinel" in m for _, m in decode(bits_only_zero, clk)[1])
    vs = decode(waveform([dict(w0=0x1234, w1=0x5678, trail_zeros=0)], "nominal_200us", clk), clk)[1]
    assert any("no LRC character" in m or "trailing zeros" in m for _, m in vs), vs
    print("planted violations: every check fires")

    rng = random.Random(5)
    for _ in range(300):
        w = {}
        for ln in ("cls", "clk", "dat"):
            t, lst = 0, [(0, 1)]
            for _ in range(rng.randrange(0, 150)):
                t += rng.choice([1, 40, 800, 4000, 10000, 40000, 100000])
                lst.append((t, rng.randrange(2)))
            w[ln] = lst
        fr, v = decode(w, clk)
        assert isinstance(fr, list) and isinstance(v, list)
    decode({}, clk)
    decode({"cls": [(0, 0)]}, clk)
    print("random wires: never raise")
    print("self_test passed")


if __name__ == "__main__":
    self_test()
