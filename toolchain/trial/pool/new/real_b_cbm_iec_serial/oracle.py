"""Oracle: Commodore serial bus (IEC, as on the VIC-20 / C64 / 1541), byte transfer with EOI.

Two open-drain lines, `clk` and `data`, idle high (released). Frames are words, one per byte:
bits 7-0 = the byte, bit 8 = 1 for the last byte of a message (sent with EOI).
The wire has both parties on it (the talker drives `clk` and the data bits, the listener the
handshakes on `data`); a profile gives both parties' timings. `waveform` also takes a dict.
"""

import bisect
import random

SOURCES = [
    "J. Butterfield, 'How the VIC/64 Serial Bus Works', Compute! July 1983: ready-to-send, "
    "ready-for-data, EOI by delay > 200 us acknowledged by a >= 60 us DATA pulse, bits LSB "
    "first valid while CLK is released, frame handshake within 1000 us",
    "Commodore 64 Programmer's Reference Guide (1982), Serial bus timing: Tne <= 200 us, "
    "Ts >= 20 us, Tv >= 20 us, Tf <= 1000 us, Tbb >= 100 us, Tye >= 200 us, Tei >= 60 us, "
    "Try <= 60 us",
    "M. Steil, 'Commodore Peripheral Bus: Part 4: Standard Serial', "
    "https://www.pagetable.com/?p=1135 (step-by-step byte transfer)",
    "C64 KERNAL ROM ISOUR routine: LSB first, a 1 bit leaves DATA released (high)",
    "Task setting (this card): no ATN line; a message starts with the talker pulling CLK and the "
    "listener answering by pulling DATA; it ends after the EOI byte with both lines released; "
    "the timing windows below are this task's choices inside the sources' limits.",
]

LP = (0, 1000000)          # CLK fall (message start) -> listener pulls DATA
TBB = (100000, 1000000)    # DATA fall (start answer / frame ack) -> talker releases CLK
RFD = (0, 2000000)         # CLK rise -> listener releases DATA (ready for data)
TNE = (0, 150000)          # DATA rise -> talker pulls CLK (not the last byte)
TYE = (200000, 300000)     # DATA rise -> listener pulls DATA (EOI acknowledgement)
TEI = (60000, 100000)      # EOI acknowledgement low time
TRY = (0, 60000)           # end of EOI acknowledgement -> talker pulls CLK
TS = (25000, 200000)       # CLK low before each bit's CLK rise
SETUP = 20000              # DATA steady this long before CLK rises
HOLD = 1000                # DATA steady this long after CLK falls
TV = (20000, 100000)       # CLK high for each bit
REL = 20000                # after the 8th bit's CLK fall the talker releases DATA within this
TF = (30000, 1000000)      # 8th bit's CLK fall -> listener pulls DATA (frame acknowledgement)
IDLE_MIN = 200000          # both lines released this long before a new message

PROFILES = {
    "nominal": dict(lead=300000, lp=20000, tbb=120000, rfd=30000, tne=40000, tye=250000,
                    tei=80000, tr=20000, ts=70000, tv=40000, rel=5000, dset=10000,
                    tf=40000, idle=500000, jitter=2000),
    "fast_limit": dict(lead=300000, lp=5000, tbb=100000, rfd=2000, tne=2000, tye=200000,
                       tei=60000, tr=2000, ts=25000, tv=20000, rel=2000, dset=4000,
                       tf=30000, idle=200000, jitter=500),
    "slow_limit": dict(lead=300000, lp=900000, tbb=1000000, rfd=2000000, tne=150000,
                       tye=300000, tei=100000, tr=60000, ts=200000, tv=100000, rel=20000,
                       dset=30000, tf=1000000, idle=1000000, jitter=500),
    "drive_like": dict(lead=500000, lp=50000, tbb=150000, rfd=60000, tne=60000, tye=230000,
                       tei=70000, tr=30000, ts=80000, tv=60000, rel=10000, dset=20000,
                       tf=100000, idle=2000000, jitter=3000),
}

# Lower bounds used when jitter is applied (keeps edges of different parties apart).
_JLIM = dict(lp=(1000, LP[1]), tbb=TBB, rfd=(1000, RFD[1]), tne=(1000, TNE[1]), tye=TYE,
             tei=TEI, tr=(1000, TRY[1]), ts=TS, tv=TV, tf=TF, idle=(IDLE_MIN, 10 ** 9))


def _profile(profile):
    return dict(profile) if isinstance(profile, dict) else dict(PROFILES[profile])


def messages(frames):
    """Split frame words into messages; a word with bit 8 set ends one."""
    out, cur = [], []
    for w in frames:
        cur.append(int(w) & 0x1FF)
        if w & 0x100:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def waveform(frames, profile, clock_hz=40_000_000, rng_seed=None):
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter", 0)

    def j(key):
        v = p[key]
        if rng is None or not jit or key not in _JLIM:
            return v
        lo, hi = _JLIM[key]
        return min(hi, max(lo, v + rng.uniform(-jit, jit)))

    ev = []        # (ns, seq, driver, pulled)
    seq = [0]

    def put(t, drv, pulled):
        seq[0] += 1
        ev.append((t, seq[0], drv, pulled))

    t = p["lead"]
    for mi, msg in enumerate(messages(frames)):
        if mi:
            t += j("idle")
        put(t, "tc", True)                      # talker pulls CLK: message start
        t += j("lp")
        put(t, "ld", True)                      # listener answers
        ref = t
        for w in msg:
            eoi = bool(w & 0x100)
            t = ref + j("tbb")
            put(t, "tc", False)                 # ready to send
            t += j("rfd")
            put(t, "ld", False)                 # ready for data
            if not eoi:
                t += j("tne")
            else:
                t += j("tye")
                put(t, "ld", True)              # EOI acknowledgement
                t += j("tei")
                put(t, "ld", False)
                t += j("tr")
            put(t, "tc", True)
            fall = t
            for k in range(8):
                b = (w >> k) & 1
                ts = j("ts")
                if not b:
                    put(fall + p["dset"], "td", True)
                rise = fall + ts
                put(rise, "tc", False)
                fall = rise + j("tv")
                put(fall, "tc", True)
                if not b:
                    put(fall + p["rel"], "td", False)
            ref = fall + j("tf")
            put(ref, "ld", True)                # frame acknowledgement
            t = ref
        if msg and msg[-1] & 0x100:
            t = ref + j("tbb")
            put(t, "tc", False)
            t += j("rfd")
            put(t, "ld", False)                 # bus idle
    ev.sort()
    k = clock_hz / 1e9
    st = {"tc": False, "td": False, "ld": False}
    out = {"clk": [(0, 1)], "data": [(0, 1)]}
    for tt, _, drv, pulled in ev:
        st[drv] = pulled
        tick = int(round(tt * k))
        lv = {"clk": 0 if st["tc"] else 1, "data": 0 if (st["td"] or st["ld"]) else 1}
        for line in out:
            if lv[line] != out[line][-1][1]:
                if out[line][-1][0] == tick:
                    out[line][-1] = (tick, lv[line])
                else:
                    out[line].append((tick, lv[line]))
    for line in out:            # drop no-op entries left by same-tick merges
        res = [out[line][0]]
        for e in out[line][1:]:
            if e[1] != res[-1][1]:
                res.append(e)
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


class _Cut(Exception):
    pass


def _decode(edges, clock_hz):
    clock_hz = float(clock_hz) if clock_hz else 40e6
    ns = 1e9 / clock_hz
    tol = ns
    W = {"clk": _norm(edges, "clk", 1), "data": _norm(edges, "data", 1)}
    T = {ln: [t for t, _ in W[ln]] for ln in W}
    frames, viol = [], []

    def level(ln, tick):
        return W[ln][bisect.bisect_right(T[ln], tick) - 1][1]

    def nxt(ln, after):
        """First edge tick strictly after `after`, or None."""
        i = bisect.bisect_right(T[ln], after)
        return T[ln][i] if i < len(T[ln]) else None

    def between(ln, a, b):
        """Edge ticks with a < tick < b (b None = to the end)."""
        i = bisect.bisect_right(T[ln], a)
        out = []
        while i < len(T[ln]) and (b is None or T[ln][i] < b):
            out.append(T[ln][i])
            i += 1
        return out

    def chk(d_ticks, lim, t, msg):
        d = d_ticks * ns
        if not (lim[0] - tol <= d <= lim[1] + tol):
            viol.append((t, msg))

    def need(x, t, msg):
        if x is None:
            viol.append((t, msg))
            raise _Cut()
        return x

    def _message(f):
        """Parse one message from its CLK fall. Returns the tick the bus went idle."""
        d = need(nxt("data", f), f, "listener did not answer the message start")
        r0 = nxt("clk", f)
        if r0 is not None and r0 < d:
            viol.append((r0, "listener did not answer the message start"))
            raise _Resync(r0)
        chk(d - f, LP, d, "listener answered the message start too late")
        ref, eoi_prev = d, False
        while True:
            # ready to send
            r = need(nxt("clk", ref), ref, "message cut short")
            early = between("data", ref, r + 1)
            if early:
                viol.append((early[0], "listener released data before ready-to-send"))
                raise _Resync(early[0])
            chk(r - ref, TBB, r, "ready-to-send out of range")
            # ready for data
            u = need(nxt("data", r), r, "listener never became ready for data")
            cf = nxt("clk", r)
            if cf is not None and cf < u:
                viol.append((cf, "talker pulled clock before ready-for-data"))
                raise _Resync(cf)
            chk(u - r, RFD, u, "ready-for-data too late")
            if eoi_prev:
                return u
            cf = need(cf, u, "message cut short")
            dmoves = between("data", u, cf + 1)
            if dmoves:
                df = dmoves[0]
                dr = dmoves[1] if len(dmoves) > 1 else None
                chk(df - u, TYE, df, "EOI acknowledgement out of range")
                if dr is None or dr > cf:
                    viol.append((df, "EOI acknowledgement not released before the byte"))
                    raise _Resync(cf)
                chk(dr - df, TEI, dr, "EOI acknowledgement length out of range")
                if len(dmoves) > 2:
                    viol.append((dmoves[2], "data moved before the first bit"))
                chk(cf - dr, TRY, cf, "talker slow to resume after the EOI acknowledgement")
                eoi = True
            else:
                eoi = False
                if (cf - u) * ns > TNE[1] + tol:
                    viol.append((cf, "talker slow to start a byte"))
            prev_fall, value = cf, 0
            for k in range(8):
                rise = need(nxt("clk", prev_fall), prev_fall, "message cut short")
                fall = need(nxt("clk", rise), rise, "message cut short")
                chk(rise - prev_fall, TS, rise, "clock low before a bit out of range")
                chk(fall - rise, TV, fall, "clock high for a bit out of range")
                for e in between("data", prev_fall - 1, rise + 1):
                    if (e - prev_fall) * ns < HOLD - tol:
                        viol.append((e, "data changed right after the clock fell"))
                    elif (rise - e) * ns < SETUP - tol:
                        viol.append((e, "data not set up before the clock rose"))
                for e in between("data", rise, fall + 1):
                    viol.append((e, "data changed while the clock was high"))
                value |= level("data", rise) << k
                prev_fall = fall
            # talker releases data, listener acknowledges the frame
            if level("data", prev_fall - 1) == 1 and not between("data", prev_fall - 1, prev_fall + 1):
                rel = prev_fall
            else:
                rel = need(nxt("data", prev_fall - 1), prev_fall,
                           "talker did not release data after the last bit")
                if level("data", rel) != 1 or (rel - prev_fall) * ns > REL + tol:
                    viol.append((rel, "talker did not release data after the last bit"))
                elif (rel - prev_fall) * ns < HOLD - tol:
                    viol.append((rel, "data changed right after the clock fell"))
            fa = nxt("data", rel)
            nclk = nxt("clk", prev_fall)
            if fa is None:
                viol.append((prev_fall, "no frame acknowledgement"))
                raise _Cut()
            if nclk is not None and nclk < fa:
                viol.append((nclk, "talker released clock before the frame acknowledgement"))
                raise _Resync(nclk)
            chk(fa - prev_fall, TF, fa, "frame acknowledgement out of range")
            frames.append(value | (0x100 if eoi else 0))
            ref, eoi_prev = fa, eoi

    if W["clk"][0][1] != 1 or W["data"][0][1] != 1:
        viol.append((0, "bus not idle at start"))
    t = 0
    idle_since = None
    while True:
        f = nxt("clk", t)
        if f is None or level("clk", f) != 0:
            for e in between("data", t, None):
                viol.append((e, "data moved while the bus was idle"))
                break
            if f is not None:           # a CLK rise while idle: skip it
                t = f
                continue
            break
        moved = between("data", t, f + 1)
        if moved:
            viol.append((moved[0], "data moved while the bus was idle"))
        if level("data", f) != 1:
            viol.append((f, "message started with data low"))
        if idle_since is not None and (f - idle_since) * ns < IDLE_MIN - tol:
            viol.append((f, "message started too soon after the previous one"))
        idle_since = None
        try:
            t = _message(f)
            idle_since = t
        except _Cut:
            break
        except _Resync as r:
            t = max(r.tick, f)
    return frames, viol


class _Resync(Exception):
    def __init__(self, tick):
        Exception.__init__(self)
        self.tick = tick


def self_test():
    clk = 40_000_000
    frames = [0x41, 0x42, 0x143, 0x1FF, 0x00, 0x55, 0xAA, 0x180, 0x0F, 0x1F0]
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
    msg = [0x12, 0x134]
    fires("slow start answer", waveform(msg, dict(nom, lp=1100000), clk), "start too late", msg)
    fires("short tbb", waveform(msg, dict(nom, tbb=80000), clk), "ready-to-send", msg)
    fires("slow rfd", waveform(msg, dict(nom, rfd=2100000), clk), "ready-for-data too late", msg)
    fires("slow tne", waveform(msg, dict(nom, tne=170000), clk), "slow to start a byte", msg)
    fires("early eoi ack", waveform(msg, dict(nom, tye=180000), clk), "EOI acknowledgement out", msg)
    fires("short eoi ack", waveform(msg, dict(nom, tei=40000), clk), "EOI acknowledgement length",
          msg)
    fires("slow resume", waveform(msg, dict(nom, tr=80000), clk), "slow to resume", msg)
    fires("short ts", waveform(msg, dict(nom, ts=22000, dset=1500, rel=1200), clk), "clock low before a bit",
          msg)
    fires("long tv", waveform(msg, dict(nom, tv=120000), clk), "clock high for a bit", msg)
    fires("late setup", waveform(msg, dict(nom, dset=60000), clk), "not set up", msg)
    fires("no hold", waveform(msg, dict(nom, dset=500, rel=500), clk), "right after the clock fell",
          msg)
    fires("late release", waveform([0x00, 0x100], dict(nom, rel=25000, dset=30000, tf=60000), clk),
          "did not release data", [0x00, 0x100])
    fires("early release", waveform([0x00, 0x100], dict(nom, rel=400, dset=2000), clk),
          "right after the clock fell", [0x00, 0x100])
    fires("late frame ack",waveform(msg, dict(nom, tf=1100000), clk), "frame acknowledgement out",
          msg)
    fires("short idle", waveform([0x101, 0x102], dict(nom, idle=150000), clk), "too soon",
          [0x101, 0x102])
    w = waveform([0x101], nom, clk)
    fires("cut", {"clk": w["clk"][:6], "data": w["data"]}, "cut short")
    # data moves while CLK is high during a bit
    w = waveform([0x1FF], nom, clk)
    r1, f1 = w["clk"][4][0], w["clk"][5][0]           # first bit's CLK rise and fall
    mid = (r1 + f1) // 2
    w["data"] = sorted(w["data"] + [(mid, 0), (mid + 40, 1)])
    fires("glitch while clk high", w, "while the clock was high")
    fires("idle data glitch", {"clk": [(0, 1)], "data": [(0, 1), (100, 0), (200, 1)]},
          "while the bus was idle")
    fires("no listener", {"clk": [(0, 1), (10000, 0), (90000, 1)], "data": [(0, 1)]},
          "did not answer")
    fires("not idle", {"clk": [(0, 0)], "data": [(0, 1)]}, "not idle at start")
    # listener releases DATA before the talker's ready-to-send
    fires("early rfd", {"clk": [(0, 1), (10000, 0), (40000, 1)],
                        "data": [(0, 1), (12000, 0), (20000, 1)]}, "before ready-to-send")
    # talker pulls CLK while the listener still holds DATA (no ready-for-data)
    fires("no rfd wait", {"clk": [(0, 1), (10000, 0), (20000, 1), (21000, 0)],
                          "data": [(0, 1), (12000, 0), (40000, 1)]}, "before ready-for-data")
    # no frame acknowledgement at the end of the wire
    w = waveform([0x1FF], nom, clk)
    last_fall = [t for t, lv in w["clk"] if lv == 0][-1]
    fires("no frame ack", {"clk": [e for e in w["clk"] if e[0] <= last_fall],
                           "data": [e for e in w["data"] if e[0] <= last_fall + 100]},
          "no frame acknowledgement")

    w = waveform([0x1FF], nom, clk)
    fires("eoi ack held", {"clk": w["clk"], "data": w["data"][:4] + w["data"][5:]},
          "not released before the byte")
    w = waveform([0x1FF], dict(nom, tr=50000), clk)
    dr = w["data"][4][0]
    w["data"] = sorted(w["data"] + [(dr + 400, 0), (dr + 440, 1)])
    fires("data before first bit", w, "data moved before the first bit")
    w = waveform([0x1FF], nom, clk)
    r_end = w["clk"][-1][0]
    w["data"] = w["data"][:-2] + [(r_end + 400, 0), (r_end + 2000, 1)]
    fires("clock before frame ack", w, "before the frame acknowledgement")
    fires("start with data low", {"clk": [(0, 1), (10000, 0)], "data": [(0, 1), (5000, 0)]},
          "started with data low")
    fires("never ready", {"clk": [(0, 1), (1000, 0), (10000, 1)], "data": [(0, 1), (2000, 0)]},
          "never became ready")

    rng = random.Random(3)
    for trial in range(3000):
        wire = {}
        for ln in ("clk", "data"):
            t, ed = 0, [(0, rng.randint(0, 1))]
            for _ in range(rng.randint(0, 60)):
                t += rng.choice([0, 1, 40, 800, 1600, 4000, rng.randint(0, 50000)])
                ed.append((t, rng.randint(0, 1)))
            wire[ln] = ed
        if trial % 100 == 0:
            wire = {"clk": [(None, 0)], "data": 5}
        f, v = decode(wire, clk)
        assert not any("decoder error" in m for _, m in v), (trial, v)
    print("random wires: ok")
    print("self-test passed")


if __name__ == "__main__":
    self_test()
