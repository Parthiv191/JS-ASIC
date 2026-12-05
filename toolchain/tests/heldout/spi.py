"""SPI held-out oracle: waveform generator and checking decoder (standard library only).

SPI has no formal standard. Mode numbering follows the Motorola convention every vendor uses:
mode = 2*CPOL + CPHA. CPOL is the SCLK idle level. CPHA=0: data is sampled on the leading
(first) SCLK edge of each bit and shifted on the trailing edge; the first bit must be on the
line before the first edge. CPHA=1: data is shifted on the leading edge and sampled on the
trailing edge. CS is active low. Timing limits come from the target part's datasheet (LIMITS).

frames (input of waveform/drives, output of decode): a list of transactions, one per CS-low
window:
    {"mosi": bytes, "miso": bytes, "mode": 0..3, "lsb_first": bool}
"miso" defaults to b"\\xff" * len(mosi) (a target that sends nothing reads as ones with a
pull-up); "mode" defaults to 0 and "lsb_first" to False. Both byte strings have the same length.
decode returns every key; canonical(frames) gives the form decode returns.

Lines: "cs", "sclk", "mosi" (controller), "miso" (target). drives() uses Z (-1) for a released
MISO; the wire (waveform/combine) shows a released MISO as 1 (a pull-up is assumed).

Decoder conventions (ticks at clock_hz; every interval is compared exactly, in integers):
* A data change at the same tick as a sampling edge counts as after the edge (hold time 0), so
  the bit sampled is the level strictly before the edge. A MISO change at a sampling-edge tick
  is reported (the controller would see zero setup time).
* t_lead is CS fall -> first SCLK edge; t_lag is the last *sampling* edge -> CS rise (the more
  permissive reading of the 25LC256's TCSH figure; W25Q64JV tCHSH is also relative to the last
  rising edge); t_idle is CS high time between transactions.
* MISO changes are checked against the part's output-valid (t_v, max) and output-hold (t_ho,
  min) relative to the latest shifting edge; changes before the first shifting edge (the first
  bit in CPHA=0) are not checked (datasheets give no limit relative to CS fall).
* Not checked: TCLD/TCLE (25LC256 Fig. 1-2 labels I could not tie to edges unambiguously),
  output disable time (the release is invisible behind the pull-up), HOLD pin timing, rise and
  fall times (the wire here is ideal).
"""
from __future__ import annotations

import random
from bisect import bisect_left, bisect_right

SOURCES = [
    "Microchip 25AA256/25LC256 datasheet DS21822G, Table 1-2 'AC characteristics' (params 1-15) "
    "and Figures 1-2/1-3 (serial input/output timing, modes 0,0 and 1,1)",
    "Winbond W25Q64JV datasheet rev. J (2018-03-27), section 9.6 'AC Electrical Characteristics' "
    "(fR, tCLH/tCLL, tSLCH, tDVCH, tCHDX, tCHSH, tSHSL1, tSHQZ, tCLQV, tCLQX)",
    "Motorola SPI block guide CPOL/CPHA convention (mode = 2*CPOL + CPHA), used by all vendors",
    "Arduino AVR SPI library: SPI_CLOCK_DIV4 default = 4 MHz at 16 MHz (profile timings around "
    "the clock are typical values, not datasheet limits)",
]

Z = -1

# Part limits, ns. t_period = 1 / fCLK(max). None = not specified.
LIMITS: dict[str, dict] = {
    # 25LC256, 4.5 V <= VCC <= 5.5 V
    "25lc256_5v": {"t_period": 100, "t_high": 50, "t_low": 50, "t_lead": 50, "t_lag": 100,
                   "t_idle": 50, "t_su": 10, "t_hd": 20, "t_v": 50, "t_ho": 0, "t_dis": 40,
                   "modes": (0, 3)},
    # 25LC256, 2.5 V <= VCC < 4.5 V
    "25lc256_2v5": {"t_period": 200, "t_high": 100, "t_low": 100, "t_lead": 100, "t_lag": 200,
                    "t_idle": 50, "t_su": 20, "t_hd": 40, "t_v": 100, "t_ho": 0, "t_dis": 80,
                    "modes": (0, 3)},
    # 25AA256, 1.8 V <= VCC < 2.5 V (3 MHz -> 333.3 ns; 333 is the permissive integer)
    "25lc256_1v8": {"t_period": 333, "t_high": 150, "t_low": 150, "t_lead": 150, "t_lag": 250,
                    "t_idle": 50, "t_su": 30, "t_hd": 50, "t_v": 160, "t_ho": 0, "t_dis": 160,
                    "modes": (0, 3)},
    # W25Q64JV, Read Data (03h) at fR = 50 MHz; tCLH/tCLL = 45% of 20 ns = 9 ns; tCLQX 1.5 -> 1
    "w25q64jv_03h": {"t_period": 20, "t_high": 9, "t_low": 9, "t_lead": 3, "t_lag": 3,
                     "t_idle": 10, "t_su": 1, "t_hd": 2, "t_v": 6, "t_ho": 1, "t_dis": 7,
                     "modes": (0, 3)},
    # Structural checks only (byte count, CPOL at CS edges, MISO not changing at a sampling edge)
    "none": {"t_period": 0, "t_high": 0, "t_low": 0, "t_lead": 0, "t_lag": 0, "t_idle": 0,
             "t_su": 0, "t_hd": 0, "t_v": None, "t_ho": 0, "t_dis": None,
             "modes": (0, 1, 2, 3)},
}

# Controller (and the modelled target's) timing, ns.
#   t_period/t_high/t_low: SCLK; phases are stretched equally if high+low < period.
#   t_lead: CS fall -> first edge; t_lag: last sampling edge -> CS rise (at least one tick after
#   the last edge); t_idle: CS high between transactions; t_mosi: MOSI change after the
#   controller's shifting edge; t_gap: extra idle-phase time between bytes;
#   t_tgt_out: target MISO change after its shifting edge (<= part TV);
#   t_tgt_dis: target releases MISO after CS rise.
PROFILES: dict[str, dict] = {
    "25lc256_5v_fastest": {"limits": "25lc256_5v", "t_period": 100, "t_high": 50, "t_low": 50,
                           "t_lead": 50, "t_lag": 100, "t_idle": 50, "t_mosi": 0, "t_gap": 0,
                           "t_tgt_out": 25, "t_tgt_dis": 40},
    "25lc256_2v5_fastest": {"limits": "25lc256_2v5", "t_period": 200, "t_high": 100,
                            "t_low": 100, "t_lead": 100, "t_lag": 200, "t_idle": 50,
                            "t_mosi": 0, "t_gap": 0, "t_tgt_out": 50, "t_tgt_dis": 80},
    "25lc256_1v8_fastest": {"limits": "25lc256_1v8", "t_period": 334, "t_high": 150,
                            "t_low": 150, "t_lead": 150, "t_lag": 250, "t_idle": 50,
                            "t_mosi": 0, "t_gap": 0, "t_tgt_out": 100, "t_tgt_dis": 160},
    # needs clock_hz >= 1 GHz to resolve; t_lead 10 (> tSLCH 3) leaves the generic target time
    # to drive its first MISO bit in CPHA=0
    "w25q64jv_50mhz": {"limits": "w25q64jv_03h", "t_period": 20, "t_high": 10, "t_low": 10,
                       "t_lead": 10, "t_lag": 3, "t_idle": 10, "t_mosi": 0, "t_gap": 0,
                       "t_tgt_out": 6, "t_tgt_dis": 7},
    # SPI is static (W25Q64JV: "D.C." minimum clock; 25LC256 gives no minimum)
    "slowest_10khz": {"limits": "25lc256_1v8", "t_period": 100_000, "t_high": 50_000,
                      "t_low": 50_000, "t_lead": 50_000, "t_lag": 50_000, "t_idle": 100_000,
                      "t_mosi": 0, "t_gap": 0, "t_tgt_out": 100, "t_tgt_dis": 160},
    # Arduino Uno hardware SPI at 4 MHz, CS by digitalWrite; lead/lag/gap are typical
    # software overheads (approximate, not from a datasheet)
    "arduino_avr_4mhz": {"limits": "25lc256_5v", "t_period": 250, "t_high": 125, "t_low": 125,
                         "t_lead": 1500, "t_lag": 1500, "t_idle": 3000, "t_mosi": 0,
                         "t_gap": 500, "t_tgt_out": 25, "t_tgt_dis": 40},
}

DEFAULT_LIMITS = "25lc256_5v"

_NS = 1_000_000_000


def _t(ns: int, hz: int) -> int:
    """ns -> ticks, rounded up (so a minimum is always met)."""
    return -((-ns * hz) // _NS)


def _ge(ticks: int, ns, hz: int) -> bool:
    return ns is None or ticks * _NS >= ns * hz


def _le(ticks: int, ns, hz: int) -> bool:
    return ns is None or ticks * _NS <= ns * hz


def _fmt(ticks: int, hz: int) -> str:
    return f"{ticks * _NS / hz:g} ns"


def _norm(changes, idle):
    last: dict[int, int] = {}
    for t, v in changes:
        last[t] = v
    out = [(0, idle)]
    for t in sorted(last):
        v = last[t]
        if t == 0:
            out[0] = (0, v)
        elif v != out[-1][1]:
            out.append((t, v))
    return out


class _Line:
    def __init__(self, edges):
        self.t = [e[0] for e in edges]
        self.v = [e[1] for e in edges]

    def before(self, tick):
        i = bisect_left(self.t, tick) - 1
        return self.v[max(i, 0)]

    def changes(self, a, b):
        """Change ticks c with a <= c < b (the initial entry is not a change)."""
        i = max(bisect_left(self.t, a), 1)
        j = bisect_left(self.t, b)
        return self.t[i:j]

    def last_change_before(self, tick):
        i = bisect_left(self.t, tick) - 1
        return self.t[i] if i >= 1 else None

    def first_change_from(self, tick):
        i = max(bisect_left(self.t, tick), 1)
        return self.t[i] if i < len(self.t) else None

    def has_change_at(self, tick):
        i = bisect_left(self.t, tick)
        return i >= 1 and i < len(self.t) and self.t[i] == tick


def canonical(frames):
    out = []
    for f in frames:
        mosi = bytes(f["mosi"])
        miso = bytes(f.get("miso", b"\xff" * len(mosi)))
        if len(miso) != len(mosi):
            raise ValueError("mosi and miso must have the same length")
        out.append({"mosi": mosi, "miso": miso, "mode": int(f.get("mode", 0)),
                    "lsb_first": bool(f.get("lsb_first", False))})
    return out


def _bits(data: bytes, lsb_first: bool):
    for b in data:
        for i in range(8):
            yield (b >> i) & 1 if lsb_first else (b >> (7 - i)) & 1


def drives(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else profile
    hz = clock_hz
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def T(ns, jitter=False):
        t = _t(ns, hz)
        if rng is not None and jitter:
            t += rng.randint(0, max(1, t // 4))
        return t

    frames = canonical(frames)
    cpol0 = (frames[0]["mode"] >> 1) if frames else 0
    cs, sclk, mosi, miso = [], [], [], []
    t = T(p["t_idle"], True)
    sclk_level = cpol0
    for f in frames:
        cpol, cpha = f["mode"] >> 1, f["mode"] & 1
        if sclk_level != cpol:
            sclk.append((t, cpol))
            sclk_level = cpol
            t += T(p["t_idle"], True)
        hi, lo = T(p["t_high"], True), T(p["t_low"], True)
        per = T(p["t_period"])
        if hi + lo < per:
            d = per - hi - lo
            hi += d // 2
            lo += d - d // 2
        active, idle_ph = (hi, lo) if cpol == 0 else (lo, hi)
        d_m, d_t = T(p["t_mosi"]), T(p["t_tgt_out"])
        if d_t >= min(active, idle_ph) or d_m >= min(active, idle_ph):
            raise ValueError(f"clock_hz={hz} too coarse for profile: output delay >= SCLK phase")
        lead = T(p["t_lead"], True)
        if cpha == 0 and d_t >= lead:
            raise ValueError("target output delay >= CS lead; first MISO bit would be late")
        mo = list(_bits(f["mosi"], f["lsb_first"]))
        mi = list(_bits(f["miso"], f["lsb_first"]))
        n = len(mo)
        fall = t
        cs.append((fall, 0))
        if cpha == 0 and n:
            mosi.append((fall, mo[0]))
            miso.append((fall + d_t, mi[0]))
        e = fall + lead
        last_sample = last_edge = fall
        for k in range(n):
            if k and k % 8 == 0:
                e += T(p["t_gap"], True)
            sclk.append((e, 1 - cpol))  # leading edge
            if cpha == 1:
                mosi.append((e + d_m, mo[k]))
                miso.append((e + d_t, mi[k]))
            else:
                last_sample = e
            tr = e + active
            sclk.append((tr, cpol))  # trailing edge
            if cpha == 0:
                if k + 1 < n:
                    mosi.append((tr + d_m, mo[k + 1]))
                    miso.append((tr + d_t, mi[k + 1]))
            else:
                last_sample = tr
            last_edge = tr
            e = tr + idle_ph
        rise = max(last_sample + T(p["t_lag"], True), last_edge + 1)
        cs.append((rise, 1))
        miso.append((rise + T(p["t_tgt_dis"]), Z))
        t = rise + T(p["t_idle"], True)
    return {"controller": {"cs": _norm(cs, 1), "sclk": _norm(sclk, cpol0),
                           "mosi": _norm(mosi, 1)},
            "target": {"miso": _norm(miso, Z)}}


def combine(drv):
    """Wire levels from per-party drives: wired-AND, with Z (and 1) meaning released/pulled up."""
    lines: dict[str, list] = {}
    for party in drv.values():
        for name, edges in party.items():
            lines.setdefault(name, []).append(edges)
    out = {}
    for name, lists in lines.items():
        ticks = sorted({t for e in lists for t, _ in e})
        idx = [0] * len(lists)
        changes = []
        for t in ticks:
            lv = []
            for i, e in enumerate(lists):
                while idx[i] + 1 < len(e) and e[idx[i] + 1][0] <= t:
                    idx[i] += 1
                lv.append(e[idx[i]][1])
            changes.append((t, 0 if 0 in lv else 1))
        first = changes[0][1] if changes and changes[0][0] == 0 else 1
        out[name] = _norm(changes, first)
    return out


def waveform(frames, profile, clock_hz, rng_seed=None):
    return combine(drives(frames, profile, clock_hz, rng_seed))


def _pack(bits, lsb_first):
    out = bytearray()
    for i in range(0, len(bits) - len(bits) % 8, 8):
        chunk = bits[i:i + 8]
        if lsb_first:
            chunk = chunk[::-1]
        v = 0
        for b in chunk:
            v = (v << 1) | b
        out.append(v)
    return bytes(out)


def decode(edges, clock_hz, mode=0, lsb_first=False, limits=DEFAULT_LIMITS):
    """mode / lsb_first: one value for every transaction, or a list with one per transaction.
    limits: a LIMITS name or a dict with the same keys."""
    hz = clock_hz
    lim = LIMITS[limits] if isinstance(limits, str) else limits
    cs_e = edges["cs"]
    sclk = _Line(edges["sclk"])
    mosi = _Line(edges.get("mosi", [(0, 1)]))
    miso = _Line(edges.get("miso", [(0, 1)]))
    sclk_changes = edges["sclk"][1:]
    viol: list[tuple[int, str]] = []
    wins = []
    state = cs_e[0][1]
    start = 0 if state == 0 else None
    if state == 0:
        viol.append((0, "CS already low at the start of the capture"))
    for t, v in cs_e[1:]:
        if v == 0 and state == 1:
            start = t
        elif v == 1 and state == 0:
            wins.append((start, t))
        state = v
    if state == 0:
        wins.append((start, None))
        viol.append((start, "CS still low at the end of the capture"))
    frames = []
    for wi, (f, r) in enumerate(wins):
        m = mode[wi] if isinstance(mode, (list, tuple)) else mode
        lsb = lsb_first[wi] if isinstance(lsb_first, (list, tuple)) else lsb_first
        cpol, cpha = m >> 1, m & 1
        if m not in lim["modes"]:
            viol.append((f, f"mode {m} is not supported by the part (modes {lim['modes']})"))
        if wi and wins[wi - 1][1] is not None:
            gap = f - wins[wi - 1][1]
            if not _ge(gap, lim["t_idle"], hz):
                viol.append((f, f"CS high for {_fmt(gap, hz)} < t_idle {lim['t_idle']} ns"))
        if sclk.before(f) != cpol:
            viol.append((f, f"SCLK at {sclk.before(f)} when CS fell; CPOL={cpol} needs {cpol}"))
        end = r if r is not None else float("inf")
        # SCLK not back at idle when CS rises is allowed (permissive); t_lag is checked instead
        ed = [(t, v) for t, v in sclk_changes if f <= t <= end]
        samp = [t for t, v in ed if (v != cpol) == (cpha == 0)]
        shift = [t for t, v in ed if (v != cpol) != (cpha == 0)]
        if ed and not _ge(ed[0][0] - f, lim["t_lead"], hz):
            viol.append((ed[0][0], f"CS lead {_fmt(ed[0][0] - f, hz)} < t_lead "
                                   f"{lim['t_lead']} ns"))
        if samp and r is not None and not _ge(r - samp[-1], lim["t_lag"], hz):
            viol.append((r, f"CS lag {_fmt(r - samp[-1], hz)} after the last sampling edge "
                            f"< t_lag {lim['t_lag']} ns"))
        for i in range(len(ed) - 1):
            (a, va), (b, _) = ed[i], ed[i + 1]
            key = "t_high" if va == 1 else "t_low"
            if not _ge(b - a, lim[key], hz):
                viol.append((b, f"SCLK {'high' if va else 'low'} for {_fmt(b - a, hz)} < "
                                f"{key} {lim[key]} ns"))
            if i + 2 < len(ed) and not _ge(ed[i + 2][0] - a, lim["t_period"], hz):
                viol.append((ed[i + 2][0], f"SCLK period {_fmt(ed[i + 2][0] - a, hz)} < "
                                           f"t_period {lim['t_period']} ns (fCLK max)"))
        mo_bits, mi_bits = [], []
        for s in samp:
            mo_bits.append(mosi.before(s))
            mi_bits.append(miso.before(s))
            lc = mosi.last_change_before(s)
            if lc is not None and not _ge(s - lc, lim["t_su"], hz):
                viol.append((s, f"MOSI setup {_fmt(s - lc, hz)} < t_su {lim['t_su']} ns"))
            nc = mosi.first_change_from(s)
            if nc is not None and not _ge(nc - s, lim["t_hd"], hz):
                viol.append((nc, f"MOSI hold {_fmt(nc - s, hz)} < t_hd {lim['t_hd']} ns"))
            if miso.has_change_at(s):
                viol.append((s, "MISO changed at a sampling edge (zero setup at the controller)"))
        for c in miso.changes(f + 1, r if r is not None else 1 << 62):
            i = bisect_right(shift, c) - 1
            if i < 0:
                continue
            d = c - shift[i]
            if not _le(d, lim["t_v"], hz):
                viol.append((c, f"MISO changed {_fmt(d, hz)} after the shifting edge > t_v "
                                f"{lim['t_v']} ns"))
            if not _ge(d, lim["t_ho"], hz):
                viol.append((c, f"MISO changed {_fmt(d, hz)} after the shifting edge < t_ho "
                                f"{lim['t_ho']} ns"))
        if len(samp) % 8:
            viol.append((r if r is not None else f,
                         f"{len(samp)} bits in the transaction: not a whole number of bytes"))
        frames.append({"mosi": _pack(mo_bits, lsb), "miso": _pack(mi_bits, lsb), "mode": m,
                       "lsb_first": bool(lsb)})
    viol.sort(key=lambda x: x[0])
    return frames, viol
