"""Oracle: BiSS C point-to-point sensor read (unidirectional use, CDM = 0), 500 kHz MA.

Data channel (26 bits, MSB first): MT7..MT0 (multi-turn), ST15..ST0 (single-turn), nE, nW,
then CRC-6 (poly 0x43 = x^6+x+1, start 0, inverted before transmission).
Frames are tuples (w0, w1): w0 = MT << 8 | nE << 1 | nW, w1 = ST.
waveform() also takes dicts for planted faults (see _norm).
"""
import bisect
import random

SOURCES = [
    "iC-Haus / BiSS Interface: BiSS C Protocol Description, Rev D2 (biss-interface.com, 2025): "
    "BiSS frame (Idle, Header LAT/ACK/STR/CDS, Data Channels, Timeout), Figure 15 data channel "
    "(8-bit multi-turn, 16-bit single-turn, ERR, WRN, 6-bit CRC inverted), Processing Time, "
    "CDM inverted on MA during Timeout, Table 10 characteristics (tTO 12.5-40 us, busy_s 0-8, "
    "tCycle_min 250 us, MA low/high >= 40 %)",
    "BiSS AN3: BiSS CRC Polynomials and Calculation, Rev E3: process data CRC poly 0x43, start value 0, "
    "inverted",
]

DATA_BITS = 26
CRC_POLY = 0x03          # x^6 + x + 1 without the x^6 term
HALF_MIN_NS, HALF_MAX_NS = 800, 1250
SLO_DELAY_MAX_NS = 400
TO_MIN_NS, TO_MAX_NS = 12_500, 40_000
BUSY_MAX = 8
CYCLE_MIN_NS = 250_000
FRAME_END_NS = 5_000     # MA high this long ends the clocking of a frame
SLACK = 0.02

PROFILES = {
    # MA timing belongs to the master, the rest to the encoder (the sender).
    "nominal_500k": dict(ma_half_ns=1000, slo_delay_ns=(100, 100), busy=(0, 0), timeout_ns=(20_000, 20_000),
                         cycle_ns=(300_000, 300_000), jitter_ns=20),
    "fast_encoder_500k": dict(ma_half_ns=980, slo_delay_ns=(0, 25), busy=(0, 0), timeout_ns=(12_800, 13_000),
                              cycle_ns=(256_000, 260_000), jitter_ns=20),
    "slow_encoder_500k": dict(ma_half_ns=1020, slo_delay_ns=(300, 350), busy=(8, 8), timeout_ns=(38_500, 39_000),
                              cycle_ns=(400_000, 500_000), jitter_ns=20),
    "fast_master_500k": dict(ma_half_ns=830, slo_delay_ns=(100, 150), busy=(0, 0), timeout_ns=(20_000, 20_000),
                             cycle_ns=(255_000, 256_000), jitter_ns=10),
    "busy_encoder_500k": dict(ma_half_ns=1000, slo_delay_ns=(50, 200), busy=(1, 4), timeout_ns=(18_000, 25_000),
                              cycle_ns=(260_000, 350_000), jitter_ns=20),
}


def crc6(bits):
    """BiSS CRC-6, poly 0x43, start 0, MSB first; returns the CRC before inversion."""
    reg = 0
    for b in bits:
        fb = (b & 1) ^ ((reg >> 5) & 1)
        reg = (reg << 1) & 0x3F
        if fb:
            reg ^= CRC_POLY
    return reg


def crc16_left_aligned(bits):
    """Same CRC in a 16-bit register: poly 0x0C00, start 0, MSB first; top 6 bits = crc6."""
    reg = 0
    for b in bits:
        fb = (b & 1) ^ ((reg >> 15) & 1)
        reg = (reg << 1) & 0xFFFF
        if fb:
            reg ^= 0x0C00
    return reg


def data_bits(w0, w1):
    mt = (w0 >> 8) & 0xFF
    return ([(mt >> (7 - k)) & 1 for k in range(8)] + [(w1 >> (15 - k)) & 1 for k in range(16)]
            + [(w0 >> 1) & 1, w0 & 1])


def _norm(f):
    if isinstance(f, dict):
        d = dict(f)
    else:
        d = dict(w0=f[0], w1=f[1])
    for k, v in dict(bad_crc=False, busy=None, timeout_ns=None, no_ack=False, early_ack=False, cds=0,
                     extra_clocks=0, short=None, gap_ns=None, half_ns=None, no_stop=False,
                     late_slo_ns=None, force_gap_ns=None).items():
        d.setdefault(k, v)
    return d


def _ticks(ns, clock_hz):
    return int(round(ns * clock_hz / 1e9))


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else dict(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0

    def pick(r):
        lo, hi = r
        return rng.uniform(lo, hi) if rng else (lo + hi) / 2

    def pick_int(r):
        lo, hi = r
        return rng.randint(lo, hi) if rng else lo

    ma, slo = [], []
    t = 10_000.0
    prev_start = None
    for f in frames:
        d = _norm(f)
        if prev_start is not None and d["force_gap_ns"] is not None:
            t = prev_start + d["force_gap_ns"]
        elif prev_start is not None:
            t = max(t + 2_000, prev_start + (d["gap_ns"] if d["gap_ns"] is not None else pick(p["cycle_ns"])))
        start = t
        prev_start = start
        half = d["half_ns"] or p["ma_half_ns"]
        busy = d["busy"] if d["busy"] is not None else pick_int(p["busy"])
        bits = data_bits(d["w0"], d["w1"])
        c = crc6(bits) ^ 0x3F
        if d["bad_crc"]:
            c ^= 0x04
        crc_bits = [(c >> (5 - k)) & 1 for k in range(6)]
        # SLO value set at rising edge k (k = 1 is LAT, no change)
        seq = [None, 0] + [0] * busy + [1, d["cds"]] + bits + crc_bits + [0]
        if d["early_ack"]:
            seq[0] = 0
        if d["no_ack"]:
            seq = [None] + [1] * (len(seq) - 1)
        if d["no_stop"]:
            seq[-1] = 1
        n_rise = len(seq)
        if d["short"] is not None:
            n_rise = d["short"]
        n_rise += d["extra_clocks"]
        tt = start
        t_last_rise = start
        for k in range(1, n_rise + 1):
            jf = rng.uniform(-jit, jit) if rng else 0.0
            ma.append((tt + jf, 0))
            tt += half
            jr = rng.uniform(-jit, jit) if rng else 0.0
            ma.append((tt + jr, 1))
            t_last_rise = tt + jr
            if k <= len(seq) and seq[k - 1] is not None:
                dl = d["late_slo_ns"] if (d["late_slo_ns"] is not None and k == 3) else pick(p["slo_delay_ns"])
                slo.append((tt + jr + dl, seq[k - 1]))
            tt += half
        to = d["timeout_ns"] if d["timeout_ns"] is not None else pick(p["timeout_ns"])
        t_rise = t_last_rise + to
        slo.append((t_rise, 1))
        t = t_rise
    out = {}
    for name, ev in (("ma", ma), ("slo", slo)):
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

    def next_edge(self, t, level):
        """First edge strictly after t that goes to `level`."""
        i = bisect.bisect_right(self.t, t)
        while i < len(self.t):
            if self.v[i] == level:
                return self.t[i]
            i += 1
        return None

    def edges_in(self, a, b):
        i = bisect.bisect_right(self.t, a)
        j = bisect.bisect_right(self.t, b)
        return list(zip(self.t[i:j], self.v[i:j]))


def decode(edges, clock_hz, **options):
    nspt = 1e9 / clock_hz
    viol = []
    frames = []
    try:
        ma = _Line(edges.get("ma"), nspt)
        slo = _Line(edges.get("slo"), nspt)
        if ma.v[0] != 1 or slo.v[0] != 1:
            viol.append((0.0, "a line does not start high (idle)"))
        prev_start = None
        idle_from = 0.0          # SLO edges after this time (until next frame) are idle-time toggles
        t = -1.0
        while True:
            f1 = ma.next_edge(t, 0)
            if f1 is None:
                break
            # SLO edges while idle
            for te, lv in slo.edges_in(idle_from, f1):
                viol.append((te, "SLO changed while the bus was idle"))
            if slo.at(f1) != 1:
                viol.append((f1, "MA started a frame before SLO went high (timeout not over)"))
            if prev_start is not None and f1 - prev_start < CYCLE_MIN_NS * (1 - SLACK):
                viol.append((f1, "frames start less than 250 us apart"))
            prev_start = f1
            # collect clock edges of this frame
            falls, rises = [f1], []
            cur = f1
            ended_low = False
            while True:
                r = ma.next_edge(cur, 1)
                if r is None:
                    ended_low = True
                    break
                rises.append(r)
                nf = ma.next_edge(r, 0)
                if nf is None or nf - r > FRAME_END_NS:
                    break
                falls.append(nf)
                cur = nf
            t_stp = rises[-1] if rises else f1
            t = t_stp
            # MA half periods
            for i, fa in enumerate(falls):
                if i < len(rises):
                    lo = rises[i] - fa
                    if not (HALF_MIN_NS * (1 - SLACK) <= lo <= HALF_MAX_NS * (1 + SLACK)):
                        viol.append((fa, "MA low phase outside 800-1250 ns"))
                if i + 1 < len(falls):
                    hi = falls[i + 1] - rises[i]
                    if not (HALF_MIN_NS * (1 - SLACK) <= hi <= HALF_MAX_NS * (1 + SLACK)):
                        viol.append((rises[i], "MA high phase outside 800-1250 ns"))
            if ended_low:
                viol.append((f1, "frame cut short (MA left low)"))
                idle_from = f1
                break
            # SLO edges inside the frame must follow an MA rising edge by 0-400 ns
            for te, lv in slo.edges_in(f1, t_stp + SLO_DELAY_MAX_NS * (1 + SLACK)):
                i = bisect.bisect_right(rises, te) - 1
                if i < 0 or te - rises[i] > SLO_DELAY_MAX_NS * (1 + SLACK):
                    viol.append((te, "SLO changed more than 400 ns after an MA rising edge"))
            # samples at falling edges 2.. (sample i is the bit set at rising edge i-1)
            s = [slo.at(fa) for fa in falls[1:]]
            pos = 0
            ok = True

            def need(n):
                return pos + n <= len(s)

            if not need(2):
                viol.append((f1, "frame cut short")); ok = False
            elif s[0] != 1:
                viol.append((falls[1], "SLO low before the ACK clock (ACK too early)")); ok = False
            elif s[1] != 0:
                viol.append((falls[2], "no ACK: SLO not low after the second MA rising edge")); ok = False
            if ok:
                pos = 2
                busy = 0
                while pos < len(s) and s[pos] == 0:
                    busy += 1
                    pos += 1
                if pos >= len(s):
                    viol.append((f1, "frame cut short (no start bit)")); ok = False
                elif busy > BUSY_MAX:
                    viol.append((falls[pos + 1], "start bit came more than 8 clocks late")); ok = False
            if ok:
                pos += 1  # STR
                if not need(1 + DATA_BITS + 6):
                    viol.append((f1, "frame cut short (data or CRC missing)")); ok = False
            if ok:
                if s[pos] != 0:
                    viol.append((falls[pos + 1], "CDS bit is not 0"))
                pos += 1
                db = s[pos:pos + DATA_BITS]
                pos += DATA_BITS
                cb = s[pos:pos + 6]
                pos += 6
                if pos != len(s):
                    viol.append((falls[pos + 1] if pos + 1 < len(falls) else t_stp,
                                 "MA clocked past the stop bit"))
                if slo.at(t_stp + SLO_DELAY_MAX_NS * (1 + SLACK)) != 0:
                    viol.append((t_stp, "no stop bit: SLO not low after the last MA rising edge"))
                    ok = False
                crc_rx = sum(b << (5 - k) for k, b in enumerate(cb)) ^ 0x3F
                if crc_rx != crc6(db):
                    viol.append((t_stp, "CRC mismatch"))
                    ok = False
                if ok:
                    mt = sum(b << (7 - k) for k, b in enumerate(db[:8]))
                    st = sum(b << (15 - k) for k, b in enumerate(db[8:24]))
                    frames.append(((mt << 8) | (db[24] << 1) | db[25], st))
            # timeout: SLO rises 12.5-40 us after the last rising edge
            tr = slo.next_edge(t_stp + SLO_DELAY_MAX_NS * (1 + SLACK), 1)
            nf = ma.next_edge(t_stp, 0)
            if tr is None or (nf is not None and tr > nf):
                if slo.at(t_stp + SLO_DELAY_MAX_NS * (1 + SLACK)) == 0:
                    viol.append((t_stp, "SLO never went high after the frame (no timeout end)"))
                idle_from = t_stp + SLO_DELAY_MAX_NS * (1 + SLACK)
            else:
                d = tr - t_stp
                if d < TO_MIN_NS * (1 - SLACK) or d > TO_MAX_NS * (1 + SLACK):
                    viol.append((tr, "timeout outside 12.5-40 us"))
                idle_from = tr
        for te, lv in slo.edges_in(idle_from, float("inf")):
            viol.append((te, "SLO changed while the bus was idle"))
    except Exception as exc:  # random wires must never raise
        viol.append((0.0, f"undecodable wire: {type(exc).__name__}"))
    tick = lambda x: int(round(x / nspt))
    return frames, [(tick(x), m) for x, m in sorted(viol, key=lambda v: v[0])]


# ---------------------------------------------------------------- self-test

def self_test():
    clk = 40_000_000
    rng0 = random.Random(3)
    for _ in range(200):
        bits = [rng0.randrange(2) for _ in range(26)]
        assert crc16_left_aligned(bits) >> 10 == crc6(bits)
    base = [(0x0003, 0x0000), (0xFF02, 0xFFFF), (0x1201, 0xA5C3), (0x8000, 0x0001), (0x0000, 0x8000)]
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            got = decode(waveform(base, name, clk, seed), clk)
            assert got == (base, []), (name, seed, got)
    print("clean: all profiles decode with no violations")

    def viol(frames, expect, profile="nominal_500k"):
        fr, v = decode(waveform(frames, profile, clk, 9), clk)
        msgs = [m for _, m in v]
        assert any(expect in m for m in msgs), (expect, msgs)
        return fr, msgs

    g = (0x0103, 0x1234)
    fr, _ = viol([dict(w0=0x0003, w1=0x0001, bad_crc=True), g], "CRC mismatch")
    assert fr == [g], fr
    viol([dict(w0=3, w1=1, busy=9), g], "more than 8 clocks late")
    viol([dict(w0=3, w1=1, no_ack=True), g], "no ACK")
    viol([dict(w0=3, w1=1, early_ack=True), g], "ACK too early")
    viol([dict(w0=3, w1=1, cds=1), g], "CDS bit is not 0")
    viol([dict(w0=3, w1=1, extra_clocks=2), g], "clocked past the stop bit")
    viol([dict(w0=3, w1=1, short=20), g], "cut short")
    viol([dict(w0=3, w1=1, timeout_ns=8_000), g], "timeout outside")
    viol([dict(w0=3, w1=1, timeout_ns=60_000), g], "timeout outside")
    viol([g, dict(w0=3, w1=1, gap_ns=150_000)], "less than 250 us apart")
    viol([dict(w0=3, w1=1, half_ns=600), g], "MA low phase")
    viol([dict(w0=3, w1=1, half_ns=1500), g], "MA high phase")
    viol([dict(w0=3, w1=1, late_slo_ns=700), g], "more than 400 ns after")
    viol([dict(w0=3, w1=0xFFFE, no_stop=True), g], "no stop bit")
    w = waveform([g], "nominal_500k", clk)
    w["slo"] = w["slo"] + [(w["slo"][-1][0] + 4000, 0), (w["slo"][-1][0] + 8000, 1)]
    assert any("while the bus was idle" in m for _, m in decode(w, clk)[1])
    viol([dict(w0=3, w1=1, timeout_ns=35_000), dict(w0=g[0], w1=g[1], force_gap_ns=100_000)],
         "before SLO went high")
    assert any("does not start high" in m for _, m in decode({"ma": [(0, 0)], "slo": [(0, 1)]}, clk)[1])
    w = waveform([g], "nominal_500k", clk)
    w["ma"] = w["ma"] + [(w["ma"][-1][0] + 2_000_000, 0)]
    assert any("MA left low" in m for _, m in decode(w, clk)[1])
    w = waveform([g], "nominal_500k", clk)
    w["slo"] = w["slo"][:-1]
    assert any("never went high" in m for _, m in decode(w, clk)[1])
    print("planted violations: every check fires")

    rng = random.Random(5)
    for _ in range(300):
        w = {}
        for ln in ("ma", "slo"):
            t, lst = 0, [(0, 1)]
            for _ in range(rng.randrange(0, 120)):
                t += rng.choice([1, 10, 40, 80, 400, 2000, 20000])
                lst.append((t, rng.randrange(2)))
            w[ln] = lst
        fr, v = decode(w, clk)
        assert isinstance(fr, list) and isinstance(v, list)
    decode({}, clk)
    decode({"ma": [(0, 0)]}, clk)
    print("random wires: never raise")
    print("self_test passed")


if __name__ == "__main__":
    self_test()
