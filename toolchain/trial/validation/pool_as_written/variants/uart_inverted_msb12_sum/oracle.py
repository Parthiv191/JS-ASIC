"""Oracle for uart_inverted_msb12_sum.

An asynchronous serial line like a UART, changed three ways: every level is inverted (idle low,
start bit high, data bit 1 low), each character carries 12 data bits sent most significant bit
first, and characters travel in packets of four whose 12-bit sum is zero.
"""
import bisect
import random

SOURCES = (
    "Invented variant of asynchronous start-stop serial framing (the UART character format of "
    "TIA-232-F / any 8N1 UART): levels inverted, 12 data bits MSB first, one stop bit, and a "
    "packet of 3 data characters plus a check character whose 12-bit sum is zero. "
    "Spec: card.md in this folder."
)

LINE = "line"
IDLE = 0
DATA_BITS = 12
MASK = 0xFFF
BIT_NS = 4000            # 250 kbaud
RATE_TOL = 0.02          # sender bit time 3920-4080 ns
EDGE_SLACK_NS = 150      # per-edge wander plus one 25 ns tick of rounding
PACKET_GAP_BITS = 8      # idle after the check character's stop bit
CHAR_BITS = 1 + DATA_BITS + 1

PROFILES = {
    # bit_ns: bit time; stop_ns: stop bit; char_gap_ns: extra idle between characters of a
    # packet; packet_gap_ns: idle after the check character's stop bit; jitter_ns: per-edge.
    "nominal_250k": dict(bit_ns=4000, stop_ns=4000, char_gap_ns=0, packet_gap_ns=40000,
                         jitter_ns=0),
    "fast_limit_250k": dict(bit_ns=3920, stop_ns=3920, char_gap_ns=0,
                            packet_gap_ns=8 * 3920, jitter_ns=40),
    "slow_limit_250k": dict(bit_ns=4080, stop_ns=4080, char_gap_ns=20000,
                            packet_gap_ns=200000, jitter_ns=40),
    "mcu_two_stop_250k": dict(bit_ns=4010, stop_ns=8020, char_gap_ns=6000,
                              packet_gap_ns=60000, jitter_ns=25),
}


def check_word(d0, d1, d2):
    """The check character C: (d0 + d1 + d2 + C) mod 4096 == 0."""
    return (-(d0 + d1 + d2)) & MASK


# ---------------------------------------------------------------- helpers

def _norm(seq, idle):
    """(ticks, levels): ticks rising from 0, levels alternating; levels[0] is the level at 0."""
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


def _level_at(ticks, levels, t):
    i = bisect.bisect_right(ticks, t) - 1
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
    if isinstance(profile, dict):
        return dict(profile)
    return dict(PROFILES[profile])


# ---------------------------------------------------------------- waveform

def waveform(frames, profile="nominal_250k", clock_hz=40_000_000, rng_seed=None):
    """frames: packets (d0, d1, d2), or (d0, d1, d2, c) to force the check character."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0) if rng else 0
    bit = p["bit_ns"]
    w = _Wire(IDLE, clock_hz)
    t = 10.0 * bit
    for frame in frames:
        data = [int(x) & MASK for x in frame[:3]]
        c = int(frame[3]) & MASK if len(frame) > 3 else check_word(*data)
        chars = data + [c]
        for ci, word in enumerate(chars):
            slots = [1] + [1 - ((word >> (DATA_BITS - 1 - b)) & 1) for b in range(DATA_BITS)] + [0]
            for k, lv in enumerate(slots):
                if lv != w.level:
                    u = rng.uniform(-jit, jit) if jit else 0.0
                    w.set(t + k * bit + u, lv)
            t += DATA_BITS * bit + bit + p["stop_ns"]
            t += p["char_gap_ns"] if ci < 3 else p["packet_gap_ns"]
    return {LINE: w.ev}


# ---------------------------------------------------------------- decode

def decode(edges, clock_hz=40_000_000, bit_ns=BIT_NS, **options):
    """Return (frames, violations). A good packet decodes to (d0, d1, d2); a packet whose sum is
    not zero decodes to (d0, d1, d2, c) and logs a violation."""
    viol = []
    ticks, levels = _norm((edges or {}).get(LINE, []), IDLE)
    k = clock_hz / 1e9
    T = bit_ns * k

    def tol(n_bits):
        return (RATE_TOL * n_bits * bit_ns + EDGE_SLACK_NS) * k

    if levels[0] != IDLE:
        viol.append((0, "line not idle low at start"))
    rises = [ticks[i] for i in range(1, len(ticks)) if levels[i] == 1]
    chars = []                       # (start tick, value)
    search_from = 0
    prev_start = None
    for s in rises:
        if s < search_from:
            continue
        if _level_at(ticks, levels, s + 0.5 * T) != 1:
            viol.append((s, "start bit shorter than half a bit"))
            search_from = s + 1
            continue
        value = 0
        for b in range(DATA_BITS):
            lv = _level_at(ticks, levels, s + (1.5 + b) * T)
            value = (value << 1) | (1 - lv)
        stop_at = s + (CHAR_BITS - 0.5) * T
        if _level_at(ticks, levels, stop_at) != 0:
            viol.append((s, "framing error: stop bit high"))
            search_from = stop_at
            continue
        lo = bisect.bisect_right(ticks, s)
        hi = bisect.bisect_right(ticks, stop_at)
        for e in ticks[lo:hi]:
            rel = e - s
            nb = int(round(rel / T))
            if nb < 1 or nb > CHAR_BITS - 1 or abs(rel - nb * T) > tol(nb):
                viol.append((e, "edge off the bit grid (bit time outside 3920-4080 ns)"))
                break
        if prev_start is not None and len(chars) % 4 != 0:
            if s - prev_start < CHAR_BITS * T - tol(CHAR_BITS):
                viol.append((s, "stop bit shorter than one bit"))
        if prev_start is not None and len(chars) % 4 == 0:
            n = CHAR_BITS + PACKET_GAP_BITS
            if s - prev_start < n * T - tol(n):
                viol.append((s, "packet gap shorter than 8 bit times"))
        chars.append((s, value))
        prev_start = s
        search_from = stop_at
    frames = []
    full = len(chars) - len(chars) % 4
    for j in range(0, full, 4):
        d0, d1, d2, c = (v for _, v in chars[j:j + 4])
        if (d0 + d1 + d2 + c) & MASK:
            viol.append((chars[j + 3][0], "bad checksum"))
            frames.append((d0, d1, d2, c))
        else:
            frames.append((d0, d1, d2))
    if len(chars) % 4:
        viol.append((chars[full][0], "incomplete packet: %d characters" % (len(chars) % 4)))
    if levels[-1] != IDLE:
        viol.append((ticks[-1], "line not idle low at end of wire"))
    return frames, viol


# ---------------------------------------------------------------- self-test

def _fires(viol, text):
    return any(text in m for _, m in viol)


def self_test():
    rng = random.Random(7)
    base = [(0x000, 0x000, 0x000), (0xFFF, 0xFFF, 0xFFF), (0xFFF, 0x001, 0x000),
            (0x555, 0xAAA, 0x800), (0x123, 0x456, 0x789)]
    base += [tuple(rng.randrange(4096) for _ in range(3)) for _ in range(6)]
    n = 0
    for name in PROFILES:
        for seed in [None, 1, 2, 3, 4, 5]:
            got = decode(waveform(base, name, rng_seed=seed))
            assert got == (base, []), (name, seed, got)
            n += 1
    # another tick rate gives the same answer
    got = decode(waveform(base, "slow_limit_250k", clock_hz=50_000_000, rng_seed=9),
                 clock_hz=50_000_000)
    assert got == (base, []), got

    # planted violations
    f, v = decode(waveform([(0x123, 0x456, 0x789, 0x000)], "nominal_250k"))
    assert f == [(0x123, 0x456, 0x789, 0x000)] and _fires(v, "bad checksum"), v

    wire = waveform([(1, 2, 3)], "nominal_250k")
    ev = wire[LINE]
    s = ev[1][0]                                   # first start edge
    stop_mid = s + int(13.5 * 160)
    bad = sorted(ev + [(stop_mid - 20, 1), (stop_mid + 20, 0)])
    assert _fires(decode({LINE: bad})[1], "framing error")

    bad = [(0, 0), (100, 1), (140, 0)] + [(t + 400, l) for t, l in ev[1:]]
    assert _fires(decode({LINE: bad})[1], "start bit shorter")

    p = dict(PROFILES["nominal_250k"], bit_ns=4300)
    assert _fires(decode(waveform([(0x555, 0x555, 0x555)], p))[1], "off the bit grid")
    p = dict(PROFILES["nominal_250k"], bit_ns=3700, char_gap_ns=20000)
    assert _fires(decode(waveform([(0x555, 0x555, 0x555)], p))[1], "off the bit grid")

    p = dict(PROFILES["nominal_250k"], stop_ns=2500)
    assert _fires(decode(waveform([(0xFFF, 0xFFF, 0xFFF)], p))[1], "stop bit shorter")

    p = dict(PROFILES["nominal_250k"], packet_gap_ns=20000)
    assert _fires(decode(waveform([(1, 2, 3), (4, 5, 6)], p))[1], "packet gap")

    ev = waveform([(1, 2, 3)], "nominal_250k")[LINE]
    cut = [e for e in ev if e[0] < 10 * 160 + 2 * 14 * 160 - 10]
    f, v = decode({LINE: cut})
    assert f == [] and _fires(v, "incomplete packet"), v

    assert _fires(decode({LINE: [(0, 1)]})[1], "not idle low at start")

    # random wires never raise
    for i in range(300):
        r = random.Random(i)
        evs = [(r.randrange(-5, 200000), r.choice([0, 1, 2, None])) for _ in range(r.randrange(60))]
        decode({LINE: evs}, clock_hz=r.choice([40_000_000, 39_200_000, 40_800_000]))
        decode({"other": evs})
    decode({LINE: [("x", 1), (5,), None]})
    print("uart_inverted_msb12_sum oracle: %d clean decodes and every planted violation fired" % n)
    print("self-test passed")


if __name__ == "__main__":
    self_test()
