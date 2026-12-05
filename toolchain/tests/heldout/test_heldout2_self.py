"""Self-tests for the held-out protocol oracles: round trips for every profile, and every
decoder check firing on a planted violation."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import i2c  # noqa: E402
import jtag  # noqa: E402
import mdio  # noqa: E402
import onewire  # noqa: E402
import spi  # noqa: E402

MODS = [spi, i2c, onewire, jtag, mdio]
SEEDS = [None, 1, 2]


# ---------------------------------------------------------------- helpers

def renorm(ch):
    out = [ch[0]]
    for t, v in sorted(ch[1:], key=lambda e: e[0]):
        if v != out[-1][1]:
            out.append((t, v))
    return out


def move(edges, line, old_tick, new_tick):
    ch = list(edges[line])
    i = next(i for i, (t, _) in enumerate(ch) if i > 0 and t == old_tick)
    ch[i] = (new_tick, ch[i][1])
    return {**edges, line: renorm(ch)}


def cut(edges, tick):
    """Drop every change after tick."""
    return {k: [e for i, e in enumerate(v) if i == 0 or e[0] <= tick] for k, v in edges.items()}


def has(viol, text):
    return any(text in m for _, m in viol)


def check_wire(w):
    for line, e in w.items():
        assert e[0][0] == 0, line
        for (a, va), (b, vb) in zip(e, e[1:]):
            assert b > a and va != vb, line
        assert all(v in (0, 1) for _, v in e), line


# ---------------------------------------------------------------- interface

@pytest.mark.parametrize("mod", MODS, ids=lambda m: m.__name__)
def test_interface(mod):
    assert isinstance(mod.SOURCES, list) and mod.SOURCES
    assert all(isinstance(s, str) and s for s in mod.SOURCES)
    assert len(mod.PROFILES) >= 3
    for name, prof in mod.PROFILES.items():
        for k, v in prof.items():
            if k in ("limits", "mode"):
                continue
            assert isinstance(v, int) and not isinstance(v, bool), (name, k)
    for fn in ("waveform", "drives", "decode", "combine", "canonical"):
        assert callable(getattr(mod, fn))


# ---------------------------------------------------------------- SPI

SPI_FRAMES = [{"mosi": b"\x03\x00\x10\xa5", "miso": b"\xff\x12\x34\x5a", "mode": m,
               "lsb_first": lsb} for m in range(4) for lsb in (False, True)]
SPI_FRAMES.append({"mosi": b"", "miso": b"", "mode": 0, "lsb_first": False})


def spi_rt(frames, profile, hz, seed=None, limits=None):
    lim = dict(spi.LIMITS[limits or spi.PROFILES[profile]["limits"]])
    lim["modes"] = (0, 1, 2, 3)
    w = spi.waveform(frames, profile, hz, seed)
    return w, spi.decode(w, hz, mode=[f["mode"] for f in frames],
                         lsb_first=[f["lsb_first"] for f in frames], limits=lim)


@pytest.mark.parametrize("profile", list(spi.PROFILES))
@pytest.mark.parametrize("seed", SEEDS)
def test_spi_round_trip(profile, seed):
    hz = 1_000_000_000
    w, (fr, v) = spi_rt(SPI_FRAMES, profile, hz, seed)
    check_wire(w)
    assert fr == spi.canonical(SPI_FRAMES)
    assert v == []
    assert spi.combine(spi.drives(SPI_FRAMES, profile, hz, seed)) == w


def test_spi_default_decode_and_coarse_clock():
    fr = [{"mosi": b"\x9f", "miso": b"\x00"}]
    w = spi.waveform(fr, "25lc256_5v_fastest", 200_000_000)
    assert spi.decode(w, 200_000_000) == (spi.canonical(fr), [])
    with pytest.raises(ValueError):
        spi.waveform(fr, "w25q64jv_50mhz", 100_000_000)


def spi_prof(**kw):
    p = dict(spi.PROFILES["25lc256_5v_fastest"])
    p.update(kw)
    return p


@pytest.mark.parametrize("kw,text", [
    ({"t_lead": 30}, "CS lead"),
    ({"t_lag": 60}, "CS lag"),
    ({"t_idle": 30}, "CS high for"),
    ({"t_high": 40, "t_low": 60}, "SCLK high"),
    ({"t_high": 60, "t_low": 40}, "SCLK low"),
    ({"t_mosi": 45}, "MOSI setup"),
])
def test_spi_timing_checks(kw, text):
    hz = 1_000_000_000
    fr = [{"mosi": b"\x55\xaa"}, {"mosi": b"\x0f"}]
    w = spi.waveform(fr, spi_prof(**kw), hz)
    _, v = spi.decode(w, hz)
    assert has(v, text), v


def test_spi_period_check():
    hz = 1_000_000_000
    p = dict(spi.PROFILES["w25q64jv_50mhz"], t_high=9, t_low=9, t_period=18, t_tgt_out=5)
    _, v = spi.decode(spi.waveform([{"mosi": b"\x00"}], p, hz), hz, limits="w25q64jv_03h")
    assert has(v, "SCLK period"), v


def test_spi_mosi_hold_and_miso_checks():
    hz = 1_000_000_000
    fr = [{"mosi": b"\x55", "miso": b"\x55"}]
    w = spi.waveform(fr, "25lc256_5v_fastest", hz)
    s = next(t for t, v in w["sclk"][1:] if v == 1)  # first sampling edge (mode 0)
    nxt = next(t for t, _ in w["mosi"][1:] if t > s)
    _, v = spi.decode(move(w, "mosi", nxt, s + 5), hz)
    assert has(v, "MOSI hold"), v
    nxt = next(t for t, _ in w["miso"][1:] if t > s)
    s2 = next(t for t, v in w["sclk"][1:] if v == 1 and t > nxt)
    _, v = spi.decode(move(w, "miso", nxt, s2), hz)
    assert has(v, "MISO changed at a sampling edge"), v
    w = spi.waveform(fr, "slowest_10khz", hz)  # target output 100 ns > TV 50 ns at 5 V
    _, v = spi.decode(w, hz, limits="25lc256_5v")
    assert has(v, "> t_v"), v


def test_spi_structure_checks():
    hz = 1_000_000_000
    fr = [{"mosi": b"\xa5"}]
    w = spi.waveform(fr, "25lc256_5v_fastest", hz)
    sc = w["sclk"]
    short = {**w, "sclk": sc[:-2]}
    _, v = spi.decode(short, hz)
    assert has(v, "not a whole number of bytes"), v
    _, v = spi.decode(w, hz, mode=3)
    assert has(v, "CPOL"), v
    w1 = spi.waveform([{"mosi": b"\xa5", "mode": 1}], "25lc256_5v_fastest", hz)
    _, v = spi.decode(w1, hz, mode=1)
    assert has(v, "not supported"), v
    _, v = spi.decode(cut(w, w["cs"][1][0] + 300), hz)
    assert has(v, "CS still low"), v


# ---------------------------------------------------------------- I2C

I2C_FRAMES = [
    [{"addr": 0x50, "read": False, "data": b"\x00\x10"},
     {"addr": 0x50, "read": True, "data": b"\xab\xcd\xef", "stretch": [0, 3000, 0, 0]}],
    [{"addr": 0x3C, "read": False, "data": b"\x80\x00\xff", "stretch": [5000, 0, 0, 0]}],
    [{"addr": 0x00, "read": False, "data": b"\x06"}],
    [{"addr": 0x7F, "read": True, "data": b"\x00"}],
]


@pytest.mark.parametrize("profile", list(i2c.PROFILES))
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("hz", [1_000_000, 10_000_000, 100_000_000])
def test_i2c_round_trip(profile, seed, hz):
    w = i2c.waveform(I2C_FRAMES, profile, hz, seed)
    check_wire(w)
    assert i2c.decode(w, hz) == (i2c.canonical(I2C_FRAMES), [])
    mode = i2c.PROFILES[profile]["mode"]
    assert i2c.decode(w, hz, mode=mode) == (i2c.canonical(I2C_FRAMES), [])
    assert i2c.combine(i2c.drives(I2C_FRAMES, profile, hz, seed)) == w


def test_i2c_drives_are_open_drain_and_stretch_is_target_scl():
    d = i2c.drives(I2C_FRAMES, "standard_fastest", 10_000_000)
    assert set(d) == {"controller", "target"}
    assert len(d["target"]["scl"]) > 1  # the target stretched SCL
    for party in d.values():
        for e in party.values():
            assert e[0] == (0, 1)


def i2c_prof(base="standard_fastest", **kw):
    p = dict(i2c.PROFILES[base])
    p.update(kw)
    return p


@pytest.mark.parametrize("kw,text", [
    ({"t_low": 4000, "t_high": 6000}, "t_low"),
    ({"t_low": 6500, "t_high": 3500}, "t_high"),
    ({"mode": "fast-plus", "t_low": 4700, "t_high": 4000}, "t_period"),
    ({"t_hd_sta": 3000}, "t_hd_sta"),
    ({"t_su_sta": 4000}, "t_su_sta"),
    ({"mode": "fast-plus", "t_dat": 4600}, "t_su_dat"),
    ({"t_su_sto": 3000}, "t_su_sto"),
    ({"t_buf": 3000}, "t_buf"),
])
def test_i2c_timing_checks(kw, text):
    hz = 10_000_000
    w = i2c.waveform(I2C_FRAMES, i2c_prof(**kw), hz)
    fr, v = i2c.decode(w, hz, mode="standard")
    assert fr == i2c.canonical(I2C_FRAMES)
    assert has(v, text), v


def test_i2c_auto_mode_accepts_fast_timing_at_100k_and_rejects_too_fast():
    hz = 10_000_000
    p = i2c_prof("fast_fastest", t_low=1300, t_high=8700)  # legal Fm at 100 kHz
    w = i2c.waveform(I2C_FRAMES, p, hz)
    assert i2c.decode(w, hz)[1] == []
    assert has(i2c.decode(w, hz, mode="standard")[1], "t_low")
    p = i2c_prof("fast_fastest", mode="fast-plus", t_low=500, t_high=500)
    assert has(i2c.decode(i2c.waveform(I2C_FRAMES, p, hz), hz)[1], "t_low")


@pytest.mark.parametrize("seg,text", [
    ({"addr": 0x51, "read": False, "data": b"", "ack": [False]}, "no target acknowledged"),
    ({"addr": 0x51, "read": False, "data": b"\x01\x02", "ack": [True, False, True]},
     "did not acknowledge data byte 0"),
    ({"addr": 0x51, "read": False, "data": b"\x01\x02", "ack": [True, False, True]},
     "after a NACK"),
    ({"addr": 0x51, "read": True, "data": b"\x01\x02", "ack": [True, True, True]},
     "must NACK"),
])
def test_i2c_ack_checks(seg, text):
    hz = 10_000_000
    fr = [[seg]]
    got, v = i2c.decode(i2c.waveform(fr, "standard_fastest", hz), hz)
    assert got == i2c.canonical(fr)
    assert has(v, text), v


def test_i2c_framing_checks():
    hz = 10_000_000
    _, v = i2c.decode(i2c.waveform([[]], "standard_fastest", hz), hz)
    assert has(v, "void message"), v
    w = i2c.waveform([[{"addr": 0x20, "data": b"\x00"}]], "standard_fastest", hz)
    stop = w["sda"][-1][0]
    _, v = i2c.decode(cut(w, stop - 1), hz)
    assert has(v, "no STOP"), v
    # STOP in the middle of the data byte: SDA rises while SCL is high after 3 data bits
    rises = [t for t, x in w["scl"][1:] if x == 1]
    r = rises[9 + 3]
    bad = cut(w, r)
    bad["sda"] = renorm(bad["sda"] + [(r + 20, 1)])
    _, v = i2c.decode(bad, hz)
    assert has(v, "inside a byte"), v


# ---------------------------------------------------------------- 1-Wire

ROM = bytes.fromhex("28ff4c1d6f1603")
ROM += bytes([onewire.crc8(ROM)])
OW_FRAMES = [
    {"presence": True, "rom_cmd": 0x33, "rom": ROM, "data": b"", "dirs": ""},
    {"presence": True, "rom_cmd": 0xCC, "rom": None, "data": b"\x44", "dirs": "w"},
    {"presence": True, "rom_cmd": 0x55, "rom": ROM,
     "data": b"\xbe\x50\x05\x4b\x46\x7f\xff\x0c\x10\x1c", "dirs": "wrrrrrrrrr"},
    {"presence": True, "rom_cmd": 0xF0, "rom": ROM, "data": b"", "dirs": ""},
    {"presence": True, "rom_cmd": 0xEC, "rom": ROM, "data": b"\xff\x00", "dirs": "wr"},
    {"presence": True, "rom_cmd": None, "rom": None, "data": b"", "dirs": ""},
]


def test_onewire_crc8():
    assert onewire.crc8(bytes.fromhex("021CB801000000")) == 0xA2  # Maxim AN27 example
    assert onewire.crc8(ROM) == 0


@pytest.mark.parametrize("profile", list(onewire.PROFILES))
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("hz", [1_000_000, 10_000_000])
def test_onewire_round_trip(profile, seed, hz):
    w = onewire.waveform(OW_FRAMES, profile, hz, seed)
    check_wire(w)
    dirs = [f["dirs"] for f in OW_FRAMES]
    assert onewire.decode(w, hz, dirs=dirs) == (onewire.canonical(OW_FRAMES), [])
    assert onewire.decode(w, hz) == (onewire.canonical(OW_FRAMES, dirs_known=False), [])
    assert onewire.combine(onewire.drives(OW_FRAMES, profile, hz, seed)) == w


def ow_prof(base="an126_standard", **kw):
    p = dict(onewire.PROFILES[base])
    p.update(kw)
    return p


@pytest.mark.parametrize("kw,text", [
    ({"w0_low": 40_000, "w0_rest": 30_000}, "write-0 low"),
    ({"w1_low": 20_000, "w1_rest": 50_000}, "outside tLOW0"),
    ({"w1_rest": 50_000}, "tSLOT + tREC"),
    ({"w0_rest": 500}, "tREC"),
    ({"w1_low": 500, "w1_rest": 69_500}, "< 1 us"),
    ({"w0_low": 200_000}, "too long for a slot"),
    ({"rst_low": 400_000}, "too long for a slot"),
    ({"rst_low": 1_000_000}, "tRSTL max"),
    ({"rst_rest": 100_000}, "tRSTH"),
    ({"tgt_pdh": 70_000}, "tPDHIGH"),
    ({"tgt_pdl": 300_000}, "tPDLOW"),
    ({"tgt_r0": 70_000}, "read-0 held"),
])
def test_onewire_timing_checks(kw, text):
    hz = 10_000_000
    _, v = onewire.decode(onewire.waveform(OW_FRAMES, ow_prof(**kw), hz), hz,
                          dirs=[f["dirs"] for f in OW_FRAMES])
    assert has(v, text), v


def test_onewire_protocol_checks():
    hz = 1_000_000
    no_p = [dict(OW_FRAMES[0], presence=False)]
    _, v = onewire.decode(onewire.waveform(no_p, "an126_standard", hz), hz)
    assert has(v, "no presence pulse"), v
    bad = [dict(OW_FRAMES[0], rom=ROM[:7] + bytes([ROM[7] ^ 1]))]
    _, v = onewire.decode(onewire.waveform(bad, "an126_standard", hz), hz)
    assert has(v, "CRC mismatch"), v
    for cmd, text in ((0x12, "unknown ROM command"), (0x3C, "overdrive")):
        fr = [{"presence": True, "rom_cmd": cmd, "data": b"", "dirs": ""}]
        _, v = onewire.decode(onewire.waveform(fr, "an126_standard", hz), hz)
        assert has(v, text), v


def test_onewire_search_checks():
    hz = 1_000_000
    fr = [OW_FRAMES[3]]
    d = onewire.drives(fr, "an126_standard", hz)
    alone = {"controller": d["controller"], "target": {"dq": d["target"]["dq"][:3]}}
    _, v = onewire.decode(onewire.combine(alone), hz)
    assert has(v, "no target answered"), v
    other = bytearray(ROM)
    other[1] ^= 0x01
    d2 = onewire.drives([dict(fr[0], rom=bytes(other))], "an126_standard", hz)
    mixed = {"controller": d2["controller"], "target": d["target"]}  # AN126 slots: all 70 us
    _, v = onewire.decode(onewire.combine(mixed), hz)
    assert has(v, "which no target has"), v


def test_onewire_structure_checks():
    hz = 1_000_000
    fr = [OW_FRAMES[1]]
    w = onewire.waveform(fr, "an126_standard", hz)
    dq = w["dq"]
    _, v = onewire.decode({"dq": dq[:-2]}, hz)
    assert has(v, "trailing slots"), v
    _, v = onewire.decode({"dq": dq[:-1]}, hz)
    assert has(v, "held low at the end"), v
    _, v = onewire.decode({"dq": dq[:-16 * 2 + 3 * 2]}, hz)  # 3 slots after the reset
    assert has(v, "only 3 slots"), v
    _, v = onewire.decode({"dq": renorm(dq + [(10, 0), (16, 1)])}, hz)
    assert has(v, "before any reset"), v
    # a written 0x00 byte with one slot shortened to 30 us reads as a read-0: mixed byte
    fr = [{"presence": True, "rom_cmd": 0xCC, "data": b"\x00", "dirs": "w"}]
    w = onewire.waveform(fr, "an126_standard", hz)
    last_rise = w["dq"][-1][0]
    _, v = onewire.decode(move(w, "dq", last_rise, last_rise - 30), hz)
    assert has(v, "mixes read-0 and write-0"), v


# ---------------------------------------------------------------- JTAG

JTAG_FRAMES = [
    {"op": "reset"},
    {"op": "dr", "len": 32, "tdi": 0, "tdo": 0x4BA00477},
    {"op": "ir", "len": 4, "tdi": 0xE, "tdo": 0x1},
    {"op": "idle", "cycles": 3},
    {"op": "dr", "len": 35, "tdi": 0x512345678, "tdo": 0x287654321},
    {"op": "ir", "len": 1, "tdi": 1, "tdo": 1},
    {"op": "dr", "len": 1, "tdi": 1, "tdo": 0},
    {"op": "reset"},
    {"op": "idle", "cycles": 1},
]


@pytest.mark.parametrize("profile", list(jtag.PROFILES))
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("hz", [100_000_000, 1_000_000_000])
def test_jtag_round_trip(profile, seed, hz):
    w = jtag.waveform(JTAG_FRAMES, profile, hz, seed)
    check_wire(w)
    assert jtag.decode(w, hz) == (jtag.canonical(JTAG_FRAMES), [])
    assert jtag.combine(jtag.drives(JTAG_FRAMES, profile, hz, seed)) == w


def test_jtag_starts_without_reset_and_tdo_is_z_when_idle():
    fr = [{"op": "ir", "len": 6, "tdi": 0x09, "tdo": 0x01}]
    d = jtag.drives(fr, "adapter_1mhz", 100_000_000)
    assert d["target"]["tdo"][0] == (0, jtag.Z) and d["target"]["tdo"][-1][1] == jtag.Z
    assert jtag.decode(jtag.combine(d), 100_000_000) == (jtag.canonical(fr), [])


def test_jtag_capture_checks():
    hz = 100_000_000
    fr = [{"op": "reset"}, {"op": "ir", "len": 4, "tdi": 0, "tdo": 0b0010}]
    _, v = jtag.decode(jtag.waveform(fr, "adapter_1mhz", hz), hz)
    assert has(v, "Capture-IR must load"), v
    fr = [{"op": "reset"}, {"op": "dr", "len": 32, "tdi": 0, "tdo": (0x7F << 1) | 1}]
    _, v = jtag.decode(jtag.waveform(fr, "adapter_1mhz", hz), hz)
    assert has(v, "manufacturer code"), v
    fr = [{"op": "reset"}, {"op": "ir", "len": 4, "tdi": 0xE, "tdo": 1},
          {"op": "dr", "len": 32, "tdi": 0, "tdo": (0x7F << 1) | 1}]  # not after reset
    assert jtag.decode(jtag.waveform(fr, "adapter_1mhz", hz), hz)[1] == []


def test_jtag_edge_checks():
    hz = 100_000_000
    w = jtag.waveform(JTAG_FRAMES, "adapter_1mhz", hz)
    rises = [t for t, v in w["tck"][1:] if v == 1]
    for line, name in (("tms", "TMS"), ("tdi", "TDI")):
        c = w[line][1][0]
        r = next(x for x in rises if x > c)
        _, v = jtag.decode(move(w, line, c, r), hz)
        assert has(v, f"{name} changed at a TCK rising edge"), v
    c = w["tdo"][1][0]
    r = next(x for x in rises if x > c)
    _, v = jtag.decode(move(w, "tdo", c, r), hz)
    assert has(v, "TDO changed at a TCK rising edge"), v
    _, v = jtag.decode(move(w, "tdo", c, r + 5), hz)
    assert has(v, "TDO changed while TCK was high"), v
    lim = {"t_period": 2000, "t_high": 600, "t_low": 600, "t_su": 600, "t_hd": 600,
           "t_tdo": 10}
    _, v = jtag.decode(w, hz, limits=lim)
    for text in ("TCK period", "TCK high", "TCK low", "TMS setup", "TMS hold", "TDO changed 20"):
        assert has(v, text), (text, v)
    _, v = jtag.decode(cut(w, rises[12]), hz)
    assert has(v, "capture ended inside a DR scan"), v


def test_jtag_scan_without_shift():
    # reset, RTI, Select-DR, Capture-DR, Exit1-DR, Update-DR, RTI
    tms = [1, 1, 1, 1, 1, 0, 1, 0, 1, 1, 0]
    ch_tck, ch_tms = [], []
    for i, m in enumerate(tms):
        ch_tms.append((100 * i + 10, m))
        ch_tck += [(100 * i + 50, 1), (100 * i + 100, 0)]
    w = {"tck": [(0, 0)] + ch_tck, "tms": renorm([(0, 1)] + ch_tms), "tdi": [(0, 1)],
         "tdo": [(0, 1)]}
    ops, v = jtag.decode(w, 100_000_000)
    assert ops == [{"op": "reset"}]
    assert has(v, "no Shift clocks"), v


# ---------------------------------------------------------------- MDIO

MDIO_FRAMES = [
    {"op": "read", "phyad": 1, "regad": 2, "data": 0x0022},
    {"op": "write", "phyad": 31, "regad": 0, "data": 0x8000},
    {"op": "read", "phyad": 0, "regad": 3, "data": 0x1622},
    {"op": "read", "phyad": 5, "regad": 31, "data": 0},
    {"op": "write", "phyad": 0, "regad": 31, "data": 0xFFFF},
]


@pytest.mark.parametrize("profile", list(mdio.PROFILES))
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("hz", [100_000_000, 1_000_000_000])
def test_mdio_round_trip(profile, seed, hz):
    d = mdio.drives(MDIO_FRAMES, profile, hz, seed)
    w = mdio.waveform(MDIO_FRAMES, profile, hz, seed)
    check_wire(w)
    assert mdio.combine(d) == w
    assert mdio.conflicts(d) == []
    assert mdio.decode(w, hz) == (mdio.canonical(MDIO_FRAMES), [])


def test_mdio_turnaround_drives():
    hz = 1_000_000_000
    d = mdio.drives([MDIO_FRAMES[0]], "spec_fastest", hz)
    sta, phy = d["controller"]["mdio"], d["target"]["mdio"]
    assert sta[-1][1] == mdio.Z and phy[-1][1] == mdio.Z
    rises = [t for t, v in d["controller"]["mdc"][1:] if v == 1]
    # STA released after REGAD (bit 45); the PHY drives TA's 0 after the TA1 edge (bit 46)
    assert [t for t, v in sta if v == mdio.Z][-1] > rises[45]
    first_phy = phy[1]
    assert first_phy[1] == 0 and rises[46] <= first_phy[0] <= rises[46] + 300


def mdio_prof(base="spec_fastest", **kw):
    p = dict(mdio.PROFILES[base])
    p.update(kw)
    return p


@pytest.mark.parametrize("kw,text", [
    ({"t_high": 100, "t_high_rd": 100, "t_low": 300}, "MDC high"),
    ({"t_low": 100, "t_high": 300, "t_high_rd": 300, "t_sta": 300}, "MDC low"),
    ({"t_low": 160, "t_high": 160, "t_high_rd": 160, "t_sta": 160, "t_phy": 150},
     "MDC period"),
    ({"t_sta": 395}, "setup"),
    ({"t_sta": 5}, "hold"),
    ({"t_phy": 350}, "> 300 ns"),
])
def test_mdio_timing_checks(kw, text):
    hz = 1_000_000_000
    fr, v = mdio.decode(mdio.waveform(MDIO_FRAMES, mdio_prof(**kw), hz), hz)
    assert fr == mdio.canonical(MDIO_FRAMES)
    assert has(v, text), v


@pytest.mark.parametrize("extra,text", [
    ({"preamble": 31}, "preamble of 31"),
    ({"phy_present": False}, "no PHY answered"),
    ({"op": "write", "ta": 0b11}, "write TA is 11"),
    ({"st": 0b00}, "Clause 45"),
    ({"opcode": 0b11}, "OP=11"),
])
def test_mdio_frame_checks(extra, text):
    hz = 100_000_000
    fr = [dict(MDIO_FRAMES[0], **extra)]
    got, v = mdio.decode(mdio.waveform(fr, "spec_fastest", hz), hz)
    assert has(v, text), v
    if text in ("preamble of 31", "no PHY answered", "write TA is 11"):
        assert got == mdio.canonical(fr)


def test_mdio_truncated():
    hz = 100_000_000
    w = mdio.waveform(MDIO_FRAMES[:1], "spec_fastest", hz)
    rises = [t for t, v in w["mdc"][1:] if v == 1]
    _, v = mdio.decode(cut(w, rises[50]), hz)
    assert has(v, "capture ended inside a frame"), v
