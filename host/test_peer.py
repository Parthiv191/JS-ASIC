"""host/peer.py against a fake serial port that answers like the sketch, and the sketch's tables
against peer.py and bringup.py. Run:
    cd host && python -m pytest -q test_peer.py
"""
import inspect
import re
from pathlib import Path

import pytest

import peer
from peer import MODES, Line, Peer, parse

SKETCH = Path(__file__).resolve().parents[1] / "fpga" / "arduino" / "jsasic_peer" / "jsasic_peer.ino"
READY = b"READY jsasic_peer 1 board=uno f_cpu=16000000\r\n"


class FakePeerPort:
    """The sketch's side of the USB serial port. Each key written queues `script[key]`'s lines
    (default: a MODE line for its mode, and DONE for a one-shot one); 'v' queues READY. readline()
    returns the next queued chunk, or b"" as a real port does when its timeout runs out. `boot`
    lines are queued from the start, as from a board that reset on open."""

    def __init__(self, script=None, boot=(), chunks=False):
        self.script = script or {}
        self.out = [bytes(b) for b in boot]
        self.written = b""
        self.chunks = chunks          # split each line in two, as a port timeout can

    def write(self, b):
        self.written += bytes(b)
        for c in bytes(b).decode():
            if c == "v":
                self._queue([READY])
                continue
            name = next(n for n, (k, _) in MODES.items() if k == c)
            default = [f"MODE {name}\r\n".encode()] + ([f"DONE {name}\r\n".encode()] if MODES[name][1] else [])
            self._queue(self.script.get(c, default))

    def _queue(self, lines):
        for ln in lines:
            self.out += [ln[:5], ln[5:]] if self.chunks else [ln]

    def readline(self):
        return self.out.pop(0) if self.out else b""


# ---------------------------------------------------------------------------------- parsing
def test_parse_gives_the_kind_label_and_bytes():
    ln = parse("GOT miso: 5E A5 3c 81\r\n")
    assert (ln.kind, ln.label, ln.data) == ("GOT", "miso", [0x5E, 0xA5, 0x3C, 0x81])
    ln = parse("SENT 4A 53 00 FF")
    assert (ln.kind, ln.label, ln.data) == ("SENT", None, [0x4A, 0x53, 0x00, 0xFF])
    assert parse("GOT reg:").data == []
    ln = parse("ERR 0x5A: address not acknowledged")
    assert (ln.kind, ln.text, ln.data) == ("ERR", "0x5A: address not acknowledged", None)
    assert parse("MODE spi-flash").text == "spi-flash"
    assert str(parse("OK the chip served 68 A5\r\n")) == "OK the chip served 68 A5"


def test_a_line_that_is_not_the_sketchs_is_unparsed():
    assert parse("garbage from a reset").kind == "?"
    assert parse("").kind == "?"
    for bad in ("GOT 5E A5 (offered)", "SENT 123", "GOT miso: 5G"):
        assert parse(bad).kind == "?", bad


# ---------------------------------------------------------------------------------- the driver
def test_hello_asks_for_ready():
    port = FakePeerPort()
    assert Peer(port).hello(0.05).kind == "READY"
    assert port.written == b"v"


def test_hello_takes_the_ready_of_a_board_that_reset():
    port = FakePeerPort(boot=[b"\x00junk\r\n", READY])
    assert Peer(port).hello(0.05).text.startswith("jsasic_peer 1 board=uno")


def test_hello_gives_up_without_ready():
    class Silent(FakePeerPort):
        def write(self, b):
            self.written += bytes(b)
    with pytest.raises(TimeoutError):
        Peer(Silent()).hello(0.02)


def test_mode_sends_the_key_and_returns_through_mode():
    port = FakePeerPort({"e": [b"MODE i2c-eeprom\r\n", b"INFO I2C target at 0x50\r\n"]})
    p = Peer(port)
    got = p.mode("i2c-eeprom", 0.05)
    assert port.written == b"e"
    assert [g.kind for g in got] == ["MODE"]
    assert [str(g) for g in p.lines(0.02)] == ["INFO I2C target at 0x50"]


def test_mode_rejects_an_unknown_name_and_a_missing_mode_line():
    with pytest.raises(KeyError):
        Peer(FakePeerPort()).mode("i2c-rom")
    with pytest.raises(TimeoutError):
        Peer(FakePeerPort({"t": [b"INFO nothing\r\n"]})).mode("uart-tx", 0.02)


def test_run_returns_a_one_shot_transaction_through_done():
    port = FakePeerPort({"g": [b"MODE i2c-ctl-read\r\n", b"SENT reg: 0F\r\n", b"GOT 68 A5\r\n",
                               b"OK the chip served 68 A5\r\n", b"DONE i2c-ctl-read\r\n", b"INFO later\r\n"]})
    got = Peer(port).run("i2c-ctl-read", 0.05)
    assert [g.kind for g in got] == ["MODE", "SENT", "GOT", "OK", "DONE"]
    assert got[2].data == [0x68, 0xA5]
    with pytest.raises(ValueError):
        Peer(port).run("uart-tx")


def test_lines_join_a_line_the_port_timeout_cut():
    port = FakePeerPort({"s": [b"MODE spi-ctl\r\n", b"GOT miso: 5E A5 3C 81\r\n", b"DONE spi-ctl\r\n"]}, chunks=True)
    got = Peer(port).run("spi-ctl", 0.05)
    assert [g.kind for g in got] == ["MODE", "GOT", "DONE"]
    assert got[1].data == [0x5E, 0xA5, 0x3C, 0x81]


def test_lines_echo_each_line():
    seen = []
    p = Peer(FakePeerPort({"p": [b"MODE pulse\r\n", b"INFO high pulses\r\n"]}), echo=seen.append)
    p.mode("pulse", 0.05)
    p.lines(0.02)
    assert [str(s) for s in seen] == ["MODE pulse", "INFO high pulses"]


# ---------------------------------------------------------------------------------- the CLI
def test_cli_fires_a_one_shot_mode_count_times_and_exits_0(capsys):
    port = FakePeerPort({"w": [b"MODE i2c-ctl-write\r\n", b"OK 0x5B not acknowledged\r\n", b"SENT 12 34\r\n",
                               b"OK 0x5A acknowledged\r\n", b"DONE i2c-ctl-write\r\n"]})
    assert peer.main(["i2c-ctl-write", "--count", "3", "--every", "0"], port=port) == 0
    assert port.written == b"v" + b"w" * 3
    assert "peer: 6 OK, 0 ERR, 0 unparsed" in capsys.readouterr().out


def test_cli_exits_1_on_an_err_line(capsys):
    port = FakePeerPort({"s": [b"MODE spi-ctl\r\n", b"GOT miso: FF FF FF FF\r\n",
                               b"ERR want MISO 5E A5 3C 81\r\n", b"DONE spi-ctl\r\n"]})
    assert peer.main(["spi-ctl"], port=port) == 1
    assert "1 ERR" in capsys.readouterr().out


def test_cli_listens_in_a_listening_mode(capsys):
    port = FakePeerPort({"t": [b"MODE uart-tx\r\n", b"GOT 48 69 0D 0A\r\n", b"ERR want the 31 bytes\r\n"]})
    assert peer.main(["uart-tx", "--listen", "0.05"], port=port) == 1
    out = capsys.readouterr().out
    assert "GOT 48 69 0D 0A" in out and "peer: 0 OK, 1 ERR" in out


# ------------------------------------------------------------- the sketch against peer.py, bringup.py
def sketch() -> str:
    return SKETCH.read_text(encoding="utf-8")


def test_peer_modes_match_the_sketchs_table():
    rows = re.findall(r"ROW\('(.)',\s*\w+,\s*\"([^\"]+)\",\s*([01]),", sketch())
    assert len(rows) == len(MODES)
    assert {name: (key, once == "1") for key, name, once in rows} == MODES


def byte_array(name: str) -> list[int]:
    m = re.search(rf"\b{name}\[\d*\]\s*=\s*\{{([^}}]*)\}}", sketch())
    assert m, f"no {name} in the sketch"
    return [int(x, 0) for x in re.sub(r"//[^\n]*", "", m.group(1)).split(",") if x.strip()]


def test_the_sketch_expects_what_bringup_sends_and_serves():
    import bringup
    assert tuple(byte_array("I2C_TARGET_VALUES")) == bringup.I2C_TARGET_VALUES
    assert tuple(byte_array("SPI_TARGET_REPLY")) == bringup.SPI_TARGET_REPLY
    hello = re.search(r'HELLO\[\] PROGMEM = "([^"]*)"', sketch()).group(1)
    text = inspect.signature(bringup.layer_uart_tx).parameters["text"].default
    assert hello.encode().decode("unicode_escape").encode() == text


def test_the_sketch_answers_the_jedec_id_fpga_sim_uses():
    """fpga/sim's spi_flash model answers EF 40 18, and the monitor test sees FF9F EF00 4000 1800."""
    reply, frame = byte_array("FLASH_REPLY"), byte_array("JEDEC_READ")
    assert reply[:4] == [0xFF, 0xEF, 0x40, 0x18] and frame == [0x9F, 0, 0, 0]
    assert [r << 8 | f for r, f in zip(reply, frame)] == [0xFF9F, 0xEF00, 0x4000, 0x1800]


def test_the_device_layers_expect_what_the_sketch_sends():
    """bringup.py's device layers check the peer's values by default (PEER), so each must be what
    the sketch sends: a bit slipped on SPI or I2C shows only as a wrong value."""
    import bringup
    reply, frame = byte_array("FLASH_REPLY"), byte_array("JEDEC_READ")
    assert tuple(reply[1:4]) == bringup.PEER_JEDEC
    assert tuple(byte_array("WRITE_BYTES")) == bringup.PEER_WRITE
    assert tuple(byte_array("SPI_FRAME")) == bringup.PEER_SPI_FRAME
    assert tuple(byte_array("UART_BYTES")) == bringup.PEER_MONITOR["uart"] == tuple(bringup.UART_RX_BYTES)
    assert tuple(r << 8 | f for r, f in zip(reply, frame)) == bringup.PEER_MONITOR["spi"]
    consts = dict(re.findall(r"\b([A-Z_]+_(?:ADDR|REG)) = (0x[0-9A-F]+)", sketch()))
    assert int(consts["TARGET_REG"], 16) == bringup.PEER_READ_REG
    assert re.search(r"eeprom_byte\(uint8_t i\) \{ return 0xC3 \^ \(i & 63\); \}", sketch())
    ee_reg = int(consts["EEPROM_REG"], 16)
    assert bringup.PEER_MONITOR["i2c"] == (ee_reg, *bringup.peer_eeprom(ee_reg, 2))
    assert bringup.peer_eeprom(0, 2) == [0xC3, 0xC2] and bringup.peer_eeprom(63, 2) == [0xC3 ^ 63, 0xC3]
