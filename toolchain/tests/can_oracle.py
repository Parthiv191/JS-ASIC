"""An independent CAN 2.0A reference: a sender's waveform and a compliant receiver, written from the
Bosch specification before the library's program and sharing no code with it. Same interface as
tests/heldout, but its author had read this repository, so it isn't a held-out oracle.

A frame is a dict: `id` (11 bits), `rtr` (0 data, 1 remote), `dlc` (0-8), `data` (bytes) and, from
`decode`, `ack` (a dominant ACK slot was seen). Levels are RXD's: 0 dominant, 1 recessive."""
from __future__ import annotations

import random

SOURCES = [
    "Robert Bosch GmbH, CAN Specification 2.0 (Sep. 1991), Part A: 3.1.1 and 3.1.2 (frames, CRC), "
    "3.1.3 (error frame), 3.1.5 (interframe space), 4 (message validation), 5 (coding), 6 (errors), "
    "8 (bit timing), 9 (oscillator tolerance)",
    "F. Hartwich, A. Bassemir (Bosch), The Configuration of the CAN Bit Timing, 6th iCC: section 3 "
    "(synchronization on recessive to dominant edges only), section 4 (conditions I and II)",
]

# A 500 kbit/s node's bit timing: 16 time quanta of 125 ns, sampled at 75%, SJW 4. Bosch allows
# PROP_SEG 1-8, PHASE_SEG1 1-8, SJW up to min(4, PHASE_SEG1).
TIMING = dict(prop=7, ps1=4, ps2=4, sjw=4)

# ppm: the sender's clock error. fall/rise: how late RXD's edges to dominant and to recessive come,
# in ns (a transceiver's are unequal). jitter: each edge moves by up to this either way.
PROFILES = {
    "nominal": dict(bps=500_000, ppm=0, fall=0, rise=0, jitter=0),
    "crystal_fast": dict(bps=500_000, ppm=5000, fall=0, rise=0, jitter=0),
    "crystal_slow": dict(bps=500_000, ppm=-5000, fall=0, rise=0, jitter=0),
    "slow_rise": dict(bps=500_000, ppm=0, fall=0, rise=150, jitter=0),
    "slow_fall": dict(bps=500_000, ppm=0, fall=150, rise=0, jitter=0),
    "corner_fast": dict(bps=500_000, ppm=5000, fall=0, rise=150, jitter=25),
    "corner_slow": dict(bps=500_000, ppm=-5000, fall=150, rise=0, jitter=25),
}


def tolerance(prop: int, ps1: int, ps2: int, sjw: int) -> float:
    """The largest clock error each node may have: the paper's conditions I and II."""
    bit = 1 + prop + ps1 + ps2
    return min(min(ps1, ps2) / (2 * (13 * bit - ps2)), sjw / (20 * bit))


def field(value: int, width: int) -> list[int]:
    return [value >> k & 1 for k in reversed(range(width))]


def number(bits: list[int]) -> int:
    return int("".join(map(str, bits)), 2) if bits else 0


def crc(bits: list[int]) -> list[int]:
    """3.1.1's CRC as the polynomial division it defines: the stream with 15 zeros appended, divided
    by x^15 + x^14 + x^10 + x^8 + x^7 + x^4 + x^3 + 1; the remainder, highest power first."""
    generator = [int(p in (15, 14, 10, 8, 7, 4, 3, 0)) for p in reversed(range(16))]
    rest = list(bits) + [0] * 15
    for k in range(len(bits)):
        if rest[k]:
            for j, g in enumerate(generator):
                rest[k + j] ^= g
    return rest[len(bits):]


def stuff(bits: list[int]) -> list[int]:
    """5: after five consecutive bits of one value in the stream being sent (stuff bits included), a
    complementary bit."""
    out: list[int] = []
    for b in bits:
        out.append(b)
        if len(out) >= 5 and len(set(out[-5:])) == 1:
            out.append(1 - b)
    return out


def body(frame: dict) -> list[int]:
    """SOF to the end of the CRC sequence, before stuffing."""
    head = [0] + field(frame["id"], 11) + [frame.get("rtr", 0), 0, 0] + field(frame["dlc"], 4)
    data = [] if frame.get("rtr") else [b for byte in frame["data"] for b in field(byte, 8)]
    return head + data + crc(head + data)


def wire(frame: dict, ack: int = 0) -> list[int]:
    """Every bit on the bus: the stuffed part, CRC delimiter, ACK slot, ACK delimiter, end of frame."""
    return stuff(body(frame)) + [1, ack, 1] + [1] * 7


def render(bits: list[int], profile, clock_hz: int, rng_seed=None, lead: int = 20) -> list[tuple[int, int]]:
    """RXD for these bits, after `lead` recessive ones: [(tick, level), ...] from (0, 1)."""
    p = dict(PROFILES[profile] if isinstance(profile, str) else profile)
    rng = random.Random(rng_seed)
    bit = clock_hz / p["bps"] / (1 + p["ppm"] / 1e6)
    out, level = [(0, 1)], 1
    for k, b in enumerate(bits):
        if b != level:
            late = p["rise"] if b else p["fall"]
            late += rng.uniform(-p["jitter"], p["jitter"]) if rng_seed is not None else 0
            out.append((round((lead + k) * bit + late * clock_hz / 1e9), b))
            level = b
    return out


def waveform(frames: list[dict], profile, clock_hz: int, rng_seed=None, ack: int = 0,
             gap: int = 3) -> dict[str, list[tuple[int, int]]]:
    """The frames on RXD, `gap` recessive bits apart (3: INTERMISSION, the shortest)."""
    bits = [b for f in frames for b in wire(f, ack) + [1] * gap]
    return {"rxd": render(bits, profile, clock_hz, rng_seed)}


def decode(edges: dict[str, list[tuple[int, int]]], clock_hz: int, *, bps: int = 500_000, ppm: float = 0,
           timing: dict = TIMING) -> tuple[list[dict], list[tuple[int, str]]]:
    """What a receiver with this bit timing reads, and each violation as (tick, text). It hard
    synchronizes on SOF and resynchronizes by at most SJW on recessive to dominant edges only
    (8, 9.1 [4]); after an error it waits for 11 recessive bits. A frame counts if the end of frame
    is clean up to its last but one bit (4)."""
    changes = edges["rxd"]
    tq = clock_hz / bps / (1 + ppm / 1e6) / (1 + sum(timing[k] for k in ("prop", "ps1", "ps2")))
    before, after, sjw = 1 + timing["prop"] + timing["ps1"], timing["ps2"], timing["sjw"]
    end = changes[-1][0] + 40 * (before + after) * tq
    at, level = 0, changes[0][1]

    def step(now: float) -> tuple[int, bool]:
        """The level at `now`, and whether it fell since the last call."""
        nonlocal at, level
        fell = False
        while at < len(changes) and changes[at][0] <= now:
            fell |= level == 1 and changes[at][1] == 0
            level = changes[at][1]
            at += 1
        return level, fell

    t = 0.0
    frames: list[dict] = []
    bad: list[tuple[int, str]] = []

    def sample(last: int) -> int:
        """Run a bit from just after one sample point to the next, a time quantum at a time."""
        nonlocal t
        left, k, synced = after + before, 0, last == 0
        while left:
            t += tq
            left -= 1
            k += 1
            lv, fell = step(t)
            if fell and not synced:
                synced = True
                phase = k - (after + 1)          # 0: the edge lies in SYNC_SEG
                left += min(phase, sjw) if phase > 0 else -min(-phase, sjw)
                left = max(left, 0)
        return level

    while t < end:
        while t < end and not step(t)[1]:        # bus idle, up to the next SOF
            t += tq
        if t >= end:
            break
        start = t
        for _ in range(before - 1):
            t += tq
            step(t)
        if level:                                # gone by the sample point: not an SOF
            continue
        got, raw, error = [0], [0], None
        need = 19
        while len(got) < need or len(set(raw[-5:])) == 1:
            b = sample(raw[-1])
            raw.append(b)
            if len(raw) > 5 and len(set(raw[-6:-1])) == 1 and b == raw[-2]:
                error = "stuff error"
                break
            if len(raw) > 5 and len(set(raw[-6:-1])) == 1:
                continue                         # a stuff bit
            got.append(b)
            if len(got) == 19:
                dlc = number(got[15:19])
                if dlc > 8:
                    bad.append((round(t), f"DLC {dlc}"))
                need = 34 + (0 if got[12] else 8 * min(dlc, 8))
        if error is None:
            last = raw[-1]
            tail = []
            for _ in range(9):
                tail.append(sample(last))
                last = tail[-1]
            data = got[19:-15]
            f = dict(id=number(got[1:12]), rtr=got[12], dlc=number(got[15:19]),
                     data=[number(data[k:k + 8]) for k in range(0, len(data), 8)], ack=tail[1] == 0)
            if crc(got[:-15]) != got[-15:]:
                error = "CRC error"
            elif tail[0] == 0 or 0 in tail[2:]:
                error = "form error"
            elif number(got[1:8]) == 0x7F:
                bad.append((round(start), "ID-10 to ID-4 all recessive"))
                frames.append(f)
            else:
                frames.append(f)
        if error:
            bad.append((round(t), error))
            quiet, last = 0, level
            while quiet < 11 and t < end:
                last = sample(last)
                quiet = quiet + 1 if last else 0
    return frames, bad
