"""usb_device.py's register writes against the fake bridge (the firmware itself: toolchain/tests/test_usb_device.py)."""
import usb_device
from emu.usb_device import build, report
from emu_host import ENG0, E_ROLE, RUN, Bridge, Chip
from test_emu_host import FakeBridgePort


def test_plug_and_move(monkeypatch):
    monkeypatch.setattr(usb_device.time, "sleep", lambda s: None)
    port = FakeBridgePort()
    chip = Chip(Bridge(port))
    usb_device.plug(chip)
    prog = build().program_bytes()
    assert bytes(port.mem[0x1000 + i] for i in range(len(prog))) == prog
    assert port.mem[ENG0 + E_ROLE] == 1 and port.mem[RUN] == 1
    usb_device.move(chip, 3, -2)
    assert port.tx == report(3, -2)


def test_a_report_never_splits(monkeypatch):
    """With three words waiting (a doorbell was taken) there is room for one: it waits for two."""
    port = FakeBridgePort()
    port.pending = 3
    seen = []

    def sleep(_):
        seen.append(list(port.tx))
        port.pending -= 1
    monkeypatch.setattr(usb_device.time, "sleep", sleep)
    usb_device.move(Chip(Bridge(port)), 1, 1)
    assert seen == [[]] and port.tx == report(1, 1)
