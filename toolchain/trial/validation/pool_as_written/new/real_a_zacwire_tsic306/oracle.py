"""Oracle: ZACwire digital output of an IST TSic 306 temperature sensor (11-bit reading).

One transmission = two packets, each: start bit, 8 data bits MSB first, even parity bit.
Packet 1 carries 00000 + T10..T8, packet 2 carries T7..T0. Duty-cycle coded bits in a 125 us
window: start = 50 % low, logic 1 = 25 % low, logic 0 = 75 % low; the line idles high.
Frames are 16-bit words (packet1 << 8 | packet2); waveform() also takes dicts for planted faults.
"""
import bisect
import random

SOURCES = [
    "ZMD AG & IST AG: TSic Technical Notes - ZACwire Digital Output, Rev. 2.3, 2006: 1.1 packet "
    "(start, 8 data bits MSB first, even parity, 8 kHz / 125 us window, idle high, two packets with a "
    "stop bit between them, 5 MSBs of packet 1 zero-padded), 1.2 bit encoding (start 50 %, logic 1 "
    "75 %, logic 0 25 % duty), 1.3 reading with Tstrobe",
]

T_NOM_NS = 125_000
T_MIN_NS, T_MAX_NS = 106_250, 143_750      # +-15 %
SPACING_TOL = 0.05                          # falling edges inside a packet: +-5 % of the packet's T
LOW_TOL = 0.125                             # low time within +-T/8 of nominal
STOP_MIN, STOP_MAX = 0.5, 2.0               # high stop between packets, in T (after parity window)
GAP_MIN_NS = 1_000_000                      # idle between transmissions
NEW_TX_NS = 600_000                         # a silence this long separates transmissions
SLACK = 0.02

PROFILES = {
    "nominal_8khz": dict(t_ns=(125_000, 125_000), stop_t=(1.0, 1.0), gap_ns=(2_000_000, 2_000_000), jitter=0.01),
    "fast_limit": dict(t_ns=(107_500, 107_500), stop_t=(0.55, 0.6), gap_ns=(1_030_000, 1_050_000), jitter=0.01),
    "slow_limit": dict(t_ns=(142_500, 142_500), stop_t=(1.9, 1.95), gap_ns=(4_000_000, 5_000_000), jitter=0.01),
    "warm_sensor": dict(t_ns=(118_000, 132_000), stop_t=(0.9, 1.1), gap_ns=(1_500_000, 3_000_000), jitter=0.02),
}


def _parity_even(b):
    return bin(b & 0xFF).count("1") & 1


def _norm(f):
    if isinstance(f, dict):
        d = dict(f)
    else:
        d = dict(value=f)
    for k, v in dict(bad_parity=None, t_ns=None, stop_t=None, gap_ns=None, low_override=None,
                     spacing_skew=None, packets=2, bits=8).items():
        d.setdefault(k, v)
    return d


def _ticks(ns, clock_hz):
    return int(round(ns * clock_hz / 1e9))


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else dict(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter", 0) if rng else 0

    def pick(r):
        lo, hi = r
        return rng.uniform(lo, hi) if rng else (lo + hi) / 2

    ev = []
    t = 200_000.0
    first = True
    for f in frames:
        d = _norm(f)
        if not first:
            t += d["gap_ns"] if d["gap_ns"] is not None else pick(p["gap_ns"])
        first = False
        T = d["t_ns"] or pick(p["t_ns"])
        v = d["value"] & 0xFFFF
        for pk, byte in enumerate(((v >> 8) & 0xFF, v & 0xFF)[:d["packets"]]):
            par = _parity_even(byte)
            if d["bad_parity"] == pk + 1:
                par ^= 1
            bits = [(byte >> (7 - k)) & 1 for k in range(8)][:d["bits"]] + [par]
            lows = [0.5] + [0.25 if b else 0.75 for b in bits]
            for k, lo in enumerate(lows):
                if d["low_override"] is not None and d["low_override"][0] == pk and d["low_override"][1] == k:
                    lo = d["low_override"][2]
                start = t + k * T
                if d["spacing_skew"] is not None and d["spacing_skew"][0] == pk and k >= d["spacing_skew"][1]:
                    start += d["spacing_skew"][2] * T
                j1 = rng.uniform(-jit, jit) * T if (rng and k) else 0.0
                j2 = rng.uniform(-jit, jit) * T if rng else 0.0
                ev.append((start + j1, 0))
                ev.append((start + j1 + lo * T + j2, 1))
            t += len(lows) * T
            if pk == 0:
                t += (d["stop_t"] if d["stop_t"] is not None else pick(p["stop_t"])) * T
    lst = [(0, 1)]
    for tn, lv in sorted(ev, key=lambda x: x[0]):
        tk = max(_ticks(tn, clock_hz), lst[-1][0])
        if lv != lst[-1][1]:
            lst.append((tk, lv))
    return {"zac": lst}


# ---------------------------------------------------------------- decode

def decode(edges, clock_hz, **options):
    nspt = 1e9 / clock_hz
    viol = []
    frames = []
    try:
        pts = []
        for e in sorted(edges.get("zac") or [(0, 1)], key=lambda x: x[0]):
            lv = 1 if e[1] else 0
            if not pts or lv != pts[-1][1]:
                pts.append((e[0] * nspt, lv))
        if not pts or pts[0][1] != 1:
            viol.append((0.0, "line does not start high (idle)"))
        # low pulses: (fall time, low duration or None if the line ends low)
        pulses = []
        for i, (tt, lv) in enumerate(pts):
            if lv == 0 and i > 0:
                nxt = pts[i + 1][0] if i + 1 < len(pts) else None
                pulses.append((tt, None if nxt is None else nxt - tt))
        if pts and pts[-1][1] == 0:
            viol.append((pts[-1][0], "line left low at the end"))
        i = 0
        prev_end = None            # end of the previous transmission's last window
        while i < len(pulses):
            # one transmission: packets separated by short stops
            tx_start = pulses[i][0]
            if prev_end is not None and tx_start - prev_end < GAP_MIN_NS * (1 - SLACK):
                viol.append((tx_start, "idle between transmissions shorter than 1 ms"))
            packets = []
            ok = True
            while i < len(pulses):
                pk_start = pulses[i][0]
                group = [pulses[i]]
                j = i + 1
                while j < len(pulses) and len(group) < 10 and pulses[j][0] - group[-1][0] < 1.6 * T_MAX_NS:
                    group.append(pulses[j])
                    j += 1
                i = j
                if len(group) < 10 or any(g[1] is None for g in group):
                    viol.append((pk_start, "incomplete packet (fewer than 10 bits)"))
                    ok = False
                    pend = group[-1][0] + T_NOM_NS
                    packets.append(None)
                else:
                    T = (group[9][0] - group[0][0]) / 9.0
                    if T < T_MIN_NS * (1 - SLACK) or T > T_MAX_NS * (1 + SLACK):
                        viol.append((pk_start, "bit window outside 106.25-143.75 us"))
                        ok = False
                    for a, b in zip(group, group[1:]):
                        if abs((b[0] - a[0]) - T) > SPACING_TOL * T:
                            viol.append((b[0], "bit window length uneven inside a packet"))
                            ok = False
                            break
                    st = group[0][1] / T
                    if abs(st - 0.5) > LOW_TOL:
                        viol.append((pk_start, "start bit low time not 50 % of the window"))
                        ok = False
                    byte = 0
                    bits = []
                    for g in group[1:]:
                        x = g[1] / T
                        if abs(x - 0.25) <= LOW_TOL:
                            bits.append(1)
                        elif abs(x - 0.75) <= LOW_TOL:
                            bits.append(0)
                        else:
                            viol.append((g[0], "bit low time neither 25 % nor 75 % of the window"))
                            ok = False
                            bits.append(1 if x < 0.5 else 0)
                    for b in bits[:8]:
                        byte = (byte << 1) | b
                    if (sum(bits[:8]) + bits[8]) & 1:
                        viol.append((pk_start, f"parity error in packet {len(packets) + 1}"))
                        ok = False
                    packets.append(byte)
                    pend = group[9][0] + T
                # next packet of this transmission?
                if len(packets) == 2 or i >= len(pulses):
                    break
                nxt = pulses[i][0]
                if nxt - pend > NEW_TX_NS:
                    break
                stop = nxt - pend
                Tref = T if packets[-1] is not None else T_NOM_NS
                if stop < STOP_MIN * Tref * (1 - SLACK) or stop > STOP_MAX * Tref * (1 + SLACK):
                    viol.append((nxt, "stop between packets outside 0.5-2 bit windows"))
                    ok = False
            prev_end = pend
            if len(packets) != 2:
                viol.append((tx_start, "transmission without a second packet"))
                ok = False
            elif ok:
                if packets[0] & 0xF8:
                    viol.append((tx_start, "packet 1 padding bits (7..3) not zero"))
                frames.append((packets[0] << 8) | packets[1])
    except Exception as exc:  # random wires must never raise
        viol.append((0.0, f"undecodable wire: {type(exc).__name__}"))
    tick = lambda x: int(round(x / nspt))
    return frames, [(tick(x), m) for x, m in sorted(viol, key=lambda v: v[0])]


# ---------------------------------------------------------------- self-test

def self_test():
    clk = 40_000_000
    base = [0x0000, 0x07FF, 0x0496, 0x0155, 0x02AA, 0x0001, 0x0700]
    for name in PROFILES:
        for seed in (None, 1, 2, 3, 4):
            got = decode(waveform(base, name, clk, seed), clk)
            assert got == (base, []), (name, seed, got)
    print("clean: all profiles decode with no violations")

    def viol(frames, expect, profile="nominal_8khz"):
        fr, v = decode(waveform(frames, profile, clk, 11), clk)
        msgs = [m for _, m in v]
        assert any(expect in m for m in msgs), (expect, msgs)
        return fr, msgs

    g = 0x0321
    fr, _ = viol([dict(value=0x0123, bad_parity=1), g], "parity error in packet 1")
    assert fr == [g], fr
    fr, _ = viol([dict(value=0x0123, bad_parity=2), g], "parity error in packet 2")
    assert fr == [g], fr
    viol([dict(value=0x0123, t_ns=95_000), g], "bit window outside")
    viol([dict(value=0x0123, t_ns=160_000), g], "bit window outside")
    viol([dict(value=0x0123, low_override=(0, 0, 0.3)), g], "start bit low time")
    viol([dict(value=0x0123, low_override=(1, 3, 0.5)), g], "neither 25 % nor 75 %")
    viol([dict(value=0x0123, spacing_skew=(1, 4, 0.2)), g], "uneven")
    viol([dict(value=0x0123, stop_t=0.2), g], "stop between packets")
    viol([dict(value=0x0123, stop_t=3.0), g], "stop between packets")
    viol([dict(value=0x0123, packets=1), g], "without a second packet")
    viol([dict(value=0x0123, bits=6), g], "incomplete packet")
    viol([g, dict(value=0x0123, gap_ns=700_000)], "shorter than 1 ms")
    fr, _ = viol([0x1234, g], "padding bits")
    assert fr == [0x1234, g]
    w = waveform([g], "nominal_8khz", clk)
    w["zac"].append((w["zac"][-1][0] + 4000, 0))
    assert any("left low" in m for _, m in decode(w, clk)[1])
    assert any("does not start high" in m for _, m in decode({"zac": [(0, 0)]}, clk)[1])
    print("planted violations: every check fires")

    rng = random.Random(5)
    for _ in range(300):
        t, lst = 0, [(0, 1)]
        for _ in range(rng.randrange(0, 120)):
            t += rng.choice([1, 100, 1250, 2500, 3750, 5000, 50000])
            lst.append((t, rng.randrange(2)))
        fr, v = decode({"zac": lst}, clk)
        assert isinstance(fr, list) and isinstance(v, list)
    decode({}, clk)
    decode({"zac": [(0, 0)]}, clk)
    print("random wires: never raise")
    print("self_test passed")


if __name__ == "__main__":
    self_test()
