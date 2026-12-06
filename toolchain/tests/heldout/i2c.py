"""I2C held-out oracle (NXP UM10204 rev. 7.0, 1 Oct 2021): generator and checking decoder.

frames (input of waveform/drives, output of decode): a list of transactions (START ... STOP);
each transaction is a list of segments, one per START or repeated START:
    {"addr": 0..127, "read": bool, "data": bytes, "ack": [bool, ...]}
"ack" has 1 + len(data) entries: ack[0] is the target's answer to the address byte; ack[i+1]
follows data byte i and comes from the target on a write and from the controller on a read.
Default: every byte ACKed, except the last byte of a read, which the controller NACKs (3.1.6
item 5). A transaction with no segments is a START followed by a STOP (an illegal "void
message", 3.1.10 note 5). Optional generator-only key "stretch": [ns, ...] (1 + len(data)
entries): the target holds SCL low for that much longer in the LOW period after the ACK clock
of that byte (byte-level clock stretching, 3.1.9). decode cannot see who stretched, so it never
returns "stretch"; canonical(frames) gives the form decode returns.

Lines "scl", "sda". Both are open drain: in drives(), per party ("controller", "target"),
0 = pulling low, 1 = released; the wire is the wired-AND (combine()).

Decoder conventions:
* Same-tick changes are ordered SCL falling, then SDA, then SCL rising. So an SDA change at the
  tick SCL falls is data (tHD;DAT = 0 is legal), and one at the tick SCL rises has zero set-up
  time (a tSU;DAT violation, never a START/STOP).
* mode=None (default) checks the transfer against Standard-mode and against Fast-mode limits and
  reports the one with fewer violations (a Fast-mode bus may legally run at 100 kHz with
  Fast-mode tLOW). Pass mode="standard"/"fast"/"fast-plus" to check one mode.
* tVD;DAT/tVD;ACK are not checked: UM10204 Table 11 note [3] says the maximum applies only if
  the LOW period is not stretched, and on the wire a slow controller looks the same as a
  stretched one. tSU;DAT before the SCL rise is checked instead (the receiver's requirement).
* tr/tf, tSP (spike suppression) and the 300 ns internal SDA hold of note [2] are analog/
  device-internal and do not apply to an ideal digital trace.
* fSCL max is checked as the SCL rising-edge to rising-edge time within a transaction.
* 10-bit addresses (11110xx) are decoded as 7-bit addresses 0x78-0x7B.

Reported events (decode's second value): every timing limit of Table 11 that is broken, a NACK of
an address or of a written byte, an ACK from the controller on the last byte it reads before
Sr/P, any byte after a NACK, START/STOP inside a byte, a void message, no STOP at the end.
"""
from __future__ import annotations

import random

SOURCES = [
    "NXP UM10204 I2C-bus specification and user manual, rev. 7.0 (1 Oct 2021): 3.1.3 data "
    "validity, 3.1.4 START/STOP, 3.1.5 byte format, 3.1.6 ACK/NACK (five NACK conditions), "
    "3.1.9 clock stretching, 3.1.10 target address and R/W (combined format, note 5 void "
    "message), Table 11 timing (Standard-mode, Fast-mode, Fast-mode Plus) with notes [1]-[4]",
    "Linux drivers/i2c/algos/i2c-algo-bit.c (sdalo/sdahi/scllo/sclhi, i2c_start/repstart/stop, "
    "i2c_outb/inb, acknak) and drivers/i2c/busses/i2c-gpio.c (default udelay 5 us = 100 kHz)",
]

# UM10204 rev 7 Table 11, ns. t_period = 1 / fSCL(max).
LIMITS: dict[str, dict] = {
    "standard": {"t_period": 10_000, "t_hd_sta": 4000, "t_low": 4700, "t_high": 4000,
                 "t_su_sta": 4700, "t_hd_dat": 0, "t_su_dat": 250, "t_su_sto": 4000,
                 "t_buf": 4700, "t_vd_dat": 3450, "t_vd_ack": 3450},
    "fast": {"t_period": 2500, "t_hd_sta": 600, "t_low": 1300, "t_high": 600, "t_su_sta": 600,
             "t_hd_dat": 0, "t_su_dat": 100, "t_su_sto": 600, "t_buf": 1300, "t_vd_dat": 900,
             "t_vd_ack": 900},
    "fast-plus": {"t_period": 1000, "t_hd_sta": 260, "t_low": 500, "t_high": 260,
                  "t_su_sta": 260, "t_hd_dat": 0, "t_su_dat": 50, "t_su_sto": 260,
                  "t_buf": 500, "t_vd_dat": 450, "t_vd_ack": 450},
}

# Controller timing, ns: t_low/t_high (SCL), t_hd_sta, t_su_sta, t_su_sto, t_buf (also the idle
# time before the first START), t_dat (controller's SDA change after SCL falls);
# t_tgt_dat: the modelled target's SDA change after SCL falls.
PROFILES: dict[str, dict] = {
    # every Standard-mode minimum, tLOW+tHIGH stretched to the 10 us fSCL period, tHD;DAT = 0
    "standard_fastest": {"mode": "standard", "t_low": 4700, "t_high": 5300, "t_hd_sta": 4000,
                         "t_su_sta": 4700, "t_su_sto": 4000, "t_buf": 4700, "t_dat": 0,
                         "t_tgt_dat": 300},
    # fSCL has no minimum (Table 11: 0 kHz); data placed mid-LOW (allowed, note [3])
    "standard_slowest": {"mode": "standard", "t_low": 50_000, "t_high": 50_000,
                         "t_hd_sta": 50_000, "t_su_sta": 50_000, "t_su_sto": 50_000,
                         "t_buf": 100_000, "t_dat": 25_000, "t_tgt_dat": 300},
    "fast_fastest": {"mode": "fast", "t_low": 1300, "t_high": 1200, "t_hd_sta": 600,
                     "t_su_sta": 600, "t_su_sto": 600, "t_buf": 1300, "t_dat": 0,
                     "t_tgt_dat": 300},
    # i2c-gpio default udelay=5: tLOW = udelay/2 + (udelay+1)/2 = 5 us, tHIGH = 5 us, SDA set
    # udelay/2 = 2 us after SCL falls, tHD;STA = tSU;STA = tSU;STO = tBUF = 5 us
    "linux_i2c_algo_bit_100k": {"mode": "standard", "t_low": 5000, "t_high": 5000,
                                "t_hd_sta": 5000, "t_su_sta": 5000, "t_su_sto": 5000,
                                "t_buf": 5000, "t_dat": 2000, "t_tgt_dat": 300},
    # i2c-gpio,delay-us = 2 (250 kHz): legal Fast-mode
    "linux_i2c_algo_bit_udelay2": {"mode": "fast", "t_low": 2000, "t_high": 2000,
                                   "t_hd_sta": 2000, "t_su_sta": 2000, "t_su_sto": 2000,
                                   "t_buf": 2000, "t_dat": 1000, "t_tgt_dat": 300},
}

_NS = 1_000_000_000


def _t(ns: int, hz: int) -> int:
    return -((-ns * hz) // _NS)


def _ge(ticks: int, ns, hz: int) -> bool:
    return ns is None or ticks * _NS >= ns * hz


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


def _full(seg):
    data = bytes(seg.get("data", b""))
    read = bool(seg.get("read", False))
    ack = seg.get("ack")
    if ack is None:
        if read:
            ack = [True] + [True] * max(len(data) - 1, 0) + ([False] if data else [])
        else:
            ack = [True] * (1 + len(data))
    ack = [bool(a) for a in ack]
    if len(ack) != 1 + len(data):
        raise ValueError("ack needs 1 + len(data) entries")
    stretch = list(seg.get("stretch", [0] * (1 + len(data))))
    if len(stretch) != 1 + len(data):
        raise ValueError("stretch needs 1 + len(data) entries")
    addr = int(seg["addr"])
    if not 0 <= addr < 128:
        raise ValueError("7-bit address expected")
    return {"addr": addr, "read": read, "data": data, "ack": ack, "stretch": stretch}


def canonical(frames):
    out = []
    for txn in frames:
        segs = []
        for s in txn:
            f = _full(s)
            del f["stretch"]
            segs.append(f)
        out.append(segs)
    return out


def drives(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else profile
    lim = LIMITS[p["mode"]]
    hz = clock_hz
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def T(ns, jitter=False):
        t = _t(ns, hz)
        if rng is not None and jitter:
            t += rng.randint(0, max(1, t // 4))
        return t

    c_scl, c_sda, g_scl, g_sda = [], [], [], []
    d_c, d_g = T(p["t_dat"]), T(p["t_tgt_dat"])
    su, per = T(lim["t_su_dat"]), T(lim["t_period"])
    st = {"prev_rise": None}

    def pulse(fall, stretch_ns):
        r_ctrl = max(fall + T(p["t_low"], True), fall + max(d_c, d_g) + su)
        if st["prev_rise"] is not None:
            r_ctrl = max(r_ctrl, st["prev_rise"] + per)
        c_scl.append((r_ctrl, 1))
        rise = r_ctrl
        if stretch_ns:
            rise = r_ctrl + T(stretch_ns)
            g_scl.append((fall, 0))
            g_scl.append((rise, 1))
        st["prev_rise"] = rise
        return rise

    def bit(fall, c_level, g_level, stretch_ns=0):
        c_sda.append((fall + d_c, c_level))
        g_sda.append((fall + d_g, g_level))
        rise = pulse(fall, stretch_ns)
        nfall = rise + T(p["t_high"], True)
        c_scl.append((nfall, 0))
        return nfall

    t = T(p["t_buf"], True)
    for txn in frames:
        segs = [_full(s) for s in txn]
        c_sda.append((t, 0))  # START
        fall = t + T(p["t_hd_sta"], True)
        c_scl.append((fall, 0))
        st["prev_rise"] = None
        pend = 0
        for k, seg in enumerate(segs):
            if k:  # repeated START: release SDA in the LOW period, SCL high, SDA falls
                c_sda.append((fall + d_c, 1))
                g_sda.append((fall + d_g, 1))
                rise = pulse(fall, pend)
                pend = 0
                sfall = rise + T(p["t_su_sta"], True)
                c_sda.append((sfall, 0))
                fall = sfall + T(p["t_hd_sta"], True)
                c_scl.append((fall, 0))
            stream = [((seg["addr"] << 1) | int(seg["read"]), "c")]
            stream += [(b, "g" if seg["read"] else "c") for b in seg["data"]]
            for j, (byte, tx) in enumerate(stream):
                for i in range(7, -1, -1):
                    v = (byte >> i) & 1
                    fall = bit(fall, v, 1, pend) if tx == "c" else bit(fall, 1, v, pend)
                    pend = 0
                lvl = 0 if seg["ack"][j] else 1
                fall = bit(fall, 1, lvl) if tx == "c" else bit(fall, lvl, 1)
                pend = seg["stretch"][j]
        # STOP: SDA low in the LOW period, SCL high, SDA rises
        c_sda.append((fall + d_c, 0))
        g_sda.append((fall + d_g, 1))
        rise = pulse(fall, pend)
        stop = rise + T(p["t_su_sto"], True)
        c_sda.append((stop, 1))
        t = stop + T(p["t_buf"], True)
    return {"controller": {"scl": _norm(c_scl, 1), "sda": _norm(c_sda, 1)},
            "target": {"scl": _norm(g_scl, 1), "sda": _norm(g_sda, 1)}}


def combine(drv):
    """Wired-AND of every party's drive per line (1 = released)."""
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


def _decode(edges, hz, lim):
    ev = []
    for t, v in edges["scl"][1:]:
        ev.append((t, 0 if v == 0 else 2, "scl", v))
    for t, v in edges["sda"][1:]:
        ev.append((t, 1, "sda", v))
    ev.sort(key=lambda e: (e[0], e[1]))
    scl, sda = edges["scl"][0][1], edges["sda"][0][1]
    V: list[tuple[int, str]] = []
    frames = []

    def need(cond_ticks, key, tick, what):
        if not _ge(cond_ticks, lim[key], hz):
            V.append((tick, f"{what} {_fmt(cond_ticks, hz)} < {key} {lim[key]} ns"))

    s = {"txn": None, "seg": None, "bits": [], "start": None, "hd_sta": False,
         "last_rise": None, "last_fall": None, "per_rise": None, "sda_low_chg": None,
         "last_stop": None, "txn_start": None, "byte_rise": None}

    def finish_seg(t, why):
        # the SCL pulse that carries a Sr/P sampled one "bit" at its rising edge: drop it
        if s["bits"]:
            s["bits"].pop()
            if s["bits"]:
                V.append((t, f"{why} after {len(s['bits'])} bits of a byte (inside a byte)"))
            s["bits"] = []
        elif s["byte_rise"] is not None and s["byte_rise"] == s["last_rise"]:
            V.append((t, f"{why} during the HIGH period of the ACK clock (inside a byte)"))
        seg = s["seg"]
        if seg is not None:
            if seg["read"] and seg["data"] and seg["ack"][-1]:
                V.append((t, "controller ACKed the last byte it read before "
                             f"{why}; it must NACK it (UM10204 3.1.6 item 5)"))
            seg["data"] = bytes(seg["data"])
            s["seg"] = None

    def byte_done(t):
        b = 0
        for x in s["bits"][:8]:
            b = (b << 1) | x
        ack = s["bits"][8] == 0
        s["bits"] = []
        s["byte_rise"] = t
        seg = s["seg"]
        if seg is None:
            seg = {"addr": b >> 1, "read": bool(b & 1), "data": bytearray(), "ack": [ack]}
            s["seg"] = seg
            s["txn"].append(seg)
            if not ack:
                V.append((t, f"NACK: no target acknowledged address 0x{b >> 1:02x} "
                             f"({'read' if b & 1 else 'write'})"))
            return
        if not seg["ack"][-1]:
            V.append((t, "byte transferred after a NACK; the controller must send STOP or Sr"))
        seg["data"].append(b)
        seg["ack"].append(ack)
        if not ack and not seg["read"]:
            V.append((t, f"NACK: target did not acknowledge data byte {len(seg['data']) - 1} "
                         f"(0x{b:02x})"))

    for t, _, line, v in ev:
        if line == "scl":
            if v == scl:
                continue
            scl = v
            if v == 0:
                if s["txn"] is not None:
                    if s["hd_sta"]:
                        need(t - s["start"], "t_hd_sta", t, "START hold")
                        s["hd_sta"] = False
                    if s["last_rise"] is not None:
                        need(t - s["last_rise"], "t_high", t, "SCL HIGH")
                s["last_fall"] = t
                s["sda_low_chg"] = None
            else:
                if s["txn"] is not None:
                    if s["last_fall"] is not None and s["last_fall"] >= s["txn_start"]:
                        need(t - s["last_fall"], "t_low", t, "SCL LOW")
                    if s["per_rise"] is not None:
                        need(t - s["per_rise"], "t_period", t, "SCL period (fSCL max)")
                    s["per_rise"] = t
                    if s["sda_low_chg"] is not None:
                        need(t - s["sda_low_chg"], "t_su_dat", t, "data set-up")
                    s["bits"].append(sda)
                    if len(s["bits"]) == 9:
                        byte_done(t)
                s["last_rise"] = t
        else:
            if v == sda:
                continue
            sda = v
            if scl == 0:
                s["sda_low_chg"] = t
                continue
            if v == 0:  # START or repeated START
                if s["txn"] is not None:
                    if s["last_rise"] is not None:
                        need(t - s["last_rise"], "t_su_sta", t, "repeated START set-up")
                    finish_seg(t, "repeated START")
                else:
                    if s["last_stop"] is not None:
                        need(t - s["last_stop"], "t_buf", t, "bus free time")
                    s["txn"] = []
                    s["txn_start"] = t
                    s["per_rise"] = None
                s["start"] = t
                s["hd_sta"] = True
                s["bits"] = []
            else:  # STOP
                if s["txn"] is None:
                    continue
                if s["last_rise"] is not None:
                    need(t - s["last_rise"], "t_su_sto", t, "STOP set-up")
                finish_seg(t, "STOP")
                if not s["txn"]:
                    V.append((t, "START immediately followed by STOP (void message, illegal "
                                 "format, UM10204 3.1.10 note 5)"))
                frames.append(s["txn"])
                s["txn"] = None
                s["last_stop"] = t
    if s["txn"] is not None:
        end = max(edges["scl"][-1][0], edges["sda"][-1][0])
        finish_seg(end, "end of capture")
        V.append((end, "capture ended inside a transaction (no STOP)"))
        frames.append(s["txn"])
    V.sort(key=lambda x: x[0])
    return frames, V


def decode(edges, clock_hz, mode=None):
    if mode is not None:
        return _decode(edges, clock_hz, LIMITS[mode])
    best = None
    for m in ("standard", "fast"):
        fr, v = _decode(edges, clock_hz, LIMITS[m])
        if best is None or len(v) < len(best[1]):
            best = (fr, v)
    return best
