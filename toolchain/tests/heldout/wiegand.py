"""Reference oracle for the Wiegand interface (access-control card readers).

Lines "d0" and "d1": idle 1 (open collector / open drain with pull-ups). A 0 bit is
a low pulse on d0, a 1 bit a low pulse on d1. Bits are sent MSB first; a frame is a
bit string in the order sent. Times are integer nanoseconds.

Limits checked by decode (all options, defaults below), each widened by one clock
tick for sampling quantisation:
    pulse width   20..100 us   (SIA AC-01: Tpw min 20 us, max 100 us; 50 us typical)
    pulse interval 200 us..20 ms, measured falling edge to falling edge
                  (SIA AC-01: Tpi min 200 us, max 20 ms; 1-2 ms typical)
    end of frame  no falling edge for 25 ms (eof_ns). This is the timeout of the
                  widely used Arduino Wiegand library (monkeyboard
                  Wiegand-Protocol-Library-for-Arduino, `> 25` ms), and it is just
                  above the 20 ms interval limit, so every legal interval stays
                  inside one frame. An interval between 20 ms and 25 ms is a
                  violation but the bit still joins the frame.
Also reported: both lines low at the same time, a line low at the start or end of
the capture, and a parity error in any 26-bit frame (H10301 layout).
"""

import random

SOURCES = [
    "SIA AC-01 (1996) 'Access Control Standard Protocol for the 26-Bit Wiegand "
    "Reader Interface': data 0 / data 1 lines, 5 V open collector idle high, pulse "
    "width 20-100 us, pulse interval 200 us-20 ms, 26-bit format with leading even "
    "and trailing odd parity (from memory)",
    "HID Global 'Understanding Card Data Formats' and H10301 26-bit format "
    "description: P(even over bits 2-13) + 8-bit facility code + 16-bit card number "
    "+ P(odd over bits 14-25); typical reader output 50 us pulse, 2 ms interval "
    "(some reader families 40 us / 1 ms) (from memory)",
    "monkeyboard Wiegand-Protocol-Library-for-Arduino (Wiegand.cpp): falling-edge "
    "interrupts on D0/D1 shift in 0/1, frame complete after 25 ms with no pulse, "
    "26-bit parity check (from memory)",
    "paulo-raca / jpliew Arduino Wiegand libraries: same edge-interrupt model, "
    "frames of arbitrary length (from memory)",
]

_DEFAULT = {
    "pulse_ns": 50_000,
    "interval_ns": 2_000_000,
    "pulse_jitter_ns": 0,
    "interval_jitter_ns": 0,
    "frame_gap_ns": 100_000_000,   # after the last pulse of a frame
    "lead_in_ns": 1_000_000,
}

PROFILES = {
    # Fastest legal sender (SIA AC-01 minimums). No jitter: any would leave the limits.
    "spec_fast": dict(_DEFAULT, pulse_ns=20_000, interval_ns=200_000,
                      frame_gap_ns=30_000_000),
    # Slowest legal sender (SIA AC-01 maximums).
    "spec_slow": dict(_DEFAULT, pulse_ns=100_000, interval_ns=20_000_000),
    # Typical HID proximity reader: 50 us / 2 ms (from memory).
    "hid_typical": dict(_DEFAULT, pulse_jitter_ns=5_000, interval_jitter_ns=100_000),
    # Faster reader family: 40 us / 1 ms (from memory), with jitter.
    "reader_1ms": dict(_DEFAULT, pulse_ns=40_000, interval_ns=1_000_000,
                       pulse_jitter_ns=4_000, interval_jitter_ns=50_000),
}


def h10301(facility, card):
    """26-bit H10301 frame: even parity, 8-bit facility, 16-bit card, odd parity."""
    if not 0 <= facility <= 0xFF or not 0 <= card <= 0xFFFF:
        raise ValueError("facility must be 8 bits and card 16 bits")
    data = format(facility, "08b") + format(card, "016b")
    even = str(data[:12].count("1") % 2)
    odd = str(1 - data[12:].count("1") % 2)
    return even + data + odd


def parse_h10301(bits):
    """(facility, card, parity_ok) from a 26-bit frame."""
    if len(bits) != 26 or set(bits) - {"0", "1"}:
        raise ValueError("an H10301 frame is 26 characters of 0 and 1")
    facility = int(bits[1:9], 2)
    card = int(bits[9:25], 2)
    ok = bits[:13].count("1") % 2 == 0 and bits[13:].count("1") % 2 == 1
    return facility, card, ok


def _profile(profile):
    if isinstance(profile, str):
        return dict(PROFILES[profile])
    p = dict(_DEFAULT)
    p.update(profile)
    return p


def _to_tick(t_ns, clock_hz):
    return (t_ns * clock_hz + 500_000_000) // 1_000_000_000


def waveform(frames, profile="hid_typical", clock_hz=1_000_000, rng_seed=None):
    p = _profile(profile)
    rng = random.Random(rng_seed) if rng_seed is not None else None

    def jit(key):
        j = p[key] if rng else 0
        return rng.randint(-j, j) if j else 0

    lines = {"d0": [(0, 1)], "d1": [(0, 1)]}
    start = p["lead_in_ns"]
    for bits in frames:
        if not bits or set(bits) - {"0", "1"}:
            raise ValueError(f"bad Wiegand frame {bits!r}")
        end = start
        for i, b in enumerate(bits):
            if i:
                start += p["interval_ns"] + jit("interval_jitter_ns")
            width = p["pulse_ns"] + jit("pulse_jitter_ns")
            name = "d1" if b == "1" else "d0"
            for t, lvl in ((start, 0), (start + width, 1)):
                tick = _to_tick(t, clock_hz)
                if tick <= lines[name][-1][0]:
                    raise ValueError("clock too slow for this profile: edges collide")
                lines[name].append((tick, lvl))
            end = start + width
        start = end + p["frame_gap_ns"]
    return lines


def _segments(edges, viol, name):
    """Low pulses of one line as [(t_fall, t_rise or None)]; reports bad entries."""
    pulses = []
    cur_lvl, cur_t = 1, 0
    first = True
    fall = None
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
                    fall = 0
                cur_lvl, cur_t = lvl, 0
                continue
        if tick < cur_t or (tick == cur_t and lvl != cur_lvl):
            viol.append((tick, f"{name}: edge at tick {tick} is out of order, ignored"))
            continue
        if lvl == cur_lvl:
            continue
        if lvl == 0:
            fall = tick
        else:
            pulses.append((fall, tick))
            fall = None
        cur_lvl, cur_t = lvl, tick
    if cur_lvl == 0:
        viol.append((fall, f"{name}: line still low at end of capture"))
        pulses.append((fall, None))
    return pulses


def decode(edges, clock_hz, pulse_min_ns=20_000, pulse_max_ns=100_000,
           interval_min_ns=200_000, interval_max_ns=20_000_000, eof_ns=25_000_000,
           check_parity_26=True):
    viol = []
    tick_ns = 1e9 / clock_hz
    pulses = []
    for name, bit in (("d0", "0"), ("d1", "1")):
        if name not in edges:
            viol.append((0, f"no '{name}' line given"))
        for t0, t1 in _segments(edges.get(name), viol, name):
            pulses.append((t0, t1, bit, name))
    pulses.sort(key=lambda p: (p[0], p[2]))

    # both lines low at once
    low_until = {"d0": -1, "d1": -1}   # tick until which a line is low; inf if stuck
    inf = float("inf")
    for t0, t1, bit, name in pulses:
        other = "d1" if name == "d0" else "d0"
        if low_until[other] > t0:
            viol.append((t0, f"both d0 and d1 low at tick {t0}"))
        low_until[name] = max(low_until[name], inf if t1 is None else t1)

    frames = []
    cur, prev, fstart = [], None, None

    def close():
        if not cur:
            return
        bits = "".join(cur)
        if check_parity_26 and len(bits) == 26 and not parse_h10301(bits)[2]:
            viol.append((fstart, f"26-bit frame {bits} fails its parity check"))
        frames.append(bits)

    for t0, t1, bit, name in pulses:
        if t1 is not None:
            w = (t1 - t0) * tick_ns
            if not pulse_min_ns - tick_ns <= w <= pulse_max_ns + tick_ns:
                viol.append((t0, f"{name} pulse lasts {w / 1e3:.1f} us, outside "
                                 f"{pulse_min_ns / 1e3:g}..{pulse_max_ns / 1e3:g} us"))
        if prev is not None:
            gap = (t0 - prev) * tick_ns
            if gap >= eof_ns:
                close()
                cur = []
            elif not interval_min_ns - tick_ns <= gap <= interval_max_ns + tick_ns:
                viol.append((t0, f"pulse interval {gap / 1e3:.1f} us, outside "
                                 f"{interval_min_ns / 1e3:g}..{interval_max_ns / 1e3:g} us"))
        if not cur:
            fstart = t0
        cur.append(bit)
        prev = t0
    close()
    return frames, viol
