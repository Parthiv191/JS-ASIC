"""PS/2 device-to-host (keyboard/mouse): held-out reference device and host receiver.

Wire
----
Two open-collector lines, ``"clk"`` and ``"data"``, both idle high. The device drives the
clock. A frame is 11 bits: start 0, 8 data bits LSB first, odd parity, stop 1. The device
changes DATA while CLK is high; the host reads DATA on each falling edge of CLK.

frames
------
``list[int]``: the bytes the device sends, in order. waveform() also accepts
``{"byte": b, "parity": p}`` (force the parity bit) and ``{"byte": b, "stop": 0}`` to plant
errors; decode() returns plain ints.

Timing limits (ns) -- Chapweske, "The PS/2 Mouse/Keyboard Protocol" (which bases them on
the IBM PS/2 Hardware Interface Technical Reference; the IBM table itself was not consulted)
-----------------------------------------------------------------------------------------
=========================================  ================
clock frequency                            10 .. 16.7 kHz
CLK low time, CLK high time (in a frame)   30 000 .. 50 000
DATA change after CLK rising edge (T4)     >= 5 000
DATA change before CLK falling edge (T1)   5 000 .. 25 000
CLK continuously high before the device    >= 50 000
  starts to transmit (drives the start bit)
host inhibit                               CLK held low >= 100 000 by the host
=========================================  ================

Receiver model (decode)
-----------------------
On each CLK falling edge the host samples DATA. Idle: a falling edge with DATA low starts a
frame. Then 10 more falling edges complete it. Reported: start/stop/parity errors, every clock
half-period outside 30-50 us, every DATA transition that happens while CLK is low, sooner than
5 us after a CLK rise, or outside 5-25 us before the next CLK fall, more than one DATA change in
a high phase, and a DATA start-bit fall less than 50 us after the last CLK rise (only checked
when an earlier CLK rise exists in the capture). Host timeout: the frame must complete within
2 ms of its first falling edge (a legal frame takes at most 1.1 ms; Chapweske gives no
device-to-host timeout, 2 ms mirrors her host-to-device limit and is the permissive choice;
the Arduino PS2Keyboard library resets its bit counter after 250 ms without a clock edge).
A frame that times out, or is cut by CLK held low > 100 us (host inhibit), is discarded and
reported. A CLK pulse with DATA high while idle is reported as a stray clock.

Profiles
--------
``spec_fastest``: 16.7 kHz (30 + 30 us), DATA changes 15 us after each rise, 50 us wait.
``spec_slowest``: 10 kHz (50 + 50 us), DATA changes 25 us before each fall (T1 at its 25 us
maximum), 1 ms between bytes. ``ps2dev_arduino``: the ps2dev library (device emulation):
CLKFULL = 40 us per clock phase, CLKHALF = 20 us (DATA changes mid-high), BYTEWAIT = 1000 us
after each byte; +-2 us of software jitter.
Open questions: the device-side 50 us check is phrased as "clock high for 50 us before it
begins to transmit"; we read "begins" as the DATA start-bit fall.
"""

import bisect
import math
import random

SOURCES = [
    "Adam Chapweske, 'The PS/2 Mouse/Keyboard Protocol' (2003), sections 'Communication: "
    "General Description' and 'Device-to-Host' (mirror: burtonsys.com/ps2_chapweske.htm).",
    "IBM Personal System/2 Hardware Interface Technical Reference, Keyboard and Auxiliary "
    "Device Controller (data/clock timing table) - via Chapweske; not consulted directly.",
    "ps2dev Arduino library src/ps2dev.cpp: CLKFULL 40, CLKHALF 20, BYTEWAIT 1000 (us).",
    "PS2Keyboard Arduino library (P. Stoffregen) ps2interrupt(): 250 ms inter-bit reset.",
]

LOW_MIN, LOW_MAX = 30_000, 50_000
HIGH_MIN, HIGH_MAX = 30_000, 50_000
T4_MIN = 5_000
T1_MIN, T1_MAX = 5_000, 25_000
PRESEND_MIN = 50_000
FRAME_TIMEOUT = 2_000_000
INHIBIT = 100_000

PROFILES = {
    "spec_fastest": {"clk_low_ns": 30_000, "clk_high_ns": 30_000, "t1_ns": 15_000,
                     "wait_ns": 50_000, "jitter_ns": 0},
    "spec_slowest": {"clk_low_ns": 50_000, "clk_high_ns": 50_000, "t1_ns": 25_000,
                     "wait_ns": 1_000_000, "jitter_ns": 0},
    "ps2dev_arduino": {"clk_low_ns": 40_000, "clk_high_ns": 40_000, "t1_ns": 20_000,
                       "wait_ns": 1_020_000, "jitter_ns": 2_000},
}


class _Sig:
    def __init__(self, edges):
        ticks, levels = [], []
        for t, v in sorted(edges, key=lambda e: e[0]):
            v = 1 if v else 0
            if ticks and t == ticks[-1]:
                levels[-1] = v
                if len(levels) >= 2 and levels[-2] == v:
                    ticks.pop()
                    levels.pop()
                continue
            if levels and levels[-1] == v:
                continue
            ticks.append(t)
            levels.append(v)
        if not ticks:
            ticks, levels = [0], [1]
        self.t, self.v = ticks, levels

    def at(self, tick):
        i = bisect.bisect_right(self.t, tick) - 1
        return self.v[max(i, 0)]

    def changes(self):
        return list(zip(self.t[1:], self.v[1:]))

    def changes_in(self, lo, hi):
        i = bisect.bisect_right(self.t, lo)
        out = []
        while i < len(self.t) and self.t[i] <= hi:
            if i > 0:
                out.append((self.t[i], self.v[i]))
            i += 1
        return out

    def next_change(self, tick, level=None):
        """First change strictly after tick (optionally only to `level`)."""
        i = bisect.bisect_right(self.t, tick)
        while i < len(self.t):
            if level is None or self.v[i] == level:
                return self.t[i]
            i += 1
        return None

    def last_change_before(self, tick, level=None):
        i = bisect.bisect_left(self.t, tick) - 1
        while i > 0:
            if level is None or self.v[i] == level:
                return self.t[i]
            i -= 1
        return None


class _Wave:
    def __init__(self, idle):
        self.out = [(0, idle)]

    def set(self, tick, level):
        if tick < self.out[-1][0]:
            raise ValueError("edges out of order")
        if tick == self.out[-1][0] and len(self.out) > 1:
            self.out.pop()
        if level != self.out[-1][1]:
            if tick == 0:
                raise ValueError("change at tick 0")
            self.out.append((tick, level))


def _resolve(profile):
    if isinstance(profile, dict):
        p = dict(PROFILES["ps2dev_arduino"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    k = clock_hz / 1e9
    lo_t = lambda ns: math.ceil(ns * k - 1e-9)  # noqa: E731  (min limit -> round up)
    hi_t = lambda ns: math.floor(ns * k + 1e-9)  # noqa: E731

    def pick(nominal, mn, mx):
        v = nominal + (rng.uniform(-1, 1) * p["jitter_ns"] if rng and p["jitter_ns"] else 0)
        tick = round(v * k)
        a, b = lo_t(mn), hi_t(mx)
        if mn <= nominal <= mx:  # a legal profile stays legal after rounding
            if a > b:
                raise ValueError("clock_hz too coarse for the PS/2 limits")
            tick = min(b, max(a, tick))
        return max(1, tick)

    clk, dat = _Wave(1), _Wave(1)
    t = lo_t(p["wait_ns"]) + 1  # clock has been high since tick 0
    for item in frames:
        if isinstance(item, dict):
            byte = item["byte"]
            par = item.get("parity")
            stop = item.get("stop", 1)
        else:
            byte, par, stop = item, None, 1
        if not 0 <= byte <= 0xFF:
            raise ValueError("bytes only")
        if par is None:
            par = 1 ^ (bin(byte).count("1") & 1)
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [par, stop]
        # start bit: DATA falls, then CLK falls T1 later
        dat.set(t, 0)
        t1 = pick(p["t1_ns"], T1_MIN, T1_MAX)
        t += t1
        for i, b in enumerate(bits):
            if i:
                # CLK is high; DATA changes, then CLK falls t1 later
                high = pick(p["clk_high_ns"], HIGH_MIN, HIGH_MAX)
                t1 = pick(p["t1_ns"], T1_MIN, min(T1_MAX, high / k - T4_MIN))
                if T1_MIN <= p["t1_ns"] <= T1_MAX:  # legal profile: keep T4 >= 5 us
                    t1 = min(t1, high - lo_t(T4_MIN))
                dat.set(t + high - t1, b)
                t += high
            clk.set(t, 0)
            t += pick(p["clk_low_ns"], LOW_MIN, LOW_MAX)
            clk.set(t, 1)
        if stop == 0:
            dat.set(t + lo_t(T4_MIN), 1)
        t += pick(p["wait_ns"], PRESEND_MIN, 10 ** 12)
    return {"clk": clk.out, "data": dat.out}


def decode(edges, clock_hz):
    clk = _Sig(edges["clk"])
    dat = _Sig(edges["data"])
    k = clock_hz / 1e9

    def ns(ticks):
        return ticks / k

    frames, viol = [], []
    falls = [t for t, v in clk.changes() if v == 0]
    i = 0
    while i < len(falls):
        f0 = falls[i]
        r0 = clk.next_change(f0, level=1)
        if dat.at(f0) != 0:
            if r0 is None or ns(r0 - f0) < INHIBIT:
                viol.append((f0, "stray CLK pulse with DATA high (no start bit)"))
            i += 1
            continue
        # a frame: f0 and the next 10 falling edges
        fr = falls[i:i + 11]
        bad = None
        rises = []
        for f in fr:
            if ns(f - f0) > FRAME_TIMEOUT:
                break
            r = clk.next_change(f, level=1)
            if r is None or ns(r - f) > INHIBIT:
                bad = (f, "CLK held low > 100 us inside a frame (host inhibit or stuck)")
                break
            rises.append(r)
        if bad is None and len(fr) < 11:
            bad = (f0, "frame incomplete at end of capture")
        elif bad is None and ns(fr[10] - f0) > FRAME_TIMEOUT:
            bad = (f0, "frame not completed within the 2 ms host timeout")
        if bad is not None:
            viol.append(bad)
            # skip the falling edges of the broken frame
            j = i + 1
            while j < len(falls) and ns(falls[j] - f0) <= FRAME_TIMEOUT and j < i + 11:
                j += 1
            i = j
            continue
        bits = [dat.at(f) for f in fr]
        byte = sum(b << n for n, b in enumerate(bits[1:9]))
        if bits[10] != 1:
            viol.append((fr[10], f"stop bit 0 (byte 0x{byte:02x})"))
        if (sum(bits[1:10]) & 1) != 1:
            viol.append((fr[9], f"parity error (byte 0x{byte:02x}, odd parity)"))
        for j in range(11):
            low = ns(rises[j] - fr[j])
            if not LOW_MIN - 1e-6 <= low <= LOW_MAX + 1e-6:
                viol.append((fr[j], f"CLK low {low / 1000:.2f} us outside 30-50 us (bit {j})"))
            if j < 10:
                high = ns(fr[j + 1] - rises[j])
                if not HIGH_MIN - 1e-6 <= high <= HIGH_MAX + 1e-6:
                    viol.append((rises[j], f"CLK high {high / 1000:.2f} us outside 30-50 us "
                                           f"(after bit {j})"))
        # DATA transitions
        prev_rise = clk.last_change_before(f0, level=1)
        start_fall = dat.last_change_before(f0 + 1, level=0)
        if start_fall is None or start_fall > f0:
            start_fall = f0
        t1 = ns(f0 - start_fall)
        if not T1_MIN - 1e-6 <= t1 <= T1_MAX + 1e-6:
            viol.append((start_fall, f"start bit: DATA fall {t1 / 1000:.2f} us before CLK fall "
                                     f"(5-25 us)"))
        if prev_rise is not None and ns(start_fall - prev_rise) < PRESEND_MIN - 1e-6:
            viol.append((start_fall, f"device started {ns(start_fall - prev_rise) / 1000:.2f} us "
                                     f"after CLK went high (needs >= 50 us)"))
        for j in range(11):
            for e, _lvl in dat.changes_in(fr[j], rises[j] - 1):
                viol.append((e, f"DATA changed while CLK low (bit {j})"))
            if j < 10:
                ch = dat.changes_in(rises[j] - 1, fr[j + 1])
                if len(ch) > 1:
                    viol.append((ch[1][0], f"DATA changed {len(ch)} times in one CLK high phase"))
                for e, _lvl in ch[:1]:
                    after = ns(e - rises[j])
                    before = ns(fr[j + 1] - e)
                    if after < T4_MIN - 1e-6:
                        viol.append((e, f"DATA changed {after / 1000:.2f} us after CLK rise "
                                        f"(>= 5 us)"))
                    if not T1_MIN - 1e-6 <= before <= T1_MAX + 1e-6:
                        viol.append((e, f"DATA changed {before / 1000:.2f} us before CLK fall "
                                        f"(5-25 us)"))
        frames.append(byte)
        i += 11
    return frames, viol
