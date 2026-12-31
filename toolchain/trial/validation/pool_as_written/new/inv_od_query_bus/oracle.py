"""Oracle for inv_od_query_bus: a one-wire open-drain request/reply bus with pulse-width bits.

The host sends a break and a 16-bit request; the device answers after a turnaround with a
16-bit reply on the same wire. Bits are low pulses: 10 us = 0, 30 us = 1, with 10 us high
between bits. Standard library only. Times are in ns inside the oracle; wires are in ticks.
A frame is (request, reply), reply None when the device stays silent.
"""
import random

SOURCES = "invented for this trial; card.md is the whole spec"

LINE = "bus"
IDLE = 1

NOM = dict(brk_ns=150_000, bh_ns=20_000, t0_ns=10_000, t1_ns=30_000, rec_ns=10_000,
           idle_ns=100_000)
TA_NOM_NS = 30_000
TOL = 0.04
SLACK_NS = 250
TA_MIN_NS = 20_000 - SLACK_NS
TA_MAX_NS = 60_000 + SLACK_NS
REPLY_TIMEOUT_NS = 100_000
GAP_CUT_NS = 50_000            # a high of more than 50 us inside a message cuts it short
SHORT_NS, ONE_NS, INVALID_NS, BREAK_NS = 5_000, 20_000, 45_000, 100_000
IDLE_MIN_NS = NOM["idle_ns"] * (1 - TOL) - SLACK_NS


def _scaled(f, ta_ns, jitter_ns):
    p = {k: int(round(v * f)) for k, v in NOM.items()}
    p["ta_ns"] = ta_ns
    p["jitter_ns"] = jitter_ns
    return p


PROFILES = {
    "nominal": _scaled(1.00, 30_000, 100),
    "fast_limit": _scaled(0.96, 20_000, 100),      # 4 % fast, device answers at 20 us
    "slow_limit": _scaled(1.04, 60_000, 100),      # 4 % slow, device answers at 60 us
    "chip_slow_2pct": _scaled(1.02, 30_600, 25),   # a chip pair whose clocks run 2 % slow
}


def _profile(profile):
    if isinstance(profile, dict):
        p = dict(PROFILES["nominal"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def _bits(word):
    return [(word >> (15 - i)) & 1 for i in range(16)]


def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: (request, reply) pairs, reply None for a silent device."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0)

    def j():
        return rng.uniform(-jit, jit) if rng else 0.0

    ev = []

    def low(t, w):
        ev.append((t + j(), 0))
        ev.append((t + w + j(), 1))
        return t + w

    def message(t, word):
        for i, b in enumerate(_bits(word & 0xFFFF)):
            if i:
                t += p["rec_ns"]
            t = low(t, p["t1_ns"] if b else p["t0_ns"])
        return t

    t = float(p["idle_ns"])
    for req, rep in frames:
        t = low(t, p["brk_ns"]) + p["bh_ns"]
        end = message(t, req)
        if rep is None:
            t = end + REPLY_TIMEOUT_NS + p["idle_ns"]
        else:
            t = message(end + p["ta_ns"], rep) + p["idle_ns"]
    k = clock_hz / 1e9
    out = [(0, IDLE)]
    for ns, lvl in ev:
        out.append((max(1, int(round(ns * k))), lvl))
    return {LINE: out}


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
    """Returns ([(request, reply or None), ...], [(tick, message), ...])."""
    tns = 1e9 / clock_hz
    init, trans = _transitions(edges.get(LINE, []), IDLE)
    viol = []

    def V(tick, msg):
        viol.append((int(round(tick)), msg))

    def check(val, nom, msg, tick):
        if abs(val - nom) > nom * TOL + SLACK_NS:
            V(tick, msg)

    lows = []
    fall = None
    if init == 0:
        V(0, "line not idle at start")
        fall = 0
    for t, l in trans:
        if l == 0:
            fall = t
        else:
            lows.append((fall, t))
            fall = None
    if fall is not None:
        lows.append((fall, None))

    frames = []
    st = {"s": "idle", "bits": [], "req": None, "req_end": None, "brk_rise": None,
          "idle_ref": None, "idle_need": IDLE_MIN_NS}

    def end_txn(rep, ref, need):
        if st["s"] in ("ta", "rep"):
            frames.append((st["req"], rep))
        st.update(s="idle", bits=[], idle_ref=ref, idle_need=need)

    prev_rise = 0
    for f, r in lows:
        gap = (f - prev_rise) * tns
        s = st["s"]
        if s in ("req", "rep") and gap > GAP_CUT_NS:
            V(prev_rise + GAP_CUT_NS / tns, "message cut short")
            end_txn(None, prev_rise, IDLE_MIN_NS)
        elif s == "ta" and gap > REPLY_TIMEOUT_NS:
            V(st["req_end"] + REPLY_TIMEOUT_NS / tns, "no reply")
            end_txn(None, st["req_end"], REPLY_TIMEOUT_NS + IDLE_MIN_NS)
        if r is None:
            if st["s"] in ("req", "rep", "ta"):
                V(f, "message cut short")
                end_txn(None, f, IDLE_MIN_NS)
            V(f, "bus left low at end")
            break
        w = (r - f) * tns
        if st["s"] == "ta":
            if w >= BREAK_NS:
                V(f, "break before reply timeout")
                end_txn(None, st["req_end"], 0)
            else:
                if gap < TA_MIN_NS or gap > TA_MAX_NS:
                    V(f, "reply turnaround out of range")
                st.update(s="rep", bits=[])
        if w >= BREAK_NS:
            if st["s"] in ("req", "rep"):
                V(f, "message cut short")
                end_txn(None, prev_rise, 0)
            check(w, NOM["brk_ns"], "break out of tolerance", f)
            if st["idle_ref"] is not None and (f - st["idle_ref"]) * tns < st["idle_need"]:
                V(f, "idle too short before break")
            st.update(s="req", bits=[], brk_rise=r)
            prev_rise = r
            continue
        if w < SHORT_NS or w >= INVALID_NS:
            V(f, "low pulse too short" if w < SHORT_NS else "invalid low pulse")
            if st["s"] in ("req", "rep"):
                end_txn(None, r, IDLE_MIN_NS)
            prev_rise = r
            continue
        bit = 1 if w >= ONE_NS else 0
        check(w, NOM["t1_ns"] if bit else NOM["t0_ns"], "bit low time out of tolerance", f)
        if st["s"] == "idle":
            V(f, "bit outside a message")
            prev_rise = r
            continue
        if st["bits"]:
            check(gap, NOM["rec_ns"], "bit recovery out of tolerance", f)
        elif st["s"] == "req":
            check((f - st["brk_rise"]) * tns, NOM["bh_ns"], "break-to-first-bit out of tolerance", f)
        st["bits"].append(bit)
        if len(st["bits"]) == 16:
            val = int("".join(map(str, st["bits"])), 2)
            if st["s"] == "req":
                st.update(s="ta", req=val, req_end=r, bits=[])
            else:
                end_txn(val, r, IDLE_MIN_NS)
        prev_rise = r
    if st["s"] == "ta":
        V(st["req_end"] + REPLY_TIMEOUT_NS / tns, "no reply")
        end_txn(None, st["req_end"], 0)
    elif st["s"] in ("req", "rep"):
        V(prev_rise, "message cut short")
        end_txn(None, prev_rise, 0)
    return frames, viol


# ---------------------------------------------------------------- self-test

def _msgs(res):
    return [m for _, m in res[1]]


def self_test():
    frames = [(0xC3A5, 0x5A3C), (0x0000, 0xFFFF), (0xFFFF, 0x0000), (0x1234, 0xBEEF),
              (0x8001, 0x7FFE)]
    n = 0
    for name in PROFILES:
        for seed in [None] + list(range(25)):
            got = decode(waveform(frames, name, 40_000_000, seed), 40_000_000)
            assert got == (frames, []), (name, seed, got)
            n += 1
    assert decode(waveform(frames, "nominal", 16_000_000, 2), 16_000_000) == (frames, [])

    def planted(msg, fr, prof=None, edit=None, expect_frames=None):
        w = waveform(fr, prof or "nominal", 40_000_000)
        if edit:
            w = {LINE: edit(w[LINE])}
        res = decode(w, 40_000_000)
        assert msg in _msgs(res), (msg, res)
        if expect_frames is not None:
            assert res[0] == expect_frames, (msg, res)

    one = [(0x1234, 0xABCD)]
    planted("break out of tolerance", one, dict(brk_ns=120_000), expect_frames=one)
    planted("bit low time out of tolerance", one, dict(t0_ns=14_000), expect_frames=one)
    planted("bit recovery out of tolerance", one, dict(rec_ns=15_000), expect_frames=one)
    planted("break-to-first-bit out of tolerance", one, dict(bh_ns=30_000), expect_frames=one)
    planted("reply turnaround out of range", one, dict(ta_ns=70_000), expect_frames=one)
    planted("reply turnaround out of range", one, dict(ta_ns=15_000), expect_frames=one)
    silent = [(0x1111, 0x2222), (0x3333, None), (0x4444, 0x5555)]
    planted("no reply", silent, expect_frames=silent)
    planted("no reply", [(0x3333, None)], expect_frames=[(0x3333, None)])
    planted("idle too short before break", one * 2, dict(idle_ns=50_000), expect_frames=one * 2)
    planted("message cut short", one, dict(rec_ns=60_000), expect_frames=[])
    planted("message cut short", one * 2, edit=lambda e: e[:-6], expect_frames=[one[0], (0x1234, None)])
    planted("low pulse too short", one,
            edit=lambda e: e[:4] + [(e[3][0] + 100, 0), (e[3][0] + 104, 1)] + e[4:],
            expect_frames=[])
    planted("invalid low pulse", one, dict(t1_ns=60_000), expect_frames=[])
    planted("bit outside a message", one,
            edit=lambda e: [e[0], (40, 0), (440, 1)] + e[1:], expect_frames=one)

    def early_break(e):
        end = e[-1][0]
        return e + [(end + 1600, 0), (end + 1600 + 6000, 1)]
    planted("break before reply timeout", [(0x1234, None)], edit=early_break,
            expect_frames=[(0x1234, None)])
    planted("line not idle at start", one, edit=lambda e: [(0, 0), (40, 1)] + e[1:])
    planted("bus left low at end", one, edit=lambda e: e + [(e[-1][0] + 8000, 0)],
            expect_frames=one)

    rng = random.Random(3)
    for _ in range(3000):
        t = 0
        seq = [(0, rng.randint(0, 1))]
        for _ in range(rng.randint(0, 80)):
            t += rng.choice([0, 1, 100, 400, 800, 1200, 2000, 4000, 6000, 9000])
            seq.append((t, rng.randint(0, 1)))
        if rng.random() < 0.2:
            rng.shuffle(seq)
        decode({LINE: seq}, rng.choice([40_000_000, 10_000_000]))
    decode({}, 40_000_000)
    print("inv_od_query_bus self-test: %d round trips, 17 planted checks, 3000 random wires: PASS" % n)


if __name__ == "__main__":
    self_test()
