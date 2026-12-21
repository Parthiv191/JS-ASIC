"""A reference attempt: the library's UART at the card's rate."""
from emu.protocols import get


def build():
    return get("uart").build(bit_cycles=round(40_000_000 / 115200))
