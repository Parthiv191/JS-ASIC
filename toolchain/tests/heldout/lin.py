"""LIN 2.x (LIN 2.2A / ISO 17987): held-out reference master+slave sender and passive receiver.

Wire
----
One line, ``"lin"``: recessive = 1 (idle), dominant = 0. A frame is a header sent by the master
-- BREAK field (>= 13 nominal bits dominant + break delimiter >= 1 nominal bit recessive),
SYNC byte 0x55, protected identifier (PID) -- then an optional response from one node: 1..8
data bytes and a checksum byte. Every byte is UART 8N1, LSB first.

frames
------
``list[dict]``, one dict per frame slot: ``{"id": 0..63, "data": [bytes 0..8 long],
"checksum": "enhanced" | "classic" | None}``. ``data == []`` with ``checksum None`` is a header
with no response (e.g. an unanswered event-triggered frame). waveform() defaults
``checksum`` to classic for IDs 0x3C/0x3D and enhanced otherwise; it also accepts ``"pid"``
(raw PID byte, to plant a parity error) and ``"checksum_value"`` (raw checksum byte).
decode() returns exactly the three keys.

Rules checked (LIN 2.2A section numbers)
----------------------------------------
* 2.3.1.1 BREAK >= 13 nominal bits; break delimiter >= 1 nominal bit (the footnote warns that
  UART-made delimiters can be shorter; it is still a "shall", so reported).
  A slave detects a break at 11 bits (9.5 for crystal slaves): decode() treats a dominant
  pulse >= 11 bits followed by a valid SYNC as a header; a shorter one is not a header.
* 2.3.1.2 SYNC = 0x55. The receiver measures the master's bit time T from it (falling edges
  of the start bit and bit 7 are 8 bits apart), as a synchronising slave does.
* 2.3.1.3 PID: P0 = ID0^ID1^ID2^ID4, P1 = not(ID1^ID3^ID4^ID5). IDs 62, 63 are reserved.
* 2.3.1.5 checksum: 8-bit sum with carry (subtract 255 when >= 256), inverted. Classic = data
  only, enhanced = PID + data. IDs 0x3C/0x3D always classic. For other IDs a LIN 2.x node uses
  enhanced, a LIN 1.x node classic; the master chooses per ID, which the wire does not show,
  so decode() accepts either (permissive) and reports which it found.
* 2.3.2 frame length: T_Header_Nominal = 34 T, T_Response_Nominal = 10 (N+1) T;
  maxima 1.4x each, T_Frame_Maximum = their sum. "Tools and tests shall check
  T_Frame_Maximum": decode() checks all three. The header runs from the BREAK's falling edge to
  the end of the PID stop bit; the response from there to the end of the checksum stop bit.
  Response space and inter-byte spaces must be >= 0 (no other limit).
* 6.3 bit rate 1..20 kbit/s; master within +-0.5 % of nominal (F_TOL_RES_MASTER); slave
  within +-2 % of the master after synchronisation (F_TOL_SYNC; +-1.5 % unsynchronised
  crystal slaves, +-14 % before synchronisation). decode() checks the measured master rate
  against 1..20 kbit/s +-0.5 % (or against ``bitrate=`` +-0.5 % if given), and every bit edge of
  the PID and response bytes against the measured T with +-2 % (plus 2 ticks of
  quantisation slack).
* each byte: start bit low at mid-bit, stop bit high (framing error otherwise), stop bit at
  least 1 bit long (next start edge not earlier).

``decode(edges, clock_hz, *, bitrate=None)``: with ``bitrate`` the 13-bit/1-bit and 1.4x limits
use the nominal bit time (the spec's reading); without it they use the T measured from SYNC.

Profiles (``bitrate`` in bit/s, times in ns, ``*_ppm`` rate errors)
-------------------------------------------------------------------
``spec_fastest``: 20 kbit/s, master +0.5 %, slave +1.9 % relative, BREAK 13 bits, delimiter 1
bit, no spaces. ``spec_slowest``: 1 kbit/s, master -0.5 %, slave -1.9 % relative, BREAK 20
bits, delimiter 4 bits, 3-bit spaces everywhere (header 47.1 of 47.6 bits allowed, response
13.2 of 14 bits per byte). ``nominal_19200``, ``nominal_10417``, ``nominal_9600``,
``nominal_2400``: exact rate, 13+1 bit break, 1-bit response space. ``uart_break_19200``: the
common UART trick of sending 0x00 at 9/13 of the bit rate: 9 slow bits = 13 nominal bits of
BREAK and a 1.44-bit delimiter (the slow stop bit).
Open questions: whether the 13-bit break and 1-bit delimiter are judged in nominal bits or the
master's own bits (we use the smaller of the two when ``bitrate`` is given); the spec gives no
limit on an individual space, only the 1.4x totals.
"""

import bisect
import math
import random

SOURCES = [
    "LIN Specification Package Revision 2.2A (LIN Consortium, 2010): Protocol Specification "
    "2.3.1.1 break field, 2.3.1.2 sync, 2.3.1.3 protected identifier, 2.3.1.5 checksum, "
    "2.3.2 frame length (eq. 3-8), 2.3.3 frame types; Physical Layer 6.3 bit rate tolerance "
    "(Tables 6.1-6.3: F_TOL_RES_MASTER 0.5 %, F_TOL_RES_SLAVE 1.5 %, F_TOL_UNSYNC 14 %, "
    "F_TOL_SYNC 2 %).",
    "ISO 17987-2/-3:2016 (LIN, the ISO successor of 2.2A, same values) - not consulted directly.",
]

DIAG_IDS = (0x3C, 0x3D)
RESERVED_IDS = (0x3E, 0x3F)


def _p(bitrate, master_ppm=0, slave_ppm=0, break_bits=13, delim_bits=1, header_space_bits=0,
       response_space_bits=1, interbyte_bits=0, interframe_bits=10, jitter_bits=0):
    T = 1e9 / bitrate
    c = lambda b: math.ceil(b * T)  # noqa: E731
    return {"bitrate": bitrate, "master_ppm": master_ppm, "slave_ppm": slave_ppm,
            "break_ns": c(break_bits), "delimiter_ns": c(delim_bits),
            "header_space_ns": c(header_space_bits), "response_space_ns": c(response_space_bits),
            "interbyte_ns": c(interbyte_bits), "interframe_ns": c(interframe_bits),
            "jitter_ns": c(jitter_bits)}


PROFILES = {
    "spec_fastest": _p(20000, 5000, 19000, response_space_bits=0, interframe_bits=2),
    "spec_slowest": _p(1000, -5000, -19000, break_bits=20, delim_bits=4, header_space_bits=3,
                       response_space_bits=3, interbyte_bits=3, interframe_bits=5),
    "nominal_19200": _p(19200, jitter_bits=1),
    "nominal_10417": _p(10417, jitter_bits=1),
    "nominal_9600": _p(9600, jitter_bits=1),
    "nominal_2400": _p(2400, jitter_bits=1),
    "uart_break_19200": _p(19200, delim_bits=13 / 9, jitter_bits=0.5),
}


def protect(ident):
    """6-bit ID -> protected identifier byte."""
    b = [(ident >> i) & 1 for i in range(6)]
    p0 = b[0] ^ b[1] ^ b[2] ^ b[4]
    p1 = 1 ^ (b[1] ^ b[3] ^ b[4] ^ b[5])
    return (ident & 0x3F) | (p0 << 6) | (p1 << 7)


def checksum(data, pid=None):
    """Inverted 8-bit sum with carry; enhanced if pid is given."""
    s = pid or 0
    for x in data:
        s += x
        if s >= 256:
            s -= 255
    return (~s) & 0xFF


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

    def index(self, tick):
        return bisect.bisect_left(self.t, tick)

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
        p = dict(PROFILES["nominal_19200"])
        p.update(profile)
        return p
    return dict(PROFILES[profile])


def waveform(frames, profile, clock_hz, rng_seed=None):
    p = _resolve(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    Tn = 1e9 / p["bitrate"]
    Tm = Tn / (1 + p["master_ppm"] / 1e6)
    Ts = Tm / (1 + p["slave_ppm"] / 1e6)
    w = _Wave(1, clock_hz)

    def send(t, value, T):
        bits = [0] + [(value >> i) & 1 for i in range(8)] + [1]
        for i, b in enumerate(bits):
            w.set_ns(t + i * T, b)
        return t + 10 * T

    def extras(n, base, limit):
        """n random extra gaps, scaled down so base + sum stays under limit."""
        ex = [rng.uniform(0, p["jitter_ns"]) if rng else 0.0 for _ in range(n)]
        room = limit - base
        s = sum(ex)
        if s > 0 and s > room:
            ex = [e * max(0.0, room) / s for e in ex]
        return ex

    t = 5 * Tn
    for fr in frames:
        ident = fr["id"]
        if not 0 <= ident <= 0x3F:
            raise ValueError("id is 6 bits")
        data = list(fr.get("data") or [])
        if len(data) > 8:
            raise ValueError("at most 8 data bytes")
        kind = fr.get("checksum") or ("classic" if ident in DIAG_IDS else "enhanced")
        pid = fr.get("pid", protect(ident))
        hbase = p["break_ns"] + p["delimiter_ns"] + p["header_space_ns"] + 20 * Tm
        hx = extras(3, hbase, 1.4 * 34 * Tn * 0.99)
        f0 = t
        w.set_ns(t, 0)
        t += p["break_ns"] + hx[0]
        w.set_ns(t, 1)
        t += p["delimiter_ns"] + hx[1]
        t = send(t, 0x55, Tm)
        t += p["header_space_ns"] + hx[2]
        t = send(t, pid, Tm)
        if data:
            cs = fr.get("checksum_value")
            if cs is None:
                cs = checksum(data, pid if kind == "enhanced" else None)
            body = data + [cs]
            rbase = p["response_space_ns"] + p["interbyte_ns"] * len(data) + 10 * len(body) * Ts
            rx = extras(len(body), rbase, 1.4 * 10 * len(body) * Tn * 0.99)
            for i, b in enumerate(body):
                t += (p["response_space_ns"] if i == 0 else p["interbyte_ns"]) + rx[i]
                t = send(t, b, Ts)
        t += p["interframe_ns"]
        t = max(t, f0 + 1)
    return {"lin": w.out}


def decode(edges, clock_hz, *, bitrate=None):
    sig = _Sig(edges["lin"])
    k = clock_hz / 1e9
    TOL = 0.02
    frames, viol = [], []

    def slack(j):
        return 2 + 0.25 * j

    def try_header(f0):
        r0 = sig.next_change(f0, level=1, strict=True)
        if r0 is None:
            return None
        i = sig.index(r0)
        es = sig.t[i + 1:i + 11]
        if len(es) < 10:
            return None
        f1 = es[0]
        T = (es[8] - f1) / 8
        if T <= 0:
            return None
        if any(abs(e - (f1 + j * T)) > 0.25 * T + 1 for j, e in enumerate(es)):
            return None
        if r0 - f0 < 11 * T - slack(11):
            return None
        return {"f0": f0, "r0": r0, "f1": f1, "T": T, "es": es}

    def read_byte(f, T):
        def samp(j):
            c = f + (j + 0.5) * T
            s = sig.at(c - T / 16) + sig.at(c) + sig.at(c + T / 16)
            return 1 if s >= 2 else 0
        vals = [samp(j) for j in range(10)]
        value = sum(b << i for i, b in enumerate(vals[1:9]))
        grid_bad = None
        for e, _lvl in sig.changes_in(f, f + 9.5 * T):
            d = e - f
            j = round(d / T)
            if j < 1 or abs(d - j * T) > TOL * j * T + slack(j):
                grid_bad = e
                break
        return value, vals[0] == 0, vals[9] == 1, grid_bad

    pos = 0
    while True:
        f0 = sig.next_change(math.ceil(pos), level=0)
        if f0 is None:
            break
        h = try_header(f0)
        if h is None:
            r = sig.next_change(f0, level=1, strict=True)
            viol.append((f0, "bus activity outside a frame (dominant pulse not followed by a "
                             "valid BREAK/SYNC)"))
            if r is None:
                break
            pos = r
            continue
        T = h["T"]
        Tref = 1e9 / bitrate * k if bitrate else T
        Tmin = min(T, Tref)
        rate = clock_hz / T
        q = 1.5 / (8 * T)  # relative quantisation error of the measured rate
        if bitrate:
            if abs(rate / bitrate - 1) > 0.005 + q:
                viol.append((f0, f"master bit rate {rate:.1f} bit/s is outside {bitrate} +-0.5 %"))
        elif not (1000 * (1 - 0.005 - q) <= rate <= 20000 * (1 + 0.005 + q)):
            viol.append((f0, f"bit rate {rate:.1f} bit/s outside 1..20 kbit/s"))
        brk = h["r0"] - f0
        if brk < 13 * Tmin - slack(13):
            viol.append((f0, f"BREAK {brk / T:.2f} bits < 13 nominal bits"))
        dl = h["f1"] - h["r0"]
        if dl < Tmin - slack(1):
            viol.append((h["r0"], f"break delimiter {dl / T:.2f} bits < 1 nominal bit"))
        for j, e in enumerate(h["es"]):
            if abs(e - (h["f1"] + j * T)) > 0.05 * T + slack(j):
                viol.append((e, "SYNC field bit timing irregular"))
                break
        # PID
        fp = sig.next_change(h["es"][9], level=0, strict=True)
        if fp is None:
            viol.append((h["es"][9], "header ends after SYNC: no protected identifier"))
            break
        if fp < h["f1"] + 10 * T * (1 - TOL) - slack(10):
            viol.append((fp, "SYNC stop bit shorter than 1 bit"))
        if try_header(fp):
            viol.append((fp, "header aborted after SYNC by a new BREAK"))
            pos = fp
            continue
        pid, s_ok, p_ok, bad = read_byte(fp, T)
        if not s_ok:
            viol.append((fp, "PID: false start bit"))
        if not p_ok:
            viol.append((fp, "PID: framing error (stop bit low)"))
        if bad is not None:
            viol.append((bad, "PID: bit edge off the grid (rate outside +-2 % or glitch)"))
        ident = pid & 0x3F
        if protect(ident) != pid:
            viol.append((fp, f"PID parity error: 0x{pid:02x} (expected 0x{protect(ident):02x})"))
        if ident in RESERVED_IDS:
            viol.append((fp, f"reserved identifier 0x{ident:02x}"))
        hdr_end = fp + 10 * T
        hlen = hdr_end - f0
        hmax = 1.4 * 34 * Tref
        if hlen > hmax + slack(34):
            viol.append((f0, f"header {hlen / Tref:.2f} bits > T_Header_Maximum 47.6 bits"))
        # response
        body = []
        prev = fp
        t = fp + 9.5 * T
        if not p_ok:
            r = sig.next_change(math.ceil(t), level=1)
            t = r if r is not None else math.inf
        nxt = None
        while t < math.inf:
            fb = sig.next_change(math.ceil(t), level=0)
            if fb is None:
                break
            if try_header(fb):
                nxt = fb
                break
            rb = sig.next_change(fb, level=1, strict=True)
            if rb is None or rb - fb > 10 * T * (1 + TOL) + slack(10):
                viol.append((fb, "dominant pulse longer than a byte inside a frame that is not "
                                 "a valid BREAK/SYNC"))
                t = rb if rb is not None else math.inf
                body.append(None)
                break
            if fb < prev + 10 * T * (1 - TOL) - slack(10):
                viol.append((fb, "stop bit shorter than 1 bit (byte starts too early)"))
            val, s_ok, st_ok, bad = read_byte(fb, T)
            if not s_ok:
                viol.append((fb, "false start bit (glitch)"))
                t = fb + 1
                continue
            if not st_ok:
                viol.append((fb, f"framing error: stop bit low (response byte {len(body)})"))
            if bad is not None:
                viol.append((bad, f"response byte {len(body)}: bit edge off the grid (slave rate "
                                  f"outside +-2 % of the master, or glitch)"))
            body.append(val)
            prev = fb
            t = fb + 9.5 * T
            if not st_ok:
                r = sig.next_change(math.ceil(t), level=1)
                t = r if r is not None else math.inf
        body = [b for b in body if b is not None]
        frame = {"id": ident, "data": [], "checksum": None}
        if len(body) == 1:
            viol.append((hdr_end, "response has a single byte (checksum without data)"))
        elif len(body) >= 2:
            data, cs = body[:-1], body[-1]
            frame["data"] = data
            if len(data) > 8:
                viol.append((hdr_end, f"response has {len(data)} data bytes (> 8)"))
            enh = checksum(data, pid)
            cla = checksum(data)
            if ident in DIAG_IDS:
                if cs == cla:
                    frame["checksum"] = "classic"
                elif cs == enh:
                    frame["checksum"] = "enhanced"
                    viol.append((prev, f"ID 0x{ident:02x} must use the classic checksum"))
                else:
                    viol.append((prev, f"checksum error: 0x{cs:02x} (classic 0x{cla:02x})"))
            elif cs == enh:
                frame["checksum"] = "enhanced"
            elif cs == cla:
                frame["checksum"] = "classic"
            else:
                viol.append((prev, f"checksum error: 0x{cs:02x} (enhanced 0x{enh:02x}, "
                                   f"classic 0x{cla:02x})"))
            resp_end = prev + 10 * T
            n = len(data)
            rlen = resp_end - hdr_end
            rmax = 1.4 * 10 * (n + 1) * Tref
            if rlen > rmax + slack(10 * (n + 1)):
                viol.append((hdr_end, f"response {rlen / Tref:.2f} bits > T_Response_Maximum "
                                      f"{1.4 * 10 * (n + 1):.1f} bits"))
            if resp_end - f0 > hmax + rmax + slack(34 + 10 * (n + 1)):
                viol.append((f0, f"frame {(resp_end - f0) / Tref:.2f} bits > T_Frame_Maximum "
                                 f"{(hmax + rmax) / Tref:.1f} bits"))
        frames.append(frame)
        pos = nxt if nxt is not None else t
        if pos == math.inf:
            break
    return frames, viol
