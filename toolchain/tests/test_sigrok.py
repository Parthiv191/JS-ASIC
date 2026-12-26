"""The library's wire, decoded by sigrok (emu/sigrok.py): an outside decoder, written by people who
never saw this chip, reads what every role of a protocol put on the wire.

Each test runs one description in all three roles on the model, writes the wire as a VCD and
compares sigrok's decode with the words the hosts sent. Skipped when sigrok-cli isn't installed
(set SIGROK_CLI). The reference is sigrok-cli 0.8.0-git-f44dd91 (the nightly of 12-21):
libsigrokdecode 0.5.3's PS/2 decoder emits a frame only on the 12th falling clock edge (a frame
has 11, so every later frame is misaligned too), its DMX512 decoder reads the line itself (it
doesn't stack on UART) and misreads E1.11 frames that its UART decoder reads, and its WS281x
decoder has no wireorder option, so those three need the newer decoders.
"""
import functools
import os
import re
import subprocess

import pytest

from emu import sigrok
from emu.isa import Role
from emu.protocols import get, run_roles

ALL = (Role.P0, Role.P1, Role.MON)
TAIL = 20_000     # idle after the run (500 µs): a WS2812 decoder shows the last LED at the latch
EXE = sigrok.find()
# a SIGROK_CLI that names no file fails the tests (in decode) rather than skipping them
pytestmark = pytest.mark.skipif(EXE is None and not os.environ.get("SIGROK_CLI"),
                                reason="sigrok-cli not found: install it or set SIGROK_CLI")


@functools.cache
def _decoders_version() -> tuple[int, ...]:
    if EXE is None:
        return (99,)
    out = subprocess.run([EXE, "--version"], capture_output=True, text=True).stdout
    m = re.search(r"libsigrokdecode (\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else (99,)     # unreadable: run the tests and fail, don't skip


def needs_newer(why: str):
    """Skip on libsigrokdecode 0.5.3 or older (module docstring)."""
    v = _decoders_version()
    return pytest.mark.skipif(v <= (0, 5, 3), reason=f"libsigrokdecode {v}: {why}")


def run(name: str, words: dict[str, list[int]], max_ticks: int = 3_000_000, settle: bool = True, **params):
    """`settle=False` for receivers that poll for ever (Wiegand): the run goes to `max_ticks`."""
    desc = get(name).build(**params)
    t = run_roles(desc, ALL, words, max_ticks=max_ticks)
    assert t.quiescent or not settle, f"{name}: the run didn't finish in {max_ticks} ticks"
    return t


def decode(t, decoders: list[str], annotations: str) -> list[str]:
    return [text for _, text in sigrok.decode(sigrok.levels(t), t.ticks + TAIL, decoders, annotations, exe=EXE)]


# ---------------------------------------------------------------- UART
@pytest.mark.parametrize("data_bits,parity,stop_bits", [(8, "none", 1), (8, "even", 1), (7, "odd", 2)])
def test_uart(data_bits, parity, stop_bits):
    words = [0x55, 0x00, 0x7F, 0x2A, 0x01] + ([0xA4, 0xFF] if data_bits == 8 else [])
    t = run("uart", {"tx": words}, bit_cycles=347, data_bits=data_bits, parity=parity, stop_bits=stop_bits)
    got = decode(t, [f"uart:rx=line:baudrate={40e6 / 347:.0f}:data_bits={data_bits}:parity={parity}"
                     f":stop_bits={float(stop_bits)}"], "uart=rx-data")
    assert got == [f"{w:02X}" for w in words]
    assert not decode(t, [f"uart:rx=line:baudrate={40e6 / 347:.0f}:data_bits={data_bits}:parity={parity}"
                          f":stop_bits={float(stop_bits)}"], "uart=rx-warnings")


# ---------------------------------------------------------------- SPI
@pytest.mark.parametrize("cpol,cpha", [(0, 0), (0, 1), (1, 0), (1, 1)])
def test_spi(cpol, cpha):
    mosi, miso = [0x44, 0x20, 0x82], [0x3C, 0xFD, 0xE6]
    t = run("spi", {"ctl": [w for m in mosi for w in (0, m)], "per": miso}, cpol=cpol, cpha=cpha)
    dec = [f"spi:clk=sck:mosi=mosi:miso=miso:cs=cs:wordsize=8:cpol={cpol}:cpha={cpha}"]
    assert decode(t, dec, "spi=mosi-data") == [f"{w:02X}" for w in mosi]
    assert decode(t, dec, "spi=miso-data") == [f"{w:02X}" for w in miso]


# ---------------------------------------------------------------- I2C
def test_i2c_write():
    data = [0x44, 0x20, 0x82]
    t = run("i2c", {"ctl": [w for d in data for w in (0x5A << 1, d)]})
    got = decode(t, ["i2c:scl=scl:sda=sda"], "i2c=start:address-write:data-write:ack:nack:stop")
    assert got == [x for d in data for x in ("Start", "Write", "Address write: 5A", "ACK", f"Data write: {d:02X}", "ACK",
                                             "Stop")]



def test_i2c_register_map():
    """The register read with a register map (plan B1's stand-in): a repeated START, then the map's
    bytes for the register asked, the register auto-incrementing, the last byte NACKed."""
    from emu.protocols.i2c_reg import serves
    regs = {0x75: 0x68, 0x3B: 0x01, 0x3C: 0xF4, 0xFF: 0x5C, 0x00: 0x99}
    asked = [0x75, 0x3B, 0x3A, 0xFF]
    t = run("i2c_reg", {"ctl": [w for r in asked for w in (0x5A << 1, r, 0x5A << 1 | 1)]},
            half_cycles=50, data_bytes=2, regs=regs)
    got = decode(t, ["i2c:scl=scl:sda=sda"],
                 "i2c=start:repeat-start:address-read:address-write:data-read:data-write:ack:nack:stop")
    want = []
    for r in asked:
        b = serves(r, 2, regs)
        want += ["Start", "Write", "Address write: 5A", "ACK", f"Data write: {r:02X}", "ACK",
                 "Start repeat", "Read", "Address read: 5A", "ACK",
                 f"Data read: {b[0]:02X}", "ACK", f"Data read: {b[1]:02X}", "NACK", "Stop"]
    assert got == want

# ---------------------------------------------------------------- MDIO
@pytest.mark.parametrize("op", ["read", "write"])
def test_mdio(op):
    from emu.protocols.mdio import header
    regs = [8, 4, 16]
    sta = [w for r in regs for w in ([header(op, 1, r)] + ([0xBEEF ^ r] if op == "write" else []))]
    t = run("mdio", {"sta": sta}, op=op, phy=1, value=0x1622)
    want = [f"{op.upper() + ':':7}{(0x1622 if op == 'read' else 0xBEEF ^ r):04X} PHYAD: 01 REGAD: {r:02d}" for r in regs]
    assert decode(t, ["mdio:mdc=mdc:mdio=mdio"], "mdio=decode") == want


# ---------------------------------------------------------------- Microwire (93Cxx EEPROM)
def test_microwire():
    """Every 93C46 instruction, decoded by the microwire decoder and the 93xx EEPROM decoder
    stacked on it; the status checks after WRITE, ERASE, ERAL and WRAL show busy, then ready."""
    from emu.protocols.microwire import host_words
    values = (0xA5C3, 0x0F01)
    ins = [("ewen", 0, None), ("read", 5, None), ("read", 0, None), ("write", 3, 0x8001), ("erase", 63, None),
           ("eral", 0, None), ("wral", 0, 0x1234), ("ewds", 0, None)]
    t = run("microwire", {"ctl": [w for op, a, v in ins for w in host_words(op, a, v)]}, values=values)
    mw = "microwire:cs=cs:sk=sk:si=di:so=do"
    want = []
    for op, a, v in ins:
        want += {"ewen": ["Write enable"], "ewds": ["Write disable"], "eral": ["Erase all memory"],
                 "wral": ["Write all memory", f"Data: 0x{v or 0:04x}"],
                 "read": ["Read word", f"Address: 0x{a:04x}", f"Data: 0x{values[a % 2]:04x}"],
                 "write": ["Write word", f"Address: 0x{a:04x}", f"Data: 0x{v or 0:04x}"],
                 "erase": ["Erase word", f"Address: 0x{a:04x}"]}[op]
    got = decode(t, [mw, "eeprom93xx:addresssize=6:wordsize=16"], "eeprom93xx=si-data:so-data:warning")
    assert got == want
    assert decode(t, [mw], "microwire=status-check-ready:status-check-busy:warning") == ["Busy", "Ready"] * 4


# ---------------------------------------------------------------- JTAG
def test_jtag_idcode():
    tdi = [0x44CB, 0x204F, 0x8298, 0x3C5F]
    t = run("jtag", {"ctl": tdi}, idcode=0x4BA00477)
    got = decode(t, ["jtag:tdi=tdi:tdo=tdo:tck=tck:tms=tms"], "jtag=bitstring-tdi:bitstring-tdo")
    assert [g.split("(")[1].split(")")[0] for g in got] == ["0x204f44cb", "0x4ba00477", "0x3c5f8298", "0x4ba00477"]


# ---------------------------------------------------------------- LIN
def test_lin():
    """IDs with each pair of parity bits and 0x3C (the classic checksum), every field built from
    what the hosts sent. sigrok shows a frame when the next BREAK comes (a frame's length isn't on
    the wire), so a last frame ends the one before; a bad parity or checksum would come out as an
    error, not as data."""
    from emu.protocols.lin import checksum, pid
    ids = [0x11, 0x02, 0x00, 0x01, 0x3C, 0x08]
    resp = [0x3C, 0xFD, 0xE6, 0xF1, 0x10, 0x20, 0x00, 0xFF, 0x55, 0xAA, 0x01, 0x80]
    assert [pid(i) >> 6 for i in ids[:4]] == [0, 1, 2, 3]
    t = run("lin", {"cmd": ids, "resp": resp})
    got = decode(t, ["uart:rx=line:baudrate=19203", "lin"], "lin=data")
    want = []
    for i, ident in enumerate(ids[:-1]):
        data = resp[2 * i:2 * i + 2]
        want += ["Sync", f"ID: {ident:02X} Parity: {pid(ident) >> 6} (ok)", *(f"Data: 0x{b:02X}" for b in data),
                 f"Checksum: 0x{checksum(pid(ident), data):02X}"]
    assert got == want


# ---------------------------------------------------------------- DMX512
@needs_newer("its DMX512 decoder doesn't stack on UART, and alone misreads E1.11 frames")
def test_dmx512():
    slots = [0x44, 0x20, 0x82, 0x3C, 0xFD, 0xE6, 0xF1, 0xC2]
    t = run("dmx512", {"ctl": slots}, slots=8)
    got = decode(t, ["uart:rx=line:baudrate=250000:stop_bits=2.0", "dmx512"], "dmx512=startcode:chan_data")
    assert got == ["STARTCODE 0"] + [f"CHANNEL {i + 1}: {v}" for i, v in enumerate(slots)]


# ---------------------------------------------------------------- PS/2
@needs_newer("its PS/2 decoder waits for a 12th clock edge")
def test_ps2():
    data = [0x44, 0x20, 0x82, 0x00, 0xFF]
    t = run("ps2", {"dev": data})
    got = decode(t, ["ps2:clk=clk:data=data"], "ps2=word:parity-ok:parity-err")
    assert got == [x for d in data for x in (f"Data: {d:02x}", "Parity OK")]


# ---------------------------------------------------------------- 1-Wire
def test_onewire_reset_presence_and_command():
    t = run("onewire", {"ctl": [0x33]})
    assert decode(t, ["onewire_link:owr=dq", "onewire_network"], "onewire_network=text") == [
        "Reset/presence: true", "ROM command: 0x33 'Read ROM'"]


@pytest.mark.xfail(strict=True, reason="documented limit (onewire.py, verification.md held-out round 1): in a read "
                                       "slot DQ is released for 0.5 µs between the controller's low and the "
                                       "device's 0, so a decoder sees a second fall inside the slot")
def test_onewire_read_slots():
    t = run("onewire", {"ctl": [0x33]})
    assert not decode(t, ["onewire_link:owr=dq"], "onewire_link=warning")


# ---------------------------------------------------------------- WS2812
@needs_newer("its WS281x decoder has no wireorder option")
def test_ws2812():
    grb = [0x10, 0xFF, 0x00, 0x81, 0x7E, 0x2A]
    t = run("ws2812", {"ctl": grb}, leds=2)
    got = decode(t, ["rgb_led_ws281x:din=din:wireorder=GRB:textorder=RGB"], "rgb_led_ws281x=rgb")
    assert got == [f"#{grb[i + 1]:02x}{grb[i]:02x}{grb[i + 2]:02x}" for i in range(0, len(grb), 3)]


# ---------------------------------------------------------------- Wiegand
def test_wiegand():
    """Two H10301 frames at 50 µs pulses every 200 µs, a resync gap apart: 26 bits each, even
    parity over the first 12, the facility code, the card number, odd parity over the last 12."""
    from emu.protocols.wiegand import frame_words
    cards = [(17, 4242), (200, 65535)]
    t = run("wiegand", {"reader": [w for f, c in cards for w in frame_words(f << 16 | c)]}, max_ticks=2_700_000,
            settle=False, pulse_cycles=2000, interval_cycles=8000)
    want = []
    for f, c in cards:
        body = f"{f:08b}{c:016b}"
        want.append(f"26 bits {body[:12].count('1') % 2}{body}{1 - body[12:].count('1') % 2}")
    assert decode(t, ["wiegand:d0=d0:d1=d1:bitwidth_ms=1"], "wiegand=state") == want


# ---------------------------------------------------------------- NEC IR
@needs_newer("its ir_nec decoder has no warning annotation")
def test_nec():
    """At NEC's own 562.5 µs unit (about 6.4 M ticks, the slowest test here): a code, its inverted
    bytes, then a repeat code."""
    from emu.protocols.nec import REPEAT
    t = run("nec", {"tx": [0x04, 0x08, 0, REPEAT]}, max_ticks=8_000_000)
    got = decode(t, ["ir_nec:ir=ir"], "ir_nec=addr:addr-inv:cmd:cmd-inv:repeat-code:warning")
    assert got == ["Address: 0x04", "Address#: 0xFB", "Command: 0x08", "Command#: 0xF7", "Repeat code"]


# ---------------------------------------------------------------- RC-5 IR
@pytest.mark.parametrize("protocol", ["standard", "extended"])
def test_rc5(protocol):
    """At RC-5's own 889 µs half-bit, two frames with each toggle, all-ones and all-zero fields, and
    for extended RC-5 commands past 63 (bit 6 goes out as S2 inverted, ERR in the word). Fields
    from the words sent (rc5.fields); sigrok names each address and command after a dash."""
    from emu.protocols.rc5 import fields, word
    cmds = [(31, 127, 1), (0, 64, 0)] if protocol == "extended" else [(31, 63, 1), (0, 0, 0)]
    words = [word(*c) for c in cmds]
    t = run("rc5", {"tx": words}, max_ticks=3_000_000, period=32)
    got = decode(t, [f"ir_rc5:ir=ir:protocol={protocol}"], "ir_rc5=address:command:togglebit-0:togglebit-1")
    want = []
    for w in words:
        a, c, tg = fields(w)
        want += ([f"CMD[6]#: {1 - (c >> 6)}"] if protocol == "extended" else []) + [
            f"Togglebit: {tg}", f"Address: {a}", f"Command: {c}"]
    assert [g.split(" (")[0] for g in got] == want
# ---------------------------------------------------------------- SWD
SWD_DP = {("R", 0x0): "IDCODE", ("R", 0x4): "R CTRL/STAT", ("R", 0x8): "RESEND", ("R", 0xC): "RDBUFF",
          ("W", 0x0): "W ABORT", ("W", 0x4): "W CTRL/STAT", ("W", 0x8): "W SELECT", ("W", 0xC): "W RESERVED"}


@pytest.mark.parametrize("op", ["read", "write"])
def test_swd(op):
    """At 1 MHz: the line reset, the JTAG-to-SWD switch and a second line reset, then DP and AP
    accesses, each named from the request the host sent (ADIv5's DP registers), ACK OK and the
    data: the target's value for a read, the host's words for a write. A bad parity would come out
    as an extra annotation. The SELECT write keeps CTRLSEL 0, so the names stay the bank 0 ones.
    8 idle cycles: after a read sigrok takes the turnaround's 1 as a request bit and finds the
    request by its pattern, so with some idle counts a request can match a few bits early (with
    2, one to 0x8 after a read: the turnaround, the two 0s and its first five bits look like a
    request); with 7 or more none can."""
    from emu.protocols.swd import request
    rw = "R" if op == "read" else "W"
    value = 0x2BA01477
    acc = [(0, 0x0, 0x1234, 0xABCD), (1, 0xC, 0x0000, 0x0000), (1, 0x4, 0xFFFF, 0xFFFF), (0, 0x8, 0x00F0, 0x0F00)]
    host = [w for ap, a, lo, hi in acc for w in [request(ap, int(op == "read"), a)] + ([lo, hi] if op == "write" else [])]
    t = run("swd", {"host": host}, op=op, value=value, idle=8)
    want = ["LINERESET", "JTAG->SWD", "LINERESET"]
    for ap, a, lo, hi in acc:
        name = f"{rw} AP{a:x}" if ap else SWD_DP[rw, a]
        want += [name, "OK", f"0x{(value if op == 'read' else hi << 16 | lo):08x}"]
    assert decode(t, ["swd:swclk=swclk:swdio=swdio"], "swd=reset:enable:read:write:ack:data:parity") == want
# ---------------------------------------------------------------- DALI
def test_dali():
    """At DALI's own Te, 416.67 µs (about 3.5 M ticks): three queries the gear answers, each
    forward frame's address and data bytes and each answer as sigrok reads them, and the address
    field (a short address, a group address; broadcast) built from the address byte."""
    ctl, gear = [0xFFA0, 0x0391, 0x85A0], [0xFE, 0xFF, 0x42]
    t = run("dali", {"ctl": ctl, "gear": gear}, max_ticks=5_000_000, query=True, gap_te=2)
    raw = []
    for w, r in zip(ctl, gear):
        raw += ["Startbit: 1", f"Raw data: {w >> 8:02X}", f"Raw data: {w & 0xFF:02X}", "Startbit: 1", f"Reply: {r:02X}"]
    assert decode(t, ["dali:dali=dali"], "dali=raw") == raw
    # IEC 62386-102's address byte: 0AAAAAAS a short address, 100GGGGS a group, 1111111S broadcast
    # (sigrok shows BROADCAST in its command field, so it has no address field)
    field = lambda a: ([] if a >= 0xFE else [f"Group address: {a >> 1 & 0xF}"] if a & 0x80   # noqa: E731
                       else [f"Short address: {a >> 1}"])
    assert decode(t, ["dali:dali=dali"], "dali=address:reply") == [
        x for w, r in zip(ctl, gear) for x in field(w >> 8) + [f"Reply: {r}"]]
# ---------------------------------------------------------------- I2S
@pytest.mark.parametrize("bits", [8, 16, 24, 32])
def test_i2s(bits):
    """Stereo frames at 13 cycles a half (1.54 MHz SCK), left then right: sigrok takes a word's
    end from WS changing, so the stream's start (WS high for one bit, then low for one) makes the
    first left sample whole, and every word must be `bits` long to come out as sent."""
    top = (1 << bits) - 1
    samples = [0x44CB2A1F & top, 0x204F9C3E & top, top, 0, 1 << (bits - 1), 1]
    tx = [w for s in samples for w in ([s >> 16, s & 0xFFFF] if bits > 16 else [s])]
    t = run("i2s", {"tx": tx}, bits=bits, half_cycles=13)
    got = decode(t, ["i2s:sck=sck:ws=ws:sd=sd"], "i2s=left:right:warnings")
    assert got == [f"{('Left', 'Right')[i % 2]} channel: {s:08x}" for i, s in enumerate(samples)]
# ---------------------------------------------------------------- HDMI-CEC
@needs_newer("its CEC decoder has no frame annotation")
def test_cec():
    """At CEC's own 50 µs unit (about 6.4 M ticks): a message to playback device 1 the follower
    acknowledges (User Control Pressed, volume up), then one to tuner 1 that nobody does, which
    sigrok's decoder ends at the NACK, as a real initiator would stop there (the library's sends
    its data blocks anyway: a documented limit, so sigrok then warns of bits with no start bit)."""
    t = run("cec", {"init": [0x04, 0x44, 0x41, 0x03, 0x00, 0x00]}, max_ticks=8_000_000, blocks=2, gap_bits=1)
    got = decode(t, ["cec:cec=cec"], "cec=frame:eom-0:eom-1:ack:nack")
    assert got == ["EOM=N", "ACK", "EOM=N", "ACK", "EOM=Y", "ACK", "04:44:41", "EOM=N", "NACK", "03"]
# ---------------------------------------------------------------- SAE J1850 VPW
@needs_newer("it has no SAE J1850 VPW decoder")
def test_j1850():
    """At J1850's own µs (unit 40, about 400k ticks): a GM mode 0x22 request (read data by ID) and
    a mode 0x41 answer, without IFRs (sigrok's decoder has no IFR: it would take the EOD for an
    unknown symbol). Not mode 1: sigrok's decoder fails on a mode 1 frame (it formats a data
    byte's tuple as a byte). The chip sees the bus through an inverting transceiver, so the wire
    is inverted back to the bus's levels (active high) first: the decoder has no polarity option."""
    req = [0x6C, 0x10, 0xF1, 0x22, 0x11, 0x93]
    other = [0x48, 0x6B, 0x10, 0x41, 0x00, 0xBE]
    t = run("j1850", {"tester": req + other}, unit=40, nbytes=5, ifr=False)
    bus = {"vpw": [(tick, 1 - lv) for tick, lv in sigrok.levels(t)["vpw"]]}
    got = [text for _, text in sigrok.decode(bus, t.ticks + TAIL, ["sae_j1850_vpw:data=vpw"],
                                             "sae_j1850_vpw=sof:byte:ifs:warn", exe=EXE)]
    assert got == ["1x SOF"] + ["%02x" % b for b in req] + ["EOF", "1x SOF"] + ["%02x" % b for b in other] + ["EOF"]
# ---------------------------------------------------------------- S/PDIF
@needs_newer("its S/PDIF decoder has no sample annotation, and calls the first preamble unknown while it syncs")
def test_spdif():
    """Twelve frames at a 50-cycle half-cell (6.25 kHz at 40 MHz), blocks of 4 frames: the decoder
    needs a few pulses to find the three widths, so it starts a frame or so in; from there every
    preamble, sample (24 bits, the 16-bit sample in the top), C and P bit as sent, and the sample
    rate it measures over ten frames."""
    frames = [(0x1234, 0xABCD), (0x0001, 0x8000), (0xFFFF, 0x0000), (0x5555, 0xAAAA)] * 3
    cs = 0b1011                         # C = 1, 1, 0, 1 in frames 0-3 of each block
    t = run("spdif", {"tx": [w for f in frames for w in f]}, half=50, block=4, channel_status=cs)
    dec = ["spdif:data=spdif"]
    pre, smp, cp = [], [], []
    for i, (left, right) in enumerate(frames):
        c = cs >> (i % 4) & 1
        pre += ["Preamble B" if i % 4 == 0 else "Preamble M", "Preamble W"]
        smp += [f"Audio 0x{left << 8:x}", f"Audio 0x{right << 8:x}"]
        for s in (left, right):
            cp += [f"C: {c}", f"P: {(bin(s).count('1') + c) & 1}"]
    for want, ann, per in ((pre, "preamble", 1), (smp, "sample", 1), (cp, "chan_stat:parity", 2)):
        got = decode(t, dec, f"spdif={ann}")
        # a run from where the decoder found the widths (within a frame) to the last subframe but
        # one: the last subframe's last bit ends only at an edge that never comes
        i = next(k for k in range(0, 4 * per, per) if want[k:k + len(got)] == got)
        assert i + len(got) >= len(want) - per, (ann, i, len(got))
    assert set(decode(t, dec, "spdif=validity")) == {"V"}
    assert "Audio samplingrate:   6.25 kHz; Bit rate:  0.400 MBit/s" in decode(t, dec, "spdif=bitrate")


# ---------------------------------------------------------------- MIDI
def _midi_text(msg: list[int]) -> str:
    """A regex for what the midi decoder shows for one message (the parts it names from tables,
    note and controller names, as `.*`)."""
    st, data = msg[0], msg[1:]
    ch = f"Channel {(st & 0xF) + 1}: "
    kind = st >> 4
    if kind == 0x9 and data[1] == 0:                  # note on with velocity 0 is a note off
        kind = 0x8
    if kind in (0x8, 0x9):
        return ch + rf"note {'on' if kind == 0x9 else 'off'} \(note = {data[0]} '.*', velocity = {data[1]}\)"
    if kind == 0xA:
        return ch + f"polyphonic key pressure / aftertouch of {data[1]} for note = {data[0]} '.*'"
    if kind == 0xB:
        return ch + rf"control change '.*' \(param = 0x{data[1]:02x}\)"
    if kind == 0xC:
        return ch + rf"program change to instrument {data[0] + 1} \(.*\)"
    if kind == 0xD:
        return ch + f"channel pressure / aftertouch {data[0]}"
    if kind == 0xE:
        return ch + rf"pitch bend change 0x{data[0]:02x} 0x{data[1]:02x} \({data[1] << 7 | data[0]}\)"
    if st == 0xF0:
        return "system exclusive: for '.*' with payload " + " ".join(f"0x{b:02x}" for b in data[1:-1])
    if st == 0xF2:
        return rf"System Common: song position pointer 0x{data[0]:02x} 0x{data[1]:02x} \({data[1] << 7 | data[0]}\)"
    if st == 0xF3:
        return f"System Common: song select number {data[0]}"
    if st == 0xF6:
        return "System Common: tune request"
    return "System Realtime: " + {0xF8: "timing clock", 0xFA: "start", 0xFC: "stop", 0xFE: "active sensing"}[st]


def test_midi():
    """MIDI at 31250 baud (1280 cycles a bit at 40 MHz), decoded by sigrok's uart and midi stacked:
    every channel message kind, a note on sent by running status (left out on the wire: uart sees
    the bytes sent, midi the messages), real time between a message's bytes and in SysEx, system
    common messages and SysEx. Both the decoder and the receivers emit a message at its last
    byte, so they agree on the order, real time first."""
    msgs = [[0x93, 0x3C, 0xF8, 0x40], [0x93, 0x3E, 0x00], [0x83, 0x3C, 0x10], [0xAF, 0x7F, 0x55],
            [0xB2, 0x40, 0x7F], [0xC5, 0x07], [0xDA, 0x2A], [0xE1, 0x00, 0x40], [0xF2, 0x10, 0x20],
            [0xF3, 0x07], [0xF6], [0xFA], [0xFC], [0xFE], [0xF0, 0x7E, 0xF8, 0x7F, 0x09, 0x01, 0xF7]]
    words = [w for m in msgs for w in m]
    t = run("midi", {"out": words}, max_ticks=8_000_000)
    wire = words[:4] + words[5:]                      # the second 0x93: running status
    dec = ["uart:rx=line:baudrate=31250", "midi"]
    assert decode(t, dec, "uart=rx-data") == [f"{b:02X}" for b in wire]
    assert not decode(t, dec, "uart=rx-warnings")
    order = [[0xF8], msgs[0][:2] + msgs[0][3:]] + msgs[1:-1] + [[0xF8], [0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7]]
    got = decode(t, dec, "midi=text-verbose:text-sysreal-verbose:text-error")
    assert len(got) == len(order), got
    for text, m in zip(got, order):
        assert re.fullmatch(_midi_text(m), text), (text, [hex(b) for b in m])


# ---------------------------------------------------------------- SPI NOR flash
def test_spiflash():
    """A W25Q80DV's commands at 1 MHz (mode 0), decoded by the spi decoder and the spiflash decoder
    stacked on it (chip winbond_w25q80dv): RDID, WREN, a 2-byte RDSR, a page program and the
    controller's status polls (busy twice, then ready), a READ, WRDI, then an SE the decoder warns
    has no WREN and the flash ignores (one poll). The decoder names a device by its RES ID (0x13),
    so it calls the RDID's 0x14 "Unknown"."""
    from emu.protocols.spiflash import JEDEC_ID, command, served
    page, data = [0xAA, 0x55, 0x01], [0x3C, 0xC3]
    ctl = (command("rdid") + command("wren") + command("rdsr", n=2) + command("pp", 0x123456, page)
           + command("read", 0x000010, n=2) + command("wrdi") + command("se", 0x010000))
    t = run("spiflash", {"ctl": ctl, "flash": served(data)}, program_polls=2)
    dec = ["spi:clk=sck:mosi=mosi:miso=miso:cs=cs:wordsize=8:cpol=0:cpha=0", "spiflash:chip=winbond_w25q80dv"]
    rdsr = "Command: Read status register (RDSR)"
    assert decode(t, dec, "spiflash=commands") == [
        "Read identification (RDID): Device = Winbond Unknown", "Command: Write enable (WREN)", rdsr, rdsr,
        f"Page program (addr 0x123456, {len(page)} bytes): " + " ".join(f"{b:02x}" for b in page), rdsr, rdsr, rdsr,
        "Read data (addr 0x000010, 2 bytes): " + " ".join(f"{b:02x}" for b in data), "Command: Write disable (WRDI)",
        "Erase sector 65536 (0x010000)", rdsr]
    ident = [f"Manufacturer ID: 0x{JEDEC_ID[0]:02x}", f"Memory type: 0x{JEDEC_ID[1]:02x}", f"Device ID: 0x{JEDEC_ID[2]:02x}"]
    assert decode(t, dec, "spiflash=fields")[1:4] == ident
    # WEL after WREN (twice), then busy twice and ready after the PP, and ready after the SE
    assert [x for x in decode(t, dec, "spiflash=bits") if "progress" in x] == (
        ["No write operation in progress."] * 2 + ["Write operation in progress."] * 2
        + ["No write operation in progress."] * 2)
    assert decode(t, dec, "spiflash=warnings") == ["Warning: WREN might be missing"]


# ---------------------------------------------------------------- quadrature encoder
@pytest.mark.parametrize("idle", [0, 1])
def test_quadrature(idle):
    """Three moves (5 forward, 3 back, 4 back, through 0) at a step every 100 µs: sigrok's Gray code
    decoder (d0 = A, d1 = B) counts each step the way it went, phase by phase, 100 µs apart within a
    move. At tick 0 the lines read 1 (phase 2: undriven, as pulled up before RUN): with `idle=0`
    the encoder's start-up drive puts both low at tick 1, and the decoder reports that illegal
    transition (an increment of ±π, no count); with `idle=1` they rest high and nothing comes
    before the first step. The decoder ends each annotation at the next edge, so the last step has
    none (the receivers' last push has it)."""
    from emu.protocols.quadrature import resync_gap, to_word
    moves = [5, -3, -4]
    t = run("quadrature", {"enc": [to_word(m) for m in moves]}, settle=False,
            max_ticks=12 * 4000 + 3 * resync_gap(40000) + 2000, idle=idle)
    pos, counts = 0, []
    for m in moves:
        for _ in range(abs(m)):
            pos += 1 if m > 0 else -1
            counts.append(pos)
    assert [e.rx for e in t.engines[1:]] == [[5, 2, (-2) % (1 << 15)]] * 2

    def ann(a):
        return sigrok.decode(sigrok.levels(t), t.ticks + TAIL, ["graycode:d0=a:d1=b"], f"graycode={a}", exe=EXE)
    start = [(x, text) for x, text in ann("phase") if x <= 1]
    inc = ann("increment")
    if idle == 0:
        assert start == [(0, "2"), (1, "0")]
        assert inc[0][0] == 1 and inc[0][1] not in ("+1", "-1")     # ±π: two steps at once
    else:
        assert start == [(0, "2")]
        assert inc[0] == (25, "+1")
    assert [(x, text) for x, text in ann("count") if x <= 1] == [(0, "0")]

    def steps(a):
        return [text for x, text in ann(a) if x > 1]
    counts = counts[:-1]
    assert steps("count") == [str(c) for c in counts]
    assert steps("phase") == [str((2 * idle + c) % 4) for c in counts]
    lasts = {4, 7}                                      # an interval runs to the next step: a pause there
    gaps = steps("interval")
    assert len(gaps) == len(counts)
    # "100 µs, 10.0 kHz": the frequency alone, as the µ's bytes depend on sigrok-cli's output code page
    assert all(g.startswith("100 ") and g.endswith("s, 10.0 kHz") for i, g in enumerate(gaps) if i not in lasts), gaps
    assert all(g.endswith(" Hz") and g.startswith("1.04 ms") for i, g in enumerate(gaps) if i in lasts), gaps


# ---------------------------------------------------------------- RC servo PWM
def test_servo():
    """At a servo's own timing (40 cycles a µs, the default 18.5 ms gap): pulses of 1000, 2000 and
    1500 µs (about 2.4 M ticks). The decoder measures each frame from rise to rise, so the third
    pulse closes the second frame: the duty cycle is the width over the width plus the gap, the
    period that sum (19.5 and 20.5 ms, about 50 Hz); the servo and the monitor push the widths."""
    widths = [1000, 2000, 1500]
    t = run("servo", {"ctl": widths}, max_ticks=2_600_000)
    assert t.engines[1].rx == t.engines[2].rx == widths
    dec = ["pwm:data=pwm:polarity=active-high"]
    assert decode(t, dec, "pwm=duty-cycle") == ["%f%%" % (100 * w / (w + 18500)) for w in widths[:2]]
    assert decode(t, dec, "pwm=period") == ["%.1f ms" % ((w + 18500) / 1000) for w in widths[:2]]
# ---------------------------------------------------------------- EM4100
def em4100_fields(version, serial, trailer=True):
    """sigrok's field annotations for a frame of this ID, from the ID alone: the header, each row's
    nibble and its parity (version or customer ID rows 0-1, data rows 2-9), then the stop bit and
    the four column parities."""
    nibs = [version >> 4 & 15, version & 15] + [serial >> 28 - 4 * k & 15 for k in range(8)]
    out = ["Header"]
    for k, n in enumerate(nibs):
        out += [f"{'Version/customer' if k < 2 else 'Data'}: {n:X}", "Row parity: OK"]
    return out + (["Stop bit"] + [f"Column parity {c}: OK" for c in range(1, 5)] if trailer else [])


EM4100_FIELDS = "em4100=header:version-customer:data:rowparity-ok:rowparity-err:colparity-ok:colparity-err:stopbit"


def test_em4100():
    """At RF/64 (512 µs a bit, at 125 kHz), three IDs, one frame each, back to back, the datasheet's
    code (sigrok's polarity=active-low). sigrok's decoder starts its Manchester phase at the first
    edge and corrects it at the first run of two half-bits, which comes after the first header, so
    frame 0 is lost (a false header and wrong nibbles). It reads a frame's stop bit at the next edge,
    which never comes after the last frame. So: frame 1 whole, as a tag annotation and field by field,
    and frame 2's header and rows. The datasheet's code is what sigrok calls active-low."""
    from emu.protocols.em4100 import id_words
    ids = [(0xA5, 0x0000_FFFF), (0x12, 0x3456_789A), (0x00, 0xFFFF_FFFF)]
    t = run("em4100", {"tag": [w for i in ids for w in id_words(*i)]}, max_ticks=4_500_000)
    for et in t.engines[1:]:            # the reader and the monitor at RF/64 too
        assert et.rx == [w for i in ids for w in id_words(*i)] and not et.events
    dec = ["em4100:data=data:polarity=active-low:datarate=64:coilfreq=125000"]
    assert decode(t, dec, "em4100=tag") == ["Tag: 123456789A"]
    want = em4100_fields(*ids[1]) + em4100_fields(*ids[2], trailer=False)
    got = decode(t, dec, EM4100_FIELDS)
    assert got[-len(want):] == want
    # sigrok's default, active-high, is the other code: it reads every bit inverted, so no tag
    assert decode(t, ["em4100:data=data:datarate=64"], "em4100=tag") == []


def test_em4100_active_high():
    """The complement code (polarity=active-high, the line idle high) at a short half-bit, sigrok
    told the carrier that makes it RF/64 (200 cycles a bit at 40 MHz: 12.8 MHz). As above: frame 1
    whole, and frame 2's header and rows."""
    from emu.protocols.em4100 import id_words
    ids = [(0xA5, 0x0000_FFFF), (0x12, 0x3456_789A), (0x00, 0xFFFF_FFFF)]
    t = run("em4100", {"tag": [w for i in ids for w in id_words(*i)]}, half=100, polarity="active-high")
    dec = ["em4100:data=data:polarity=active-high:datarate=64:coilfreq=12800000"]
    assert decode(t, dec, "em4100=tag") == ["Tag: 123456789A"]
    want = em4100_fields(*ids[1]) + em4100_fields(*ids[2], trailer=False)
    assert decode(t, dec, EM4100_FIELDS)[-len(want):] == want


# ---------------------------------------------------------------- Sony SIRC IR
@needs_newer("it has no Sony SIRC decoder")
@pytest.mark.parametrize("bits", [12, 15, 20])
def test_sirc(bits):
    """At SIRC's own 600 µs unit, one frame of each width, with a period just long enough (the
    run settles a frame later): command, address and (20 bits) the extended byte, from the words
    sent (command | address << 7, then the extended byte)."""
    ws = {12: [0x15 | 0x01 << 7], 15: [0x5A | 0xA5 << 7], 20: [0x3C | 0x1A << 7, 0xC3]}[bits]
    t = run("sirc", {"tx": ws}, max_ticks=2_000_000, bits=bits, period=3 * bits + 8)
    got = decode(t, ["ir_sirc:ir=ir"], "ir_sirc=command:address:extended:warning")
    want = [f"Command: 0x{ws[0] & 0x7F:02X}", f"Address: 0x{ws[0] >> 7:02X}"]
    assert got == want + ([f"Extended: 0x{ws[1]:02X}"] if bits == 20 else [])


# ---------------------------------------------------------------- Futaba S.BUS
@needs_newer("it has no S.BUS decoder")
def test_sbus():
    """At S.BUS's 100000 baud (400 cycles a bit), inverted 8E2, two frames of all 16 channels from
    the host, 3.2 ms apart (the 7 ms and 14 ms gaps only add delay; at the shortest period, 312
    bits, the frames are 12 idle bits apart, and sigrok's UART decoder ends an S.BUS frame only
    after a UART frame's time of idle, so it runs them together): its UART decoder with invert_rx
    under its S.BUS decoder shows the header, every channel, the two digital channels, frame lost
    and failsafe as sent, the footer, and no warnings (a bad header, footer, flag bits 4-7 or
    parity would add one)."""
    frames = [([0, 2047, 0x555, 0x2AA, 1, 1024, 7, 2000, 3, 0x7FF, 0x123, 0x456, 0x789, 0x2BC, 0x3FF, 0x401], 0x0F),
              ([100 * i for i in range(16)], 0x0C)]
    t = run("sbus", {"tx": [w for chans, flags in frames for w in chans + [flags]]}, period=320 * 400)
    dec = ["uart:rx=sbus:baudrate=100000:parity=even:stop_bits=2.0:invert_rx=yes", "sbus_futaba"]
    want = []
    for chans, flags in frames:
        want += ["0x0f"] + [str(c) for c in chans] + [str(flags >> k & 1) for k in range(4)] + ["0x00"]
    assert decode(t, dec, "sbus_futaba=header:proportional:digital:framelost:failsafe:footer") == want
    assert not decode(t, dec, "sbus_futaba=warning")
    assert not decode(t, dec, "uart=rx-warnings:rx-parity-err")
# ---------------------------------------------------------------- USB low speed
def test_usb_ls():
    """Three DATA packets at 27 cycles a bit (1.48 Mb/s at 40 MHz; sigrok's low-speed decoder
    takes 1.5 Mb/s and resyncs on edges): every SYNC, PID, data byte and CRC16 as sent, the CRC16
    sigrok computes matching the one the CRC unit sent, and no signalling error. The bytes are
    heavy in 1s, so stuffed bits come mid-byte, across XFERs and after a byte's last bit."""
    from emu.protocols.usb_ls import crc16, words
    packets = [(0xC3, [0xFF, 0x7F, 0xFE, 0x12]), (0x4B, [0x80, 0xDF, 0xFF, 0xFC]), (0xC3, [0x00, 0x01, 0xAA, 0x3F])]
    t = run("usb_ls", {"host": [w for pid, data in packets for w in words(pid, data)]}, bit_cycles=27)
    sig = "usb_signalling:dp=dp:dm=dm:signalling=low-speed"
    want = []
    for pid, data in packets:
        want += ["SYNC: 00000001", "PID: " + {0xC3: "DATA0", 0x4B: "DATA1"}[pid]]
        want += [f"Databyte: {b:02X}" for b in data] + [f"CRC16: 0x{crc16(data):04X}"]
    assert decode(t, [sig, "usb_packet"], "usb_packet=sync-ok:sync-err:pid:data:crc16-ok:crc16-err") == want
    assert decode(t, [sig], "usb_signalling=error") == []
    assert decode(t, [sig], "usb_signalling=eop") == ["EOP"] * len(packets)
