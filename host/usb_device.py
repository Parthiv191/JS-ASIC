"""Run the chip as a USB low-speed mouse (toolchain/emu/usb_device.py) and move it from this PC.

    python usb_device.py --port COM5          # plugs in, draws squares; Ctrl-C unplugs

usb_device.md, beside this file, has the wiring, the bitstream it needs, the steps and what not to do. Untested on
a real computer."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "toolchain"))

from emu.isa import Role  # noqa: E402
from emu.usb_device import build, report  # noqa: E402

from emu_host import SOFT_RESET, TX_DEPTH, Chip  # noqa: E402

SQUARE = [(5, 0)] * 20 + [(0, 5)] * 20 + [(-5, 0)] * 20 + [(0, -5)] * 20


def plug(chip: Chip) -> None:
    chip.load(build())                  # stops the engines, which lets the pull-up go
    chip.write(SOFT_RESET, [1])
    time.sleep(0.5)                     # long enough for the computer to see the unplug
    chip.set_role(0, Role.P1)
    chip.run(1)


def move(chip: Chip, dx: int, dy: int, buttons: int = 0, timeout: float = 60.0) -> None:
    """Waits for room for both words and sends them in one frame: a doorbell whose report is late leaves the
    firmware in a POP, deaf to the bus. TimeoutError when the computer doesn't poll, as when it didn't enumerate."""
    end = time.monotonic() + timeout
    while chip.fifo_counts(0)[0] > TX_DEPTH - 2:
        if time.monotonic() > end:
            raise TimeoutError("the computer isn't polling the mouse")
        time.sleep(0.001)
    chip.tx_push(0, report(dx, dy, buttons))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", required=True)
    chip = Chip.open(ap.parse_args().port)
    plug(chip)
    try:
        while True:
            for step in SQUARE:
                move(chip, *step)
    except KeyboardInterrupt:
        pass
    finally:
        chip.run(0)
