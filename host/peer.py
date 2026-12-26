"""The PC side of the Arduino peer (fpga/arduino/jsasic_peer): pick a mode, read what it reports.

    peer = Peer.open("COM7")               # pyserial, 115200 baud; waits for the READY line
    peer.run("i2c-ctl-read")               # a one-shot mode: its lines through DONE
    peer.mode("uart-tx"); peer.lines(10)   # a listening mode: what it reports for 10 s

    python peer.py --port COM7 i2c-ctl-write                       # one transaction
    python peer.py --port COM7 i2c-ctl-write --count 120 --every 1 # alongside bringup.py --repeat 100
    python peer.py --port COM7 uart-tx --listen 30                 # print what arrives for 30 s

It exits 1 if the sketch printed any ERR line. The sketch prints one line per event, its first
word the kind: READY, MODE, SENT, GOT, OK, ERR, INFO, DONE (fpga/arduino/README.md). SENT and GOT
carry hex bytes after an optional `label:`.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass

BAUD = 115200
# name: (key, one-shot), as the sketch's MODES table has them; test_peer.py checks they agree
MODES = {
    "uart-tx": ("t", False),
    "uart-rx": ("r", True),
    "i2c-eeprom": ("e", False),
    "spi-flash": ("f", False),
    "i2c-ctl-write": ("w", True),
    "i2c-ctl-read": ("g", True),
    "spi-ctl": ("s", True),
    "monitor-uart": ("u", True),
    "monitor-spi": ("m", True),
    "monitor-i2c": ("i", True),
    "monitor-spi-dev": ("M", True),
    "monitor-i2c-dev": ("I", True),
    "pulse": ("p", False),
    "latency": ("l", False),
    "idle": ("x", False),
}
KINDS = ("READY", "MODE", "SENT", "GOT", "OK", "ERR", "INFO", "DONE")


@dataclass
class Line:
    kind: str                       # one of KINDS, or "?" for a line the sketch didn't write
    text: str                       # what follows the kind
    label: str | None = None        # SENT, GOT: the word before ':' (mosi, miso, reg, ...)
    data: list[int] | None = None   # SENT, GOT: the bytes

    def __str__(self) -> str:
        return f"{self.kind} {self.text}".rstrip() if self.kind != "?" else self.text


def parse(raw: str) -> Line:
    """One line of the sketch's output. SENT and GOT must carry only two-digit hex bytes after
    the label, else the line is "?"."""
    s = raw.strip()
    kind, _, text = s.partition(" ")
    if kind not in KINDS:
        return Line("?", s)
    ln = Line(kind, text)
    if kind in ("SENT", "GOT"):
        words = text.split()
        if words and words[0].endswith(":"):
            ln.label, words = words[0][:-1], words[1:]
        if not all(len(w) == 2 and all(c in "0123456789abcdefABCDEF" for c in w) for w in words):
            return Line("?", s)
        ln.data = [int(w, 16) for w in words]
    return ln


class Peer:
    """The sketch over `port`: anything with write(bytes) and readline() -> bytes, which returns
    what it has (maybe b"" or part of a line) when its timeout runs out, as pyserial's does.
    `echo(line)` sees every line read."""

    def __init__(self, port, echo=None):
        self.port = port
        self.echo = echo
        self._partial = b""

    @classmethod
    def open(cls, device: str, baud: int = BAUD, boot: float = 3.0, echo=None) -> "Peer":
        try:
            import serial  # only needed for a real port
        except ImportError:
            raise SystemExit("a real port needs pyserial: pip install pyserial") from None
        port = serial.Serial()
        port.port, port.baudrate, port.timeout = device, baud, 0.05
        port.dtr = False          # where the driver allows it, opening doesn't reset an Uno or Mega
        port.rts = False
        port.open()
        peer = cls(port, echo)
        peer.hello(boot)
        return peer

    def hello(self, boot: float = 3.0) -> Line:
        """The READY line: asks for it ('v'), and waits `boot` seconds, long enough for a board
        that reset on open (its bootloader eats the 'v', then the sketch prints READY itself)."""
        for wait in (boot, min(boot, 1.0)):
            self.port.write(b"v")
            got = self.lines(wait, until="READY")
            if got and got[-1].kind == "READY":
                return got[-1]
        raise TimeoutError("no READY line: is jsasic_peer loaded, and the port at 115200 baud?")

    def lines(self, timeout: float, until: str | None = None) -> list[Line]:
        """The lines that arrive within `timeout` seconds, parsed, through the first of kind
        `until` if one comes."""
        out = []
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            raw = self.port.readline()
            if not raw:
                continue
            if not raw.endswith(b"\n"):       # the port's timeout cut a line: keep the part
                self._partial += raw
                continue
            raw, self._partial = self._partial + raw, b""
            ln = parse(raw.decode("ascii", "replace"))
            out.append(ln)
            if self.echo is not None:
                self.echo(ln)
            if until is not None and ln.kind == until:
                break
        return out

    def mode(self, name: str, timeout: float = 2.0) -> list[Line]:
        """Press `name`'s key: the lines through its MODE line. KeyError for a mode the sketch
        doesn't have, TimeoutError if no MODE line for it comes."""
        key, _ = MODES[name]
        self.port.write(key.encode())
        got = self.lines(timeout, until="MODE")
        if not got or got[-1].kind != "MODE" or got[-1].text != name:
            raise TimeoutError(f"no 'MODE {name}' line within {timeout} s (got {[str(g) for g in got]})")
        return got

    def run(self, name: str, timeout: float = 5.0) -> list[Line]:
        """A one-shot mode's transaction: the lines through its DONE line."""
        if not MODES[name][1]:
            raise ValueError(f"{name} is a listening mode: use mode() and lines()")
        got = self.mode(name)
        got += self.lines(timeout, until="DONE")
        if got[-1].kind != "DONE":
            raise TimeoutError(f"no 'DONE {name}' line within {timeout} s")
        return got


def summary(lines: list[Line]) -> dict[str, int]:
    return {k: sum(ln.kind == k for ln in lines) for k in ("OK", "ERR", "?")}


def main(argv=None, port=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="the Arduino's serial port, e.g. COM7")
    ap.add_argument("mode", choices=list(MODES))
    ap.add_argument("--count", type=int, default=1, help="one-shot modes: how many transactions")
    ap.add_argument("--every", type=float, default=1.0, help="one-shot modes: seconds from one to the next")
    ap.add_argument("--listen", type=float, default=10.0, help="listening modes: seconds to print what arrives")
    args = ap.parse_args(argv)
    if port is None and args.port is None:
        ap.error("--port is required")
    peer = Peer.open(args.port, echo=print) if port is None else Peer(port, echo=print)
    if port is not None:
        peer.hello()
    seen: list[Line] = []
    if MODES[args.mode][1]:
        for i in range(args.count):
            t0 = time.monotonic()
            seen += peer.run(args.mode)
            if i + 1 < args.count:
                time.sleep(max(0.0, args.every - (time.monotonic() - t0)))
    else:
        seen += peer.mode(args.mode)
        seen += peer.lines(args.listen)
    s = summary(seen)
    print(f"peer: {s['OK']} OK, {s['ERR']} ERR, {s['?']} unparsed")
    return 1 if s["ERR"] else 0


if __name__ == "__main__":
    sys.exit(main())
