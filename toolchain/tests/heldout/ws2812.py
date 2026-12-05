"""WS2812 / WS2812B / WS2812B-V5 / SK6812 single-wire LED data: held-out sender and LED model.

Wire
----
One line, ``"din"``, idle low. Each bit is a high pulse then a low: a short high (T0H) is 0,
a long high (T1H) is 1. 24 bits per LED, MSB first, in G, R, B order. The first LED keeps the
first 24 bits and forwards the rest. A low time >= RES (reset) latches the data.

frames
------
``list[list[tuple[int, int, int]]]``: one inner list per latch frame (the data sent between
two resets), one ``(g, r, b)`` tuple per LED **in wire order** (green first).

Limits per part (ns; datasheet "+-150 ns" written as ranges)
------------------------------------------------------------
============  ==========  ==========  ==========  ==========  ==============  ==========
part          T0H         T1H         T0L         T1L         TH+TL           RES (min)
============  ==========  ==========  ==========  ==========  ==============  ==========
ws2812        200-500     550-850     650-950     450-750     650-1850        50 000
ws2812b       250-550     650-950     700-1000    300-600     650-1850        50 000
ws2812b_v5    220-380     580-1000    580-1000    580-1000    (not given)     280 000
sk6812        150-450     450-750     750-1050    450-750     650-1850        80 000
============  ==========  ==========  ==========  ==========  ==============  ==========

ws2812: Worldsemi WS2812 datasheet (T0H 0.35, T1H 0.7, T0L 0.8, T1L 0.6 us +-150 ns, RES > 50 us,
TH+TL 1.25 us +-600 ns). ws2812b: Worldsemi WS2812B datasheet (0.4 / 0.8 / 0.85 / 0.45 us
+-150 ns, RES > 50 us). ws2812b_v5: Worldsemi WS2812B-V5 datasheet (ranges as given; RES
> 280 us). sk6812: SK6812 datasheet SPC/SK6812 (0.3 / 0.6 / 0.9 / 0.6 us +-150 ns, Trst 80 us).
The ws2812 and ws2812b values are from memory of the datasheets (not re-fetched); V5 and
SK6812 were checked against copies found online (see SOURCES).

Decoder (as the LED does)
-------------------------
``decode(edges, clock_hz, *, part="ws2812b")``. After each rising edge the LED samples DIN once
at a fixed delay; we put that point midway between the part's T0H max and T1H min
(ws2812 525, ws2812b 600, ws2812b_v5 480, sk6812 450 ns): high at the sample -> 1. A low time
>= RES ends the latch frame; the end of the capture also ends it. Reported: TH outside the
window of the bit it decoded as, TL outside its window (a low time between TxL max and RES is
reported but does not latch: the datasheet only promises a latch at >= RES), TH+TL outside
its range, and a frame whose bit count is not a multiple of 24. The last bit's low time merges
into the reset and is not checked.

Profiles (each names its ``part``)
----------------------------------
``<part>_nominal``, ``<part>_fastest`` (all minimums, reset at RES min) and ``<part>_slowest``
(all maximums, reset 1 ms) for each part; ``adafruit_neopixel_avr16``: Adafruit_NeoPixel
on a 16 MHz AVR, 20 cycles per bit "HHHHHxxxxxxxxLLLLLLL" -> 0 = 312.5/937.5 ns,
1 = 812.5/437.5 ns, 300 us latch; ``fastled_ws2812``: FastLED WS2812Controller800Khz,
T1/T2/T3 = 250/625/375 ns -> 0 = 250/1000, 1 = 875/375 (the RP2040 pico-examples ws2812.pio,
T1=2 T2=5 T3=3 cycles at 8 MHz, gives the same; zero jitter), reset 300 us assumed;
``fastled_sk6812``: SK6812Controller 300/300/600 -> 0 = 300/900, 1 = 600/600.
Open questions: the WS2812B-V5 T1L (580-1000) conflicts with what most drivers send
(375-440 ns): those drivers are legal for ws2812b but get reported for ws2812b_v5, as the
datasheet says. Real parts latch at much shorter lows (~6-50 us) than RES min; we follow the
datasheet. RGBW SK6812 (32 bits) is not modelled.
"""

import bisect
import math
import random

SOURCES = [
    "Worldsemi WS2812 datasheet (Intelligent control LED integrated light source), 'Data "
    "transfer time' table.",
    "Worldsemi WS2812B datasheet (2013-2015 revisions), 'Data transfer time' table.",
    "Worldsemi WS2812B-V5 datasheet (learn.watterott.com/kb/ws281x/WS2812B-v5.pdf; table as "
    "quoted by search results: T0H 220-380 ns, T1H/T0L/T1L 580 ns-1 us, RES > 280 us).",
    "SK6812 datasheet, document SPC/SK6812 Rev. 02 (T0H 0.3, T1H 0.6, T0L 0.9, T1L 0.6 us "
    "+-0.15 us; TH+TL 1.25 us +-600 ns; Trst 80 us).",
    "Adafruit_NeoPixel.cpp (AVR 16 MHz 800 kHz path: 'HHHHHxxxxxxxxLLLLLLL', T=0,5,13; 300 us "
    "latch); FastLED chipsets.h (WS2812Controller800Khz C_NS(250), C_NS(625), C_NS(375); "
    "SK6812Controller 300/300/600); Raspberry Pi pico-examples pio/ws2812/ws2812.pio.",
]

PARTS = {
    "ws2812": {"t0h": (200, 500), "t1h": (550, 850), "t0l": (650, 950), "t1l": (450, 750),
               "period": (650, 1850), "res": 50_000},
    "ws2812b": {"t0h": (250, 550), "t1h": (650, 950), "t0l": (700, 1000), "t1l": (300, 600),
                "period": (650, 1850), "res": 50_000},
    "ws2812b_v5": {"t0h": (220, 380), "t1h": (580, 1000), "t0l": (580, 1000),
                   "t1l": (580, 1000), "period": None, "res": 280_000},
    "sk6812": {"t0h": (150, 450), "t1h": (450, 750), "t0l": (750, 1050), "t1l": (450, 750),
               "period": (650, 1850), "res": 80_000},
}
for _v in PARTS.values():
    _v["sample"] = (_v["t0h"][1] + _v["t1h"][0]) / 2

_NOMINAL = {
    "ws2812": (350, 800, 700, 600, 60_000),
    "ws2812b": (400, 850, 800, 450, 60_000),
    "ws2812b_v5": (300, 790, 790, 790, 300_000),
    "sk6812": (300, 900, 600, 600, 90_000),
}


def _prof(part, t0h, t0l, t1h, t1l, reset, jitter):
    return {"part": part, "t0h_ns": t0h, "t0l_ns": t0l, "t1h_ns": t1h, "t1l_ns": t1l,
            "reset_ns": reset, "jitter_ns": jitter}


PROFILES = {}
for _part, _lim in PARTS.items():
    _n = _NOMINAL[_part]
    PROFILES[f"{_part}_nominal"] = _prof(_part, _n[0], _n[1], _n[2], _n[3], _n[4], 60)
    # SK6812's T1H min (450) equals its T0H max: the fastest legal 1 is 10 ns longer
    _t1h_min = _lim["t1h"][0] + (10 if _lim["t1h"][0] <= _lim["sample"] else 0)
    PROFILES[f"{_part}_fastest"] = _prof(_part, _lim["t0h"][0], _lim["t0l"][0], _t1h_min,
                                         _lim["t1l"][0], _lim["res"], 0)
    PROFILES[f"{_part}_slowest"] = _prof(_part, _lim["t0h"][1], _lim["t0l"][1], _lim["t1h"][1],
                                         _lim["t1l"][1], 1_000_000, 0)
PROFILES["adafruit_neopixel_avr16"] = _prof("ws2812b", 313, 937, 813, 437, 300_000, 0)
PROFILES["fastled_ws2812"] = _prof("ws2812b", 250, 1000, 875, 375, 300_000, 0)
PROFILES["fastled_sk6812"] = _prof("sk6812", 300, 900, 600, 600, 300_000, 0)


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
            ticks, levels = [0], [0]
        self.t, self.v = ticks, levels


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
        p = dict(PROFILES["ws2812b_nominal"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    lim = PARTS[p["part"]]
    rng = random.Random(rng_seed) if rng_seed is not None else None
    k = clock_hz / 1e9

    s_tick = math.floor(lim["sample"] * k + 1e-9)  # last tick that still samples as 0

    def ticks(nominal, window, side=None):
        v = nominal + (rng.uniform(-1, 1) * p["jitter_ns"] if rng and p["jitter_ns"] else 0)
        t = round(v * k)
        lo, hi = window
        if lo <= nominal <= hi:  # legal profile: keep every pulse legal after tick rounding
            a, b = math.ceil(lo * k - 1e-9), math.floor(hi * k + 1e-9)
            if side == 1:
                a = max(a, s_tick + 1)  # a 1 must be seen as a 1 by the LED
            elif side == 0:
                b = min(b, s_tick)
            if a > b:
                raise ValueError("clock_hz too coarse for this part's limits")
            t = min(b, max(a, t))
        return max(1, t)

    w = _Wave(0)
    t = max(1, round(1000 * k))
    for frame in frames:
        for led in frame:
            if len(led) != 3 or not all(0 <= c <= 255 for c in led):
                raise ValueError("an LED is a (g, r, b) tuple of bytes")
            word = (led[0] << 16) | (led[1] << 8) | led[2]
            for i in range(23, -1, -1):
                b = (word >> i) & 1
                th = ticks(p["t1h_ns"] if b else p["t0h_ns"], lim["t1h" if b else "t0h"], b)
                tl = ticks(p["t1l_ns"] if b else p["t0l_ns"], lim["t1l" if b else "t0l"])
                w.set(t, 1)
                w.set(t + th, 0)
                t += th + tl
        t += max(0, math.ceil(p["reset_ns"] * k) - tl) if frame else 0
    return {"din": w.out}


def decode(edges, clock_hz, *, part="ws2812b"):
    lim = PARTS[part]
    sig = _Sig(edges["din"])
    k = clock_hz / 1e9
    T, V = sig.t, sig.v
    frames, viol = [], []
    bits = []
    eps = 1e-6

    def ns(x):
        return x / k

    def close(at):
        if bits:
            if len(bits) % 24:
                viol.append((at, f"latch frame of {len(bits)} bits is not a multiple of 24"))
            leds = []
            for n in range(len(bits) // 24):
                w = 0
                for b in bits[24 * n:24 * n + 24]:
                    w = (w << 1) | b
                leds.append(((w >> 16) & 255, (w >> 8) & 255, w & 255))
            frames.append(leds)
            bits.clear()

    i = 1 if V[0] == 0 else 0
    if V[0] == 1:
        viol.append((0, "line starts high (DIN idles low)"))
    while i < len(T):
        if V[i] != 1:
            i += 1
            continue
        r = T[i]
        if i + 1 >= len(T):
            viol.append((r, "line left high at the end of the capture"))
            break
        f = T[i + 1]
        th = ns(f - r)
        b = 1 if th > lim["sample"] else 0
        name = "T1H" if b else "T0H"
        lo, hi = lim["t1h" if b else "t0h"]
        if not lo - eps <= th <= hi + eps:
            viol.append((r, f"{name} {th:.1f} ns outside {lo}-{hi} ns"))
        bits.append(b)
        if i + 2 >= len(T):
            break
        tl = ns(T[i + 2] - f)
        if tl >= lim["res"] - eps:
            close(f)
        else:
            lname = "T1L" if b else "T0L"
            lo, hi = lim["t1l" if b else "t0l"]
            if tl > hi + eps:
                viol.append((f, f"{lname} {tl:.1f} ns > {hi} ns but shorter than RES "
                                f"{lim['res']} ns (no latch)"))
            elif tl < lo - eps:
                viol.append((f, f"{lname} {tl:.1f} ns < {lo} ns"))
            if lim["period"] and tl <= hi + eps:
                plo, phi = lim["period"]
                if not plo - eps <= th + tl <= phi + eps:
                    viol.append((r, f"bit period {th + tl:.1f} ns outside {plo}-{phi} ns"))
        i += 2
    close(T[-1])
    return frames, viol
