"""MDIO/MDC (IEEE 802.3 Clause 22) held-out oracle: generator and checking decoder.

Frame (802.3 22.2.4.5, Table 22-10), bits MSB first, each sampled on an MDC rising edge:
    PRE (32 x 1) | ST 01 | OP 10 read / 01 write | PHYAD (5) | REGAD (5) |
    TA (read: Z then 0 from the PHY; write: 1 0 from the STA) | DATA (16) | IDLE (Z)

frames (input of waveform/drives, output of decode):
    {"op": "read" | "write", "phyad": 0..31, "regad": 0..31, "data": 0..0xFFFF}
Generator-only keys (decode never returns them; canonical(frames) gives decode's form):
    "preamble": int (default 32) ones before ST; "phy_present": bool (default True; False =
    no PHY answers a read: TA's second bit and the data stay at the pull-up 1, data 0xFFFF);
    "st": 2-bit int (default 0b01), "opcode": 2-bit int (default from "op"), "ta": 2-bit int
    (write turnaround, default 0b10) to plant bad frames. The generator follows the profile
    literally (so a profile can plant timing violations); it raises ValueError only when a
    change would land at or after the next MDC rising edge.

Lines: "mdc" (STA), "mdio" (shared). drives() gives per party ("controller" = the STA,
"target" = the PHY) its own drive: 0, 1, or Z (-1) when not driving. The wire (waveform/
combine) resolves Z to 1 (802.3 requires a pull-up on MDIO; with both driving, 0 wins and
conflicts() lists the ticks).

Timing (802.3 22.2.2.13 MDC, 22.3.4 MDIO timing, Figures 22-17/22-18):
    MDC high >= 160 ns, low >= 160 ns, period >= 400 ns (2.5 MHz); no minimum frequency.
    MDIO sourced by the STA: setup >= 10 ns and hold >= 10 ns around the MDC rising edge.
    MDIO sourced by the PHY: changes 0 to 300 ns after the MDC rising edge; the STA samples it
    on the next rising edge.
Decoder conventions: the bit sampled at a rising edge is the level strictly before it; a PHY
change at the same tick as a rising edge counts as after it (delay 0 is legal). A preamble of
fewer than 32 ones is reported (legal only toward a PHY that sets register 1 bit 6, preamble
suppression). ST = 00 (Clause 45) and OP 00/11 are reported and the frame is skipped.
A read whose TA second bit is 1 is reported as "no PHY answered" (decoded data as sampled).
Not checked: the PHY's release after the last data bit (IDLE is high-impedance).
"""
from __future__ import annotations

import random
from bisect import bisect_left

SOURCES = [
    "IEEE Std 802.3-2022 Clause 22: 22.2.2.13 MDC (min high/low 160 ns, min period 400 ns), "
    "22.2.2.14 MDIO, 22.2.4.5 management frame structure (Table 22-10: PRE, ST, OP, PHYAD, "
    "REGAD, TA, DATA, IDLE), 22.2.4.5.6 turnaround, 22.3.4 MDIO timing (Figure 22-17 PHY "
    "sourced 0-300 ns, Figure 22-18 STA sourced 10 ns setup/hold) [from memory: the standard "
    "is not fetched here; every number is corroborated by the Linux constants below]",
    "Linux drivers/net/mdio/mdio-bitbang.c: MDIO_DELAY 250 ns ('Minimum MDC period is 400 ns, "
    "plus some margin'), MDIO_READ_DELAY 350 ns ('The PHY may take up to 300 ns to produce "
    "data'), MDIO_SETUP_TIME/HOLD_TIME 10 ns, 32-bit preamble, TA check, extra idle clock",
]

Z = -1

LIMITS = {"t_high": 160, "t_low": 160, "t_period": 400, "t_su": 10, "t_hd": 10,
          "t_phy_max": 300, "preamble": 32}

# STA timing, ns: MDC t_low then t_high per bit (t_high_rd for bits the STA receives); MDC idles
# low. t_sta: the STA changes MDIO this long after the MDC rising edge that sampled the previous
# bit (= hold time; setup = period - t_sta). t_phy: the PHY's output delay after the rising
# edge. idle_after_read/_write: extra MDC clocks with MDIO released after a frame. t_gap: MDC
# low between frames.
PROFILES: dict[str, dict] = {
    "spec_fastest": {"t_low": 200, "t_high": 200, "t_high_rd": 200, "t_sta": 200,
                     "t_phy": 300, "idle_after_read": 0, "idle_after_write": 0, "t_gap": 400},
    # every limit at once: 160 ns high, 400 ns period, 10 ns hold (390 ns setup), PHY at 300 ns
    "spec_edges": {"t_low": 240, "t_high": 160, "t_high_rd": 160, "t_sta": 10, "t_phy": 300,
                   "idle_after_read": 0, "idle_after_write": 0, "t_gap": 400},
    # no minimum MDC frequency
    "slow_10khz": {"t_low": 50_000, "t_high": 50_000, "t_high_rd": 50_000, "t_sta": 50_000,
                   "t_phy": 150, "idle_after_read": 1, "idle_after_write": 1,
                   "t_gap": 100_000},
    # mdiobb_send_bit: set MDIO, 250 ns, MDC=1, 250 ns, MDC=0; mdiobb_get_bit: 250 ns, MDC=1,
    # 350 ns, MDC=0, read; one get_bit after a write's data (software overhead not modelled)
    "linux_mdio_bitbang": {"t_low": 250, "t_high": 250, "t_high_rd": 350, "t_sta": 250,
                           "t_phy": 150, "idle_after_read": 0, "idle_after_write": 1,
                           "t_gap": 1000},
}

_NS = 1_000_000_000


def _t(ns: int, hz: int) -> int:
    return -((-ns * hz) // _NS)


def _ge(ticks, ns, hz):
    return ticks * _NS >= ns * hz


def _le(ticks, ns, hz):
    return ticks * _NS <= ns * hz


def _fmt(ticks, hz):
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


def canonical(frames):
    out = []
    for f in frames:
        op = f["op"]
        if op not in ("read", "write"):
            raise ValueError("op must be 'read' or 'write'")
        data = int(f.get("data", 0)) & 0xFFFF
        if op == "read" and not f.get("phy_present", True):
            data = 0xFFFF
        out.append({"op": op, "phyad": int(f["phyad"]) & 31, "regad": int(f["regad"]) & 31,
                    "data": data})
    return out


def _msb(v, n):
    return [(v >> (n - 1 - i)) & 1 for i in range(n)]


def drives(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else profile
    hz = clock_hz
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def T(ns, jitter=False):
        t = _t(ns, hz)
        if rng is not None and jitter:
            t += rng.randint(0, max(1, t // 4))
        return t

    mdc, sta, phy = [], [], []
    d_s, d_p = T(p["t_sta"]), T(p["t_phy"])
    t = T(p["t_gap"], True)  # MDC low, MDIO released
    for f in frames:
        op = f["op"]
        read = op == "read"
        st = f.get("st", 0b01)
        opc = f.get("opcode", 0b10 if read else 0b01)
        pre = f.get("preamble", 32)
        present = f.get("phy_present", True)
        data = int(f.get("data", 0)) & 0xFFFF
        head = [1] * pre + _msb(st, 2) + _msb(opc, 2) + _msb(f["phyad"], 5) + _msb(f["regad"], 5)
        n_head = len(head)
        ta = f.get("ta", 0b10)
        bits = head + ([None, 0] if read else _msb(ta, 2)) + _msb(data, 16)
        sta.append((t, head[0]))
        prev_rise = None
        cur_fall = t
        for i, b in enumerate(bits):
            sta_drives = i < n_head or not read
            if i and sta_drives:
                sta.append((prev_rise + d_s, b))
            if i == n_head and read:
                sta.append((prev_rise + d_s, Z))  # TA first bit: both released
            if read and i >= n_head + 1 and present:
                phy.append((prev_rise + d_p, b))
            lo = T(p["t_low"], True)
            r = cur_fall + lo
            hi = T(p["t_high"] if sta_drives else p["t_high_rd"], True)
            if read and i >= n_head + 1 and d_p >= (r - prev_rise):
                raise ValueError(f"clock_hz={hz}: PHY delay not before the next MDC rise")
            if sta_drives and i and d_s >= (r - prev_rise):
                raise ValueError(f"clock_hz={hz}: STA change not before the next MDC rise")
            mdc.append((r, 1))
            cur_fall = r + hi
            mdc.append((cur_fall, 0))
            prev_rise = r
        last = prev_rise
        if read:
            if present:
                phy.append((last + d_p, Z))
        else:
            sta.append((last + d_s, Z))
        for _ in range(p["idle_after_read"] if read else p["idle_after_write"]):
            r = cur_fall + T(p["t_low"], True)
            mdc.append((r, 1))
            cur_fall = r + T(p["t_high_rd"], True)
            mdc.append((cur_fall, 0))
        t = cur_fall + T(p["t_gap"], True)
    return {"controller": {"mdc": _norm(mdc, 0), "mdio": _norm(sta, Z)},
            "target": {"mdio": _norm(phy, Z)}}


def combine(drv):
    """Wire levels: Z (released) reads as 1 through the pull-up; if both drive, 0 wins."""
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


def conflicts(drv):
    """Ticks where the STA and the PHY drive MDIO to different levels at the same time."""
    a = drv["controller"]["mdio"]
    b = drv["target"]["mdio"]
    ticks = sorted({t for t, _ in a} | {t for t, _ in b})
    out = []
    ia = ib = 0
    for t in ticks:
        while ia + 1 < len(a) and a[ia + 1][0] <= t:
            ia += 1
        while ib + 1 < len(b) and b[ib + 1][0] <= t:
            ib += 1
        va, vb = a[ia][1], b[ib][1]
        if va != Z and vb != Z and va != vb:
            out.append(t)
    return out


def waveform(frames, profile, clock_hz, rng_seed=None):
    return combine(drives(frames, profile, clock_hz, rng_seed))


def decode(edges, clock_hz):
    hz = clock_hz
    L = LIMITS
    V: list[tuple[int, str]] = []
    mdc_e = edges["mdc"]
    mt = [e[0] for e in edges["mdio"]]
    mv = [e[1] for e in edges["mdio"]]

    def before(tick):
        i = bisect_left(mt, tick) - 1
        return mv[max(i, 0)]

    def changes(a, b):  # a <= c < b
        i = max(bisect_left(mt, a), 1)
        j = bisect_left(mt, b)
        return mt[i:j]

    ch = mdc_e[1:]
    for i in range(len(ch) - 1):
        (a, va), (b, _) = ch[i], ch[i + 1]
        key = "t_high" if va == 1 else "t_low"
        if not _ge(b - a, L[key], hz):
            V.append((b, f"MDC {'high' if va else 'low'} {_fmt(b - a, hz)} < {L[key]} ns"))
    rises = [t for t, v in ch if v == 1]
    for a, b in zip(rises, rises[1:]):
        if not _ge(b - a, L["t_period"], hz):
            V.append((b, f"MDC period {_fmt(b - a, hz)} < 400 ns (2.5 MHz max)"))
    samples = [before(r) for r in rises]

    def sta_bit(i):
        r = rises[i]
        lo = changes(0, r)
        if lo:
            c = lo[-1]
            if not _ge(r - c, L["t_su"], hz):
                V.append((r, f"STA-driven MDIO setup {_fmt(r - c, hz)} < 10 ns"))
        hi = changes(r, 1 << 62)
        if hi and not _ge(hi[0] - r, L["t_hd"], hz):
            V.append((hi[0], f"STA-driven MDIO hold {_fmt(hi[0] - r, hz)} < 10 ns"))

    def phy_bit(i):
        a, r = rises[i - 1], rises[i]
        for c in changes(a, r):
            if not _le(c - a, L["t_phy_max"], hz):
                V.append((c, f"PHY-driven MDIO changed {_fmt(c - a, hz)} after MDC rose "
                             f"> 300 ns"))

    frames = []
    i, n, ones = 0, len(rises), 0
    while i < n:
        if samples[i] == 1:
            ones += 1
            i += 1
            continue
        # a 0 after a run of ones: ST's first bit
        if i + 32 > n:
            V.append((rises[i], "capture ended inside a frame"))
            break
        if ones < L["preamble"]:
            V.append((rises[i], f"preamble of {ones} ones < 32 (only legal if the PHY "
                                f"supports preamble suppression)"))
        for k in range(i - min(ones, 32), i + 14):
            if k >= 0:
                sta_bit(k)
        fb = samples[i:i + 32]
        val = lambda a, b: sum(x << (b - a - 1 - j) for j, x in enumerate(fb[a:b]))
        st, opc = val(0, 2), val(2, 4)
        if st != 0b01:
            V.append((rises[i], f"ST={st:02b}: not a Clause 22 frame (Clause 45 uses 00); "
                                f"skipped"))
        elif opc not in (0b10, 0b01):
            V.append((rises[i + 2], f"OP={opc:02b} is not a Clause 22 read (10) or write (01); "
                                    f"skipped"))
        else:
            read = opc == 0b10
            phyad, regad, data = val(4, 9), val(9, 14), val(16, 32)
            if read:
                if fb[15] != 0:
                    V.append((rises[i + 15], f"read of PHY {phyad} reg {regad}: TA second bit "
                                             f"is 1, no PHY answered"))
                for k in range(i + 15, i + 32):
                    phy_bit(k)
            else:
                if fb[14:16] != [1, 0]:
                    V.append((rises[i + 14], f"write TA is {fb[14]}{fb[15]}, must be 10"))
                for k in range(i + 14, i + 32):
                    sta_bit(k)
            frames.append({"op": "read" if read else "write", "phyad": phyad,
                           "regad": regad, "data": data})
        i += 32
        ones = 0
    V.sort(key=lambda x: x[0])
    return frames, V
