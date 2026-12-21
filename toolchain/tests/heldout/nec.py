"""Reference oracle for NEC infrared, as seen on a demodulating receiver's output.

Line "ir": idle 1, active low (a TSOP-style receiver pulls its output low while it
sees the 38 kHz carrier). Times are integer nanoseconds.

Decoder tolerance (strict check, reported as a violation when outside):
    |measured - nominal| <= max(tolerance * nominal, min_margin_ns) + 1 clock tick
    tolerance = 0.25: the TOLERANCE of 25 % that Arduino-IRremote's MATCH_MARK /
        MATCH_SPACE use.
    min_margin_ns = 160 us: Vishay TSOP datasheets give the output pulse width as
        tpi - 5/f0 < tpo < tpi + 6/f0; at 38 kHz 6/f0 = 158 us. A compliant
        receiver chain can therefore stretch or shrink a 562.5 us burst by about
        that much, which is more than 25 % of the shortest element.
    one tick: sampling quantisation of the measuring clock.
Lenient window (still decodes, but reports the strict violation): the larger of
the strict margin and the margins of the Linux ir-nec-decoder (header pulse
+/- 2 units, header space +/- 1 unit, repeat space, bit pulse, bit spaces and
trailer +/- unit/2, unit = 562.5 us). Outside the lenient window the message is
dropped and the reason is reported.

Message period: NEC messages (frames and repeat codes) start every 108 ms. A
message starting sooner than (1 - tolerance) * 108 ms after the previous one is a
violation; a repeat code with no message in the previous (1 + tolerance) * 108 ms
is reported as an orphan (still returned, as a lenient receiver would).

Standard vs extended: after decoding, if address byte 1 == ~address byte 0 the
frame is standard (8-bit address), else extended (16-bit address). This is what
IRremote and Linux do, so an extended address whose high byte is the inverse of
its low byte decodes as standard (a protocol ambiguity; see README).
"""

import random

SOURCES = [
    "NEC uPD6121/uPD6122 remote-control transmitter datasheet: leader 9 ms burst + "
    "4.5 ms space, 562.5 us bit burst, 0 = 1.125 ms / 1 = 2.25 ms bit period, "
    "LSB first, address, ~address, command, ~command, trailing burst, repeat code "
    "9 ms + 2.25 ms + burst, 108 ms period (from memory)",
    "SB-Projects 'NEC protocol' page (San Bergmans), same figures and the extended "
    "16-bit address variant (from memory)",
    "Linux drivers/media/rc/ir-nec-decoder.c: NEC_UNIT 562.5 us, header pulse 16 "
    "units (margin 2 units), header space 8 units (margin 1 unit), repeat space 4 "
    "units (margin unit/2), bit pulse/space and trailer margins unit/2, extended "
    "detection when address ^ ~address != 0xff (from memory)",
    "Arduino-IRremote ir_NEC.hpp / IRremoteInt.h: NEC_UNIT 560 us, header 16/8 "
    "units, one space 3 units, repeat space 4 units, NEC_REPEAT_PERIOD 110 ms, "
    "TOLERANCE 25 % (from memory)",
    "Vishay TSOP382../TSOP384.. datasheet: output pulse width tpi - 5/f0 < tpo < "
    "tpi + 6/f0, carrier 38 kHz, active-low output idle high (from memory)",
]

UNIT = 562_500

_NOMINAL = {
    "leader_mark_ns": 16 * UNIT,
    "leader_space_ns": 8 * UNIT,
    "repeat_space_ns": 4 * UNIT,
    "bit_mark_ns": UNIT,
    "zero_space_ns": UNIT,
    "one_space_ns": 3 * UNIT,
    "stop_mark_ns": UNIT,
    "period_ns": 108_000_000,
    "lead_in_ns": 10_000_000,
    "mark_skew_ns": 0,
    "jitter_ns": 20_000,
}

_TIMED = ("leader_mark_ns", "leader_space_ns", "repeat_space_ns", "bit_mark_ns",
          "zero_space_ns", "one_space_ns", "stop_mark_ns", "period_ns")


def _scaled(factor_num, factor_den, **over):
    p = dict(_NOMINAL)
    for k in _TIMED:
        p[k] = p[k] * factor_num // factor_den
    p.update(over)
    return p


PROFILES = {
    # Exact NEC figures (uPD6121 datasheet), small edge jitter.
    "nec_nominal": dict(_NOMINAL),
    # NEC gives no timing tolerance. Assumed legal sender range: every time
    # scaled by -10 % / +10 % (cheap ceramic resonator plus RC-oscillator remotes),
    # chosen inside the decoder's 25 % so jitter and receiver distortion still fit.
    "spec_fast": _scaled(9, 10),
    "spec_slow": _scaled(11, 10),
    # Arduino-IRremote sender: 560 us unit, 110 ms repeat period (from memory).
    "irremote_sender": dict(
        _NOMINAL, leader_mark_ns=8_960_000, leader_space_ns=4_480_000,
        repeat_space_ns=2_240_000, bit_mark_ns=560_000, zero_space_ns=560_000,
        one_space_ns=1_680_000, stop_mark_ns=560_000, period_ns=110_000_000,
        jitter_ns=10_000),
    # A nominal remote seen through a TSOP receiver at its datasheet extremes:
    # bursts stretched by 120 us (limit +6/f0 = 158 us at 38 kHz) or shortened by
    # 120 us (limit -5/f0 = 132 us); the following space changes the other way.
    "tsop_stretched": dict(_NOMINAL, mark_skew_ns=120_000, jitter_ns=15_000),
    "tsop_shortened": dict(_NOMINAL, mark_skew_ns=-120_000, jitter_ns=5_000),
}

# (nominal, Linux ir-nec-decoder margin)
_ELEMENTS = {
    "leader_mark": (16 * UNIT, 2 * UNIT),
    "leader_space": (8 * UNIT, UNIT),
    "repeat_space": (4 * UNIT, UNIT // 2),
    "bit_mark": (UNIT, UNIT // 2),
    "zero_space": (UNIT, UNIT // 2),
    "one_space": (3 * UNIT, UNIT // 2),
    "stop_mark": (UNIT, UNIT // 2),
}


# ---------------------------------------------------------------- sender

def _profile(profile):
    if isinstance(profile, str):
        return dict(PROFILES[profile])
    p = dict(_NOMINAL)
    p.update(profile)
    return p


def _frame_bits(frame):
    """32 bits, LSB-first order as sent."""
    if not isinstance(frame, dict):
        raise ValueError(f"bad NEC frame {frame!r}")
    if "raw32" in frame:
        word = frame["raw32"]
        if not 0 <= word < 1 << 32:
            raise ValueError("raw32 out of range")
    else:
        a, c = frame["address"], frame["command"]
        if not 0 <= c <= 0xFF:
            raise ValueError("command must be 8 bits")
        if frame.get("extended"):
            if not 0 <= a <= 0xFFFF:
                raise ValueError("extended address must be 16 bits")
            word = a | c << 16 | (c ^ 0xFF) << 24
        else:
            if not 0 <= a <= 0xFF:
                raise ValueError("standard address must be 8 bits")
            word = a | (a ^ 0xFF) << 8 | c << 16 | (c ^ 0xFF) << 24
    return [(word >> i) & 1 for i in range(32)]


def _message_segments(frame, p):
    """[(level, duration_ns)] for one message, starting with its leader burst."""
    segs = [(0, p["leader_mark_ns"])]
    if frame == "REPEAT":
        segs.append((1, p["repeat_space_ns"]))
    else:
        segs.append((1, p["leader_space_ns"]))
        for b in _frame_bits(frame):
            segs.append((0, p["bit_mark_ns"]))
            segs.append((1, p["one_space_ns"] if b else p["zero_space_ns"]))
    segs.append((0, p["stop_mark_ns"]))
    skew = p["mark_skew_ns"]
    out = []
    for i, (lvl, d) in enumerate(segs):
        if lvl == 0:
            d += skew
        elif i > 0:
            d -= skew
        out.append((lvl, d))
    return out


def _to_tick(t_ns, clock_hz):
    return (t_ns * clock_hz + 500_000_000) // 1_000_000_000


def waveform(frames, profile="nec_nominal", clock_hz=1_000_000, rng_seed=None):
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None
    jit = p["jitter_ns"] if rng else 0
    events = []  # (time_ns, level)
    start = p["lead_in_ns"]
    for frame in frames:
        t = start
        for lvl, d in _message_segments(frame, p):
            events.append((t, lvl))
            t += d
        events.append((t, 1))
        start += p["period_ns"]
    out = [(0, 1)]
    for t, lvl in events:
        if jit:
            t += rng.randint(-jit, jit)
        tick = _to_tick(t, clock_hz)
        if tick <= out[-1][0]:
            raise ValueError("clock too slow for this profile: edges collide")
        out.append((tick, lvl))
    return {"ir": out}


# ---------------------------------------------------------------- receiver

def _segments(edges, viol, name):
    """Normalise one line's edge list to [(level, t0, t1 or None)].

    Reports entries that are malformed or out of order and skips them."""
    segs = []
    cur_lvl, cur_t = 1, 0
    first = True
    for item in edges or []:
        try:
            tick, lvl = item
            tick = int(tick)
            lvl = 1 if lvl else 0
        except (TypeError, ValueError):
            viol.append((cur_t, f"{name}: malformed edge entry {item!r} ignored"))
            continue
        if first:
            first = False
            if tick != 0:
                viol.append((tick, f"{name}: edge list does not start at tick 0"))
            if tick <= 0:
                if lvl != 1:
                    viol.append((0, f"{name}: line starts low (idle is high)"))
                cur_lvl, cur_t = lvl, 0
                continue
        if tick < cur_t or (tick == cur_t and segs and lvl != cur_lvl):
            viol.append((tick, f"{name}: edge at tick {tick} is out of order, ignored"))
            continue
        if lvl == cur_lvl:
            continue
        if tick > cur_t:
            segs.append((cur_lvl, cur_t, tick))
        cur_lvl, cur_t = lvl, tick
    segs.append((cur_lvl, cur_t, None))
    # merge neighbours of equal level (possible after skipped zero-length runs)
    merged = []
    for s in segs:
        if merged and merged[-1][0] == s[0]:
            merged[-1] = (s[0], merged[-1][1], s[2])
        else:
            merged.append(s)
    return merged


def decode(edges, clock_hz, tolerance=0.25, min_margin_ns=160_000,
           period_ns=108_000_000, check_period=True):
    viol = []
    frames = []
    tick_ns = 1e9 / clock_hz
    if "ir" not in edges:
        viol.append((0, "no 'ir' line given"))
    segs = _segments(edges.get("ir"), viol, "ir")

    def dur(seg):
        return None if seg[2] is None else (seg[2] - seg[1]) * tick_ns

    def classify(name, d):
        nom, linux = _ELEMENTS[name]
        strict = max(tolerance * nom, min_margin_ns) + tick_ns
        lenient = max(strict, linux + tick_ns)
        err = abs(d - nom)
        if err <= strict:
            return "ok"
        return "loose" if err <= lenient else "bad"

    def window(name):
        nom, _ = _ELEMENTS[name]
        m = max(tolerance * nom, min_margin_ns)
        return f"{(nom - m) / 1e3:.1f}..{(nom + m) / 1e3:.1f} us"

    def check(name, seg, what):
        d = dur(seg)
        r = classify(name, d)
        if r != "ok":
            viol.append((seg[1], f"{what} lasts {d / 1e3:.1f} us, outside {window(name)}"))
        return r

    last_start = None
    k, n = 0, len(segs)
    while k < n:
        seg = segs[k]
        if seg[0] == 1:
            k += 1
            continue
        d = dur(seg)
        if d is None:
            viol.append((seg[1], "line stuck low at end of capture"))
            break
        if classify("leader_mark", d) == "bad":
            viol.append((seg[1], f"unexpected {d / 1e3:.1f} us burst while idle "
                                 "(not a 9 ms leader)"))
            k += 1
            continue
        check("leader_mark", seg, "leader burst")
        start = seg[1]
        k += 1
        sp = segs[k]  # a mark is always followed by a segment
        d = dur(sp)
        if d is None:
            viol.append((sp[1], "message truncated after leader burst"))
            break
        if classify("leader_space", d) != "bad":
            kind = "frame"
            check("leader_space", sp, "leader space")
        elif classify("repeat_space", d) != "bad":
            kind = "repeat"
            check("repeat_space", sp, "repeat-code space")
        else:
            viol.append((sp[1], f"space after leader lasts {d / 1e3:.1f} us: neither "
                                f"4.5 ms ({window('leader_space')}) nor 2.25 ms "
                                f"({window('repeat_space')}); message dropped"))
            k += 1
            continue
        k += 1
        bits = []
        aborted = False
        if kind == "frame":
            for b in range(32):
                mk = segs[k]
                dm = dur(mk)
                if dm is None:
                    viol.append((mk[1], f"line stuck low in bit {b}"))
                    aborted = True
                    k = n
                    break
                if classify("bit_mark", dm) == "bad":
                    viol.append((mk[1], f"frame aborted at bit {b}: burst lasts "
                                        f"{dm / 1e3:.1f} us, not 562.5 us"))
                    aborted = True
                    break
                check("bit_mark", mk, f"bit {b} burst")
                sp = segs[k + 1]
                ds = dur(sp)
                if ds is None:
                    viol.append((sp[1], f"frame truncated after bit {b} burst "
                                        f"({b} of 32 bits received)"))
                    aborted = True
                    k = n
                    break
                if classify("zero_space", ds) != "bad":
                    check("zero_space", sp, f"bit {b} space (0)")
                    bits.append(0)
                elif classify("one_space", ds) != "bad":
                    check("one_space", sp, f"bit {b} space (1)")
                    bits.append(1)
                else:
                    viol.append((sp[1], f"frame aborted at bit {b}: space lasts "
                                        f"{ds / 1e3:.1f} us, neither a 0 nor a 1"))
                    aborted = True
                    k += 2
                    break
                k += 2
        if aborted:
            continue
        mk = segs[k]
        dm = dur(mk)
        if dm is None:
            viol.append((mk[1], "line stuck low at end of capture"))
            break
        if mk[0] != 0 or classify("stop_mark", dm) == "bad":
            viol.append((mk[1], f"{kind} has no valid 562.5 us trailing burst "
                                f"(got {dm / 1e3:.1f} us); dropped"))
            continue
        check("stop_mark", mk, "trailing burst")
        k += 1
        # message accepted
        if check_period and last_start is not None:
            gap = (start - last_start) * tick_ns
            if gap < (1 - tolerance) * period_ns:
                viol.append((start, f"message starts {gap / 1e6:.2f} ms after the "
                                    f"previous one; NEC period is {period_ns / 1e6:g} ms"))
        if kind == "repeat":
            if check_period and (last_start is None or
                                 (start - last_start) * tick_ns > (1 + tolerance) * period_ns):
                viol.append((start, "repeat code with no message in the previous "
                                    f"{(1 + tolerance) * period_ns / 1e6:g} ms"))
            frames.append("REPEAT")
        else:
            by = [sum(bits[8 * i + j] << j for j in range(8)) for i in range(4)]
            if by[0] ^ by[1] == 0xFF:
                fr = {"address": by[0], "command": by[2]}
            else:
                fr = {"address": by[0] | by[1] << 8, "command": by[2], "extended": True}
            if by[2] ^ by[3] != 0xFF:
                fr["error"] = "inversion"
                viol.append((start, f"command inversion failed: command 0x{by[2]:02x}, "
                                    f"inverted command 0x{by[3]:02x}"))
            frames.append(fr)
        last_start = start
    return frames, viol
