"""1-Wire (standard speed) held-out oracle: generator and checking decoder.

frames (input of waveform/drives, output of decode): a list of transactions, one per reset:
    {"presence": bool,          # a target answered the reset with a presence pulse
     "rom_cmd": int | None,     # first byte after reset; None = nothing after the reset
     "rom": bytes | None,       # 8 ROM bytes (family, 48-bit serial, CRC) for 0x33 Read ROM
                                # (sent by the target), 0x55 Match ROM (sent by the master),
                                # 0xF0 Search ROM / 0xEC Alarm Search (the ROM of the single
                                # responding target, which the master selects); None otherwise
     "data": bytes,             # bytes after the ROM layer (function command and its data)
     "dirs": str}               # one char per data byte: "w" master writes, "r" master reads
                                # (the target sends); decode gives "?" where it cannot tell
A low of exactly 60 us is read as a write-0 when the direction is unknown (60 us is both the
tLOW0 minimum and, in my reading, the read-0 maximum), so the slowest target profile holds a
read-0 for 59 us. Bytes go LSB first. ROM commands handled: 0x33 Read ROM, 0x55 Match ROM, 0xCC Skip ROM,
0xF0 Search ROM, 0xEC Alarm Search, 0xA5 Resume (DS2431 family; no ROM bytes); 0x3C/0x69
(overdrive) are reported and the rest of the transaction is not decoded.

Line "dq", open drain: drives() gives each party's own drive (0 = pulling low, 1 = released);
the wire is the wired-AND (combine()).

Direction on the wire. A slot whose low time is <= 15 us is a 1 (write-1 or read-1, which look
alike on the wire); 15-60 us is a read-0 (the target holds the line; tRDV = 15 us); >= 60 us is a
write-0 (tLOW0 60-120 us). So the bits are always decodable, but the direction of a byte with no
0 bits (0xFF) is not: decode returns "?" for it, unless decode(..., dirs=[...]) is told the
directions. In the ROM layer the direction follows from the command. With dirs given (or in the
ROM layer) a write-0 shorter than 60 us is reported; without, it reads as a read-0.
canonical(frames, dirs_known=False) gives what decode returns without dirs.

Limits (DS18B20 datasheet AC table unless noted; the decoder uses the more permissive value
where sources differ):
    tRSTL  480 us min; 960 us max (DS18B20 note 9: longer can power-on-reset a parasite-powered
           part; the 1-Wire figure says "reset pulse 480-960 us")
    tRSTH  480 us min (master release -> next slot)
    tPDHIGH 15-60 us, tPDLOW 60-240 us (target)
    tSLOT  60 us min (+ tREC 1 us min between slots -> 61 us fall to fall); the DS18B20 max of
           120 us is not checked: the end of a slot is not visible on the wire and recovery may
           be infinite ("Infinite recovery time can occur between bits")
    tLOW0  60-120 us, tLOW1 1-15 us, read initiation low >= 1 us, tRDV 15 us
    read-0 low <= 60 us: the target must release by the end of the shortest legal slot (my
           reading; the datasheet says "by the end of the time slot")
Other parts are stricter (e.g. DS2431 uses tSLOT 65 us, tREC 5 us, tRSTL max 640 us; from
memory, not checked here).
"""
from __future__ import annotations

import random

SOURCES = [
    "Dallas/Maxim DS18B20 datasheet: AC electrical characteristics (tSLOT, tREC, tLOW0, tLOW1, "
    "tRDV, tRSTH, tRSTL + note 9, tPDHIGH, tPDLOW), 'Initialization procedure', 'Read/write "
    "time slots', ROM commands (33h, 55h, CCh, F0h, ECh), CRC (X^8+X^5+X^4+1)",
    "Maxim AN126 '1-Wire Communication Through Software', standard-speed delays A-J "
    "(A=6, B=64, C=60, D=10, E=9, F=55, G=0, H=480, I=70, J=410 us) [from memory; identical to "
    "the Linux w1 values below]",
    "Linux drivers/w1/w1_io.c: w1_write_bit (6/64, 60/10 us), w1_read_bit (6/9/55 us), "
    "w1_reset_bus (500 us low, 70 us to sample, msleep(1))",
    "Arduino OneWire library (PaulStoffregen/OneWire OneWire.cpp): reset 480/70/410 us, "
    "write_bit 1: 10/55 us, 0: 65/5 us, read_bit 3/10/53 us",
    "Maxim AN27 'Understanding and using cyclic redundancy checks with Maxim iButton "
    "products' (Dallas CRC-8, example ROM 02 1C B8 01 00 00 00 -> CRC A2h)",
]

LIMITS = {
    "t_rstl_min": 480_000, "t_rstl_max": 960_000, "t_rsth_min": 480_000,
    "t_pdh_min": 15_000, "t_pdh_max": 60_000, "t_pdl_min": 60_000, "t_pdl_max": 240_000,
    "t_slot_min": 60_000, "t_rec_min": 1_000,
    "t_low0_min": 60_000, "t_low0_max": 120_000,
    "t_low1_min": 1_000, "t_low1_max": 15_000,
    "t_rdv": 15_000, "t_rd0_max": 60_000,
}

# Master timing, ns. Write-1: w1_low then w1_rest; write-0: w0_low then w0_rest; read: r_low,
# release, sample after r_sample, then r_rest; reset: rst_low, then rst_sample (presence sample)
# and rst_rest (rst_sample + rst_rest = tRSTH). Target: tgt_pdh (wait before presence),
# tgt_pdl (presence length), tgt_r0 (how long it holds a read-0 from the falling edge).
_TGT = {"tgt_pdh": 30_000, "tgt_pdl": 120_000, "tgt_r0": 30_000}
PROFILES: dict[str, dict] = {
    "an126_standard": {"w1_low": 6000, "w1_rest": 64_000, "w0_low": 60_000, "w0_rest": 10_000,
                       "r_low": 6000, "r_sample": 9000, "r_rest": 55_000,
                       "rst_low": 480_000, "rst_sample": 70_000, "rst_rest": 410_000, **_TGT},
    "linux_w1": {"w1_low": 6000, "w1_rest": 64_000, "w0_low": 60_000, "w0_rest": 10_000,
                 "r_low": 6000, "r_sample": 9000, "r_rest": 55_000,
                 "rst_low": 500_000, "rst_sample": 70_000, "rst_rest": 1_000_000, **_TGT},
    "arduino_onewire": {"w1_low": 10_000, "w1_rest": 55_000, "w0_low": 65_000,
                        "w0_rest": 5000, "r_low": 3000, "r_sample": 10_000, "r_rest": 53_000,
                        "rst_low": 480_000, "rst_sample": 70_000, "rst_rest": 410_000, **_TGT},
    # every minimum: 61 us fall-to-fall slots, 1 us low pulses, 480 us reset / 480 us high
    "spec_fastest": {"w1_low": 1000, "w1_rest": 60_000, "w0_low": 60_000, "w0_rest": 1000,
                     "r_low": 1000, "r_sample": 13_000, "r_rest": 47_000,
                     "rst_low": 480_000, "rst_sample": 70_000, "rst_rest": 410_000,
                     "tgt_pdh": 15_000, "tgt_pdl": 60_000, "tgt_r0": 15_500},
    # every maximum: tLOW1 15 us, tLOW0 120 us, reset 960 us, long recovery, slow target
    "spec_slowest": {"w1_low": 15_000, "w1_rest": 200_000, "w0_low": 120_000,
                     "w0_rest": 200_000, "r_low": 13_000, "r_sample": 1000, "r_rest": 200_000,
                     "rst_low": 960_000, "rst_sample": 75_000, "rst_rest": 1_000_000,
                     "tgt_pdh": 60_000, "tgt_pdl": 240_000, "tgt_r0": 59_000},
}

ROM_READ, ROM_MATCH, ROM_SKIP, ROM_SEARCH, ROM_ALARM, ROM_RESUME = 0x33, 0x55, 0xCC, 0xF0, 0xEC, 0xA5
ROM_OD_SKIP, ROM_OD_MATCH = 0x3C, 0x69

_NS = 1_000_000_000


def crc8(data: bytes) -> int:
    """Dallas/Maxim CRC-8: X^8 + X^5 + X^4 + 1, LSB first (reflected 0x8C), init 0."""
    crc = 0
    for b in data:
        for _ in range(8):
            mix = (crc ^ b) & 1
            crc >>= 1
            if mix:
                crc ^= 0x8C
            b >>= 1
    return crc


def _t(ns: int, hz: int) -> int:
    return -((-ns * hz) // _NS)


def _us(ticks: int, hz: int) -> str:
    return f"{ticks * _NS / hz / 1000:g} us"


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


def canonical(frames, dirs_known=True):
    out = []
    for f in frames:
        data = bytes(f.get("data", b""))
        dirs = f.get("dirs")
        if dirs is None:
            dirs = "w" * len(data)
        if len(dirs) != len(data):
            raise ValueError("dirs needs one char per data byte")
        if not dirs_known:
            dirs = "".join("?" if b == 0xFF else d for b, d in zip(data, dirs))
        cmd = f.get("rom_cmd")
        rom = f.get("rom")
        if cmd is None:
            data, dirs = b"", ""
        if cmd not in (ROM_READ, ROM_MATCH, ROM_SEARCH, ROM_ALARM):
            rom = None
        else:
            rom = bytes(rom) if rom is not None else bytes(8)
            if len(rom) != 8:
                raise ValueError("rom must be 8 bytes")
        out.append({"presence": bool(f.get("presence", True)), "rom_cmd": cmd, "rom": rom,
                    "data": data, "dirs": dirs})
    return out


def _lsb_bits(data):
    for b in data:
        for i in range(8):
            yield (b >> i) & 1


def drives(frames, profile, clock_hz, rng_seed=None):
    p = PROFILES[profile] if isinstance(profile, str) else profile
    hz = clock_hz
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def T(ns):
        return _t(ns, hz)

    def J(ns):  # jittered; only for durations with no maximum
        t = _t(ns, hz)
        if rng is not None:
            t += rng.randint(0, max(1, t // 4))
        return t

    m, g = [], []  # master, target
    t = J(100_000)
    for f in canonical(frames):
        rl = T(p["rst_low"])
        m.append((t, 0))
        rel = t + rl
        m.append((rel, 1))
        if f["presence"]:
            g.append((rel + T(p["tgt_pdh"]), 0))
            g.append((rel + T(p["tgt_pdh"]) + T(p["tgt_pdl"]), 1))
        t = rel + T(p["rst_sample"]) + J(p["rst_rest"])
        slots: list[tuple[str, int]] = []  # ("w", bit) master writes, ("r", bit) target sends
        cmd = f["rom_cmd"]
        if cmd is not None:
            slots += [("w", b) for b in _lsb_bits([cmd])]
            rom = f["rom"] if f["rom"] is not None else bytes(8)
            if cmd == ROM_READ:
                slots += [("r", b) for b in _lsb_bits(rom)]
            elif cmd == ROM_MATCH:
                slots += [("w", b) for b in _lsb_bits(rom)]
            elif cmd in (ROM_SEARCH, ROM_ALARM):
                for b in _lsb_bits(rom):
                    slots += [("r", b), ("r", 1 - b), ("w", b)]
            for byte, d in zip(f["data"], f["dirs"]):
                kind = "r" if d == "r" else "w"
                slots += [(kind, b) for b in _lsb_bits([byte])]
        for kind, b in slots:
            m.append((t, 0))
            if kind == "w":
                low, rest = (T(p["w1_low"]), J(p["w1_rest"])) if b else (T(p["w0_low"]),
                                                                         J(p["w0_rest"]))
                m.append((t + low, 1))
                t += low + rest
            else:
                m.append((t + T(p["r_low"]), 1))
                if b == 0:
                    g.append((t, 0))
                    g.append((t + T(p["tgt_r0"]), 1))
                t += T(p["r_low"]) + T(p["r_sample"]) + J(p["r_rest"])
    return {"controller": {"dq": _norm(m, 1)}, "target": {"dq": _norm(g, 1)}}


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


def decode(edges, clock_hz, dirs=None):
    """dirs: optional list (one str per transaction) of data-byte directions ("w"/"r"/"?")."""
    hz = clock_hz
    L = LIMITS
    V: list[tuple[int, str]] = []

    def ge(ticks, ns):
        return ticks * _NS >= ns * hz

    def le(ticks, ns):
        return ticks * _NS <= ns * hz

    e = edges["dq"]
    pulses = []
    fall = 0 if e[0][1] == 0 else None
    for t, v in e[1:]:
        if v == 0:
            fall = t
        elif fall is not None:
            pulses.append((fall, t))
            fall = None
    if fall is not None:
        V.append((fall, "DQ held low at the end of the capture"))

    frames = []
    cur = None

    def finish(c):
        if not c["presence"]:
            V.append((c["release"], "no presence pulse after the reset"))
        tx_dirs = None
        if dirs is not None and len(frames) < len(dirs):
            tx_dirs = dirs[len(frames)]
        frames.append(_parse(c, tx_dirs, hz, V))

    for f, r in pulses:
        low = r - f
        if ge(low, L["t_rstl_min"]):
            if not le(low, L["t_rstl_max"]):
                V.append((f, f"reset low {_us(low, hz)} > tRSTL max 960 us"))
            if cur is not None:
                finish(cur)
            cur = {"release": r, "presence": False, "pwin": True, "slots": [],
                   "prev_fall": None, "prev_rise": None, "reset_fall": f}
            continue
        if cur is not None and cur["pwin"] and not ge(f - cur["release"], L["t_rsth_min"]):
            cur["pwin"] = False
            cur["presence"] = True
            d = f - cur["release"]
            if not (ge(d, L["t_pdh_min"]) and le(d, L["t_pdh_max"])):
                V.append((f, f"presence pulse started {_us(d, hz)} after the reset "
                             f"(tPDHIGH 15-60 us)"))
            if not (ge(low, L["t_pdl_min"]) and le(low, L["t_pdl_max"])):
                V.append((f, f"presence pulse {_us(low, hz)} long (tPDLOW 60-240 us)"))
            continue
        if not le(low, L["t_low0_max"]):
            V.append((f, f"low pulse of {_us(low, hz)}: too long for a slot (tLOW0 max "
                         f"120 us), too short for a reset (480 us)"))
            if cur is not None:
                cur["pwin"] = False
            continue
        if cur is None:
            V.append((f, "low pulse before any reset (ignored)"))
            continue
        cur["pwin"] = False
        if not cur["slots"]:
            d = f - cur["release"]
            if not ge(d, L["t_rsth_min"]):
                V.append((f, f"first slot {_us(d, hz)} after the reset release "
                             f"< tRSTH 480 us"))
        else:
            if not ge(f - cur["prev_fall"], L["t_slot_min"] + L["t_rec_min"]):
                V.append((f, f"slot start {_us(f - cur['prev_fall'], hz)} after the previous "
                             f"slot < tSLOT + tREC 61 us"))
            if not ge(f - cur["prev_rise"], L["t_rec_min"]):
                V.append((f, f"recovery {_us(f - cur['prev_rise'], hz)} < tREC 1 us"))
        cur["prev_fall"], cur["prev_rise"] = f, r
        cur["slots"].append((f, low))
    if cur is not None:
        finish(cur)
    V.sort(key=lambda x: x[0])
    return frames, V


def _parse(c, tx_dirs, hz, V):
    L = LIMITS

    def ge(ticks, ns):
        return ticks * _NS >= ns * hz

    def le(ticks, ns):
        return ticks * _NS <= ns * hz

    slots = c["slots"]
    pos = [0]

    def take(expect):
        """Next slot as (bit, kind) where kind is 'w', 'r' or '?'; None if no slot is left."""
        if pos[0] >= len(slots):
            return None
        f, low = slots[pos[0]]
        pos[0] += 1
        if not ge(low, L["t_low1_min"]):
            V.append((f, f"low pulse {_us(low, hz)} < 1 us (tLOW1 / read initiation min)"))
        if le(low, L["t_low1_max"]):
            return 1, expect
        if expect == "w":
            if not ge(low, L["t_low0_min"]):
                V.append((f, f"write-0 low {_us(low, hz)} outside tLOW0 60-120 us "
                             f"(the target samples 15-60 us after the fall)"))
            return 0, "w"
        if expect == "r":
            if not le(low, L["t_rd0_max"]):
                V.append((f, f"read-0 held low {_us(low, hz)} > 60 us (past the shortest "
                             f"slot)"))
            return 0, "r"
        return 0, ("w" if ge(low, L["t_low0_min"]) else "r")

    def take_byte(expect):
        v, kinds = 0, set()
        for i in range(8):
            s = take(expect)
            if s is None:
                return None
            v |= s[0] << i
            kinds.add(s[1])
        return v, kinds

    out = {"presence": c["presence"], "rom_cmd": None, "rom": None, "data": b"", "dirs": ""}
    end_tick = slots[-1][0] if slots else c["release"]
    if not slots:
        return out
    if len(slots) < 8:
        V.append((end_tick, f"only {len(slots)} slots after the reset (no complete ROM "
                            f"command)"))
        return out
    cmd = take_byte("w")[0]
    out["rom_cmd"] = cmd
    if cmd in (ROM_READ, ROM_MATCH):
        rom = bytearray()
        for _ in range(8):
            b = take_byte("r" if cmd == ROM_READ else "w")
            if b is None:
                V.append((end_tick, "transaction ended inside the 64 ROM bits"))
                return out
            rom.append(b[0])
        out["rom"] = bytes(rom)
    elif cmd in (ROM_SEARCH, ROM_ALARM):
        bits = []
        for k in range(64):
            a, b, w = take("r"), take("r"), take("w")
            if w is None:
                V.append((end_tick, "transaction ended inside the Search ROM bits"))
                return out
            f = slots[pos[0] - 1][0]
            if a[0] == 1 and b[0] == 1:
                V.append((f, f"Search ROM bit {k}: no target answered (both reads 1)"))
            elif a[0] != b[0] and w[0] != a[0]:
                V.append((f, f"Search ROM bit {k}: master wrote {w[0]}, which no target has"))
            bits.append(w[0])
        out["rom"] = bytes(sum(bits[8 * i + j] << j for j in range(8)) for i in range(8))
    elif cmd in (ROM_SKIP, ROM_RESUME):
        pass
    elif cmd in (ROM_OD_SKIP, ROM_OD_MATCH):
        V.append((slots[7][0], f"overdrive ROM command 0x{cmd:02x}: overdrive speed is not "
                               f"decoded"))
        return out
    else:
        V.append((slots[7][0], f"unknown ROM command 0x{cmd:02x}"))
    if out["rom"] is not None and crc8(out["rom"][:7]) != out["rom"][7]:
        V.append((slots[min(pos[0], len(slots)) - 1][0],
                  f"ROM CRC mismatch: crc8 of {out['rom'][:7].hex()} is "
                  f"0x{crc8(out['rom'][:7]):02x}, ROM byte 7 is 0x{out['rom'][7]:02x}"))
    data, dirs = bytearray(), []
    while len(slots) - pos[0] >= 8:
        i = len(data)
        exp = tx_dirs[i] if tx_dirs is not None and i < len(tx_dirs) else "?"
        f0 = slots[pos[0]][0]
        v, kinds = take_byte(exp)
        if exp == "?":
            k = kinds - {"?"}
            if len(k) > 1:
                V.append((f0, f"data byte {i} mixes read-0 and write-0 slots"))
                exp = "?"
            else:
                exp = k.pop() if k else "?"
        data.append(v)
        dirs.append(exp)
    if pos[0] < len(slots):
        V.append((slots[pos[0]][0], f"{len(slots) - pos[0]} trailing slots do not make a "
                                    f"byte"))
    out["data"] = bytes(data)
    out["dirs"] = "".join(dirs)
    return out
