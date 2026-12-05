"""UART (asynchronous start/stop serial): held-out reference sender and receiver.

Wire
----
One line, ``"tx"``, idle high (mark = 1). A frame is a start bit (0), ``data_bits`` data bits
LSB first, an optional parity bit, then ``stop_bits`` stop bits (1). Between frames the line
idles high for any time >= 0.

frames (the structure waveform() takes and decode() returns)
------------------------------------------------------------
A list whose items are

* ``int``: one data word, ``0 <= word < 2**data_bits``;
* ``"BREAK"``: the line held low for longer than a whole frame (profile ``break_ns``), then
  high for ``break_mark_ns`` before the next item.

waveform() also accepts ``{"word": w, "parity": p}`` (force the parity bit) and
``{"word": w, "stop": 0}`` (force the first stop bit low) so tests can plant errors; decode()
always returns plain ints and ``"BREAK"``.

Line format
-----------
The format (baud, data bits 5-9, parity none/even/odd, stop bits 1 or 2) is part of each
profile. ``decode`` takes it from keyword arguments: ``profile=`` (a PROFILES key or dict) and/or
``baud=, data_bits=, parity=, stop_bits=`` which override it. With none given it decodes
115200 8N1. ``profile`` may also be a dict with the same keys as a PROFILES entry (for planting
timing errors in tests).

Receiver model (decode)
-----------------------
As a 16x-oversampling UART such as the NS16550 does:

* idle -> wait for a falling edge; the start bit is re-validated at mid-bit (a high sample there
  is a false start / glitch, reported);
* every later bit is sampled at the middle of its bit cell, measured from the start edge
  (majority of the three samples at 7/16, 8/16, 9/16 of the bit);
* **framing error**: the first stop bit sampled low. The receiver then waits for the line to
  return high before looking for the next start edge;
* **break**: start, data, parity and first stop bit all 0 *and* the line stays low for at least
  a whole frame time (16550 LSR.BI definition); reported as a ``"BREAK"`` item, not as a
  violation. The receiver waits for mark before the next start edge;
* only the first stop bit is sampled (real practice); the second stop bit is *checked* (see
  below) because it is a sender rule.

Timing limits (no formal standard exists; these are derived, see SOURCES)
-------------------------------------------------------------------------
A 16x-oversampling receiver detects the start edge up to 1/16 bit late and samples the first
stop bit at (n + 0.5) bits, where n = 1 + data_bits + parity_bits. The total sender/receiver
bit-rate mismatch it survives is therefore B(n) = (0.5 - 1/16) / (n + 0.5): 4.6 % for 8N1,
4.2 % for 8E1/9N1, 3.8 % for 9E1. Practice gives each end half of that budget, so the
**sender tolerance** is +-B(n)/2 (8N1: +-2.30 %; compare the ATmega328P datasheet's
"recommended max receiver error" of +-2.0 % for 8-bit frames and the AN2141 budget). This is
the more permissive of the common readings (the other is a flat +-2 %), as the task asks.
``decode`` reports:

* an edge inside a frame (start edge to the start of the stop bit) further than
  ``tol * k * T + 1 tick`` from its nominal position k*T (sender bit rate out of tolerance, or a
  glitch); ``rate_tolerance=`` overrides tol;
* stop bit(s) shorter than ``stop_bits`` bits (next start edge earlier than
  ``(n + stop_bits) * T * (1 - tol) - 1 tick`` after this frame's start edge);
* parity errors, framing errors, false start bits.

Profiles (all times in ns; ``rate_ppm`` is the sender's bit-rate error, + = fast)
-------------------------------------------------------------------------------
``nominal_*`` exact rate; ``fast_limit_*`` / ``slow_limit_*`` at +-2.0 % (inside the +-2.30 %
8N1 sender tolerance, the fastest/slowest legal sender with margin for tick rounding);
``avr16_u2x_115200``: Arduino AVR core at 16 MHz picks U2X=1, UBRR=16 for 115200 ->
16e6/(8*17) = 117647 baud (+2.12 %); ``avr16_9600``: UBRR=103 (U2X=0) -> 9615 baud (+0.16 %);
``ftdi_ft232r_115200``: 3 MHz / 26 -> 115385 baud (+0.16 %).
Open questions: no standard; the tolerance split and the break length a sender must use
(we send two frame times) are conventions.
"""

import bisect
import math
import random

SOURCES = [
    "No formal standard. Framing, framing-error and break definitions as in the TI/National "
    "PC16550D UART datasheet (Line Status Register: FE, PE, BI; 16x clock, mid-bit sampling).",
    "Maxim/ADI Application Note 2141, 'Determining Clock Accuracy Requirements for UART "
    "Communications' (receiver timing budget with 16x oversampling).",
    "Microchip ATmega328P datasheet, USART section 'Asynchronous Operational Range' "
    "(recommended maximum receiver baud-rate error, +-2.0 % for 8-bit frames) and the baud "
    "rate tables (UBRR, U2X).",
    "Arduino AVR core HardwareSerial::begin (tries U2X=1 first), FTDI AN232B-05 'Configuring "
    "FT232R, FT2232 and FT232B Baud Rates' (3 MHz / n, eighth-step divisors).",
]

DEFAULT_PROFILE = "nominal_115200_8n1"


def _frame_ns(baud, data_bits, parity, stop_bits):
    return math.ceil((1 + data_bits + (parity != "none") + stop_bits) * 1e9 / baud)


def _p(baud, data_bits=8, parity="none", stop_bits=1, rate_ppm=0, gap_bits=0, jitter_ppm=0,
       gap_jitter_bits=0):
    bit = 1e9 / baud
    return {
        "baud": baud,
        "data_bits": data_bits,
        "parity": parity,
        "stop_bits": stop_bits,
        "rate_ppm": rate_ppm,
        "gap_ns": math.ceil(gap_bits * bit),
        "gap_jitter_ns": math.ceil(gap_jitter_bits * bit),
        "rate_jitter_ppm": jitter_ppm,
        "break_ns": 2 * _frame_ns(baud, data_bits, parity, stop_bits),
        "break_mark_ns": math.ceil(2 * bit),
    }


PROFILES = {
    "nominal_115200_8n1": _p(115200, gap_jitter_bits=3),
    "nominal_9600_8n1": _p(9600, gap_jitter_bits=3),
    "fast_limit_115200_8n1": _p(115200, rate_ppm=20000, jitter_ppm=1000),
    "slow_limit_115200_8n1": _p(115200, rate_ppm=-20000, gap_bits=10, jitter_ppm=1000,
                                gap_jitter_bits=20),
    "nominal_9600_7e1": _p(9600, 7, "even", 1, gap_jitter_bits=2),
    "nominal_38400_8o2": _p(38400, 8, "odd", 2, gap_jitter_bits=2),
    "nominal_57600_5n1": _p(57600, 5, "none", 1, gap_jitter_bits=2),
    "fast_limit_19200_9e2": _p(19200, 9, "even", 2, rate_ppm=17000, jitter_ppm=1000),
    "slow_limit_19200_9n1": _p(19200, 9, "none", 1, rate_ppm=-19000, gap_bits=1,
                               jitter_ppm=1000),
    "avr16_u2x_115200": _p(115200, rate_ppm=round((16e6 / (8 * 17) / 115200 - 1) * 1e6),
                           gap_jitter_bits=1),
    "avr16_9600": _p(9600, rate_ppm=round((16e6 / (16 * 104) / 9600 - 1) * 1e6),
                     gap_jitter_bits=1),
    "ftdi_ft232r_115200": _p(115200, rate_ppm=round((3e6 / 26 / 115200 - 1) * 1e6)),
}


def sender_tolerance(data_bits, parity="none"):
    """Per-side bit-rate tolerance: half of a 16x receiver's budget (0.5-1/16)/(n+0.5)."""
    n = 1 + data_bits + (parity != "none")
    return (0.5 - 1.0 / 16) / (n + 0.5) / 2


# ---------------------------------------------------------------------------------------------
# helpers (each module is self-contained)

class _Sig:
    """A line's changes, normalised: sorted, same-tick changes merged, no repeated levels."""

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
        """First change at >= tick (> tick if strict), optionally only to `level`."""
        i = bisect.bisect_right(self.t, tick) if strict else bisect.bisect_left(self.t, tick)
        while i < len(self.t):
            if i > 0 and (level is None or self.v[i] == level):
                return self.t[i]
            i += 1
        return None

    def changes_in(self, lo, hi):
        """Changes with lo < tick <= hi."""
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
        self.set(round(t_ns * self.k), level)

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
        p = dict(PROFILES[DEFAULT_PROFILE])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def _parity_bit(word, parity):
    ones = bin(word).count("1")
    return ones & 1 if parity == "even" else (ones & 1) ^ 1


# ---------------------------------------------------------------------------------------------

def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    nd, par, ns = p["data_bits"], p["parity"], p["stop_bits"]
    if not 5 <= nd <= 9 or par not in ("none", "even", "odd") or ns not in (1, 2):
        raise ValueError("unsupported format")
    rng = random.Random(rng_seed) if rng_seed is not None else None
    lim = max(abs(p["rate_ppm"]), 0.95 * sender_tolerance(nd, par) * 1e6)
    w = _Wave(1, clock_hz)
    nominal_bit = 1e9 / p["baud"]
    t = 10 * nominal_bit  # idle lead-in
    for item in frames:
        if item == "BREAK":
            w.set_ns(t, 0)
            t += p["break_ns"]
            w.set_ns(t, 1)
            t += p["break_mark_ns"]
            continue
        force_par = force_stop = None
        if isinstance(item, dict):
            word = item["word"]
            force_par = item.get("parity")
            force_stop = item.get("stop")
        else:
            word = item
        if not 0 <= word < (1 << nd):
            raise ValueError(f"word {word} does not fit {nd} bits")
        ppm = p["rate_ppm"]
        if rng:
            ppm = max(-lim, min(lim, ppm + rng.uniform(-1, 1) * p["rate_jitter_ppm"]))
        bit = nominal_bit / (1 + ppm / 1e6)
        bits = [0] + [(word >> i) & 1 for i in range(nd)]
        if par != "none":
            bits.append(_parity_bit(word, par) if force_par is None else force_par)
        bits += [1 if force_stop is None else force_stop] + [1] * (ns - 1)
        for i, b in enumerate(bits):
            w.set_ns(t + i * bit, b)
        if bits[-1] == 0:  # forced-low stop bit: return to mark for one bit
            w.set_ns(t + len(bits) * bit, 1)
            t += bit
        t += len(bits) * bit + p["gap_ns"]
        if rng:
            t += rng.uniform(0, p["gap_jitter_ns"])
    return {"tx": w.out}


def decode(edges, clock_hz, *, profile=None, baud=None, data_bits=None, parity=None,
           stop_bits=None, rate_tolerance=None):
    p = _resolve(profile if profile is not None else DEFAULT_PROFILE)
    baud = baud or p["baud"]
    nd = data_bits or p["data_bits"]
    par = parity or p["parity"]
    nstop = stop_bits or p["stop_bits"]
    tol = sender_tolerance(nd, par) if rate_tolerance is None else rate_tolerance
    sig = _Sig(edges["tx"])
    T = clock_hz / baud
    npre = 1 + nd + (par != "none")
    nframe = npre + nstop
    us = 1e6 / clock_hz
    frames, viol = [], []
    ready = 0.0
    prev_start = None
    while True:
        f = sig.next_change(math.ceil(ready), level=0)
        if f is None:
            break
        if prev_start is not None:
            need = prev_start + nframe * T * (1 - tol) - 1
            if f < need - 1e-9:
                viol.append((f, f"stop bit(s) too short: next start edge {(f - prev_start) / T:.3f}"
                                f" bits after the previous start edge (need {nframe} bits)"))
            prev_start = None

        def samp(k, f=f):
            c = f + (k + 0.5) * T
            s = sig.at(c - T / 16) + sig.at(c) + sig.at(c + T / 16)
            return 1 if s >= 2 else 0

        if samp(0):
            viol.append((f, "false start bit: line high again at mid start bit (glitch)"))
            ready = f + 1
            continue
        bits = [samp(k) for k in range(1, npre)]
        stop = samp(npre)
        word = sum(b << i for i, b in enumerate(bits[:nd]))
        if stop == 0:
            r = sig.next_change(f, level=1, strict=True)
            if not any(bits) and (r is None or r >= f + nframe * T - 1):
                frames.append("BREAK")
                if r is None:
                    break
                ready = r
                continue
            viol.append((f, f"framing error: stop bit low (word 0x{word:x})"))
            frames.append(word)
            r = sig.next_change(math.ceil(f + (npre + 0.5) * T), level=1)
            if r is None:
                break
            ready = r
            continue
        if par != "none" and bits[nd] != _parity_bit(word, par):
            viol.append((f, f"parity error (word 0x{word:x}, {par} parity)"))
        for e, _lvl in sig.changes_in(f, f + (npre + 0.5) * T):
            d = e - f
            k = round(d / T)
            if k < 1 or abs(d - k * T) > tol * k * T + 1 + 1e-9:
                viol.append((e, f"edge {d * us:.3f} us after the start edge is off the bit grid "
                                f"(nearest boundary {k} bits; sender bit rate outside "
                                f"+-{tol * 100:.2f} % or glitch)"))
                break
        frames.append(word)
        prev_start = f
        ready = f + (npre + 0.5) * T
    return frames, viol
