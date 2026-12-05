"""JTAG (IEEE 1149.1) TAP held-out oracle: generator and checking decoder.

frames (input of waveform/drives, output of decode): a list of operations, each starting and
ending in Run-Test/Idle (except that the TAP powers up in Test-Logic-Reset):
    {"op": "reset"}                                   # TMS=1 x5 (-> Test-Logic-Reset), TMS=0
    {"op": "idle", "cycles": k}                       # k extra TCKs in Run-Test/Idle (k >= 1)
    {"op": "ir", "len": n, "tdi": int, "tdo": int}    # IR scan, n >= 1 bits
    {"op": "dr", "len": n, "tdi": int, "tdo": int}    # DR scan, n >= 1 bits
Scan values are LSB first: bit 0 is the first bit shifted in on TDI and the first bit out on
TDO. "tdo" is what the (single, modelled) target shifts out. Scan paths: DR = TMS 1,0,0, then n
shift clocks (TMS 0 ... 0,1), then 1 (Update-DR), 0 (Run-Test/Idle); IR = TMS 1,1,0,0, n shift
clocks, 1, 0. If the TAP is in Test-Logic-Reset when an op other than reset starts, one TMS=0
clock moves it to Run-Test/Idle first. decode also accepts Pause-xR detours (a scan's bits are
joined) and returns the same op list. A scan cut short by Test-Logic-Reset is dropped.

Lines: "tck", "tms", "tdi" (controller), "tdo" (target). drives() uses Z (-1) for TDO when the
target is not shifting; the wire (waveform/combine) shows Z as 1 (a pull-up is assumed; 1149.1
requires TMS/TDI to read as 1 when undriven, TDO is simply high-impedance).

1149.1 rules used (no numeric timing in the standard: TCK may stop in either state; limits are
device-specific):
* TMS and TDI are sampled on the rising edge of TCK; TDO changes on the falling edge of TCK.
* The TAP state graph (16 states) and "five TMS=1 clocks reach Test-Logic-Reset from any state";
  the TAP is in Test-Logic-Reset at power-up, so decode starts there.
* In Capture-IR the two least significant IR bits load 01: the first TDO bit out of every
  Shift-IR is 1, the second 0 (for a chain: the device nearest TDO).
* After Test-Logic-Reset the instruction is IDCODE (or BYPASS if the device has no device-ID
  register). IDCODE: bit 0 = 1, bits 11..1 manufacturer (JEP106: bits 7..1 the code without
  parity, bits 11..8 the bank/continuation count), bits 27..12 part number, bits 31..28
  version. The manufacturer code 00001111111 (0x7F) is not allowed. BYPASS captures 0.

Decoder checks: TMS/TDI not changing at a TCK rising-edge tick (or within the optional setup/
hold limits), TDO changing only while TCK is low (a change at the falling-edge tick is fine),
optional TCK high/low/period limits, the IR capture 01 pattern, and the IDCODE format in the
first DR scan after Test-Logic-Reset when its first TDO bit is 1 and it is at least 32 bits.
Not visible on the wire: TDO high-impedance outside Shift states (drives() shows it).
"""
from __future__ import annotations

import random
from bisect import bisect_left

SOURCES = [
    "IEEE Std 1149.1-2013 (and 1149.1-2001): TAP controller state diagram (TMS sampled on TCK "
    "rising edge), TDO changes on TCK falling edge and is inactive outside Shift-IR/Shift-DR, "
    "TMS/TDI undriven read as 1, Capture-IR loads ...01, IDCODE/BYPASS selected in "
    "Test-Logic-Reset, device identification register layout [from memory: the standard is "
    "not freely available]",
    "JEDEC JEP106 manufacturer identification code (bank + 7-bit code) as used in IDCODE",
    "FTDI AN_108 (MPSSE command processor): TCK max = 60 MHz / 2 = 30 MHz on FT2232H/FT232H; "
    "MPSSE JTAG clocks TMS/TDI out on the falling edge, reads TDO on the rising edge "
    "[from memory]",
]

Z = -1

TLR, RTI = "Test-Logic-Reset", "Run-Test/Idle"
SELDR, CAPDR, SHDR, EX1DR, PADR, EX2DR, UPDR = ("Select-DR-Scan", "Capture-DR", "Shift-DR",
                                                "Exit1-DR", "Pause-DR", "Exit2-DR",
                                                "Update-DR")
SELIR, CAPIR, SHIR, EX1IR, PAIR, EX2IR, UPIR = ("Select-IR-Scan", "Capture-IR", "Shift-IR",
                                                "Exit1-IR", "Pause-IR", "Exit2-IR",
                                                "Update-IR")
# NEXT[state] = (state after TMS=0, state after TMS=1)
NEXT = {
    TLR: (RTI, TLR), RTI: (RTI, SELDR),
    SELDR: (CAPDR, SELIR), CAPDR: (SHDR, EX1DR), SHDR: (SHDR, EX1DR), EX1DR: (PADR, UPDR),
    PADR: (PADR, EX2DR), EX2DR: (SHDR, UPDR), UPDR: (RTI, SELDR),
    SELIR: (CAPIR, TLR), CAPIR: (SHIR, EX1IR), SHIR: (SHIR, EX1IR), EX1IR: (PAIR, UPIR),
    PAIR: (PAIR, EX2IR), EX2IR: (SHIR, UPIR), UPIR: (RTI, SELDR),
}
SHIFT = (SHDR, SHIR)

# Decoder limits, ns (None = no check). "ieee1149_1" has only the structural rules above.
LIMITS: dict[str, dict] = {
    "ieee1149_1": {"t_period": None, "t_high": None, "t_low": None, "t_su": None,
                   "t_hd": None, "t_tdo": None},
}

# Controller timing, ns: TCK t_period/t_high/t_low (TCK idles low; phases stretched equally to
# the period), t_ctrl_out: TMS/TDI change after the TCK falling edge, t_tgt_out: TDO change
# after the TCK falling edge (modelled target), t_start: TCK low before the first rising edge.
PROFILES: dict[str, dict] = {
    # the standard sets no minimum frequency: TCK may be stopped (static design)
    "static_slowest_1khz": {"t_period": 1_000_000, "t_high": 500_000, "t_low": 500_000,
                            "t_ctrl_out": 0, "t_tgt_out": 50, "t_start": 1_000_000},
    # FT2232H/FT232H MPSSE at its 30 MHz maximum, TMS/TDI out on the falling edge
    "ftdi_mpsse_30mhz": {"t_period": 34, "t_high": 17, "t_low": 17, "t_ctrl_out": 0,
                         "t_tgt_out": 8, "t_start": 100},
    # a common adapter setting (OpenOCD "adapter speed 1000")
    "adapter_1mhz": {"t_period": 1000, "t_high": 500, "t_low": 500, "t_ctrl_out": 0,
                     "t_tgt_out": 20, "t_start": 1000},
    # a bit-banged controller that sets TMS/TDI a quarter period after TCK falls
    "bitbang_100khz_late_data": {"t_period": 10_000, "t_high": 5000, "t_low": 5000,
                                 "t_ctrl_out": 2500, "t_tgt_out": 100, "t_start": 10_000},
}

_NS = 1_000_000_000


def _t(ns: int, hz: int) -> int:
    return -((-ns * hz) // _NS)


def _ge(ticks, ns, hz):
    return ns is None or ticks * _NS >= ns * hz


def _le(ticks, ns, hz):
    return ns is None or ticks * _NS <= ns * hz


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
        if op == "reset":
            out.append({"op": "reset"})
        elif op == "idle":
            if int(f["cycles"]) < 1:
                raise ValueError("idle needs cycles >= 1")
            out.append({"op": "idle", "cycles": int(f["cycles"])})
        elif op in ("ir", "dr"):
            n = int(f["len"])
            if n < 1:
                raise ValueError("scan len must be >= 1")
            mask = (1 << n) - 1
            out.append({"op": op, "len": n, "tdi": int(f.get("tdi", 0)) & mask,
                        "tdo": int(f.get("tdo", 0)) & mask})
        else:
            raise ValueError(f"unknown op {op!r}")
    # merge adjacent idles (decode reports one run)
    merged = []
    for f in out:
        if f["op"] == "idle" and merged and merged[-1]["op"] == "idle":
            merged[-1] = {"op": "idle", "cycles": merged[-1]["cycles"] + f["cycles"]}
        else:
            merged.append(f)
    return merged


def _clocks(frames):
    """Per TCK: (tms, tdi, tdo-after-falling-edge or Z). tdi None = keep the previous value."""
    clk = []
    state = TLR
    for f in canonical(frames):
        if f["op"] != "reset" and state == TLR:
            clk.append((0, None, Z))
            state = RTI
        if f["op"] == "reset":
            clk += [(1, None, Z)] * 5 + [(0, None, Z)]
            state = RTI
        elif f["op"] == "idle":
            clk += [(0, None, Z)] * f["cycles"]
        else:
            n, tdi, tdo = f["len"], f["tdi"], f["tdo"]
            pre = [1, 0, 0] if f["op"] == "dr" else [1, 1, 0, 0]
            clk += [(m, None, Z) for m in pre[:-1]]
            clk.append((pre[-1], None, tdo & 1))  # enters Shift-xR; TDO shows bit 0
            for i in range(n):
                nxt = (tdo >> (i + 1)) & 1 if i + 1 < n else Z
                clk.append((1 if i == n - 1 else 0, (tdi >> i) & 1, nxt))
            clk += [(1, None, Z), (0, None, Z)]
            state = RTI
    return clk


def drives(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else profile
    hz = clock_hz
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def T(ns, jitter=False):
        t = _t(ns, hz)
        if rng is not None and jitter:
            t += rng.randint(0, max(1, t // 4))
        return t

    tck, tms, tdi, tdo = [], [], [], []
    d_c, d_t = T(p["t_ctrl_out"]), T(p["t_tgt_out"])
    fall = T(p["t_start"])  # time TMS/TDI for the first clock are set
    first = True
    for m, di, do in _clocks(frames):
        hi, lo = T(p["t_high"], True), T(p["t_low"], True)
        per = T(p["t_period"])
        if hi + lo < per:
            d = per - hi - lo
            hi += d // 2
            lo += d - d // 2
        if d_c >= lo or d_t >= lo:
            raise ValueError(f"clock_hz={hz} too coarse: output delay >= TCK low time")
        out_t = fall if first else fall + d_c
        first = False
        tms.append((out_t, m))
        if di is not None:
            tdi.append((out_t, di))
        rise = fall + lo
        tck.append((rise, 1))
        fall = rise + hi
        tck.append((fall, 0))
        tdo.append((fall + d_t, do))
    return {"controller": {"tck": _norm(tck, 0), "tms": _norm(tms, 1), "tdi": _norm(tdi, 1)},
            "target": {"tdo": _norm(tdo, Z)}}


def combine(drv):
    """Wire levels: wired-AND per line; Z and 1 both read as 1 (pull-up)."""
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


class _Line:
    def __init__(self, edges):
        self.t = [e[0] for e in edges]
        self.v = [e[1] for e in edges]

    def before(self, tick):
        i = bisect_left(self.t, tick) - 1
        return self.v[max(i, 0)]

    def last_change_before(self, tick):
        i = bisect_left(self.t, tick) - 1
        return self.t[i] if i >= 1 else None

    def first_change_from(self, tick):
        i = max(bisect_left(self.t, tick), 1)
        return self.t[i] if i < len(self.t) else None


def decode(edges, clock_hz, limits="ieee1149_1"):
    hz = clock_hz
    lim = LIMITS[limits] if isinstance(limits, str) else limits
    V: list[tuple[int, str]] = []
    tck_e = edges["tck"]
    tms, tdi = _Line(edges["tms"]), _Line(edges.get("tdi", [(0, 1)]))
    tdo = _Line(edges.get("tdo", [(0, 1)]))
    rises = [t for t, v in tck_e[1:] if v == 1]
    falls = [t for t, v in tck_e[1:] if v == 0]
    rise_set, fall_set = set(rises), set(falls)
    # TCK timing
    ch = tck_e[1:]
    for i in range(len(ch) - 1):
        (a, va), (b, _) = ch[i], ch[i + 1]
        key = "t_high" if va == 1 else "t_low"
        if not _ge(b - a, lim[key], hz):
            V.append((b, f"TCK {'high' if va else 'low'} {_fmt(b - a, hz)} < {key} "
                         f"{lim[key]} ns"))
    for a, b in zip(rises, rises[1:]):
        if not _ge(b - a, lim["t_period"], hz):
            V.append((b, f"TCK period {_fmt(b - a, hz)} < t_period {lim['t_period']} ns"))
    # TMS/TDI against rising edges
    for name, ln in (("TMS", tms), ("TDI", tdi)):
        for c in ln.t[1:]:
            if c in rise_set:
                V.append((c, f"{name} changed at a TCK rising edge (zero setup/hold)"))
        for r in rises:
            lc = ln.last_change_before(r)
            if lc is not None and not _ge(r - lc, lim["t_su"], hz):
                V.append((r, f"{name} setup {_fmt(r - lc, hz)} < t_su {lim['t_su']} ns"))
            nc = ln.first_change_from(r)
            if nc is not None and nc != r and not _ge(nc - r, lim["t_hd"], hz):
                V.append((nc, f"{name} hold {_fmt(nc - r, hz)} < t_hd {lim['t_hd']} ns"))
    # TDO only while TCK is low
    tck = _Line(tck_e)
    for c in tdo.t[1:]:
        if c in rise_set:
            V.append((c, "TDO changed at a TCK rising edge (must change on the falling edge)"))
        elif c not in fall_set and tck.before(c) == 1:
            V.append((c, "TDO changed while TCK was high (must change on the falling edge)"))
        elif lim["t_tdo"] is not None:
            i = bisect_left(falls, c + 1) - 1
            if i >= 0 and not _le(c - falls[i], lim["t_tdo"], hz):
                V.append((c, f"TDO changed {_fmt(c - falls[i], hz)} after TCK fell > t_tdo "
                             f"{lim['t_tdo']} ns"))
    # TAP replay
    ops = []
    state, ones, reset_done, idle = TLR, 0, False, 0
    after_reset = True
    scan = None
    for r in rises:
        m, di, do = tms.before(r), tdi.before(r), tdo.before(r)
        prev, nxt = state, NEXT[state][m]
        ones = ones + 1 if m else 0
        if prev in SHIFT and scan is not None:
            scan["bits"].append((di, do))
        if prev == RTI:
            if nxt == RTI:
                idle += 1
            elif idle:
                ops.append({"op": "idle", "cycles": idle})
                idle = 0
        if nxt in (CAPDR, CAPIR):
            scan = {"op": "dr" if nxt == CAPDR else "ir", "bits": [], "tick": r}
        if nxt in (UPDR, UPIR) and scan is not None:
            n = len(scan["bits"])
            op = {"op": scan["op"], "len": n,
                  "tdi": sum(b[0] << i for i, b in enumerate(scan["bits"])),
                  "tdo": sum(b[1] << i for i, b in enumerate(scan["bits"]))}
            if n == 0:
                V.append((r, f"{scan['op'].upper()} scan with no Shift clocks"))
            else:
                ops.append(op)
                _check_scan(op, after_reset, scan["tick"], V)
            if scan["op"] == "ir":
                after_reset = False
            scan = None
        if nxt == TLR:
            if prev != TLR or (ones >= 5 and not reset_done):
                if not reset_done:
                    ops.append({"op": "reset"})
                reset_done = True
            scan = None
            after_reset = True
        else:
            reset_done = False
        state = nxt
    if idle:
        ops.append({"op": "idle", "cycles": idle})
    if scan is not None:
        V.append((rises[-1], f"capture ended inside a {scan['op'].upper()} scan"))
    V.sort(key=lambda x: x[0])
    return ops, V


def _check_scan(op, after_reset, tick, V):
    bits = [(op["tdo"] >> i) & 1 for i in range(op["len"])]
    if op["op"] == "ir":
        want = [1, 0][:len(bits)]
        if bits[:2] != want:
            V.append((tick, f"Shift-IR TDO starts {bits[:2]}; Capture-IR must load ...01 "
                            f"(first bits out 1, 0)"))
    elif after_reset and bits[0] == 1 and len(bits) >= 32:
        idc = op["tdo"] & 0xFFFFFFFF
        manuf = (idc >> 1) & 0x7FF
        if manuf == 0x7F:
            V.append((tick, f"IDCODE 0x{idc:08x}: manufacturer code 00001111111 (0x7F) is "
                            f"not allowed"))
