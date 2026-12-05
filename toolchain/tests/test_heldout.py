"""The held-out round (12-04): the library against oracles written apart from it.

`tests/heldout/` holds senders and decoders for the library's protocols, written by agents that
saw only the public standards, datasheets and real drivers' sources, never this repository
(heldout/README.md). Two directions, at the 40 MHz sign-off clock:
- **their wire into our receivers:** an oracle's waveform for a named sender (the spec's fastest
  and slowest, real chips and libraries), with jitter, forced onto the line; the library's
  receiving roles run alone on it and must push exactly the data, with nothing logged;
- **our wire into their decoders:** the library in every role, and its wire must decode to the
  data with no spec violation, or only the ones its module documents.

What the round found is fixed in the library (UART's second stop bit, PS/2's start bit and its
wait before sending, DMX512's BREAK to BREAK). What it confirmed as documented limits is pinned
here as such, so a fix shows up too: `xfail(strict=True)` where the library can't take a sender,
and the exact set of violations where its wire breaks a rule on purpose or for a known reason.
"""
import os
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "heldout"))

import dmx512 as HD  # noqa: E402
import hd44780 as HH  # noqa: E402
import i2c as HI  # noqa: E402
import jtag as HJ  # noqa: E402
import lin as HL  # noqa: E402
import mdio as HM  # noqa: E402
import onewire as HO  # noqa: E402
import ps2 as HP  # noqa: E402
import spi as HS  # noqa: E402
import uart as HU  # noqa: E402
import ws2812 as HW  # noqa: E402

from emu.compiler import CompileError, compile_desc  # noqa: E402
from emu.isa import Role  # noqa: E402
from emu.model.system import EngineSpec, Glitch, System  # noqa: E402
from emu.protocols import get, run_roles  # noqa: E402
from emu.protocols.dmx512 import window  # noqa: E402
from emu.protocols.hd44780 import NIBBLE  # noqa: E402
from emu.protocols.lin import expect  # noqa: E402
from emu.protocols.onewire import default_rom  # noqa: E402
from emu.protocols.uart import parity_ok  # noqa: E402

CLK = 40_000_000
OFFSET = 400    # ticks before an oracle's tick 0: the receivers start up first
ALL = (Role.P0, Role.P1, Role.MON)


def glitches(waves, img, names, tail):
    """An oracle's levels as forced lows on the library's lines (an undriven line reads 1), from
    tick 0 at its idle level, shifted by OFFSET; a line that ends low stays low for `tail`."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    out = []
    for hname, changes in waves.items():
        if hname in names:
            segs = [(0, changes[0][1])] + [(t + OFFSET, lv) for t, lv in changes]
            for (t0, lv), nxt in zip(segs, segs[1:] + [None]):
                t1 = nxt[0] if nxt is not None else t0 + tail
                if lv == 0 and t1 > t0:
                    out.append(Glitch(idx[names[hname]], t0, t1 - t0, 0))
    return out


def receive(img, roles, waves, names, tail):
    """The library's `roles` alone on an oracle's wire, its leading idle (an LCD's power-on wait,
    say) cut to 2000 ticks."""
    lead = min((c[1][0] for c in waves.values() if len(c) > 1), default=0)
    cut = max(0, lead - 2000)
    waves = {k: [c[0]] + [(t - cut, lv) for t, lv in c[1:]] for k, c in waves.items()}
    end = max(c[-1][0] for c in waves.values()) + OFFSET
    s = System([EngineSpec(img, r) for r in roles], glitches=glitches(waves, img, names, 10 * end + tail))
    return s.run(end + tail)


def wire(trace, img, names, start=4):
    """The library's wire as an oracle takes it: per oracle line, (tick, level) changes from
    `start` (after the start-up drives), shifted to begin at 0. Every wire starts released (1)."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    out = {}
    for hname, lname in names.items():
        edges = trace.wire_edges[idx[lname]]
        level = 1 ^ (sum(1 for t in edges if t <= start) & 1)
        ch = [(0, level)]
        for t in edges:
            if t > start:
                level ^= 1
                ch.append((t - start, level))
        out[hname] = ch
    return out


def clean(trace, engines, want):
    for i in engines:
        assert trace.engines[i].rx == want, f"engine {i}: {trace.engines[i].rx}"
        assert not trace.engines[i].events, f"engine {i}: {trace.engines[i].events}"


def kinds(viol):
    """A decoder's violations, without their numbers."""
    return {"".join(c for c in m if not c.isdigit() and c != ".").strip() for _, m in viol}


# ---------------------------------------------------------------- UART
@pytest.mark.parametrize("profile", list(HU.PROFILES))
def test_uart_their_senders_into_our_receivers(profile):
    p = HU.PROFILES[profile]
    nd, par = p["data_bits"], p["parity"]
    words = [0, (1 << nd) - 1, 0x55 & ((1 << nd) - 1), random.Random(1).randrange(1 << nd)]
    img = compile_desc(get("uart").build(bit_cycles=round(CLK / p["baud"]), data_bits=nd, parity=par,
                                         stop_bits=p["stop_bits"]))
    t = receive(img, [Role.P1, Role.MON], HU.waveform(words, profile, CLK, rng_seed=7), {"tx": "line"},
                tail=20 * round(CLK / p["baud"]))
    for i in (0, 1):
        assert [w & ((1 << nd) - 1) for w in t.engines[i].rx] == words and not t.engines[i].events
        assert all(parity_ok(w, nd, par) for w in t.engines[i].rx)


@pytest.mark.parametrize("profile", list(HU.PROFILES))
def test_uart_our_sender_into_their_receiver(profile):
    """Also two stop bits: until 12-04 the second ran during the first."""
    p = HU.PROFILES[profile]
    nd = p["data_bits"]
    words = [0, (1 << nd) - 1, 0x55 & ((1 << nd) - 1), random.Random(1).randrange(1 << nd)]
    desc = get("uart").build(bit_cycles=round(CLK / p["baud"]), data_bits=nd, parity=p["parity"], stop_bits=p["stop_bits"])
    t = run_roles(desc, ALL, {"tx": words})
    assert HU.decode(wire(t, compile_desc(desc), {"tx": "line"}), CLK, profile=profile) == (words, [])


# ---------------------------------------------------------------- PS/2
PS2 = [0x00, 0xFF, 0x1C, 0xF0]


@pytest.mark.parametrize("profile", list(HP.PROFILES))
def test_ps2_their_devices_into_our_hosts(profile):
    img = compile_desc(get("ps2").build())
    t = receive(img, [Role.P1, Role.MON], HP.waveform(PS2, profile, CLK, rng_seed=3), {"clk": "clk", "data": "data"},
                tail=200_000)
    clean(t, (0, 1), PS2)


@pytest.mark.parametrize("half", [1200, 1500, 1990])
def test_ps2_our_device_into_their_host(half):
    """The data come through. What's left is the documented limit: DATA changes `ldelay` cycles
    after CLK rises (a lane launches at most 15 after its edge), where PS/2 asks 5 µs after the
    rise and 5-25 µs before the fall; hosts sample on the fall. Until 12-04 the start bit also held
    DATA low through the whole gap, and frames came with CLK high under 50 µs; at 10 kHz (2000) its
    setup was 25.05 µs, over the 25 (the review). At exactly 2000 the start bit's high runs 2
    cycles long, 50.05 µs (ps2.py)."""
    desc = get("ps2").build(half_cycles=half)
    t = run_roles(desc, ALL, {"dev": PS2}, max_ticks=3_000_000)
    frames, viol = HP.decode(wire(t, compile_desc(desc), {"clk": "clk", "data": "data"}), CLK)
    assert frames == PS2
    assert kinds(viol) == {"DATA changed  us after CLK rise (>=  us)", "DATA changed  us before CLK fall (- us)"}


# ---------------------------------------------------------------- DMX512
@pytest.mark.parametrize("profile", list(HD.PROFILES))
def test_dmx512_their_consoles_into_our_fixtures(profile):
    rng = random.Random(2)
    packets = [[0] + [rng.randrange(256) for _ in range(8)] for _ in range(2)]
    win = dict(slots=8, first=2, count=4)
    img = compile_desc(get("dmx512").build(**win))
    t = receive(img, [Role.P1, Role.MON], HD.waveform(packets, profile, CLK, rng_seed=5), {"data": "line"}, tail=40_000)
    clean(t, (0, 1), window([v for p in packets for v in p[1:]], **win))


def test_dmx512_our_console_into_their_fixture():
    """Until 12-04 an 8-slot packet came every 584 µs; E1.11 asks 1204 µs BREAK to BREAK."""
    vals = list(range(1, 17))
    desc = get("dmx512").build(slots=8)
    t = run_roles(desc, ALL, {"ctl": vals})
    assert HD.decode(wire(t, compile_desc(desc), {"data": "line"}), CLK, limits="tx") == ([[0] + vals[:8], [0] + vals[8:]], [])


# ---------------------------------------------------------------- LIN
LIN_IDS = [0x10, 0x3C, 0x2A]
LIN_DATA = [0x5A, 0x00, 0xFF, 0x13, 0xC4, 0x7E]
BUILDS_LIN = [n for n, p in HL.PROFILES.items() if p["bitrate"] >= 8400]


@pytest.mark.parametrize("profile", list(HL.PROFILES))
def test_lin_their_buses_into_our_monitor(profile):
    """A monitor on a bus another commander and responder drive. Below about 8.4 kbit/s the
    library can't build at 40 MHz: a BREAK's 11 bits don't fit a 16-bit profile (a limit)."""
    rate = HL.PROFILES[profile]["bitrate"]
    desc = get("lin").build(bit_cycles=round(CLK / rate), data_bytes=2)
    if profile not in BUILDS_LIN:
        with pytest.raises(CompileError, match="16 bits"):
            compile_desc(desc)
        return
    frames = [{"id": i, "data": LIN_DATA[2 * k:2 * k + 2]} for k, i in enumerate(LIN_IDS)]
    t = receive(compile_desc(desc), [Role.MON], HL.waveform(frames, profile, CLK, rng_seed=9), {"lin": "line"},
                tail=30 * round(CLK / rate))
    clean(t, (0,), expect(LIN_IDS, LIN_DATA, data_bytes=2)[0])


def test_lin_our_bus_into_their_monitor():
    desc = get("lin").build(data_bytes=2)
    t = run_roles(desc, ALL, {"cmd": LIN_IDS, "resp": LIN_DATA}, max_ticks=2_000_000)
    want = [{"id": i, "data": LIN_DATA[2 * k:2 * k + 2], "checksum": "classic" if i in (0x3C, 0x3D) else "enhanced"}
            for k, i in enumerate(LIN_IDS)]
    assert HL.decode(wire(t, compile_desc(desc), {"lin": "line"}), CLK, bitrate=19200) == (want, [])


# ---------------------------------------------------------------- WS2812
WS_FRAMES = [[(0x12, 0xAB, 0x00), (0xFF, 0x55, 0x81)], [(0x00, 0x7F, 0xC3), (0x3C, 0x01, 0xEE)]]
WS_LIMITS = {   # ws2812.py's docstring: what the library's sample at 500 ns can't take
    "ws2812b_slowest": "a 0 high for 550 ns (WS2812B allows up to 550) reads as 1",
    "ws2812b_v5_fastest": "800 ns bits, under the 875 ns the receivers need",
    "sk6812_fastest": "a 1 high for 460 ns (SK6812 allows down to 450) reads as 0",
}


@pytest.mark.parametrize("profile", [pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason=WS_LIMITS[n]))
                                     if n in WS_LIMITS else n for n in HW.PROFILES])
def test_ws2812_their_controllers_into_our_leds(profile):
    img = compile_desc(get("ws2812").build(leds=2))
    t = receive(img, [Role.P1, Role.MON], HW.waveform(WS_FRAMES, profile, CLK, rng_seed=2), {"din": "din"}, tail=20_000)
    clean(t, (0, 1), [b for f in WS_FRAMES for led in f for b in led])


@pytest.mark.parametrize("part", ["ws2812", "ws2812b", "ws2812b_v5", "sk6812"])
def test_ws2812_our_controller_into_their_leds(part):
    """Every part reads the frames; WS2812B-V5 flags the 550 ns low of a 1, under its 580 ns
    (documented: a `period` of 52 meets it)."""
    desc = get("ws2812").build(leds=2)
    t = run_roles(desc, ALL, {"ctl": [b for f in WS_FRAMES for led in f for b in led]})
    frames, viol = HW.decode(wire(t, compile_desc(desc), {"din": "din"}), CLK, part=part)
    assert frames == WS_FRAMES
    assert kinds(viol) == ({"TL  ns <  ns"} if part == "ws2812b_v5" else set())


# ---------------------------------------------------------------- HD44780
HD_FRAMES = [(0, 0x30), (0, 0x30), (0, 0x30), (0, 0x20), (0, 0x28), (0, 0x0C), (0, 0x06)] + \
            [(1, ord(c)) for c in "Hi!"] + [(0, 0xC0), (1, 0x7E)]


def hd_words(frames):
    """The library's host words (and what its LCD pushes) for the instructions in `frames`."""
    out, four = [], False
    for rs, v in frames:
        out.append((rs << 8) | v if four else NIBBLE | (rs << 8) | (v & 0xF0))
        if rs == 0 and v & 0xF0 in (0x20, 0x30):
            four = v & 0xF0 == 0x20
    return out


HD_NAMES = {k: k for k in ("rs", "e", "d4", "d5", "d6", "d7")}
HD_PROFILES = [n for n in HH.PROFILES if n != "spec_slow" or os.environ.get("HELDOUT_LONG") == "1"]   # 75 ms of waits
HD_LIMITS = {   # hd44780.py's docstring: E low 800 ns between nibbles, 1.7 µs between instructions
    "fastest_5v": "the datasheet's shortest E cycle (500 ns) is too quick for the receivers",
    "fastest_3v": "the datasheet's shortest E cycle at 3 V (1 µs) is too quick for the receivers",
}


@pytest.mark.parametrize("profile", [pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason=HD_LIMITS[n]))
                                     if n in HD_LIMITS else n for n in HD_PROFILES])
def test_hd44780_their_controllers_into_our_lcds(profile):
    img = compile_desc(get("hd44780").build())
    t = receive(img, [Role.P1, Role.MON], HH.waveform(HD_FRAMES, profile, CLK, rng_seed=4), HD_NAMES, tail=200_000)
    clean(t, (0, 1), hd_words(HD_FRAMES))


def test_hd44780_our_controller_into_their_lcd():
    """With the host timing the start-up (4.1 ms after the first 0x3, 100 µs after the second),
    which the library leaves to it."""
    words = hd_words(HD_FRAMES)
    img = compile_desc(get("hd44780").build())
    s = System([EngineSpec(img, r) for r in ALL])
    for k, w in enumerate(words):
        s.host_push(0, [w], at_tick=[0, 4_200 * 40, 4_400 * 40][k] if k < 3 else (4_500 + 100 * (k - 3)) * 40)
    t = s.run(2_000_000)
    assert HH.decode(wire(t, img, HD_NAMES), CLK, supply="5v") == (HD_FRAMES, [])


# ---------------------------------------------------------------- set 2: our wire into their decoders
def library_wire(oracle, name, params, names, n=3, **dec):
    """The library in every role on its own payload; the payload and what `oracle` decodes."""
    spec = get(name)
    desc = spec.build(**params)
    pay = spec.payload(random.Random(3), n, **params)
    t = run_roles(desc, ALL, pay, max_ticks=3_000_000)
    assert all(not et.events for et in t.engines)
    return pay, oracle.decode(wire(t, compile_desc(desc), names), CLK, **dec)


@pytest.mark.parametrize("mode", [0, 1, 2, 3])
def test_spi_our_bus_into_their_decoder(mode):
    """The bytes both ways, in every mode. Against the 25LC256's 50 ns output valid time our
    peripheral's MISO is late, 75-100 ns after the shifting edge (EDGE_LAT and `ldelay` at 40 MHz):
    a limit that keeps it to SCKs of about 4 MHz and slower."""
    params = dict(half_cycles=10, cpol=mode >> 1, cpha=mode & 1, words=2)
    pay, (frames, viol) = library_wire(HS, "spi", params, {"cs": "cs", "sclk": "sck", "mosi": "mosi", "miso": "miso"}, mode=mode)
    mosi = [w for k, w in enumerate(pay["ctl"]) if k % 3]   # each frame: a token, then its 2 bytes
    assert [b for f in frames for b in f["mosi"]] == mosi and [b for f in frames for b in f["miso"]] == pay["per"]
    allowed = {"MISO changed  ns after the shifting edge > t_v  ns", "mode  is not supported by the part (modes (, ))"}
    assert kinds(viol) <= allowed


def test_i2c_our_bus_into_their_decoder_at_100k():
    pay, (frames, viol) = library_wire(HI, "i2c", dict(half_cycles=200, data_bytes=2), {"sda": "sda", "scl": "scl"}, mode="standard")
    assert [b for t in frames for seg in t for b in seg["data"]] == [w for k, w in enumerate(pay["ctl"]) if k % 3] and not viol


def test_i2c_our_bus_into_their_decoder_at_385k():
    """Fast mode as fast as equal halves allow: a low of 1.3 µs (`half_cycles` 52)."""
    _, (frames, viol) = library_wire(HI, "i2c", dict(half_cycles=52, data_bytes=2), {"sda": "sda", "scl": "scl"}, mode="fast")
    assert len(frames) == 3 and not viol


def test_i2c_our_bus_into_their_decoder_at_400k():
    """The documented limit: SCL's halves are equal, so at 400 kHz its low and the bus-free time
    are 1.25 µs, under fast mode's 1.3; the data still come through."""
    pay, (frames, viol) = library_wire(HI, "i2c", dict(half_cycles=50, data_bytes=2), {"sda": "sda", "scl": "scl"}, mode="fast")
    assert [b for t in frames for seg in t for b in seg["data"]] == [w for k, w in enumerate(pay["ctl"]) if k % 3]
    assert kinds(viol) == {"SCL LOW  ns < t_low  ns", "bus free time  ns < t_buf  ns"}


def test_jtag_our_bus_into_their_decoder():
    pay, (frames, viol) = library_wire(HJ, "jtag", {}, {"tck": "tck", "tms": "tms", "tdi": "tdi", "tdo": "tdo"})
    scans = [f for f in frames if f["op"] == "dr"]
    assert len(scans) == 3 and all(f["len"] == 32 and f["tdo"] == get("jtag").defaults["idcode"] for f in scans)
    assert not viol


@pytest.mark.parametrize("op", ["read", "write"])
def test_mdio_our_bus_into_their_decoder(op):
    """Frames right both ways; a read's PHY changes MDIO after MDC falls, not within 300 ns of its
    rise (documented in mdio.py)."""
    pay, (frames, viol) = library_wire(HM, "mdio", dict(op=op), {"mdc": "mdc", "mdio": "mdio"})
    assert [f["regad"] for f in frames] == [w & 0x1F for w in pay["sta"] if w >> 12 == 1] and all(f["phyad"] == 1 for f in frames)
    assert kinds(viol) == ({"PHY-driven MDIO changed  ns after MDC rose >  ns"} if op == "read" else set())


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="in a read slot our controller lets go at 3 µs and our device pulls its 0 at "
                                       "3.5 µs: the 0.5 µs high between them reads as two slots to a spec observer")
def test_onewire_our_bus_into_their_decoder():
    pay, (frames, viol) = library_wire(HO, "onewire", {}, {"dq": "dq"})
    assert [f["rom"] for f in frames] == [bytes(default_rom())] * 3
    assert not viol
