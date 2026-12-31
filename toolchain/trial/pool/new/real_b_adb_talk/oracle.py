"""Oracle: Apple Desktop Bus (ADB), Talk transactions to a device at address 2.

One open-drain line `adb`, idle high. Frames are (command, data) pairs: command = the 8-bit
command byte, data = the 16-bit reply (first byte in bits 15-8), or None when no device answers.
The wire has both parties on it; a profile gives the host's and the device's timings.
`waveform` also takes a profile as a dict.
"""

import random

SOURCES = [
    "Apple, Guide to the Macintosh Family Hardware, 2nd ed. (1990), ch. 8 'Apple Desktop Bus'; "
    "timing table as given at https://retrotechwiki.com/Apple_Desktop_Bus: bit cell 100 us "
    "(host +-3 %, device +-30 %), '0' = 65 % low, '1' = 35 % low, attention 800 us low +-3 %, "
    "sync 65 us high +-3 %, stop-to-start Tlt 140-260 us, command byte = address(4) "
    "command(2) register(2), Talk = 11, data packet = start bit '1', 2-8 bytes, stop bit",
    "Microchip AN591 'Apple Desktop Bus (ADB)' (bit order MSB first, stop bit = '0' bit)",
    "Task setting (this card): Talk only, 2-byte replies, device address 2, device timing held "
    "to +-5 % (inside ADB's +-30 %), no service requests, no collisions, transactions >= 400 us apart.",
]

ATT = (776000, 824000)
SYNC = (63000, 67000)
H_CELL = (97000, 103000)
H_LOW1 = (32000, 38000)
H_LOW0 = (62000, 68000)
H_STOP = (62000, 68000)
TLT = (140000, 260000)        # host stop-bit rise -> device start-bit fall
D_CELL = (95000, 105000)
D_LOW1 = (30000, 40000)
D_LOW0 = (60000, 70000)
D_STOP = (60000, 70000)
THRESH = 50000                # a low shorter than this is a 1
ATT_MIN_READ = 500000         # a low at least this long is an attention
NO_REPLY = 300000             # no start bit by then: no answer
GAP = 400000                  # line released this long before the next attention
DEV_ADDR = 2

PROFILES = {
    "nominal": dict(lead=200000, att=800000, sync=65000, h_cell=100000, h_low1=35000,
                    h_low0=65000, h_stop=65000, tlt=200000, d_cell=100000, d_low1=35000,
                    d_low0=65000, d_stop=65000, gap=1000000, jitter=500),
    "fast_limit": dict(lead=100000, att=776000, sync=63000, h_cell=97000, h_low1=32000,
                       h_low0=62000, h_stop=62000, tlt=140000, d_cell=95000, d_low1=30000,
                       d_low0=60000, d_stop=60000, gap=400000, jitter=500),
    "slow_limit": dict(lead=300000, att=824000, sync=67000, h_cell=103000, h_low1=38000,
                       h_low0=68000, h_stop=68000, tlt=260000, d_cell=105000, d_low1=40000,
                       d_low0=70000, d_stop=70000, gap=2000000, jitter=500),
    "fast_host_slow_device": dict(lead=100000, att=776000, sync=63000, h_cell=97000,
                                  h_low1=32000, h_low0=62000, h_stop=62000, tlt=260000,
                                  d_cell=105000, d_low1=40000, d_low0=70000, d_stop=70000,
                                  gap=400000, jitter=500),
}


def _profile(profile):
    return dict(profile) if isinstance(profile, dict) else dict(PROFILES[profile])


def is_for_device(cmd):
    return (cmd >> 4) == DEV_ADDR and (cmd >> 2) & 3 == 3


def waveform(frames, profile, clock_hz=40_000_000, rng_seed=None):
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter", 0)

    def j(key, lim):
        v = p[key]
        if rng is None or not jit:
            return v
        return min(lim[1], max(lim[0], v + rng.uniform(-jit, jit)))

    ev = []                     # (ns, level)
    t = p["lead"]

    def bit(b, cell_k, low1_k, low0_k, cell_lim, low1_lim, low0_lim):
        nonlocal t
        cell = j(cell_k, cell_lim)
        low = j(low1_k, low1_lim) if b else j(low0_k, low0_lim)
        ev.append((t, 0))
        ev.append((t + low, 1))
        t += cell

    for f in frames:
        cmd, data = f
        cmd &= 0xFF
        ev.append((t, 0))
        t += j("att", ATT)
        ev.append((t, 1))
        t += j("sync", SYNC)
        for k in range(8):
            bit((cmd >> (7 - k)) & 1, "h_cell", "h_low1", "h_low0", H_CELL, H_LOW1, H_LOW0)
        ev.append((t, 0))
        t += j("h_stop", H_STOP)
        ev.append((t, 1))
        if data is not None:
            t += j("tlt", TLT)
            bits = [1] + [(int(data) >> (15 - k)) & 1 for k in range(16)]
            for b in bits:
                bit(b, "d_cell", "d_low1", "d_low0", D_CELL, D_LOW1, D_LOW0)
            ev.append((t, 0))
            t += j("d_stop", D_STOP)
            ev.append((t, 1))
        t += j("gap", (GAP, 10 ** 9))
    k = clock_hz / 1e9
    res = [(0, 1)]
    for tt, lv in ev:
        tick = int(round(tt * k))
        if lv != res[-1][1]:
            res.append((tick, lv))
    return {"adb": res}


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
    wire = _norm(edges, "adb", 1)
    segs = []                    # (level, start_tick, dur_ns or None)
    for i, (t, lv) in enumerate(wire):
        end = wire[i + 1][0] if i + 1 < len(wire) else None
        segs.append((lv, t, None if end is None else (end - t) * ns))
    frames, viol = [], []
    if segs[0][0] != 1:
        viol.append((0, "bus not idle high at start"))

    def chk(d, lim, t, msg):
        if d is not None and not (lim[0] - tol <= d <= lim[1] + tol):
            viol.append((t, msg))

    n = len(segs)
    i = 0
    last_release = None
    while i < n:
        lv, t, d = segs[i]
        if lv == 1:
            i += 1
            continue
        if d is None:
            viol.append((t, "bus stuck low"))
            break
        if d < ATT_MIN_READ - tol:
            viol.append((t, "stray low pulse on an idle bus"))
            i += 1
            continue
        # attention
        if last_release is not None and (t - last_release) * ns < GAP - tol:
            viol.append((t, "attention too soon after the previous transaction"))
        chk(d, ATT, t, "attention length out of range")
        i += 1

        def pairs(count, cell_lim, low1_lim, low0_lim, who):
            """Read `count` bits starting at segs[i] (a low). Returns bits or None."""
            nonlocal i
            out = []
            for _ in range(count):
                if i + 1 >= n or segs[i][0] != 0 or segs[i][2] is None or segs[i + 1][2] is None:
                    return None
                (_, tl, dl), (_, th, dh) = segs[i], segs[i + 1]
                if dl >= ATT_MIN_READ - tol:
                    return None
                b = 1 if dl < THRESH else 0
                chk(dl, low1_lim if b else low0_lim, tl, who + " bit low time out of range")
                chk(dl + dh, cell_lim, tl, who + " bit cell out of range")
                out.append(b)
                i += 2
            return out

        if i >= n or segs[i][2] is None:
            viol.append((t, "transaction cut short"))
            break
        chk(segs[i][2], SYNC, segs[i][1], "sync length out of range")
        i += 1
        bits = pairs(8, H_CELL, H_LOW1, H_LOW0, "host")
        if bits is None or i + 1 >= n or segs[i][2] is None:
            viol.append((t, "transaction cut short"))
            continue
        cmd = int("".join(map(str, bits)), 2)
        ts, ds = segs[i][1], segs[i][2]
        if ds >= ATT_MIN_READ - tol:
            viol.append((ts, "transaction cut short"))
            continue
        chk(ds, H_STOP, ts, "host stop bit out of range")
        if ds < THRESH:
            viol.append((ts, "host stop bit is not a zero"))
        i += 1
        stop_rise = segs[i][1]
        wait = segs[i][2]
        if (cmd >> 2) & 3 != 3:
            viol.append((t, "command is not a Talk"))
        if wait is None or wait > NO_REPLY + tol:
            if is_for_device(cmd):
                viol.append((stop_rise, "device did not answer its Talk"))
            frames.append((cmd, None))
            last_release = stop_rise
            i += 1
            continue
        chk(wait, TLT, stop_rise, "stop-to-start time out of range")
        if not is_for_device(cmd):
            viol.append((stop_rise, "device answered a command not addressed to it"))
        i += 1
        rbits = pairs(17, D_CELL, D_LOW1, D_LOW0, "device")
        if rbits is None or i + 1 >= n:
            viol.append((stop_rise, "reply cut short"))
            continue
        if rbits[0] != 1:
            viol.append((stop_rise, "reply start bit is not a one"))
        tds, dds = segs[i][1], segs[i][2]
        if dds is None or dds >= ATT_MIN_READ - tol:
            viol.append((tds, "reply cut short"))
            continue
        chk(dds, D_STOP, tds, "device stop bit out of range")
        if dds < THRESH:
            viol.append((tds, "device stop bit is not a zero"))
        i += 1
        last_release = segs[i][1]
        frames.append((cmd, int("".join(map(str, rbits[1:])), 2)))
    return frames, viol


def self_test():
    clk = 40_000_000
    frames = [(0x2C, 0x1234), (0x2F, 0x6203), (0x2C, 0x0000), (0x2D, 0xFFFF), (0x2E, 0x8001),
              (0x2C, 0x7F80)]
    n = 0
    for name in PROFILES:
        for seed in (None, 1, 2, 3):
            for c in (clk, 48_000_000):
                got = decode(waveform(frames, name, c, seed), c)
                assert got == (frames, []), (name, seed, c, got)
                n += 1
    mixed = [(0x2C, 0xA55A), (0x3C, None), (0x2D, 0x0F0F), (0x5C, None), (0x2C, 0x0001)]
    for name in PROFILES:
        assert decode(waveform(mixed, name, clk, 9), clk) == (mixed, []), name
    print("clean round trips:", n + 1)

    def fires(tag, wire, text, frames_expected=None):
        f, v = decode(wire, clk)
        assert any(text in m for _, m in v), (tag, v)
        if frames_expected is not None:
            assert f == frames_expected, (tag, f)
        print("  fires:", tag, "->", text)

    nom = dict(PROFILES["nominal"], jitter=0)
    one = [(0x2C, 0x1234)]
    fires("short attention", waveform(one, dict(nom, att=700000), clk), "attention length", one)
    fires("long sync", waveform(one, dict(nom, sync=72000), clk), "sync length", one)
    fires("host cell", waveform(one, dict(nom, h_cell=106000), clk), "host bit cell", one)
    fires("host low1", waveform(one, dict(nom, h_low1=28000), clk), "host bit low time", one)
    fires("host low0", waveform(one, dict(nom, h_low0=72000), clk), "host bit low time", one)
    fires("host stop", waveform(one, dict(nom, h_stop=75000), clk), "host stop bit out", one)
    fires("early reply", waveform(one, dict(nom, tlt=120000), clk), "stop-to-start", one)
    fires("late reply", waveform(one, dict(nom, tlt=280000), clk), "stop-to-start", one)
    fires("dev cell", waveform(one, dict(nom, d_cell=110000), clk), "device bit cell", one)
    fires("dev low", waveform(one, dict(nom, d_low0=73000), clk), "device bit low time", one)
    fires("dev stop", waveform(one, dict(nom, d_stop=80000), clk), "device stop bit out", one)
    fires("close", waveform(one * 2, dict(nom, gap=350000), clk), "too soon", one * 2)
    fires("no answer", waveform([(0x2C, None)], nom, clk), "did not answer", [(0x2C, None)])
    fires("wrong answer", waveform([(0x3C, 0x1111)], nom, clk), "not addressed to it")
    fires("listen", waveform([(0x28, None)], nom, clk), "not a Talk")
    w = waveform(one, nom, clk)["adb"]
    fires("cut reply", {"adb": w[:-10]}, "reply cut short")
    fires("cut command", {"adb": w[:8]}, "cut short")
    w2 = list(w)
    w2.insert(1, (2000, 0))
    w2.insert(2, (3000, 1))
    fires("stray pulse", {"adb": w2}, "stray low pulse", one)
    # reply start bit sent as a zero
    fires("start zero", {"adb": waveform([(0x2C, 0x1234)], dict(nom, d_low1=65000), clk)["adb"]},
          "start bit is not a one")
    fires("stuck low", {"adb": [(0, 1), (1000, 0)]}, "stuck low")
    fires("idle low", {"adb": [(0, 0)]}, "not idle high")
    fires("stop is one", waveform(one, dict(nom, h_stop=35000), clk), "host stop bit is not a zero")

    rng = random.Random(5)
    for trial in range(3000):
        t, ed = 0, [(0, rng.randint(0, 1))]
        for _ in range(rng.randint(0, 80)):
            t += rng.choice([1, 1400, 2600, 4000, 32000, rng.randint(0, 40000)])
            ed.append((t, rng.randint(0, 1)))
        wire = {"adb": ed} if trial % 100 else {"adb": [(None, None), ("q", 1)]}
        f, v = decode(wire, clk)
        assert not any("decoder error" in m for _, m in v), (trial, v)
    print("random wires: ok")
    print("self-test passed")


if __name__ == "__main__":
    self_test()
