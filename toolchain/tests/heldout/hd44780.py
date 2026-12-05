"""HD44780 4-bit write interface (RW tied low): held-out reference host and controller model.

Wire
----
Lines ``"rs"``, ``"e"``, ``"d4"``, ``"d5"``, ``"d6"``, ``"d7"``, all starting at 0. RW is tied
low, so the host never reads the busy flag and must wait out each instruction's execution
time. The controller latches RS and D7-D4 on the falling edge of E.

frames
------
``list[tuple[int, int]]``: ``(rs, value)`` per instruction *as the controller executes it*.
After power-on the controller is in 8-bit mode: each E pulse is a whole instruction whose
D3-D0 are not connected, so a frame there is ``(rs, nibble << 4)`` (low nibble must be 0) and
is sent as one nibble. A Function Set with DL = 0 (``(0, 0x2X)``) switches to 4-bit mode;
from then on each frame is sent as two nibbles, high first. A Function Set with DL = 1 in
4-bit mode switches back. The usual init by instruction is therefore
``[(0, 0x30), (0, 0x30), (0, 0x30), (0, 0x20), (0, 0x28), (0, 0x0C), (0, 0x01), (0, 0x06),
(1, ord("H")), ...]``. decode() assumes the power-on state (``start_mode="8bit"``; pass
``"4bit"`` for a capture that starts in 4-bit mode on a nibble boundary).

Write timing (HD44780U datasheet, "Bus Timing Characteristics", write operation; ns, minimums)
--------------------------------------------------------------------------------------------
==========================================  ===============  ===============
item                                        4.5-5.5 V        2.7-4.5 V
==========================================  ===============  ===============
enable cycle time tcycE (E rise to rise)    500              1000
enable pulse width, high PWEH               230              450
address set-up tAS (RS to E rise)           40               60
address hold tAH (RS after E fall)          10               20
data set-up tDSW (D to E fall)              80               195
data hold tH (D after E fall)               10               10
enable rise/fall tEr, tEf (max)             20               25 (not checkable on a 0/1 trace)
==========================================  ===============  ===============

Execution times (fOSC = 270 kHz; they scale with 270/fOSC): 37 us for every instruction and
data write except Return Home, 1.52 ms (Clear Display has no time in the table; 1.52 ms is the
usual reading). Initialising by instruction (Figure 24, 4-bit): wait > 15 ms after VCC reaches
4.5 V (> 40 ms after 2.7 V), Function Set 0x3, wait > 4.1 ms, 0x3, wait > 100 us, 0x3, then
0x2, then 4-bit instructions; BF cannot be checked before the last function set.
decode() measures an execution wait from an instruction's last E fall to the next
instruction's first E fall (when the controller latches the next write; the permissive choice
over measuring to E rise) and requires 37 us / 1.52 ms (clear, home) / 4.1 ms and 100 us
after the first and second 0x3 of an init sequence at the start of the capture. It uses the
typical 37 us although at the minimum fOSC of 190 kHz the time is 52.6 us (permissive).
``decode(edges, clock_hz, *, supply="5v", start_mode="8bit", check_power_on=False)``;
``check_power_on`` also requires the first E fall >= 15 ms (5 V) / 40 ms (3 V) after tick 0.

Also reported: RS changing while E is high, 4-bit instructions whose two nibbles have
different RS, an unfinished 4-bit instruction at the end.

Profiles (ns)
-------------
``fastest_5v`` / ``fastest_3v``: every datasheet minimum (RS and data change tH/tAH after
E fall, E rises tAS later, cycle stretched to tcycE, 37 us / 1.52 ms / 4.1 ms / 100 us waits).
``spec_slow``: an arbitrarily slow legal host (no write timing has a maximum): 10 us pulses,
1 ms gaps. ``liquidcrystal_avr16``: Arduino LiquidCrystal library (pulseEnable: E low,
delayMicroseconds(1), E high, delayMicroseconds(1), E low, delayMicroseconds(100);
write4bits: digitalWrite D4..D7 in turn; begin(): 50 ms, 0x3, 4.5 ms, 0x3, 4.5 ms, 0x3,
150 us, 0x2; clear()/home(): 2 ms) on a 16 MHz AVR, taking about 4 us per digitalWrite (an
approximate figure, so PWEH ~5 us and D4..D7 change 4 us apart). ``liquidcrystal_fast_mcu``:
the same library where digitalWrite takes ~0.1 us (e.g. a 240 MHz ESP32, judged at 3 V):
PWEH ~1.1 us.
Open questions: Clear Display's execution time (blank in the table); whether the wait is
measured to E rise or E fall; fOSC spread.
"""

import bisect
import math
import random

SOURCES = [
    "Hitachi HD44780U (LCD-II) datasheet ADE-207-272(Z) '99.9 Rev. 0.0: Table 6 instructions "
    "and execution times, Figures 23-24 initializing by instruction, AC characteristics "
    "'Bus Timing Characteristics - Write Operation' for VCC 2.7-4.5 V and 4.5-5.5 V, "
    "Figure 25 write timing.",
    "Arduino LiquidCrystal library src/LiquidCrystal.cpp (begin, clear, home, pulseEnable, "
    "write4bits, send).",
]

LIMITS = {
    "5v": {"tcyc": 500, "pweh": 230, "tas": 40, "tah": 10, "tdsw": 80, "th": 10,
           "power_on": 15_000_000},
    "3v": {"tcyc": 1000, "pweh": 450, "tas": 60, "tah": 20, "tdsw": 195, "th": 10,
           "power_on": 40_000_000},
}
EXEC_NS = 37_000
SLOW_EXEC_NS = 1_520_000
INIT_WAITS_NS = (4_100_000, 100_000)
LINES = ("rs", "e", "d4", "d5", "d6", "d7")


def _fastest(v):
    L = LIMITS[v]
    hold = max(L["th"], L["tah"])
    return {"supply": v, "power_on_ns": L["power_on"], "post_ns": hold, "rs_to_data_ns": 0,
            "stagger_ns": 0, "data_to_e_ns": L["tas"], "pweh_ns": L["pweh"],
            "tcyc_ns": L["tcyc"], "exec_ns": EXEC_NS, "slow_exec_ns": SLOW_EXEC_NS,
            "init_waits_ns": [INIT_WAITS_NS[0], INIT_WAITS_NS[1], EXEC_NS], "jitter_ns": 0}


def _liquidcrystal(dw, delay1, v="5v"):
    post = 100_000 + dw  # delayMicroseconds(100), then the next digitalWrite completes
    return {"supply": v, "power_on_ns": 50_000_000, "post_ns": post, "rs_to_data_ns": dw,
            "stagger_ns": dw, "data_to_e_ns": 2 * dw + delay1, "pweh_ns": dw + delay1,
            "tcyc_ns": LIMITS[v]["tcyc"], "exec_ns": post, "slow_exec_ns": post + 2_000_000,
            "init_waits_ns": [post + 4_500_000, post + 4_500_000, post + 150_000],
            "jitter_ns": dw // 4}


PROFILES = {
    "fastest_5v": _fastest("5v"),
    "fastest_3v": _fastest("3v"),
    "spec_slow": {"supply": "3v", "power_on_ns": 100_000_000, "post_ns": 1_000_000,
                  "rs_to_data_ns": 50_000, "stagger_ns": 10_000, "data_to_e_ns": 50_000,
                  "pweh_ns": 10_000, "tcyc_ns": 1000, "exec_ns": 5_000_000,
                  "slow_exec_ns": 20_000_000, "init_waits_ns": [20_000_000, 5_000_000, 5_000_000],
                  "jitter_ns": 5_000},
    "liquidcrystal_avr16": _liquidcrystal(4_000, 1_000),
    "liquidcrystal_fast_mcu": _liquidcrystal(100, 1_000, "3v"),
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
            ticks, levels = [0], [0]
        self.t, self.v = ticks, levels

    def at(self, tick):
        i = bisect.bisect_right(self.t, tick) - 1
        return self.v[max(i, 0)]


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
        p = dict(PROFILES["fastest_5v"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def _exec_ns(rs, value, index, mode8, init_run):
    if mode8 and rs == 0 and (value & 0xF0) == 0x30 and index == init_run and index < 2:
        return INIT_WAITS_NS[index]
    if rs == 0 and (value == 0x01 or (value & 0xFE) == 0x02):
        return SLOW_EXEC_NS
    return EXEC_NS


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    L = LIMITS[p["supply"]]
    rng = random.Random(rng_seed) if rng_seed is not None else None
    k = clock_hz / 1e9

    def up(ns):  # a minimum-type duration in ticks, plus optional jitter (only lengthens)
        if rng and p["jitter_ns"]:
            ns = ns + rng.uniform(0, p["jitter_ns"])
        return math.ceil(ns * k - 1e-9)

    lines = {n: _Wave(0) for n in LINES}
    rs_now = 0
    prev_rise = None
    t = max(1, up(p["power_on_ns"]))
    mode8 = True
    init_run = 0  # leading 8-bit 0x3X function sets seen so far
    for idx, (rs, value) in enumerate(frames):
        if rs not in (0, 1) or not 0 <= value <= 0xFF:
            raise ValueError("frames are (rs, byte)")
        if mode8 and value & 0x0F:
            raise ValueError("in 8-bit mode only the high nibble is wired: low nibble must be 0")
        nibbles = [value >> 4] if mode8 else [value >> 4, value & 0x0F]
        for n, nib in enumerate(nibbles):
            begin = t
            if n == 0 and rs != rs_now:
                lines["rs"].set(t, rs)
                rs_now = rs
                begin = t + up(p["rs_to_data_ns"])
            for b in range(4):
                lines[f"d{4 + b}"].set(begin + b * up(p["stagger_ns"]), (nib >> b) & 1)
            rise = begin + 3 * up(p["stagger_ns"]) + up(p["data_to_e_ns"])
            if prev_rise is not None:
                rise = max(rise, prev_rise + up(p["tcyc_ns"]))
            fall = rise + up(p["pweh_ns"])
            lines["e"].set(rise, 1)
            lines["e"].set(fall, 0)
            prev_rise = rise
            t = fall + up(p["post_ns"])
        need = _exec_ns(rs, value, idx, mode8, init_run)
        if mode8 and rs == 0 and (value & 0xF0) == 0x30 and idx == init_run:
            init_run += 1
            wait = p["init_waits_ns"][min(init_run - 1, 2)]
        elif need == SLOW_EXEC_NS:
            wait = p["slow_exec_ns"]
        else:
            wait = p["exec_ns"]
        t = fall + up(max(wait, p["post_ns"]))
        if rs == 0 and (value & 0xE0) == 0x20:
            mode8 = bool(value & 0x10)
    return {n: lines[n].out for n in LINES}


def decode(edges, clock_hz, *, supply="5v", start_mode="8bit", check_power_on=False):
    L = LIMITS[supply]
    k = clock_hz / 1e9
    sig = {n: _Sig(edges[n]) for n in LINES}
    rs = sig["rs"]
    e = sig["e"]
    dticks = sorted(set(t for n in ("d4", "d5", "d6", "d7") for t in sig[n].t[1:]))
    eps = 1e-6

    def ns(x):
        return x / k

    viol, frames = [], []
    pulses = []
    for i in range(1, len(e.t)):
        if e.v[i] == 1:
            fall = e.t[i + 1] if i + 1 < len(e.t) else None
            pulses.append((e.t[i], fall))
    mode8 = start_mode == "8bit"
    pending = None  # (rs, high nibble, first fall) of a 4-bit instruction
    last = None  # (fall tick, required exec ns, description) of the previous instruction
    init_run = 0
    prev_rise = None
    for r, f in pulses:
        if f is None:
            viol.append((r, "E left high at the end of the capture"))
            break
        # bus timing
        if ns(f - r) < L["pweh"] - eps:
            viol.append((r, f"E pulse {ns(f - r):.1f} ns < PWEH {L['pweh']} ns"))
        if prev_rise is not None and ns(r - prev_rise) < L["tcyc"] - eps:
            viol.append((r, f"E cycle {ns(r - prev_rise):.1f} ns < tcycE {L['tcyc']} ns"))
        prev_rise = r
        i = bisect.bisect_right(rs.t, r) - 1
        if i >= 1 and ns(r - rs.t[i]) < L["tas"] - eps:
            viol.append((r, f"RS set-up {ns(r - rs.t[i]):.1f} ns < tAS {L['tas']} ns"))
        j = bisect.bisect_right(rs.t, r)
        if j < len(rs.t) and rs.t[j] <= f:
            viol.append((rs.t[j], "RS changed while E high"))
        elif j < len(rs.t) and ns(rs.t[j] - f) < L["tah"] - eps:
            viol.append((rs.t[j], f"RS hold {ns(rs.t[j] - f):.1f} ns < tAH {L['tah']} ns"))
        m = bisect.bisect_right(dticks, f) - 1
        if m >= 0 and ns(f - dticks[m]) < L["tdsw"] - eps:
            viol.append((f, f"data set-up {ns(f - dticks[m]):.1f} ns < tDSW {L['tdsw']} ns"))
        if m + 1 < len(dticks) and ns(dticks[m + 1] - f) < L["th"] - eps:
            viol.append((dticks[m + 1], f"data hold {ns(dticks[m + 1] - f):.1f} ns < tH "
                                        f"{L['th']} ns"))
        # what the controller latches
        rs_v = rs.at(f)
        nib = sum(sig[f"d{4 + b}"].at(f) << b for b in range(4))
        if mode8:
            instr = (rs_v, nib << 4)
            first_fall = f
        elif pending is None:
            pending = (rs_v, nib, f)
            if last is not None:
                lf, need, what = last
                if ns(f - lf) < need - eps:
                    viol.append((f, f"write {ns(f - lf) / 1000:.3f} us after {what}: needs "
                                    f"{need / 1000:g} us (busy)"))
                last = None
            continue
        else:
            prs, hi, first_fall = pending
            pending = None
            if prs != rs_v:
                viol.append((f, "RS differs between the two nibbles of an instruction"))
            instr = (prs, (hi << 4) | nib)
        if last is not None:
            lf, need, what = last
            if ns(first_fall - lf) < need - eps:
                viol.append((first_fall, f"write {ns(first_fall - lf) / 1000:.3f} us after {what}: "
                                         f"needs {need / 1000:g} us (busy)"))
        if not frames and check_power_on and ns(first_fall) < L["power_on"] - eps:
            viol.append((first_fall, f"first write {ns(first_fall) / 1e6:.3f} ms after power-on "
                                     f"(needs > {L['power_on'] / 1e6:g} ms)"))
        idx = len(frames)
        need = _exec_ns(instr[0], instr[1], idx, mode8, init_run)
        if mode8 and instr[0] == 0 and (instr[1] & 0xF0) == 0x30 and idx == init_run:
            init_run += 1
        frames.append(instr)
        last = (f, need, f"instruction {idx} (rs={instr[0]}, 0x{instr[1]:02x})")
        if instr[0] == 0 and (instr[1] & 0xE0) == 0x20:
            mode8 = bool(instr[1] & 0x10)
    if pending is not None:
        viol.append((pending[2], "4-bit instruction missing its second nibble"))
    return frames, viol
