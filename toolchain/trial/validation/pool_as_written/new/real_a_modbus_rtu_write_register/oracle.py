"""Oracle: Modbus RTU, function 06 (Write Single Register), 4-wire, 19200 baud 8E1.

Frames are tuples (addr, reg, value):
  addr 17 -> a request to the slave and its echo reply, both valid;
  addr 0  -> a valid broadcast request (no reply).
waveform() also takes dicts for planted faults (see _norm).
"""
import bisect
import random

SOURCES = [
    "MODBUS over Serial Line Specification and Implementation Guide V1.02 (modbus.org, 2006): "
    "RTU framing 2.5.1 (11-bit characters, t1.5 and t3.5), even parity default 2.5.1, "
    "CRC-16 6.2.2, 4-wire option 3.3.3, broadcast 2.1",
    "MODBUS Application Protocol Specification V1.1b3 (modbus.org, 2012): 6.6 (06) Write Single Register, "
    "the normal response is an echo of the request",
]

BAUD = 19200
BIT_NS = 1e9 / BAUD                 # 52083.3 ns
CHAR_BITS = 11                      # start + 8 data + even parity + stop
T15_NS = 1.5 * CHAR_BITS * BIT_NS   # 859.4 us
T35_NS = 3.5 * CHAR_BITS * BIT_NS   # 2005.2 us
REPLY_MAX_NS = 20_000_000           # slave must start its reply within 20 ms
SLAVE = 17
FUNC = 6
SLACK = 0.02                        # 2 % allowance on every time limit

PROFILES = {
    # bit_ns: sender bit time; char_gap: idle between characters of one frame (min,max);
    # reply_delay: request end -> reply start; frame_gap: previous frame end -> next request.
    "nominal_19200_8e1": dict(bit_ns=52083, char_gap=(0, 0), reply_delay=(3_000_000, 3_000_000),
                              frame_gap=(3_000_000, 3_000_000), jitter_ns=150),
    "fast_limit_19200_8e1": dict(bit_ns=51562, char_gap=(0, 0), reply_delay=(2_050_000, 2_100_000),
                                 frame_gap=(2_050_000, 2_100_000), jitter_ns=150),
    "slow_limit_19200_8e1": dict(bit_ns=52604, char_gap=(700_000, 780_000), reply_delay=(18_500_000, 19_500_000),
                                 frame_gap=(4_000_000, 6_000_000), jitter_ns=150),
    "usb_rs485_adapter_19200_8e1": dict(bit_ns=52240, char_gap=(0, 250_000), reply_delay=(2_500_000, 8_000_000),
                                        frame_gap=(2_500_000, 10_000_000), jitter_ns=150),
}


def crc16(data):
    """CRC-16/MODBUS: reflected poly 0xA001 (x^16+x^15+x^2+1), init 0xFFFF, no final XOR."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame_bytes(addr, reg, value, func=FUNC, bad_crc=False):
    b = [addr & 255, func & 255, (reg >> 8) & 255, reg & 255, (value >> 8) & 255, value & 255]
    crc = crc16(b)
    if bad_crc:
        crc ^= 0x0100
    return b + [crc & 255, crc >> 8]


def _norm(f):
    if isinstance(f, dict):
        d = dict(f)
    else:
        f = tuple(f)
        if len(f) == 2:
            f = (SLAVE,) + f
        d = dict(addr=f[0], reg=f[1], value=f[2])
    d.setdefault("addr", SLAVE)
    d.setdefault("func", FUNC)
    d.setdefault("bad_crc", False)
    d.setdefault("bad_parity", None)      # index of a request byte sent with wrong parity
    d.setdefault("bad_stop", None)        # index of a request byte sent with a low stop bit
    d.setdefault("char_gaps", None)       # explicit gaps (ns) after each request byte
    d.setdefault("length", None)          # truncate the request to this many bytes
    valid = (not d["bad_crc"] and d["bad_parity"] is None and d["bad_stop"] is None
             and d["func"] == FUNC and d["length"] in (None, 8))
    d.setdefault("reply", valid and d["addr"] == SLAVE)
    d.setdefault("reply_bad_crc", False)
    d.setdefault("reply_value", d["value"])
    d.setdefault("reply_delay_ns", None)
    d.setdefault("gap_before_ns", None)
    d.setdefault("bit_ns", None)
    return d


def _ticks(ns, clock_hz):
    return int(round(ns * clock_hz / 1e9))


def _uart(t, data, bit_ns, gaps, rng, jitter, bad_parity=None, bad_stop=None):
    """Return (edges_ns as list of (t, level)), end time). Starts and ends high."""
    out = []
    for i, byte in enumerate(data):
        bits = [0] + [(byte >> k) & 1 for k in range(8)]
        par = sum(bits[1:]) & 1
        if bad_parity == i:
            par ^= 1
        bits.append(par)
        bits.append(0 if bad_stop == i else 1)
        for k, b in enumerate(bits):
            j = rng.uniform(-jitter, jitter) if (rng and k) else 0.0
            out.append((t + k * bit_ns + j, b))
        t += CHAR_BITS * bit_ns
        if bad_stop == i:
            out.append((t, 1))
        if i < len(data) - 1:
            t += gaps[i] if gaps else 0
    return out, t


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else dict(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0

    def pick(rngpair):
        lo, hi = rngpair
        return rng.uniform(lo, hi) if rng else (lo + hi) / 2

    m, s = [], []
    t = 100_000.0
    first = True
    for f in frames:
        d = _norm(f)
        if not first:
            t += d["gap_before_ns"] if d["gap_before_ns"] is not None else pick(p["frame_gap"])
        first = False
        bit = d["bit_ns"] or p["bit_ns"]
        data = frame_bytes(d["addr"], d["reg"], d["value"], d["func"], d["bad_crc"])
        if d["length"] is not None:
            data = data[:d["length"]]
        gaps = d["char_gaps"] or [pick(p["char_gap"]) for _ in data]
        e, t = _uart(t, data, bit, gaps, rng, jit, d["bad_parity"], d["bad_stop"])
        m += e
        if d["reply"]:
            t += d["reply_delay_ns"] if d["reply_delay_ns"] is not None else pick(p["reply_delay"])
            rdata = frame_bytes(d["addr"], d["reg"], d["reply_value"], d["func"], d["reply_bad_crc"])
            e, t = _uart(t, rdata, p["bit_ns"], [pick(p["char_gap"]) for _ in rdata], rng, jit)
            s += e
    out = {}
    for name, ev in (("mtx", m), ("stx", s)):
        lst = [(0, 1)]
        for tn, lv in ev:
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

    def falls_after(self, t):
        i = bisect.bisect_right(self.t, t)
        while i < len(self.t):
            if self.v[i] == 0 and i > 0 and self.v[i - 1] == 1:
                return self.t[i]
            i += 1
        return None

    def edges_in(self, a, b):
        i = bisect.bisect_right(self.t, a)
        j = bisect.bisect_left(self.t, b)
        return self.t[i:j]


def _chars(line, name, viol):
    chars = []
    t = line.falls_after(-1.0)
    while t is not None:
        if line.at(t + 0.5 * BIT_NS) != 0:
            viol.append((t, f"{name}: start bit shorter than half a bit"))
            t = line.falls_after(t)
            continue
        bits = [line.at(t + (k + 0.5) * BIT_NS) for k in range(CHAR_BITS)]
        ok = True
        for e in line.edges_in(t, t + 10.5 * BIT_NS):
            x = (e - t) / BIT_NS
            if abs(x - round(x)) > 0.3:
                viol.append((e, f"{name}: edge off the 19200 baud bit grid"))
                ok = False
                break
        val = sum(bits[1 + k] << k for k in range(8))
        if (sum(bits[1:9]) + bits[9]) & 1:
            viol.append((t, f"{name}: parity error"))
            ok = False
        if bits[10] != 1:
            viol.append((t, f"{name}: stop bit low (framing error)"))
            ok = False
        chars.append(dict(t0=t, end=t + CHAR_BITS * BIT_NS, val=val, ok=ok))
        t = line.falls_after(t + 10.5 * BIT_NS)
    return chars


def _frames_of(chars, name, viol):
    frames = []
    cur = []
    for c in chars:
        if cur:
            gap = c["t0"] - cur[-1]["end"]
            if gap > T15_NS * (1 + SLACK):
                if gap < T35_NS * (1 - SLACK):
                    viol.append((c["t0"], f"{name}: silence between frames shorter than 3.5 characters"))
                frames.append(cur)
                cur = []
        cur.append(c)
    if cur:
        frames.append(cur)
    out = []
    for fr in frames:
        data = [c["val"] for c in fr]
        ok = all(c["ok"] for c in fr)
        t0, end = fr[0]["t0"], fr[-1]["end"]
        if ok:
            if len(data) != 8:
                viol.append((t0, f"{name}: frame length is not 8 bytes"))
                ok = False
            elif crc16(data[:6]) != data[6] | (data[7] << 8):
                viol.append((t0, f"{name}: CRC mismatch"))
                ok = False
            elif data[1] != FUNC:
                viol.append((t0, f"{name}: function code is not 06"))
                ok = False
        out.append(dict(t0=t0, end=end, data=data, ok=ok))
    return out


def decode(edges, clock_hz, **options):
    nspt = 1e9 / clock_hz
    viol = []
    try:
        lm = _Line(edges.get("mtx"), nspt)
        ls = _Line(edges.get("stx"), nspt)
        reqs = _frames_of(_chars(lm, "mtx", viol), "mtx", viol)
        reps = _frames_of(_chars(ls, "stx", viol), "stx", viol)
        ev = sorted([(f["t0"], 0, f) for f in reqs] + [(f["t0"], 1, f) for f in reps], key=lambda x: (x[0], x[1]))
        frames = []
        pending = None
        last_end = None
        for t0, kind, f in ev:
            if kind == 0:
                if last_end is not None and t0 - last_end < T35_NS * (1 - SLACK):
                    viol.append((t0, "request started less than 3.5 characters after the previous frame"))
                if pending is not None:
                    viol.append((pending["t0"], "no reply to a valid request to address 17"))
                pending = None
                if f["ok"]:
                    a = f["data"][0]
                    if a == SLAVE:
                        pending = f
                    elif a == 0:
                        frames.append((0, (f["data"][2] << 8) | f["data"][3], (f["data"][4] << 8) | f["data"][5]))
                    else:
                        f["other"] = True
            else:
                if pending is None:
                    viol.append((t0, "reply without a valid request to address 17"))
                else:
                    d = t0 - pending["end"]
                    if d < T35_NS * (1 - SLACK):
                        viol.append((t0, "reply started less than 3.5 characters after the request"))
                    if d > REPLY_MAX_NS * (1 + SLACK):
                        viol.append((t0, "reply started later than 20 ms after the request"))
                    if f["ok"]:
                        if f["data"][:6] != pending["data"][:6]:
                            viol.append((t0, "reply does not echo the request"))
                        else:
                            dd = f["data"]
                            frames.append((SLAVE, (dd[2] << 8) | dd[3], (dd[4] << 8) | dd[5]))
                    pending = None
            last_end = f["end"] if last_end is None else max(last_end, f["end"])
        if pending is not None:
            viol.append((pending["t0"], "no reply to a valid request to address 17"))
    except Exception as exc:  # random wires must never raise
        return [], viol + [(0, f"undecodable wire: {type(exc).__name__}")]
    tick = lambda t: int(round(t / nspt))
    return frames, [(tick(t), msg) for t, msg in sorted(viol, key=lambda x: x[0])]


# ---------------------------------------------------------------- self-test

def self_test():
    clk = 40_000_000
    base = [(17, 0x0001, 0x0003), (17, 0x0000, 0xFFFF), (17, 0xA55A, 0x0000), (0, 0x1234, 0x5678), (17, 0xFFFF, 0x8001)]
    assert crc16([0x11, 0x06, 0x00, 0x01, 0x00, 0x03]) == 0x9B9A, hex(crc16([0x11, 0x06, 0x00, 0x01, 0x00, 0x03]))
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            got = decode(waveform(base, name, clk, seed), clk)
            assert got == (base, []), (name, seed, got)
    print("clean: all profiles decode with no violations")

    def viol(frames, expect, profile="nominal_19200_8e1", wave=None):
        w = wave or waveform(frames, profile, clk, 7)
        fr, v = decode(w, clk)
        msgs = [m for _, m in v]
        assert any(expect in m for m in msgs), (expect, msgs)
        return fr, msgs

    g = (17, 1, 2)
    fr, _ = viol([dict(reg=1, value=2, bad_crc=True), g], "mtx: CRC mismatch")
    assert fr == [g]
    viol([dict(reg=1, value=2, bad_parity=3), g], "mtx: parity error")
    viol([dict(reg=1, value=2, bad_stop=5), g], "mtx: stop bit low")
    viol([dict(reg=1, value=2, func=3)], "function code is not 06")
    viol([dict(reg=1, value=2, length=6)], "frame length is not 8 bytes")
    viol([dict(reg=1, value=2, char_gaps=[0, 0, 1_200_000, 0, 0, 0, 0, 0])], "shorter than 3.5 characters")
    viol([dict(reg=1, value=2, char_gaps=[0, 0, 3_000_000, 0, 0, 0, 0, 0])], "frame length is not 8 bytes")
    viol([dict(reg=1, value=2, reply_delay_ns=1_000_000)], "reply started less than 3.5")
    viol([dict(reg=1, value=2, reply_delay_ns=25_000_000)], "later than 20 ms")
    fr, _ = viol([dict(reg=1, value=2, reply=False), g], "no reply to a valid request")
    assert fr == [g]
    viol([dict(reg=1, value=2, reply_value=9)], "does not echo")
    fr, _ = viol([dict(reg=1, value=2, reply_bad_crc=True), g], "stx: CRC mismatch")
    assert fr == [g]
    viol([dict(addr=18, reg=1, value=2, reply=True)], "reply without a valid request")
    viol([dict(reg=1, value=2, bad_crc=True, reply=True)], "reply without a valid request")
    viol([dict(addr=0, reg=1, value=2, reply=True)], "reply without a valid request")
    viol([g, dict(reg=1, value=2, gap_before_ns=1_000_000)], "request started less than 3.5")
    viol([dict(reg=0x5555, value=0x5555, bit_ns=1e9 / 9600)], "mtx:")
    fr, msgs = decode(waveform([dict(addr=18, reg=1, value=2), g], "nominal_19200_8e1", clk), clk)
    assert fr == [g] and msgs == [], (fr, msgs)
    w = waveform([g], "nominal_19200_8e1", clk)
    w["mtx"] = [(0, 1), (40_000, 0), (40_400, 1)] + [(t + 400_000, lv) for t, lv in w["mtx"][1:]]
    assert any("start bit shorter" in m for _, m in decode(w, clk)[1])
    w = waveform([g], "nominal_19200_8e1", clk)
    t0 = w["mtx"][1][0]
    w["mtx"] = w["mtx"][:2] + [(t0 + 3000, 1), (t0 + 3100, 0)] + w["mtx"][2:]
    assert any("off the 19200 baud bit grid" in m for _, m in decode(w, clk)[1])
    print("planted violations: every check fires")

    rng = random.Random(5)
    for _ in range(300):
        w = {}
        for ln in ("mtx", "stx"):
            t, lst = 0, [(0, 1)]
            for _ in range(rng.randrange(0, 80)):
                t += rng.choice([1, 50, 2083, 4000, 40000, 100000, 900000])
                lst.append((t, rng.randrange(2)))
            w[ln] = lst
        fr, v = decode(w, clk)
        assert isinstance(fr, list) and isinstance(v, list)
    decode({}, clk)
    decode({"mtx": [(0, 0)]}, clk)
    print("random wires: never raise")
    print("self_test passed")


if __name__ == "__main__":
    self_test()
