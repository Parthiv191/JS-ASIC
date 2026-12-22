"""The held-out round (12-04): the library against oracles written apart from it.

`tests/heldout/` holds senders and decoders for the library's protocols, written by agents that
saw only the public standards, datasheets and real drivers' sources, never this repository
(heldout/README.md). Three directions, at the 40 MHz sign-off clock:
- **their wire into our receivers:** an oracle's waveform for a named sender (the spec's fastest
  and slowest, real chips and libraries), with jitter, forced onto the line; the library's
  receiving roles run alone on it and must push exactly the data, with nothing logged;
- **our wire into their decoders:** the library in every role, and its wire must decode to the
  data with no spec violation, or only the ones its module documents;
- **their controllers into our targets** (set 2, 12-05): an oracle's controller drive for a named
  controller forced onto the lines, the library's target and a monitor alone on them, and the
  wire they share decoded by the oracle: the target's answers must come out right, and both must
  push what the controller sent. This checks a target at other controllers' timing: the
  compiler checks it only at the timing its description names, which our own controller keeps
  (half periods of `half_cycles`, a CS lead of one, MDIO frames back to back), and the library
  builds at slower rates than the protocols allow (MDIO at 800 kHz, Clause 22 up to 2.5 MHz).
  The last tests turn that round: at the compiler's own limits, their controllers check the
  timing rules (isa §6), which hold and are exact for clocked edges at the worse parity of our
  clock, and lean on our controller's own pace for one wait (SPI's CS high).

What the round found is fixed in the library (UART's second stop bit, PS/2's start bit and its
wait before sending, DMX512's BREAK to BREAK, the MDIO PHY too slow for a 2.5 MHz MAC) and the
model (a run stopped before the last forced low ended). What it confirmed as documented limits
is pinned here as such, so a fix shows up too: `xfail(strict=True)` where the library can't take
a sender, and the exact set of violations where its wire breaks a rule on purpose or for a known
reason.
"""
import functools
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
import nec as HN  # noqa: E402
import onewire as HO  # noqa: E402
import ps2 as HP  # noqa: E402
import spi as HS  # noqa: E402
import uart as HU  # noqa: E402
import wiegand as HG  # noqa: E402
import ws2812 as HW  # noqa: E402

from emu.compiler import CompileError, compile_desc  # noqa: E402
from emu.isa import Role  # noqa: E402
from emu.model.system import EngineSpec, Glitch, System  # noqa: E402
from emu.protocols import get, run_roles  # noqa: E402
from emu.protocols.dmx512 import window  # noqa: E402
from emu.protocols.hd44780 import NIBBLE  # noqa: E402
from emu.protocols.i2c_reg import values_for  # noqa: E402
from emu.protocols.lin import expect  # noqa: E402
from emu.protocols.mdio import header as mdio_header  # noqa: E402
from emu.protocols.nec import REPEAT as NEC_REPEAT, build as nec_build  # noqa: E402
from emu.protocols.onewire import default_rom  # noqa: E402
from emu.protocols.uart import parity_ok  # noqa: E402
from emu.protocols.wiegand import build as wiegand_build, frame_words  # noqa: E402

from descs import shortest  # noqa: E402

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
    `start` (after the start-up drives), shifted to begin at 0. A wire starts released (1), or low
    where a forced low starts at tick 0."""
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    out = {}
    for hname, lname in names.items():
        edges = trace.wire_edges[idx[lname]]
        low = any(g.wire == idx[lname] and g.start == 0 and g.value == 0 for g in trace.glitches)
        level = (0 if low else 1) ^ (sum(1 for t in edges if t <= start) & 1)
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


# ---------------------------------------------------------------- set 2: their controllers into our targets
TARGET = (Role.P1, Role.MON)   # every set-2 library protocol has its controller as P0


def serve(oracle, frames, profile, desc, names, host=(), tail=40_000, **dec):
    """An oracle's controller drive for `frames` (Z read as released) forced onto the library's
    lines from OFFSET, the library's target (P1, pushed `host`) and a monitor alone on them; the
    trace and what the oracle decodes off the wire they share."""
    drv = oracle.drives(frames, profile, CLK)["controller"]
    waves = {k: [(t, 1 if lv < 0 else lv) for t, lv in ch] for k, ch in drv.items()}
    img = compile_desc(desc)
    end = max(c[-1][0] for c in waves.values()) + OFFSET
    s = System([EngineSpec(img, r) for r in TARGET], glitches=glitches(waves, img, names, 10 * end + tail))
    s.host_push(0, list(host))
    t = s.run(end + tail)
    return t, oracle.decode(wire(t, img, names, OFFSET), CLK, **dec)


def pushed(t):
    """What the target and the monitor pushed; neither logged anything."""
    for et in t.engines:
        assert not et.events, f"{et.name}: {et.events}"
    return [et.rx for et in t.engines]


SPI_NAMES = {"cs": "cs", "sclk": "sck", "mosi": "mosi", "miso": "miso"}
SPI_LATE = "MISO changed  ns after the shifting edge > t_v  ns"   # spi.py's documented limit
SPI_MODE = "mode  is not supported by the part (modes (, ))"     # the 25LC256 has modes 0 and 3
SPI_LIMITS = {   # spi.py's docstring
    "25lc256_5v_fastest": "SCK halves of 50 ns: MISO changes 75-100 ns after the shifting edge",
    "25lc256_2v5_fastest": "a CS lead of 100 ns and CS high for 50 ns: the peripheral needs 200 (or 100) and 150; "
                           "and in modes 0 and 2, SCK halves of 100 ns, which MISO's 75-100 ns doesn't fit",
    "25lc256_1v8_fastest": "a CS lead of 150 ns and CS high for 50 ns: the peripheral needs 200 (or 100) and 150",
}


def spi_run(profile, mode, n=3, words=2, desc=None, **timing):
    """Their controller on our peripheral (`desc`, or the library's at a half period of 10), `n`
    CS frames of `words` bytes each way: whether the wire decodes to the frames, whether both
    pushed (MISO << 8) | MOSI per byte, the trace and the violations."""
    rng = random.Random(5 + mode)
    p = dict(HS.PROFILES[profile], **timing)
    mosi = [bytes(rng.randrange(256) for _ in range(words)) for _ in range(n)]
    miso = [bytes(rng.randrange(256) for _ in range(words)) for _ in range(n)]
    frames = [{"mosi": a, "miso": b, "mode": mode} for a, b in zip(mosi, miso)]
    desc = desc or get("spi").build(half_cycles=10, cpol=mode >> 1, cpha=mode & 1, words=words)
    t, (got, viol) = serve(HS, frames, p, desc, SPI_NAMES, host=b"".join(miso), mode=mode, limits=p["limits"])
    want = [(b << 8) | a for x, y in zip(mosi, miso) for a, b in zip(x, y)]
    return got == HS.canonical(frames), [et.rx for et in t.engines] == [want, want], t, viol


# w25q64jv_50mhz isn't here: its 10 ns SCK halves need finer ticks than a 40 MHz clock's
@pytest.mark.parametrize("mode", [0, 1, 2, 3])
@pytest.mark.parametrize("profile", [pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError,
                                                                              reason=SPI_LIMITS[n]))
                                     if n in SPI_LIMITS else n for n in HS.PROFILES if n != "w25q64jv_50mhz"])
def test_spi_their_controllers_into_our_peripheral(profile, mode):
    """Our peripheral answers with its host's bytes and pushes what the controller sent, as does a
    monitor; the decoder flags only MISO late against the part's 50 ns output valid time."""
    frames_ok, rx_ok, t, viol = spi_run(profile, mode)
    pushed(t)
    assert frames_ok and rx_ok
    assert kinds(viol) <= {SPI_LATE, SPI_MODE}


@pytest.mark.parametrize("mode, lead", [(0, 200), (1, 100), (2, 200), (3, 100)])
def test_spi_peripheral_cs_timing(mode, lead):
    """The CS times our peripheral needs, found with this oracle (spi.py's docstring): from CS's
    fall to the first SCK edge, 200 ns in modes 0 and 2 (the first bit is out before that edge)
    and 100 ns in 1 and 3, after CS high for 150 ns (it leaves a frame on CS's rise). 25 ns less
    of either breaks a frame. The 25LC256's fastest SCK at 1.8 V (334 ns periods: 7-tick halves at
    40 MHz). The edges fall on cycle boundaries here; an asynchronous CS can need a cycle more."""
    ok = lambda **kw: all(spi_run("25lc256_1v8_fastest", mode, **kw)[:2])  # noqa: E731
    assert ok(t_lead=lead, t_idle=150)
    assert not ok(t_lead=lead - 25, t_idle=150)
    assert not ok(t_lead=lead, t_idle=125)


@pytest.mark.parametrize("profile", list(HI.PROFILES))
def test_i2c_their_controllers_into_our_target(profile):
    """Writes: our target ACKs its address and every byte and pushes the bytes, as does a monitor.
    Fast mode at its fastest too, whose SCL halves (1.3 and 1.2 µs) aren't equal."""
    rng = random.Random(6)
    data = [bytes(rng.randrange(256) for _ in range(2)) for _ in range(2)]
    frames = [[{"addr": 0x5A, "read": False, "data": d}] for d in data]
    t, (got, viol) = serve(HI, frames, profile, get("i2c").build(half_cycles=200, data_bytes=2),
                           {"sda": "sda", "scl": "scl"}, mode=HI.PROFILES[profile]["mode"])
    assert got == HI.canonical(frames) and not viol
    assert pushed(t) == [list(b"".join(data))] * 2


@pytest.mark.parametrize("profile", list(HI.PROFILES))
def test_i2c_reg_their_controllers_into_our_target(profile):
    """Register reads with a repeated START: our target serves its values and takes the
    controller's NACK on the last byte; it pushes the register number, a monitor the number and
    the bytes."""
    regs, vals = [0x0F, 0x75], values_for(2)
    frames = [[{"addr": 0x5A, "read": False, "data": bytes([r])}, {"addr": 0x5A, "read": True, "data": bytes(vals)}]
              for r in regs]
    t, (got, viol) = serve(HI, frames, profile, get("i2c_reg").build(half_cycles=200, data_bytes=2),
                           {"sda": "sda", "scl": "scl"}, mode=HI.PROFILES[profile]["mode"])
    assert got == HI.canonical(frames) and not viol
    assert pushed(t) == [regs, [w for r in regs for w in [r] + vals]]


ONEWIRE_LIMITS = {   # onewire.py's docstring
    "spec_fastest": "slots 61 µs apart: the device and a monitor follow 64 µs and more",
    "arduino_onewire": "the controller lets go 3 µs into a read slot and our device pulls its 0 at 3.5 µs: the "
                       "0.5 µs high reads as two slots to a spec observer (the Arduino itself, sampling at 13 µs, "
                       "reads the bit right)",
    "spec_slowest": "the controller holds a read slot low for 13 µs, past a monitor's sample at 12.5 µs",
}


@functools.lru_cache(maxsize=None)
def onewire_run(profile):
    """Read ROM from their controller: the transactions, the ROM, whether the wire decodes to them
    with no violation, and what the device and a monitor pushed."""
    rom = bytes(default_rom())
    n = 1 if profile == "spec_slowest" else 2   # its slots are up to 400 µs: one transaction
    frames = [{"presence": True, "rom_cmd": 0x33, "rom": rom, "data": b"", "dirs": ""}] * n
    t, (got, viol) = serve(HO, frames, profile, get("onewire").build(), {"dq": "dq"})
    return n, rom, got == HO.canonical(frames) and not viol, [et.rx for et in t.engines], [et.events for et in t.engines]


def onewire_xfail(names):
    return [pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError, reason=ONEWIRE_LIMITS[n]))
            if n in names else n for n in HO.PROFILES]


@pytest.mark.parametrize("profile", onewire_xfail(("spec_fastest", "arduino_onewire")))
def test_onewire_their_controllers_into_our_device(profile):
    """Read ROM: our device answers the reset and sends its ROM, and pushes the command."""
    n, _, ok, (dev, _), (events, _) = onewire_run(profile)
    assert ok and dev == [0x33] * n and not events


@pytest.mark.parametrize("profile", onewire_xfail(("spec_fastest", "spec_slowest")))
def test_onewire_their_controllers_past_our_monitor(profile):
    """A monitor on the same wire pushes the command and the ROM."""
    n, rom, _, (_, mon), (_, events) = onewire_run(profile)
    assert mon == ([0x33] + list(rom)) * n and not events


JTAG_NAMES = {"tck": "tck", "tms": "tms", "tdi": "tdi", "tdo": "tdo"}


def jtag_run(profile, n=2, desc=None, **timing):
    """IDCODE reads after a Test-Logic-Reset from their controller (on `desc`, or the library's
    target): whether the wire decodes to them with no violation, the target pushed the TDI bits
    and a monitor the IDCODE."""
    rng = random.Random(8)
    idcode = get("jtag").defaults["idcode"]
    tdis = [rng.randrange(1 << 32) for _ in range(n)]
    frames = [f for x in tdis for f in ({"op": "reset"}, {"op": "dr", "len": 32, "tdi": x, "tdo": idcode})]
    t, (got, viol) = serve(HJ, frames, dict(HJ.PROFILES[profile], **timing), desc or get("jtag").build(),
                           JTAG_NAMES)
    tdi_words = [w for x in tdis for w in (x & 0xFFFF, x >> 16)]
    return got == HJ.canonical(frames) and not viol and pushed(t) == [tdi_words, [idcode & 0xFFFF, idcode >> 16] * n]


# ftdi_mpsse_30mhz isn't here: its 17 ns TCK halves need finer ticks than a 40 MHz clock's
@pytest.mark.parametrize("profile", [
    pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError,
                                            reason="TCK at 1 MHz: the target serves up to 909 kHz"))
    if n == "adapter_1mhz" else n for n in HJ.PROFILES
    if n != "ftdi_mpsse_30mhz" and (n != "static_slowest_1khz" or os.environ.get("HELDOUT_LONG") == "1")])  # 1 kHz: 45 s
def test_jtag_their_controllers_into_our_target(profile):
    """An IDCODE read after a Test-Logic-Reset: our target shifts the IDCODE out and pushes the
    TDI bits; a monitor pushes the IDCODE."""
    assert jtag_run(profile)


def test_jtag_target_tck_limit():
    """The fastest TCK our target serves, found with this oracle (jtag.py's docstring): halves of
    550 ns, 22 cycles at 40 MHz (909 kHz). Its work between XFERs, which it starts after TCK's
    fall, fits one half period; the compiler, which checks a free-running TCK at the description's
    half period with 2% drift, accepts halves of 23 cycles."""
    assert jtag_run("adapter_1mhz", n=1, t_period=1100, t_high=550, t_low=550)
    assert not jtag_run("adapter_1mhz", n=1, t_period=1050, t_high=525, t_low=525)


MDIO_LATE = "PHY-driven MDIO changed  ns after MDC rose >  ns"   # mdio.py's documented limit


@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("profile", [
    pytest.param(n, marks=pytest.mark.xfail(strict=True, raises=AssertionError,
                                            reason="an MDC clock between frames, which the PHY counts as the next "
                                                   "frame's (it counts 64 rises to a frame)"))
    if n == "slow_10khz" else n for n in HM.PROFILES])
def test_mdio_their_stas_into_our_phy(profile, op):
    """Our PHY answers reads at Clause 22's 2.5 MHz (spec_edges: a 160 ns high and a 240 ns low)
    and at Linux's bit-banged 2 MHz, and takes writes; it pushes the header (and a write's data),
    a monitor the header and the data. Linux's extra clock after a write goes uncounted only
    because it comes while the PHY finishes the frame (mdio.py's docstring)."""
    regs = [29, 3, 17][:2 if profile == "slow_10khz" else 3]   # 6 ms frames: two will do
    value = get("mdio").defaults["value"]
    data = ([value] * 3 if op == "read" else [0xA55A, 0x0001, 0xFFFE])[:len(regs)]
    frames = [{"op": op, "phyad": 1, "regad": r, "data": v} for r, v in zip(regs, data)]
    t, (got, viol) = serve(HM, frames, profile, get("mdio").build(op=op), {"mdc": "mdc", "mdio": "mdio"})
    assert got == HM.canonical(frames)
    assert kinds(viol) <= ({MDIO_LATE} if op == "read" else set())
    heads = [mdio_header(op, 1, r) for r in regs]
    both = [w for h, v in zip(heads, data) for w in (h, v)]
    assert pushed(t) == [heads if op == "read" else both, both]


@pytest.mark.parametrize("op, rest", [("read", 250), ("write", 200)])
def test_mdio_phy_at_2_5_mhz(op, rest):
    """What our PHY needs of a free-running MDC (mdio.py's docstring): a low half of 8 cycles,
    200 ns at 40 MHz, so 2.5 MHz with even halves and no margin (7 cycles fail, and so does the
    160 ns low Clause 22 allows with a 240 ns high), and MDC low from a frame's last fall to the
    next frame's first rise for 450 ns after a read and 400 after a write (a low half and a rest
    of 250 or 200 ns here), for the pushes at a frame's end; 25 ns less fails."""
    def ok(low, high, gap):
        p = dict(HM.PROFILES["spec_fastest"], t_low=low, t_high=high, t_high_rd=high, t_sta=min(low, high) // 2,
                 t_gap=gap)
        regs = [29, 3, 17]
        data = [get("mdio").defaults["value"]] * 3 if op == "read" else [0xA55A, 0x0001, 0xFFFE]
        frames = [{"op": op, "phyad": 1, "regad": r, "data": v} for r, v in zip(regs, data)]
        t, (got, _) = serve(HM, frames, p, get("mdio").build(op=op), {"mdc": "mdc", "mdio": "mdio"})
        heads = [mdio_header(op, 1, r) for r in regs]
        both = [w for h, v in zip(heads, data) for w in (h, v)]
        return got == HM.canonical(frames) and [et.rx for et in t.engines] == [heads if op == "read" else both, both] \
            and not any(et.events for et in t.engines)
    assert ok(200, 200, rest) and ok(240, 160, rest)
    assert not ok(175, 225, rest) and not ok(160, 240, rest) and not ok(200, 200, rest - 25)


# ---------------------------------------------------------------- the compiler's limits against their controllers
def shortest_half(name, **params):
    """The shortest half period the compiler accepts for `name` with no drift (0 ppm)."""
    return shortest(lambda h: get(name).build(half_cycles=h, tolerance_ppm=0, **params), 2, 120, f"half period for {name}")


def ns(cycles):
    return cycles * 1_000_000_000 // CLK


def their_spi(desc, mode, h, high=None):
    """Their controller with SCK halves, CS lead and lag all h cycles, and CS high `high` (h)."""
    t = ns(h)
    return all(spi_run("25lc256_1v8_fastest", mode, desc=desc, t_period=2 * t, t_high=t, t_low=t, t_lead=t,
                       t_idle=ns(high or h), t_lag=t, t_tgt_out=10, t_tgt_dis=10)[:2])


def their_jtag(desc, h):
    return jtag_run("adapter_1mhz", n=1, desc=desc, t_period=2 * ns(h), t_high=ns(h), t_low=ns(h))


def their_mdio(desc, op, h):
    """Their STA with MDC halves of h cycles, frames back to back, as this library's STA."""
    p = dict(HM.PROFILES["spec_fastest"], t_low=ns(h), t_high=ns(h), t_high_rd=ns(h), t_sta=ns(h) // 2, t_gap=0)
    regs = [29, 3, 17]
    data = [get("mdio").defaults["value"]] * 3 if op == "read" else [0xA55A, 0x0001, 0xFFFE]
    frames = [{"op": op, "phyad": 1, "regad": r, "data": v} for r, v in zip(regs, data)]
    t, (got, _) = serve(HM, frames, p, desc, {"mdc": "mdc", "mdio": "mdio"})
    heads = [mdio_header(op, 1, r) for r in regs]
    both = [w for a, b in zip(heads, data) for w in (a, b)]
    return got == HM.canonical(frames) and [et.rx for et in t.engines] == [heads if op == "read" else both, both] \
        and not any(et.events for et in t.engines)


def their_i2c(desc, name, h):
    """Their controller with SCL halves and every START, STOP and bus-free time h cycles."""
    t = ns(h)
    p = dict(mode="fast", t_low=t, t_high=t, t_hd_sta=t, t_su_sta=t, t_su_sto=t, t_buf=t, t_dat=0, t_tgt_dat=300)
    if name == "i2c":
        frames = [[{"addr": 0x5A, "read": False, "data": bytes(d)}] for d in ([0x12, 0x34], [0xA5, 0x0F])]
        want = [[0x12, 0x34, 0xA5, 0x0F]] * 2
    else:
        vals = values_for(2)
        frames = [[{"addr": 0x5A, "read": False, "data": bytes([r])}, {"addr": 0x5A, "read": True, "data": bytes(vals)}]
                  for r in (0x0F, 0x75)]
        want = [[0x0F, 0x75], [0x0F] + vals + [0x75] + vals]
    t, (got, _) = serve(HI, frames, p, desc, {"sda": "sda", "scl": "scl"})
    return got == HI.canonical(frames) and [et.rx for et in t.engines] == want and not any(et.events for et in t.engines)


LIMITS = [   # (name, build parameters, their controller at h cycles on the target `desc`)
    ("spi", dict(cpol=0, cpha=0, words=2), lambda desc, h: their_spi(desc, 0, h)),
    ("spi", dict(cpol=1, cpha=0, words=2), lambda desc, h: their_spi(desc, 2, h)),
    ("jtag", {}, their_jtag),
    ("mdio", dict(op="read"), lambda desc, h: their_mdio(desc, "read", h)),
    ("mdio", dict(op="write"), lambda desc, h: their_mdio(desc, "write", h)),
    ("i2c_reg", dict(data_bytes=2), lambda desc, h: their_i2c(desc, "i2c_reg", h)),
    ("i2c", dict(data_bytes=2), lambda desc, h: their_i2c(desc, "i2c", h)),
]


def at_both_phases(monkeypatch, run):
    """`run()` with their controller starting on each parity of our clock: engines issue on
    2-cycle slots, and a real controller, free of our clock, meets both."""
    got = []
    for offset in (OFFSET, OFFSET + 1):
        monkeypatch.setitem(globals(), "OFFSET", offset)
        got.append(run())
    return got


@pytest.mark.parametrize("name, params, served", LIMITS,
                         ids=[f"{n}-{'-'.join(map(str, p.values()))}" if p else n for n, p, _ in LIMITS])
def test_the_compilers_limit_is_what_their_controller_gets(name, params, served, monkeypatch):
    """A cross-check of the timing rules (isa §6) against controllers written apart from them. The
    target is built at the shortest half period h the compiler accepts with no drift. Their
    controller, with every interval h cycles long (and frames back to back), is served right on
    either parity of our clock; a cycle faster, it isn't on one of them at least. So the rules
    hold for any controller at the description's timing, and are exact there (at h - 1 some
    targets are served on one parity, which a controller can't choose). Modes 1 and 3 of SPI are
    the exception, below."""
    h = shortest_half(name, **params)
    desc = get(name).build(half_cycles=h, tolerance_ppm=0, **params)
    assert at_both_phases(monkeypatch, lambda: served(desc, h)) == [True, True]
    assert not all(at_both_phases(monkeypatch, lambda: served(desc, h - 1)))


@pytest.mark.parametrize("mode", [1, 3])
def test_spi_modes_1_and_3_lean_on_our_controllers_cs_high(mode, monkeypatch):
    """Where the rules lean on our own controller. A COND's event comes at its nominal time or,
    if the owner's own instructions before it take longer, then (isa §6 T5-watch): our SPI
    controller holds CS high for 8 cycles between frames, as it takes a frame token there, where
    the description names a half period. At the 4-cycle half period the compiler accepts for
    modes 1 and 3 with no drift, their controller with CS high for those 4 cycles loses frames,
    and with our 8 it doesn't, on either parity of our clock: the peripheral needs 6 (spi.py's
    docstring). Clocked edges get no such credit: the compiler takes them a half period apart
    whatever the clock owner does, which the cross-check above confirms."""
    params = dict(cpol=mode >> 1, cpha=mode & 1, words=2)
    h = shortest_half("spi", **params)
    assert h == 4
    desc = get("spi").build(half_cycles=h, tolerance_ppm=0, **params)
    assert at_both_phases(monkeypatch, lambda: their_spi(desc, mode, h, high=8)) == [True, True]
    assert at_both_phases(monkeypatch, lambda: their_spi(desc, mode, h, high=4)) == [False, False]


# ---------------------------------------------------------------- Wiegand (set 3, 12-21)
# Polling receivers never go idle, so every run goes to its tick limit: one sender profile each
# way keeps the time down (about 40 s each). The 1 ms reader with jitter passes too (100 s).
WIEGAND = [(17, 4242), (200, 65535)]
WIEGAND_WORDS = [w for f, c in WIEGAND for w in frame_words(f << 16 | c)]


def test_wiegand_their_fastest_reader_into_our_panels():
    """SIA AC-01's fastest legal reader (20 µs pulses every 200 µs) into the library's panel and
    monitor at its defaults (a 25 ms timeout): both frames, H10301 parity right, nothing short."""
    img = compile_desc(wiegand_build())
    frames = [HG.h10301(f, c) for f, c in WIEGAND]
    t = receive(img, [Role.P1, Role.MON], HG.waveform(frames, "spec_fast", CLK, rng_seed=3), {"d0": "d0", "d1": "d1"},
                tail=1_200_000)
    clean(t, (0, 1), WIEGAND_WORDS)


def test_wiegand_our_reader_into_their_panel():
    """The library's reader at 50 µs pulses every 200 µs, its frames a resync gap apart (past the
    25 ms end of frame their decoder takes): two H10301 frames, no violation."""
    desc = wiegand_build(pulse_cycles=2000, interval_cycles=8000)
    t = run_roles(desc, ALL, {"reader": WIEGAND_WORDS}, max_ticks=2_700_000)
    assert [e.rx for e in t.engines[1:]] == [WIEGAND_WORDS] * 2
    frames, viol = HG.decode(wire(t, compile_desc(desc), {"d0": "d0", "d1": "d1"}), CLK)
    assert (frames, viol) == ([HG.h10301(f, c) for f, c in WIEGAND], [])
    assert all(HG.parse_h10301(b) == (f, c, True) for b, (f, c) in zip(frames, WIEGAND))


# ---------------------------------------------------------------- NEC IR (set 3, 12-21)
# At NEC's own 562.5 µs unit (22500 cycles) a code is about 2.7 M ticks, so each case sends one
# code and a repeat code (about 50 s each on the model)
NEC_CODES = [{"address": 0x04, "command": 0x08}, "REPEAT"]
NEC_WORDS = [0x04, 0x08, 0, NEC_REPEAT]


NEC_LONG = os.environ.get("HELDOUT_LONG") == "1"


@pytest.mark.parametrize("profile", ["nec_nominal"] + (["tsop_shortened", "spec_slow"] if NEC_LONG else []))
def test_nec_their_remotes_into_our_receivers(profile):
    """Their remotes (NEC's timings; with HELDOUT_LONG=1 also a receiver module's bursts 120 µs
    short and NEC 10 % slow) into the library's rx and monitor at the real unit. IRremote's 560 µs
    sender and bursts 120 µs long pass too (12-21, left out for time: about 50 s each)."""
    img = compile_desc(nec_build())
    t = receive(img, [Role.P1, Role.MON], HN.waveform(NEC_CODES, profile, CLK, rng_seed=3), {"ir": "ir"},
                tail=3_000_000)
    clean(t, (0, 1), NEC_WORDS)


@pytest.mark.xfail(strict=True, reason="documented limit (nec.py): a repeat code's burst must span the sample "
                                       "4.5 units after its fall, which a remote 10 % fast, with jitter, misses")
def test_nec_a_repeat_code_10_percent_fast():
    """NEC 10 % fast (their `spec_fast`): its codes decode (12-21), its repeat code doesn't."""
    img = compile_desc(nec_build())
    t = receive(img, [Role.P1, Role.MON], HN.waveform(["REPEAT"], "spec_fast", CLK, rng_seed=3), {"ir": "ir"},
                tail=1_000_000)
    clean(t, (0, 1), [0, NEC_REPEAT])


@pytest.mark.skipif(not NEC_LONG, reason="75 s: HELDOUT_LONG=1 (test_nec.py's wire test checks every edge)")
def test_nec_our_remote_into_their_receiver():
    """The library's remote at the real unit: a code and a repeat code, decoded with no violation
    (the repeat comes 2 + gap_units units after the code, inside their 1.25 × 108 ms)."""
    desc = nec_build()
    t = run_roles(desc, ALL, {"tx": NEC_WORDS}, max_ticks=8_000_000)
    assert [e.rx for e in t.engines[1:]] == [NEC_WORDS] * 2
    assert HN.decode(wire(t, compile_desc(desc), {"ir": "ir"}), CLK) == (NEC_CODES, [])
