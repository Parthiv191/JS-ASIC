"""Self-tests for the held-out protocol oracles: round trips for every profile, and every
spec check firing on a planted violation."""

import pathlib
import random
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import dmx512  # noqa: E402
import hd44780  # noqa: E402
import lin  # noqa: E402
import ps2  # noqa: E402
import uart  # noqa: E402
import ws2812  # noqa: E402

SEEDS = [None, 1, 7]
MODULES = [uart, dmx512, lin, ps2, ws2812, hd44780]


# --------------------------------------------------------------------------------- helpers

def level_at(edges, tick):
    lvl = edges[0][1]
    for t, v in edges:
        if t <= tick:
            lvl = v
        else:
            break
    return lvl


def normalise(edges):
    out = []
    for t, v in sorted(edges, key=lambda e: e[0]):
        if out and out[-1][0] == t:
            out[-1] = (t, v)
            if len(out) >= 2 and out[-2][1] == v:
                out.pop()
            continue
        if out and out[-1][1] == v:
            continue
        out.append((t, v))
    return out


def force(edges, t0, t1, level):
    """The line held at `level` during [t0, t1), unchanged elsewhere."""
    after = level_at(edges, t1)
    out = [e for e in edges if e[0] < t0] + [(t0, level), (t1, after)]
    out += [e for e in edges if e[0] > t1]
    return normalise(out)


def msgs(viol):
    return " | ".join(m for _, m in viol)


def has(viol, text):
    return any(text in m for _, m in viol)


def test_interface():
    for m in MODULES:
        assert isinstance(m.SOURCES, list) and m.SOURCES
        assert isinstance(m.PROFILES, dict) and len(m.PROFILES) >= 3
        for p in m.PROFILES.values():
            for key, val in p.items():
                if key.endswith("_ns"):
                    vals = val if isinstance(val, list) else [val]
                    assert all(isinstance(x, int) for x in vals), (m.__name__, key)
        assert callable(m.waveform) and callable(m.decode)


def check_edges(edges):
    for name, e in edges.items():
        assert e[0][0] == 0, name
        ticks = [t for t, _ in e]
        assert ticks == sorted(ticks) and len(set(ticks)) == len(ticks), name
        assert all(e[i][1] != e[i + 1][1] for i in range(len(e) - 1)), name


# --------------------------------------------------------------------------------- UART

def uart_frames(p, rng):
    nd = p["data_bits"]
    words = [0, (1 << nd) - 1, 0x55 & ((1 << nd) - 1)]
    words += [rng.randrange(1 << nd) for _ in range(20)]
    return words[:10] + ["BREAK"] + words[10:]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(uart.PROFILES))
def test_uart_roundtrip(name, seed):
    p = uart.PROFILES[name]
    frames = uart_frames(p, random.Random(3))
    clk = 16_000_000
    edges = uart.waveform(frames, name, clk, rng_seed=seed)
    check_edges(edges)
    got, viol = uart.decode(edges, clk, profile=name)
    assert got == frames
    assert viol == [], msgs(viol)


def test_uart_low_clock_roundtrip():
    frames = list(range(0, 256, 7))
    edges = uart.waveform(frames, "nominal_115200_8n1", 1_000_000)
    got, viol = uart.decode(edges, 1_000_000)
    assert got == frames and viol == [], msgs(viol)


def test_uart_parity_error():
    edges = uart.waveform([0x41, {"word": 0x42, "parity": 1}], "nominal_9600_7e1", 1_000_000)
    got, viol = uart.decode(edges, 1_000_000, profile="nominal_9600_7e1")
    assert got == [0x41, 0x42] and has(viol, "parity error")


def test_uart_framing_error():
    edges = uart.waveform([0x55, {"word": 0x0F, "stop": 0}, 0x33], "nominal_115200_8n1",
                          16_000_000)
    got, viol = uart.decode(edges, 16_000_000)
    assert has(viol, "framing error") and got[0] == 0x55 and got[-1] == 0x33


@pytest.mark.parametrize("ppm", [40000, -40000])
def test_uart_rate_out_of_tolerance(ppm):
    prof = dict(uart.PROFILES["nominal_115200_8n1"], rate_ppm=ppm)
    edges = uart.waveform([0x55, 0xAA, 0x01], prof, 16_000_000)
    got, viol = uart.decode(edges, 16_000_000)
    assert got == [0x55, 0xAA, 0x01] and has(viol, "off the bit grid")


def test_uart_rate_tolerance_override():
    edges = uart.waveform([0x55], "avr16_u2x_115200", 16_000_000)
    assert uart.decode(edges, 16_000_000)[1] == []
    assert has(uart.decode(edges, 16_000_000, rate_tolerance=0.015)[1], "off the bit grid")


def test_uart_stop_bits_too_short():
    edges = uart.waveform([0x12, 0x34, 0x56], "nominal_115200_8n1", 16_000_000)
    got, viol = uart.decode(edges, 16_000_000, stop_bits=2)
    assert got == [0x12, 0x34, 0x56] and has(viol, "stop bit(s) too short")


def test_uart_false_start_glitch():
    clk = 16_000_000
    edges = uart.waveform([0x12], "nominal_115200_8n1", clk)
    tx = force(edges["tx"], 20, 30, 0)
    got, viol = uart.decode({"tx": tx}, clk)
    assert got == [0x12] and has(viol, "false start bit")


def test_uart_short_low_is_not_break():
    clk = 16_000_000
    T = clk / 115200
    edges = {"tx": [(0, 1), (100, 0), (100 + round(9.7 * T), 1)]}
    got, viol = uart.decode(edges, clk)
    assert got == [0] and has(viol, "framing error")


# --------------------------------------------------------------------------------- DMX512

def dmx_frames(rng, big=True):
    frames = [[0x00] + [rng.randrange(256) for _ in range(512 if big else 40)],
              [0xCC, 0x01, 0x10],
              [0x00, 0xFF, 0x00, 0x55],
              [0x17]]
    return frames


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(dmx512.PROFILES))
def test_dmx_roundtrip(name, seed):
    frames = dmx_frames(random.Random(5), big=(seed is None))
    clk = 20_000_000
    edges = dmx512.waveform(frames, name, clk, rng_seed=seed)
    check_edges(edges)
    limits = "rx" if name == "dmx1990_min" else "tx"
    got, viol = dmx512.decode(edges, clk, limits=limits)
    assert got == frames
    assert viol == [], msgs(viol)


def test_dmx_1990_transmitter_fails_tx_limits():
    edges = dmx512.waveform([[0, 1, 2], [0, 3]], "dmx1990_min", 20_000_000)
    got, viol = dmx512.decode(edges, 20_000_000)
    assert got == [[0, 1, 2], [0, 3]]
    assert has(viol, "BREAK 88") and has(viol, "MARK AFTER BREAK 8")


def dmx_planted(clk=20_000_000, frames=None, **over):
    prof = dict(dmx512.PROFILES["typical_176"], **over)
    frames = frames or [[0, 1, 2, 3], [0, 4, 5]]
    edges = dmx512.waveform(frames, prof, clk)
    return dmx512.decode(edges, clk)


def test_dmx_break_too_short_for_receiver():
    got, viol = dmx_planted(break_ns=60_000)
    assert has(viol, "too short for a BREAK") and got == [[0, 1, 2, 3], [0, 4, 5]]


def test_dmx_break_below_tx_minimum():
    got, viol = dmx_planted(break_ns=90_000)
    assert has(viol, "BREAK 90") and not has(viol, "too short")
    assert dmx512.decode(dmx512.waveform([[0, 1]], dict(dmx512.PROFILES["typical_176"],
                                                        break_ns=90_000), 20_000_000),
                         20_000_000, limits="rx")[1] == []


def test_dmx_mab_too_short():
    got, viol = dmx_planted(mab_ns=6_000)
    assert has(viol, "MARK AFTER BREAK")


def test_dmx_bit_time_out_of_limits():
    got, viol = dmx_planted(bit_ns=4_200)
    assert has(viol, "bit-time limits")


def test_dmx_one_stop_bit():
    got, viol = dmx_planted(stop_bits=1)
    assert has(viol, "stop bits shorter than 2 bits")


def test_dmx_framing_error():
    clk = 20_000_000
    edges = dmx512.waveform([[0, 0xFF, 0xFF]], "typical_176", clk)
    d = edges["data"]
    # the third slot's start edge is the 4th falling edge after the BREAK's
    falls = [t for t, v in d if v == 0]
    s = falls[-1]
    d = force(d, s + round(9.2 * 4e-6 * clk), s + round(10.8 * 4e-6 * clk), 0)
    got, viol = dmx512.decode({"data": d}, clk)
    assert has(viol, "framing error")


def test_dmx_break_to_break_too_short():
    got, viol = dmx_planted(b2b_min_ns=0)
    assert has(viol, "BREAK to BREAK")


def test_dmx_break_to_break_too_long_and_slot_gap():
    got, viol = dmx_planted(clk=1_000_000, mbs_ns=1_100_000_000)
    assert has(viol, "MARK time between slots") and has(viol, "BREAK to BREAK")


def test_dmx_too_many_slots():
    got, viol = dmx_planted(frames=[[0] + [7] * 513, [0]], max_slots=513)
    assert len(got[0]) == 514 and has(viol, "more than 512")


def test_dmx_data_before_first_break_ignored():
    clk = 20_000_000
    edges = dmx512.waveform([[0, 9]], "typical_176", clk)
    d = edges["data"]
    shift = 2000
    junk = [(0, 1), (100, 0), (180, 1)]  # a 0x00 slot 4 us long with no BREAK before it
    d2 = junk + [(t + shift, v) for t, v in d[1:]]
    got, viol = dmx512.decode({"data": normalise(d2)}, clk)
    assert got == [[0, 9]] and viol == [], msgs(viol)


# --------------------------------------------------------------------------------- LIN

LIN_FRAMES = [
    {"id": 0x10, "data": [1, 2, 3], "checksum": "enhanced"},
    {"id": 0x3C, "data": [0x7F, 6, 0xB2, 0, 0xFF, 0xFF, 0xFF, 0xFF], "checksum": "classic"},
    {"id": 0x3D, "data": [0x7F, 6, 0xF2, 0, 0x55, 0, 0, 0], "checksum": "classic"},
    {"id": 0x22, "data": [], "checksum": None},
    {"id": 0x05, "data": [0x00], "checksum": "classic"},
    {"id": 0x00, "data": [0x00, 0x55, 0x00, 0x55, 0xFF], "checksum": "enhanced"},
    {"id": 0x3B, "data": [0x80] * 8, "checksum": "enhanced"},
]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(lin.PROFILES))
def test_lin_roundtrip(name, seed):
    clk = 2_000_000
    edges = lin.waveform(LIN_FRAMES, name, clk, rng_seed=seed)
    check_edges(edges)
    got, viol = lin.decode(edges, clk)
    assert got == LIN_FRAMES
    assert viol == [], msgs(viol)
    got, viol = lin.decode(edges, clk, bitrate=lin.PROFILES[name]["bitrate"])
    assert got == LIN_FRAMES
    assert viol == [], msgs(viol)


def test_lin_pid_and_checksum_helpers():
    assert lin.protect(0x00) == 0x80 and lin.protect(0x3C) == 0x3C and lin.protect(0x3D) == 0x7D
    assert lin.protect(0x01) == 0xC1 and lin.protect(0x3F) == 0xBF
    assert lin.checksum([0x4A, 0x55, 0x93, 0xE5]) == 0xE6  # LIN 2.2A 2.8.3 example (classic)
    assert lin.checksum([0x55, 0x93, 0xE5], 0x4A) == 0xE6


def lin_planted(frames=None, clk=2_000_000, nominal=None, **over):
    prof = dict(lin.PROFILES["nominal_19200"], **over)
    frames = frames or [{"id": 0x10, "data": [1, 2, 3, 4], "checksum": "enhanced"}]
    edges = lin.waveform(frames, prof, clk)
    return lin.decode(edges, clk, bitrate=nominal)


T19 = 1e9 / 19200


def test_lin_break_too_short():
    got, viol = lin_planted(break_ns=round(12 * T19))
    assert got[0]["data"] == [1, 2, 3, 4] and has(viol, "BREAK 12.00 bits")


def test_lin_break_under_slave_threshold_is_not_a_header():
    got, viol = lin_planted(break_ns=round(10 * T19))
    assert got == [] and has(viol, "outside a frame")


def test_lin_delimiter_too_short():
    got, viol = lin_planted(delimiter_ns=round(0.5 * T19))
    assert has(viol, "break delimiter")


def test_lin_pid_parity_error():
    got, viol = lin_planted(frames=[{"id": 0x10, "data": [1], "pid": 0x10}])
    assert has(viol, "PID parity error")


def test_lin_checksum_error():
    got, viol = lin_planted(frames=[{"id": 0x10, "data": [1, 2], "checksum_value": 0x00}])
    assert has(viol, "checksum error")


def test_lin_diagnostic_needs_classic():
    got, viol = lin_planted(frames=[{"id": 0x3C, "data": [1, 2, 3, 4, 5, 6, 7, 8],
                                     "checksum": "enhanced"}])
    assert has(viol, "must use the classic checksum")


def test_lin_reserved_id():
    got, viol = lin_planted(frames=[{"id": 0x3E, "data": [], "checksum": None}])
    assert has(viol, "reserved identifier")


def test_lin_header_too_long():
    got, viol = lin_planted(break_ns=round(30 * T19))
    assert has(viol, "T_Header_Maximum") and not has(viol, "T_Frame_Maximum")
    got, viol = lin_planted(break_ns=round(30 * T19), interbyte_ns=round(4 * T19))
    assert has(viol, "T_Frame_Maximum")


def test_lin_response_too_long():
    got, viol = lin_planted(interbyte_ns=round(6 * T19))
    assert has(viol, "T_Response_Maximum") and not has(viol, "T_Frame_Maximum")
    assert got[0]["data"] == [1, 2, 3, 4]


def test_lin_slave_rate_off():
    got, viol = lin_planted(slave_ppm=40000)
    assert has(viol, "off the grid")


def test_lin_bitrate_out_of_range():
    got, viol = lin_planted(bitrate=25000)
    assert has(viol, "outside 1..20 kbit/s")


def test_lin_master_off_nominal():
    got, viol = lin_planted(master_ppm=10000, nominal=19200)
    assert has(viol, "+-0.5 %")


def uart_byte(start, value, T):
    bits = [0] + [(value >> i) & 1 for i in range(8)] + [1]
    return [(round(start + i * T), b) for i, b in enumerate(bits)]


def test_lin_response_single_byte():
    clk = 2_000_000
    T = clk / 19200
    e = lin.waveform([{"id": 0x10, "data": [], "checksum": None}], "nominal_19200", clk)["lin"]
    e = normalise(e + uart_byte(e[-1][0] + 2 * T, 0x5A, T))
    got, viol = lin.decode({"lin": e}, clk)
    assert got == [{"id": 0x10, "data": [], "checksum": None}] and has(viol, "single byte")


def test_lin_framing_error_in_response():
    clk = 2_000_000
    edges = lin.waveform([{"id": 0x10, "data": [0xFF, 0xFF]}], "nominal_19200", clk)
    e = edges["lin"]
    Tns = 1e9 / 19200
    p = lin.PROFILES["nominal_19200"]
    start_ns = 5 * Tns + p["break_ns"] + p["delimiter_ns"] + 20 * Tns + p["response_space_ns"]
    s = round(start_ns * clk / 1e9)  # first data byte's start edge
    assert level_at(e, s) == 0 and level_at(e, s - 2) == 1
    T = clk / 19200
    e2 = force(e, s + round(9.1 * T), s + round(9.9 * T), 0)
    got, viol = lin.decode({"lin": e2}, clk)
    assert has(viol, "framing error")


# --------------------------------------------------------------------------------- PS/2

@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(ps2.PROFILES))
def test_ps2_roundtrip(name, seed):
    frames = [0x1C, 0xF0, 0x1C, 0x00, 0xFF, 0xAA] + [random.Random(9).randrange(256)
                                                     for _ in range(10)]
    clk = 1_000_000
    edges = ps2.waveform(frames, name, clk, rng_seed=seed)
    check_edges(edges)
    got, viol = ps2.decode(edges, clk)
    assert got == frames
    assert viol == [], msgs(viol)


def ps2_planted(frames=(0x1C, 0x32), **over):
    prof = dict(ps2.PROFILES["ps2dev_arduino"], jitter_ns=0, **over)
    edges = ps2.waveform(list(frames), prof, 1_000_000)
    return edges, ps2.decode(edges, 1_000_000)


def test_ps2_clock_low_too_short():
    _, (got, viol) = ps2_planted(clk_low_ns=25_000)
    assert got == [0x1C, 0x32] and has(viol, "CLK low 25.00")


def test_ps2_clock_high_too_long():
    _, (got, viol) = ps2_planted(clk_high_ns=60_000, t1_ns=20_000)
    assert has(viol, "CLK high 60.00")


def test_ps2_data_too_early_before_fall():
    _, (got, viol) = ps2_planted(clk_high_ns=50_000, t1_ns=30_000)
    assert has(viol, "before CLK fall")


def test_ps2_data_too_soon_after_rise():
    _, (got, viol) = ps2_planted(clk_high_ns=40_000, t1_ns=38_000)
    assert has(viol, "after CLK rise")


def test_ps2_presend_wait():
    _, (got, viol) = ps2_planted(wait_ns=20_000)
    assert has(viol, "needs >= 50 us")


def test_ps2_parity_and_stop():
    _, (got, viol) = ps2_planted(frames=({"byte": 0x1C, "parity": 1}, {"byte": 0x32, "stop": 0}))
    assert has(viol, "parity error") and has(viol, "stop bit 0") and got == [0x1C, 0x32]


def test_ps2_data_change_while_clock_low():
    edges, _ = ps2_planted()
    clk_e = edges["clk"]
    falls = [t for t, v in clk_e if v == 0]
    d = force(edges["data"], falls[3] + 10, falls[3] + 15, 1 - level_at(edges["data"], falls[3]))
    got, viol = ps2.decode({"clk": clk_e, "data": d}, 1_000_000)
    assert has(viol, "while CLK low")


def test_ps2_host_inhibit_mid_frame():
    edges, _ = ps2_planted()
    falls = [t for t, v in edges["clk"] if v == 0]
    c = force(edges["clk"], falls[4], falls[4] + 300, 0)
    got, viol = ps2.decode({"clk": c, "data": edges["data"]}, 1_000_000)
    assert has(viol, "CLK held low") and 0x1C not in got


def test_ps2_stray_clock_and_timeout():
    edges = {"clk": [(0, 1), (500, 0), (540, 1)], "data": [(0, 1)]}
    assert has(ps2.decode(edges, 1_000_000)[1], "stray CLK pulse")
    # start bit, then the device stops clocking for 5 ms
    clk_e = [(0, 1), (100, 0), (140, 1), (180, 0), (220, 1), (6000, 0), (6040, 1)]
    data_e = [(0, 1), (80, 0)]
    got, viol = ps2.decode({"clk": clk_e, "data": data_e}, 1_000_000)
    assert got == [] and (has(viol, "2 ms host timeout") or has(viol, "incomplete"))


# --------------------------------------------------------------------------------- WS2812

def ws_frames(rng):
    return [[(0xFF, 0x00, 0x80), (0x01, 0x02, 0x03)] + [tuple(rng.randrange(256) for _ in range(3))
                                                       for _ in range(5)],
            [(0, 0, 0)],
            [(0xAA, 0x55, 0xF0), (0x0F, 0xFF, 0x00)]]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(ws2812.PROFILES))
def test_ws2812_roundtrip(name, seed):
    frames = ws_frames(random.Random(11))
    clk = 100_000_000
    edges = ws2812.waveform(frames, name, clk, rng_seed=seed)
    check_edges(edges)
    got, viol = ws2812.decode(edges, clk, part=ws2812.PROFILES[name]["part"])
    assert got == frames
    assert viol == [], msgs(viol)


def test_ws2812_common_drivers_break_v5_t1l():
    edges = ws2812.waveform([[(255, 255, 255)]], "fastled_ws2812", 100_000_000)
    got, viol = ws2812.decode(edges, 100_000_000, part="ws2812b_v5")
    assert got == [[(255, 255, 255)]] and has(viol, "T1L")


def ws_planted(part="ws2812b", **over):
    prof = dict(ws2812.PROFILES[f"{part}_nominal"], jitter_ns=0, **over)
    edges = ws2812.waveform([[(0x0F, 0xF0, 0x3C)]], prof, 100_000_000)
    return edges, ws2812.decode(edges, 100_000_000, part=part)


def test_ws2812_t0h_too_long():
    _, (got, viol) = ws_planted(t0h_ns=580)
    assert has(viol, "T0H 580")


def test_ws2812_t1h_too_long():
    _, (got, viol) = ws_planted(t1h_ns=1000)
    assert has(viol, "T1H 1000")


def test_ws2812_t0l_too_short():
    _, (got, viol) = ws_planted(t0l_ns=500)
    assert has(viol, "T0L 500")


def test_ws2812_period():
    _, (got, viol) = ws_planted(part="ws2812", t0h_ns=200, t0l_ns=400)
    assert has(viol, "bit period")


def test_ws2812_gap_shorter_than_reset():
    edges, _ = ws_planted()
    din = edges["din"]
    # stretch the low after the 12th bit to 20 us (no latch)
    t_fall = din[24][0]
    shifted = din[:25] + [(t + 2000, v) for t, v in din[25:]]
    got, viol = ws2812.decode({"din": shifted}, 100_000_000)
    assert got == [[(0x0F, 0xF0, 0x3C)]] and has(viol, "shorter than RES")
    assert t_fall > 0


def test_ws2812_partial_led():
    edges, _ = ws_planted()
    din = edges["din"][:-2]  # drop the last bit
    got, viol = ws2812.decode({"din": din}, 100_000_000)
    assert has(viol, "not a multiple of 24")


# --------------------------------------------------------------------------------- HD44780

HD_FRAMES = [(0, 0x30), (0, 0x30), (0, 0x30), (0, 0x20), (0, 0x28), (0, 0x0C), (0, 0x01),
             (0, 0x06)] + [(1, c) for c in b"Hi!\xff"] + [(0, 0xC0), (1, 0x30), (0, 0x02),
                                                          (1, 0x00)]


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(hd44780.PROFILES))
def test_hd44780_roundtrip(name, seed):
    clk = 50_000_000
    edges = hd44780.waveform(HD_FRAMES, name, clk, rng_seed=seed)
    check_edges(edges)
    got, viol = hd44780.decode(edges, clk, supply=hd44780.PROFILES[name]["supply"],
                               check_power_on=True)
    assert got == HD_FRAMES
    assert viol == [], msgs(viol)


def test_hd44780_back_to_8bit_mode():
    frames = HD_FRAMES[:6] + [(0, 0x30), (0, 0x10), (0, 0x20), (0, 0x28), (1, 0x41)]
    edges = hd44780.waveform(frames, "fastest_5v", 50_000_000)
    got, viol = hd44780.decode(edges, 50_000_000)
    assert got == frames and viol == [], msgs(viol)


def test_hd44780_5v_timing_fails_at_3v():
    edges = hd44780.waveform(HD_FRAMES, "fastest_5v", 50_000_000)
    got, viol = hd44780.decode(edges, 50_000_000, supply="3v")
    assert got == HD_FRAMES and has(viol, "PWEH") and has(viol, "tAS")


CLK_HD = 200_000_000


def hd_planted(frames=None, **over):
    prof = dict(hd44780.PROFILES["fastest_5v"], **over)
    edges = hd44780.waveform(frames or HD_FRAMES, prof, CLK_HD)
    return edges, hd44780.decode(edges, CLK_HD)


def test_hd44780_pweh():
    _, (got, viol) = hd_planted(pweh_ns=200)
    assert has(viol, "PWEH")


def test_hd44780_tas():
    _, (got, viol) = hd_planted(data_to_e_ns=20)
    assert has(viol, "tAS")


def test_hd44780_tcyc():
    _, (got, viol) = hd_planted(tcyc_ns=300)
    assert has(viol, "tcycE")


def test_hd44780_exec_waits():
    _, (got, viol) = hd_planted(exec_ns=20_000)
    assert has(viol, "needs 37 us")
    _, (got, viol) = hd_planted(slow_exec_ns=1_000_000)
    assert has(viol, "needs 1520 us")
    _, (got, viol) = hd_planted(init_waits_ns=[1_000_000, 100_000, 37_000])
    assert has(viol, "needs 4100 us")
    _, (got, viol) = hd_planted(init_waits_ns=[4_100_000, 50_000, 37_000])
    assert has(viol, "needs 100 us")


def test_hd44780_power_on():
    edges = hd44780.waveform(HD_FRAMES, dict(hd44780.PROFILES["fastest_5v"],
                                             power_on_ns=5_000_000), CLK_HD)
    assert hd44780.decode(edges, CLK_HD)[1] == []
    assert has(hd44780.decode(edges, CLK_HD, check_power_on=True)[1], "after power-on")


def e_pulses(edges):
    e = edges["e"]
    return [(e[i][0], e[i + 1][0]) for i in range(1, len(e) - 1) if e[i][1] == 1]


def test_hd44780_data_setup_and_hold():
    edges, _ = hd_planted()
    r, f = e_pulses(edges)[5]
    d = dict(edges)
    d["d6"] = force(edges["d6"], f - 10, f + 1, 1 - level_at(edges["d6"], f))  # 50 ns setup
    got, viol = hd44780.decode(d, CLK_HD)
    assert has(viol, "tDSW")
    d = dict(edges)
    d["d5"] = force(edges["d5"], f + 1, f + 200, 1 - level_at(edges["d5"], f))  # 5 ns hold
    got, viol = hd44780.decode(d, CLK_HD)
    assert has(viol, "tH")


def test_hd44780_rs_while_e_high_and_hold():
    edges, _ = hd_planted()
    r, f = e_pulses(edges)[6]
    d = dict(edges)
    d["rs"] = force(edges["rs"], r + 5, f + 400, 1 - level_at(edges["rs"], r))
    got, viol = hd44780.decode(d, CLK_HD)
    assert has(viol, "RS changed while E high")
    d = dict(edges)
    d["rs"] = force(edges["rs"], f + 1, f + 400, 1 - level_at(edges["rs"], f))
    got, viol = hd44780.decode(d, CLK_HD)
    assert has(viol, "tAH")


def test_hd44780_rs_differs_between_nibbles():
    edges, _ = hd_planted()
    pulses = e_pulses(edges)
    # pulses 4,5 are the two nibbles of (0, 0x28); hold RS high over the second one
    r, f = pulses[5]
    d = dict(edges)
    d["rs"] = force(edges["rs"], r - 20, f + 20, 1)
    got, viol = hd44780.decode(d, CLK_HD)
    assert has(viol, "RS differs between the two nibbles")


def test_hd44780_missing_nibble():
    edges, _ = hd_planted(frames=HD_FRAMES[:6])
    d = dict(edges)
    d["e"] = edges["e"][:-2]
    got, viol = hd44780.decode(d, CLK_HD)
    assert got == HD_FRAMES[:5] and has(viol, "missing its second nibble")


# --------------------------------------------------------------------------------- robustness

LINES = {uart: ["tx"], dmx512: ["data"], lin: ["lin"], ps2: ["clk", "data"],
         ws2812: ["din"], hd44780: list(hd44780.LINES)}


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__)
def test_decoders_survive_random_wires(mod, seed):
    """Garbage in: decoders must not crash (they report, they don't raise)."""
    rng = random.Random(seed)
    edges = {}
    for name in LINES[mod]:
        t, lvl, e = 0, rng.randrange(2), []
        e.append((0, lvl))
        for _ in range(rng.randrange(0, 400)):
            t += rng.choice([1, 2, 5, 20, 100, 400, 2000, 50000])
            lvl ^= 1
            e.append((t, lvl))
        edges[name] = e
    frames, viol = mod.decode(edges, rng.choice([1_000_000, 16_000_000, 100_000_000]))
    assert isinstance(frames, list) and isinstance(viol, list)
