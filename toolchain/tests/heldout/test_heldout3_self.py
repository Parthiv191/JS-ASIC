import random

import pytest

import nec
import wiegand

CLOCKS = [1_000_000, 12_000_000, 48_000_000]

# ---------------------------------------------------------------- NEC

NEC_FRAMES = [
    {"address": 0x00, "command": 0x00},
    {"address": 0xFF, "command": 0xFF},
    {"address": 0x04, "command": 0x08},
    "REPEAT",
    "REPEAT",
    {"address": 0x1234, "command": 0x5A, "extended": True},
    {"address": 0xBEEF, "command": 0x01, "extended": True},
    "REPEAT",
    {"address": 0x59, "command": 0xA6},
]


def nec_profile(**over):
    p = dict(nec.PROFILES["nec_nominal"])
    p["jitter_ns"] = 0
    p.update(over)
    return p


@pytest.mark.parametrize("clock", CLOCKS)
@pytest.mark.parametrize("seed", [None, 1, 2, 3])
@pytest.mark.parametrize("profile", sorted(nec.PROFILES))
def test_nec_round_trip(profile, seed, clock):
    w = nec.waveform(NEC_FRAMES, profile, clock, rng_seed=seed)
    assert w["ir"][0] == (0, 1)
    assert nec.decode(w, clock) == (NEC_FRAMES, [])


def test_nec_random_round_trips():
    rng = random.Random(7)
    for i in range(200):
        frames = []
        for j in range(rng.randint(1, 4)):
            if j and rng.random() < 0.3:
                frames.append("REPEAT")
            elif rng.random() < 0.5:
                frames.append({"address": rng.randrange(256), "command": rng.randrange(256)})
            else:
                a = rng.randrange(1 << 16)
                if (a >> 8) == (a & 0xFF) ^ 0xFF:   # would decode as standard
                    a ^= 0x0100
                frames.append({"address": a, "command": rng.randrange(256), "extended": True})
        prof = rng.choice(sorted(nec.PROFILES))
        w = nec.waveform(frames, prof, 4_000_000, rng_seed=i)
        assert nec.decode(w, 4_000_000) == (frames, []), (prof, frames)


def nec_msgs(profile, frames=({"address": 3, "command": 9},), clock=1_000_000):
    return nec.decode(nec.waveform(list(frames), profile, clock), clock)


def test_nec_inversion_error():
    word = 0x12 | 0xED << 8 | 0x34 << 16 | 0x00 << 24
    frames, v = nec_msgs(nec_profile(), [{"raw32": word}])
    assert frames == [{"address": 0x12, "command": 0x34, "error": "inversion"}]
    assert len(v) == 1 and "inversion" in v[0][1]


@pytest.mark.parametrize("key,value,still_decodes", [
    ("leader_mark_ns", 6_500_000, False),
    ("leader_mark_ns", 11_500_000, False),
    ("leader_space_ns", 3_200_000, False),
    ("bit_mark_ns", 760_000, True),          # > 722.5 strict, < 843.75 lenient
    ("bit_mark_ns", 1_000_000, False),
    ("zero_space_ns", 350_000, True),
    ("one_space_ns", 1_200_000, False),
    ("one_space_ns", 2_200_000, False),
    ("stop_mark_ns", 800_000, True),
    ("stop_mark_ns", 1_200_000, False),
])
def test_nec_timing_violations(key, value, still_decodes):
    frames, v = nec_msgs(nec_profile(**{key: value}))
    assert v, "violation not reported"
    if still_decodes:
        assert frames == [{"address": 3, "command": 9}]
    else:
        assert frames == []


def test_nec_leader_mark_lenient_band():
    # 6.5 ms is 28 % short: outside the strict 25 % and outside Linux's 2-unit margin,
    # so the lenient window equals the strict one and the frame is dropped.
    frames, v = nec_msgs(nec_profile(leader_mark_ns=6_500_000))
    assert frames == [] and v


def test_nec_repeat_space_violation():
    frames, v = nec_msgs(nec_profile(repeat_space_ns=2_900_000),
                         [{"address": 1, "command": 2}, "REPEAT"])
    assert frames == [{"address": 1, "command": 2}]
    assert any("neither" in m for _, m in v)


def test_nec_period_too_short():
    frames, v = nec_msgs(nec_profile(period_ns=75_000_000),
                         [{"address": 1, "command": 2}, "REPEAT"])
    assert frames == [{"address": 1, "command": 2}, "REPEAT"]
    assert any("period" in m for _, m in v)


def test_nec_orphan_repeat():
    frames, v = nec_msgs(nec_profile(), ["REPEAT"])
    assert frames == ["REPEAT"]
    assert any("repeat code with no message" in m for _, m in v)
    frames, v = nec_msgs(nec_profile(period_ns=150_000_000), [{"address": 1, "command": 2}, "REPEAT"])
    assert any("repeat code with no message" in m for _, m in v)


def test_nec_truncated_and_glitch():
    w = nec.waveform([{"address": 1, "command": 2}], nec_profile(), 1_000_000)
    cut = {"ir": w["ir"][:20]}
    frames, v = nec.decode(cut, 1_000_000)
    assert frames == [] and v
    glitch = {"ir": [(0, 1), (100, 0), (150, 1)] + w["ir"][1:]}
    frames, v = nec.decode(glitch, 1_000_000)
    assert frames == [{"address": 1, "command": 2}]
    assert any("unexpected" in m for _, m in v)


def test_nec_stuck_low_and_bad_start():
    frames, v = nec.decode({"ir": [(0, 0)]}, 1_000_000)
    assert frames == [] and any("starts low" in m for _, m in v)
    frames, v = nec.decode({}, 1_000_000)
    assert frames == [] and v


def test_nec_tsop_distortion_beyond_datasheet():
    frames, v = nec_msgs(nec_profile(mark_skew_ns=200_000))
    assert v


def test_nec_waveform_rejects_bad_frames():
    with pytest.raises(ValueError):
        nec.waveform([{"address": 256, "command": 1}], "nec_nominal", 1_000_000)
    with pytest.raises(ValueError):
        nec.waveform([{"address": 1, "command": 1}], "nec_nominal", 1_000)


# ---------------------------------------------------------------- Wiegand

W_FRAMES = [
    wiegand.h10301(0, 0),
    wiegand.h10301(255, 65535),
    wiegand.h10301(18, 4660),
    "1",
    "0",
    "0110100111",
    "1" * 35,
    "0" * 37,
]


def test_h10301():
    bits = wiegand.h10301(1, 1)
    assert len(bits) == 26
    assert bits == "1" + "00000001" + "0000000000000001" + "0"
    assert wiegand.parse_h10301(bits) == (1, 1, True)
    bad = bits[:-1] + ("1" if bits[-1] == "0" else "0")
    assert wiegand.parse_h10301(bad)[2] is False
    for f, c in [(0, 0), (255, 65535), (123, 45678)]:
        assert wiegand.parse_h10301(wiegand.h10301(f, c)) == (f, c, True)
    with pytest.raises(ValueError):
        wiegand.parse_h10301("101")


@pytest.mark.parametrize("clock", CLOCKS)
@pytest.mark.parametrize("seed", [None, 1, 2, 3])
@pytest.mark.parametrize("profile", sorted(wiegand.PROFILES))
def test_wiegand_round_trip(profile, seed, clock):
    w = wiegand.waveform(W_FRAMES, profile, clock, rng_seed=seed)
    assert w["d0"][0] == (0, 1) and w["d1"][0] == (0, 1)
    assert wiegand.decode(w, clock) == (W_FRAMES, [])


def test_wiegand_odd_clock_quantisation():
    clock = 1_843_200
    for prof in wiegand.PROFILES:
        w = wiegand.waveform(W_FRAMES, prof, clock, rng_seed=5)
        assert wiegand.decode(w, clock) == (W_FRAMES, [])


def w_prof(**over):
    p = dict(wiegand.PROFILES["hid_typical"])
    p.update(pulse_jitter_ns=0, interval_jitter_ns=0)
    p.update(over)
    return p


def w_msgs(profile, frames=None, clock=1_000_000):
    frames = frames or [wiegand.h10301(7, 77)]
    return wiegand.decode(wiegand.waveform(frames, profile, clock), clock)


@pytest.mark.parametrize("over,word", [
    ({"pulse_ns": 10_000}, "pulse lasts"),
    ({"pulse_ns": 150_000}, "pulse lasts"),
    ({"interval_ns": 150_000}, "interval"),
    ({"interval_ns": 22_000_000}, "interval"),
])
def test_wiegand_timing_violations(over, word):
    frames, v = w_msgs(w_prof(**over))
    assert frames == [wiegand.h10301(7, 77)]
    assert any(word in m for _, m in v), v


def test_wiegand_both_low():
    frames, v = w_msgs(w_prof(pulse_ns=300_000, interval_ns=200_000), ["0101"])
    assert frames == ["0101"]
    word = "both d0 and d1 low"
    assert any(word in m for _, m in v), v


def test_wiegand_parity_violation():
    good = wiegand.h10301(7, 77)
    bad = ("0" if good[0] == "1" else "1") + good[1:]
    frames, v = w_msgs(w_prof(), [bad])
    assert frames == [bad]
    assert any("parity" in m for _, m in v)
    frames, v = wiegand.decode(wiegand.waveform([bad], w_prof(), 1_000_000), 1_000_000,
                               check_parity_26=False)
    assert v == []


def test_wiegand_frame_split_by_quiet_time():
    frames, v = w_msgs(w_prof(frame_gap_ns=26_000_000), ["101", "011"])
    assert frames == ["101", "011"] and v == []
    frames, v = w_msgs(w_prof(frame_gap_ns=10_000_000), ["101", "011"])
    assert frames == ["101011"]


def test_wiegand_stuck_and_missing_lines():
    frames, v = wiegand.decode({"d0": [(0, 1), (10, 0)], "d1": [(0, 1)]}, 1_000_000)
    assert frames == ["0"] and any("still low" in m for _, m in v)
    frames, v = wiegand.decode({"d0": [(0, 0)]}, 1_000_000)
    assert any("starts low" in m for _, m in v) and any("no 'd1'" in m for _, m in v)


# ---------------------------------------------------------------- robustness

def random_edges(rng, line_names):
    out = {}
    for name in line_names:
        if rng.random() < 0.05:
            continue
        t, lst = 0, []
        for _ in range(rng.randint(0, 80)):
            r = rng.random()
            if r < 0.05:
                lst.append(("x", None))
            elif r < 0.1:
                lst.append((t - rng.randint(0, 50), rng.randint(0, 1)))
            else:
                t += rng.choice([0, 1, rng.randint(1, 30_000), rng.randint(1, 3_000_000)])
                lst.append((t, rng.choice([0, 1, 1, 0, 2, True, None])))
        out[name] = lst
    return out


def test_decoders_never_raise_on_random_edges():
    rng = random.Random(1234)
    for _ in range(3000):
        clock = rng.choice([1_000, 1_000_000, 12_000_000])
        frames, v = nec.decode(random_edges(rng, ["ir"]), clock)
        assert isinstance(frames, list) and isinstance(v, list)
        frames, v = wiegand.decode(random_edges(rng, ["d0", "d1"]), clock)
        assert isinstance(frames, list) and isinstance(v, list)


def test_decoders_never_raise_on_mutated_waveforms():
    rng = random.Random(99)
    base_n = nec.waveform(NEC_FRAMES, "nec_nominal", 1_000_000, rng_seed=1)["ir"]
    base_w = wiegand.waveform(W_FRAMES, "hid_typical", 1_000_000, rng_seed=1)
    for _ in range(500):
        n = list(base_n)
        for _ in range(rng.randint(1, 5)):
            i = rng.randrange(1, len(n))
            op = rng.random()
            if op < 0.4:
                del n[i]
            elif op < 0.8:
                n[i] = (n[i][0] + rng.randint(-400, 400), n[i][1])
            else:
                n.insert(i, (n[i][0] - 1, 1 - n[i][1]))
        nec.decode({"ir": n}, 1_000_000)
        w = {k: list(v) for k, v in base_w.items()}
        for _ in range(rng.randint(1, 5)):
            line = rng.choice(["d0", "d1"])
            i = rng.randrange(1, len(w[line]))
            if rng.random() < 0.5:
                del w[line][i]
            else:
                w[line][i] = (w[line][i][0] + rng.randint(-3000, 3000), w[line][i][1])
        wiegand.decode(w, 1_000_000)
