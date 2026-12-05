"""DMX512-A (ANSI E1.11): held-out reference transmitter and receiver.

Wire
----
One logical line, ``"data"``: the RS-485 pair as a logic level, mark (idle) = 1. A packet is
BREAK (low), MARK AFTER BREAK (MAB, high), then 1 + N slots, N = 0..512. Each slot is one
250 kbit/s 8N2 character: start bit 0, 8 data bits LSB first, 2 stop bits 1. Slot 0 is the
START code (0x00 = dimmer data; 0xCC RDM, 0x17 text, 0x55 test, 0x91 manufacturer, 0xCF system
info are alternate START codes). Between slots: MARK time between slots (MBS / "inter-slot
time"), after the last slot: MARK before BREAK (MBB).

frames
------
``list[list[int]]``: one inner list per packet, ``[start_code, slot1, ..., slotN]``.

Timing (E1.11-2008 Table 6 as summarised by the sources; ns)
------------------------------------------------------------
=======================  ==========================  ==============================
parameter                transmitter (``"tx"``)       receiver must accept (``"rx"``)
=======================  ==========================  ==============================
bit time                 3920 .. 4080 (250 k +-2 %)   3920 .. 4080
BREAK                    >= 92 000 (typ 176 000)      >= 88 000
MAB                      12 000 .. < 1 s              8 000 .. < 1 s
MBS (between slots)      0 .. < 1 s                   0 .. < 1 s
MBB (before BREAK)       0 .. < 1 s                   0 .. < 1 s
BREAK to BREAK           1 204 000 .. 1 s             1 196 000 .. 1.25 s
data slots               0 .. 512                     0 .. 512
=======================  ==========================  ==============================

1204 us = 92 + 12 + 25 slots * 44 us, i.e. a transmitter with fewer than 24 data slots pads
MBB. There is no BREAK maximum other than the 1 s packet limit.

decode(edges, clock_hz, *, limits="tx") checks against the transmitter column by default
(this oracle judges senders); ``limits="rx"`` reports only what a receiver may reject.
Either way it *decodes* anything a receiver must accept.

Receiver model
--------------
A low period longer than 10 bits (no valid slot can be) is a BREAK. One >= 88 us is a BREAK;
a shorter one is reported (framing error, "too short for a BREAK") and still treated as a
BREAK so decoding can continue (permissive). After a BREAK, every falling edge starts a slot,
decoded as a UART at the nominal 4 us bit (sample mid-bit from the start edge); both stop bits
are sampled and a low one is a framing error. Every edge inside a slot must lie within
[k * 3920 - 1 tick, k * 4080 + 1 tick] of the start edge (bit time limits). Data before the
first BREAK is ignored (receiver not yet synchronised). A packet ends at the next BREAK or the
end of the capture.

Profiles
--------
``spec_fastest``: 3920 ns bits, BREAK 92 us, MAB 12 us, MBS 0, MBB padded to 1204 us.
``spec_slowest``: 4080 ns bits, BREAK 1 ms, MAB 100 us, MBS 1 ms, MBB 10 ms (513 slots still
fit in 1 s; the 1 s limits allow even longer). ``typical_176``: 4 us bits, BREAK 176 us,
MAB 12 us (the E1.11 typical values; also the esp_dmx library's defaults as I recall them, not
checked against its source). ``dmxserial_avr``: Arduino DMXSerial library: BREAK = a 0x00 sent
at 100 kbit/s 8E2 = 100 us, MAB ~16 us (per its source comments), interrupt-driven slots
(0-2 us MBS jitter). ``dmx1990_min``: a DMX512/1990 transmitter at BREAK 88 us / MAB 8 us:
legal for receivers (no violations with ``limits="rx"``) but below the DMX512-A transmitter
minimums (``limits="tx"`` reports it).

Open questions: the RX bit-time limits are taken equal to TX (I recall E1.11 lists the same
3.92-4.08 us for both); whether a receiver must reject a 44-88 us low as a BREAK is not stated
in my sources (we accept it with a violation).
"""

import bisect
import math
import random

SOURCES = [
    "ANSI E1.11-2008 (R2018) 'Entertainment Technology - USITT DMX512-A', section 8 (timing, "
    "Table 6 transmitter/receiver timing) as quoted by the Open Lighting Project wiki "
    "(wiki.openlighting.org/index.php/DMX) and ENTTEC 'What is DMX512'.",
    "ETC support FAQ 'DMX Speed' (BREAK 92 us, MAB 12 us for DMX512-A transmitters).",
    "TeensyDMX extras/break-timing.md (BREAK min 92 us typ 176 us no max; MAB 12 us .. < 1 s).",
    "DMXSerial (M. Hertel) src/DMXSerial.cpp: BREAKSPEED 100000, BREAKFORMAT SERIAL_8E2, "
    "'gives 100 usec break and 16 usec MAB'; DMXFORMAT SERIAL_8N2.",
]

BIT_MIN, BIT_NOM, BIT_MAX = 3920, 4000, 4080
LIMITS = {
    "tx": {"break_min": 92_000, "mab_min": 12_000, "b2b_min": 1_204_000, "b2b_max": 1_000_000_000},
    "rx": {"break_min": 88_000, "mab_min": 8_000, "b2b_min": 1_196_000, "b2b_max": 1_250_000_000},
}
MARK_MAX = 1_000_000_000  # MAB, MBS, MBB: < 1 s
MAX_SLOTS = 512


def _p(bit, brk, mab, mbs, mbb, jitter_bit=0, jitter_gap=0, b2b_min=1_204_000):
    return {"bit_ns": bit, "break_ns": brk, "mab_ns": mab, "mbs_ns": mbs, "mbb_ns": mbb,
            "bit_jitter_ns": jitter_bit, "gap_jitter_ns": jitter_gap, "b2b_min_ns": b2b_min}


PROFILES = {
    "spec_fastest": _p(3920, 92_000, 12_000, 0, 0),
    "spec_slowest": _p(4080, 1_000_000, 100_000, 1_000_000, 10_000_000, jitter_gap=50_000),
    "typical_176": _p(4000, 176_000, 12_000, 0, 0, jitter_bit=40, jitter_gap=4_000),
    "dmxserial_avr": _p(4000, 100_000, 16_000, 0, 0, jitter_gap=2_000),
    "dmx1990_min": _p(4000, 88_000, 8_000, 0, 0, b2b_min=1_196_000),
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

    def next_change(self, tick, level=None, strict=False):
        i = bisect.bisect_right(self.t, tick) if strict else bisect.bisect_left(self.t, tick)
        while i < len(self.t):
            if i > 0 and (level is None or self.v[i] == level):
                return self.t[i]
            i += 1
        return None

    def changes_in(self, lo, hi):
        i = bisect.bisect_right(self.t, lo)
        out = []
        while i < len(self.t) and self.t[i] <= hi:
            if i > 0:
                out.append((self.t[i], self.v[i]))
            i += 1
        return out


class _Wave:
    def __init__(self, idle, clock_hz):
        self.out = [(0, idle)]
        self.k = clock_hz / 1e9

    def set_ns(self, t_ns, level):
        tick = round(t_ns * self.k)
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
        p = dict(PROFILES["typical_176"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def jit(base, amount, lo=None, hi=None):
        v = base + (rng.uniform(0, amount) if rng and amount else 0)
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    w = _Wave(1, clock_hz)
    # dict profiles may also set "stop_bits" (default 2) and "max_slots" (default 512) to
    # plant violations
    t = 20_000.0  # idle mark before the first BREAK
    for packet in frames:
        if not 1 <= len(packet) <= p.get("max_slots", MAX_SLOTS) + 1:
            raise ValueError("a packet is a START code plus 0..512 slots")
        start = t
        w.set_ns(t, 0)
        t += jit(p["break_ns"], p["gap_jitter_ns"])
        w.set_ns(t, 1)
        t += jit(p["mab_ns"], p["gap_jitter_ns"])
        for i, value in enumerate(packet):
            if not 0 <= value <= 0xFF:
                raise ValueError("slot values are bytes")
            if i:
                t += jit(p["mbs_ns"], p["gap_jitter_ns"])
            bit = p["bit_ns"]
            if rng and p["bit_jitter_ns"]:
                bit = min(BIT_MAX - 2, max(BIT_MIN + 2, bit + rng.uniform(-1, 1) * p["bit_jitter_ns"]))
            bits = [0] + [(value >> k) & 1 for k in range(8)] + [1] * p.get("stop_bits", 2)
            for k, b in enumerate(bits):
                w.set_ns(t + k * bit, b)
            t += len(bits) * bit
        t += jit(p["mbb_ns"], p["gap_jitter_ns"])
        t = max(t, start + p["b2b_min_ns"] + 200)  # pad MBB to the minimum BREAK-to-BREAK time
    return {"data": w.out}


def decode(edges, clock_hz, *, limits="tx"):
    lim = LIMITS[limits]
    sig = _Sig(edges["data"])
    k = clock_hz / 1e9
    Tn = BIT_NOM * k
    one = 1.0
    frames, viol = [], []
    packet = None
    last_break = None
    prev_slot = None  # start tick of the previous slot in this packet
    pos = 0.0
    too_many = False

    def ns(ticks):
        return ticks / k

    while True:
        f = sig.next_change(math.ceil(pos), level=0)
        if f is None:
            break
        r = sig.next_change(f, level=1, strict=True)
        low = (r - f) if r is not None else None
        if low is None or low > 10 * BIT_MAX * k + one:
            # BREAK
            if packet == []:
                viol.append((f, "BREAK/MAB not followed by a START code before the next BREAK"))
            elif packet is not None:
                frames.append(packet)
                if prev_slot is not None:
                    mbb = f - (prev_slot + 11 * Tn)
                    if ns(mbb) >= MARK_MAX:
                        viol.append((f, f"MARK before BREAK {ns(mbb) / 1e6:.3f} ms >= 1 s"))
            if low is not None and ns(low) < 88_000 - 1e-6:
                viol.append((f, f"low for {ns(low) / 1000:.2f} us: framing error, too short for "
                                f"a BREAK (receiver minimum 88 us)"))
            elif low is not None and ns(low) < lim["break_min"] - 1e-6:
                viol.append((f, f"BREAK {ns(low) / 1000:.2f} us < {lim['break_min'] / 1000:g} us"))
            if last_break is not None:
                b2b = ns(f - last_break)
                if b2b < lim["b2b_min"] - 1e-6:
                    viol.append((f, f"BREAK to BREAK {b2b / 1000:.2f} us < "
                                    f"{lim['b2b_min'] / 1000:g} us"))
                if b2b > lim["b2b_max"] + 1e-6:
                    viol.append((f, f"BREAK to BREAK {b2b / 1e6:.3f} ms > "
                                    f"{lim['b2b_max'] / 1e6:g} ms"))
            last_break = f
            packet = None
            prev_slot = None
            too_many = False
            if r is None:
                break
            f2 = sig.next_change(r, level=0, strict=True)
            if f2 is None:
                break
            mab = ns(f2 - r)
            if mab < lim["mab_min"] - 1e-6:
                viol.append((r, f"MARK AFTER BREAK {mab / 1000:.2f} us < "
                                f"{lim['mab_min'] / 1000:g} us"))
            if mab >= MARK_MAX:
                viol.append((r, f"MARK AFTER BREAK {mab / 1e6:.3f} ms >= 1 s"))
            packet = []
            pos = f2
            continue
        if packet is None:
            pos = r  # not synchronised yet: skip until a BREAK
            continue
        # a slot starting at f
        if prev_slot is not None:
            if f < prev_slot + 11 * BIT_MIN * k - one - 1e-9:
                viol.append((f, f"slot starts {ns(f - prev_slot) / 1000:.2f} us after the previous"
                                f" one: stop bits shorter than 2 bits"))
            mbs = ns(f - (prev_slot + 11 * Tn))
            if mbs >= MARK_MAX:
                viol.append((f, f"MARK time between slots {mbs / 1e6:.3f} ms >= 1 s"))

        def samp(j, f=f):
            c = f + (j + 0.5) * Tn
            s = sig.at(c - Tn / 16) + sig.at(c) + sig.at(c + Tn / 16)
            return 1 if s >= 2 else 0

        if samp(0):
            viol.append((f, "false start bit (glitch)"))
            pos = f + 1
            continue
        bits = [samp(j) for j in range(1, 9)]
        value = sum(b << i for i, b in enumerate(bits))
        if not samp(9) or not samp(10):
            viol.append((f, f"framing error: stop bit {'1' if not samp(9) else '2'} low "
                            f"(slot {len(packet)})"))
        for e, _lvl in sig.changes_in(f, f + 9 * BIT_MAX * k + one):
            d = e - f
            j = max(1, round(d / Tn))
            if not (j * BIT_MIN * k - one - 1e-9 <= d <= j * BIT_MAX * k + one + 1e-9):
                viol.append((e, f"edge {ns(d) / 1000:.3f} us into slot {len(packet)} is outside "
                                f"the bit-time limits (3.92-4.08 us per bit)"))
                break
        packet.append(value)
        if len(packet) > MAX_SLOTS + 1 and not too_many:
            viol.append((f, "more than 512 data slots in a packet"))
            too_many = True
        prev_slot = f
        pos = f + 9.5 * Tn
        if samp(9) == 0:
            r2 = sig.next_change(math.ceil(pos), level=1)
            if r2 is None:
                break
            pos = r2
    if packet:
        frames.append(packet)
    return frames, viol
