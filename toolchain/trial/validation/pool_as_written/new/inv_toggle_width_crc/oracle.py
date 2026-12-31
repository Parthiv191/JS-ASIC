"""Oracle for inv_toggle_width_crc: a self-clocked run-length code with a CRC-16.

Every bit is one run of the line between two transitions (1T = 0, 2T = 1); the line toggles
after every run. A frame is a 3T low sync run, 16 data bits and 16 CRC bits.
Standard library only. Times are in ns inside the oracle; wires are in ticks of clock_hz.
"""
import random

SOURCES = "invented for this trial; card.md is the whole spec"

LINE = "line"
IDLE = 1

T_NOM_NS = 4000
IDLE_NOM_NS = 24000
TOL = 0.03            # a sender's T is within +-3 % of 4 us
SLACK_NS = 250        # plus +-250 ns per run for edge jitter and tick rounding
IDLE_MIN_NS = IDLE_NOM_NS * (1 - TOL) - SLACK_NS
RESYNC_HIGH_NS = 16000   # after an error, a high of 4T or more before a fall starts a frame
N_RUNS = 33              # sync + 32 bit runs


def _p(t_ns, jitter_ns):
    return dict(t_ns=t_ns, sync_ns=3 * t_ns, idle_ns=6 * t_ns, jitter_ns=jitter_ns)


PROFILES = {
    "nominal": _p(4000, 100),
    "fast_limit": _p(3880, 100),        # T 3 % short, +-100 ns jitter per edge
    "slow_limit": _p(4120, 100),        # T 3 % long, +-100 ns jitter per edge
    "chip_slow_2pct": _p(4080, 25),     # a chip sender whose clock runs 2 % slow
}


def _profile(profile):
    if isinstance(profile, dict):
        p = dict(PROFILES["nominal"])
        if "t_ns" in profile:
            p.update(_p(profile["t_ns"], p["jitter_ns"]))
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def crc16(word):
    """CRC-16/XMODEM of a 16-bit word fed MSB first: poly 0x1021, init 0, no reflection, no xorout."""
    return _crc_bits([(word >> (15 - i)) & 1 for i in range(16)])


def _crc_bits(bits):
    c = 0
    for b in bits:
        fb = ((c >> 15) & 1) ^ b
        c = (c << 1) & 0xFFFF
        if fb:
            c ^= 0x1021
    return c


def waveform(frames, profile="nominal", clock_hz=40_000_000, rng_seed=None):
    """frames: 16-bit words, or (word, crc) pairs to force a CRC (e.g. a bad one)."""
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p.get("jitter_ns", 0)

    def j():
        return rng.uniform(-jit, jit) if rng else 0.0

    ev = []
    t = float(p["idle_ns"])
    for fr in frames:
        if isinstance(fr, (tuple, list)):
            data, c = fr[0] & 0xFFFF, fr[1] & 0xFFFF
        else:
            data, c = fr & 0xFFFF, crc16(fr & 0xFFFF)
        bits = [(data >> (15 - i)) & 1 for i in range(16)] + [(c >> (15 - i)) & 1 for i in range(16)]
        ev.append((t + j(), 0))
        t += p["sync_ns"]
        level = 1
        for b in bits:
            ev.append((t + j(), level))
            t += (b + 1) * p["t_ns"]
            level ^= 1
        ev.append((t + j(), 1))
        t += p["idle_ns"]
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


def _classify(run_ns):
    """Run length in units of T by the receiver's windows: 0 = too short, 4 = too long."""
    if run_ns < 0.5 * T_NOM_NS:
        return 0
    if run_ns < 1.5 * T_NOM_NS:
        return 1
    if run_ns < 2.5 * T_NOM_NS:
        return 2
    if run_ns < 3.5 * T_NOM_NS:
        return 3
    return 4


def decode(edges, clock_hz=40_000_000, **options):
    """Returns (words whose CRC checks, [(tick, message), ...])."""
    tick_ns = 1e9 / clock_hz
    init, trans = _transitions(edges.get(LINE, []), IDLE)
    viol = []

    def V(tick, msg):
        viol.append((int(tick), msg))

    frames = []
    state = "idle"
    if init == 0:
        V(0, "line not idle at start")
        state = "resync"
    had_frame = False
    fr = None
    last_t, level = 0, init
    for t, l in trans:
        run_ns = (t - last_t) * tick_ns      # the run of `level` that just ended
        start_frame = False
        if state == "idle":
            if l == 0:
                if had_frame and run_ns < IDLE_MIN_NS:
                    V(t, "idle too short before frame")
                start_frame = True
        elif state == "frame":
            k = fr["k"]
            n = _classify(run_ns)
            err = None
            if k == 0:
                if n != 3:
                    err = "run too short" if n == 0 else "bad sync run"
            elif n in (1, 2):
                fr["bits"].append(n - 1)
            elif n == 0:
                err = "run too short"
            elif level == 1:
                err = "frame cut short"
            else:
                err = "invalid run in frame"
            if err is None:
                nom = (3 if k == 0 else n) * T_NOM_NS
                if abs(run_ns - nom) > nom * TOL + SLACK_NS:
                    V(last_t, "run out of tolerance")
                fr["k"] = k + 1
                if fr["k"] == N_RUNS:
                    bits = fr["bits"]
                    data = int("".join(map(str, bits[:16])), 2)
                    got = int("".join(map(str, bits[16:])), 2)
                    if crc16(data) == got:
                        frames.append(data)
                    else:
                        V(t, "CRC mismatch")
                    had_frame = True
                    fr = None
                    state = "idle"
            else:
                V(last_t, err)
                fr = None
                state = "resync"
                had_frame = True
        if state == "resync" and not start_frame:
            if l == 0 and level == 1 and run_ns >= RESYNC_HIGH_NS:
                if run_ns < IDLE_MIN_NS:
                    V(t, "idle too short before frame")
                start_frame = True
        if start_frame:
            fr = dict(k=0, bits=[])
            state = "frame"
        last_t, level = t, l
    if state == "frame":
        V(last_t, "frame cut short")
    elif level == 0:
        V(last_t, "line left low at end")
    return frames, viol


# ---------------------------------------------------------------- self-test

def _msgs(res):
    return [m for _, m in res[1]]


def self_test():
    assert _crc_bits([(x >> (7 - i)) & 1 for x in b"123456789" for i in range(8)]) == 0x31C3
    assert crc16(0x1234) == 0x13C6 and crc16(0xFFFF) == 0x1D0F and crc16(0x0001) == 0x1021
    words = [0x1234, 0x0000, 0xFFFF, 0xA55A, 0x8000, 0x0001, 0xC0DE]
    n = 0
    for name in PROFILES:
        for seed in [None] + list(range(25)):
            got = decode(waveform(words, name, 40_000_000, seed), 40_000_000)
            assert got == (words, []), (name, seed, got)
            n += 1
    assert decode(waveform(words, "nominal", 48_000_000, 5), 48_000_000) == (words, [])

    def shift(e, i, d):
        return e[:i] + [(t + d, l) for t, l in e[i:]]

    def planted(msg, frames, prof=None, edit=None, expect_frames=None):
        w = waveform(frames, prof or "nominal", 40_000_000)
        if edit:
            w = {LINE: edit(w[LINE])}
        res = decode(w, 40_000_000)
        assert msg in _msgs(res), (msg, res)
        if expect_frames is not None:
            assert res[0] == expect_frames, (msg, res)

    planted("CRC mismatch", [0x1111, (0x1234, 0x13C7), 0x2222], expect_frames=[0x1111, 0x2222])
    planted("CRC mismatch", [(0x1235, crc16(0x1234))], expect_frames=[])
    planted("run out of tolerance", [0x1234], dict(t_ns=4400), expect_frames=[0x1234])
    planted("bad sync run", [0x1234, 0x5678], dict(sync_ns=8000), expect_frames=[])
    # A 1 us low glitch inside run 1 (high).
    planted("run too short", [0x1234, 0x9999],
            edit=lambda e: e[:3] + [(e[2][0] + 40, 0), (e[2][0] + 42, 1)] + e[3:],
            expect_frames=[0x9999])
    # Run 2 (low, bit 0 of 0x1234) stretched to 3T.
    planted("invalid run in frame", [0x1234, 0x4321], edit=lambda e: shift(e, 4, 320),
            expect_frames=[0x4321])
    # Run 1 (high) stretched to 25 us: the sender stopped; the next fall starts a new frame.
    planted("frame cut short", [0x1234], edit=lambda e: shift(e, 3, 840), expect_frames=[])
    planted("frame cut short", [0x1234, 0x5678], edit=lambda e: e[:-10], expect_frames=[0x1234])
    planted("idle too short before frame", [0x1234, 0x5678], dict(idle_ns=12000),
            expect_frames=[0x1234, 0x5678])
    planted("line not idle at start", [0x1234], edit=lambda e: [(0, 0), (40, 1)] + e[1:])
    # After a CRC error the receiver resyncs; the line then drops and stays low.
    planted("line left low at end", [(0x1234, 0)],
            edit=lambda e: e + [(e[-1][0] + 40, 0), (e[-1][0] + 80, 1), (e[-1][0] + 120, 0)],
            expect_frames=[])

    rng = random.Random(11)
    for _ in range(3000):
        t = 0
        seq = [(0, rng.randint(0, 1))]
        for _ in range(rng.randint(0, 80)):
            t += rng.choice([0, 1, 20, 80, 160, 320, 480, 640, 1000, 5000])
            seq.append((t, rng.randint(0, 1)))
        if rng.random() < 0.2:
            rng.shuffle(seq)
        decode({LINE: seq}, rng.choice([40_000_000, 10_000_000]))
    decode({}, 40_000_000)
    print("inv_toggle_width_crc self-test: %d round trips, 11 planted checks, 3000 random wires: PASS" % n)


if __name__ == "__main__":
    self_test()
