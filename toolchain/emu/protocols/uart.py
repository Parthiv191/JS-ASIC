"""UART: one start bit, 5..9 data bits LSB first, an optional parity bit, one or two stop bits
(8N1 by default; 8E1, 8O1 and 8N2 are common too).

The transmitter owns the line; the receiver and a monitor follow it. The start edge is an
unbounded COND, so idle time between frames is free, and a framing error (low stop bit,
or a short start bit) aborts back to the frame start to wait for the next start edge.

With two stop bits the transmitter sends both, but the receivers check only the first, at its
middle, and then wait for the next start edge, as real UARTs do: so they also take frames sent
with one stop bit, back to back at bit periods an 8N1 image accepts. The second is the start
edge's nominal time, a bit after the first stop bit ends, which nobody follows; the receivers'
steps are 8N1's. (Until 12-04 it was a RAW DELAY in the transmitter's role block, which ran
during the first stop bit, so only one went out: the held-out oracle found it.)

With parity, the transmitter computes the parity bit in its role block, and the receiver and a
monitor push the data bits with the parity bit above them (bit `data_bits`), straight from the
XFER; `parity_ok` checks such a word. Checking it on the chip would cost the receivers ~30 cycles
after the stop bit, which a back-to-back start edge doesn't leave below ~150-cycle bits.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec, slack

PARITIES = ("none", "even", "odd")


def parity_bit(word: int, parity: str) -> int:
    """The bit that makes the count of ones in `word` plus it even (or odd)."""
    ones = bin(word).count("1") & 1
    return ones if parity == "even" else ones ^ 1


def parity_ok(word: int, data_bits: int, parity: str) -> bool:
    """Whether a received word (the data bits, the parity bit above them) has the right parity."""
    return parity == "none" or (word >> data_bits & 1) == parity_bit(word & ((1 << data_bits) - 1), parity)


def fold_parity(d: Description, rd: str, tmp: str, width: int) -> None:
    """rd := the XOR of rd's low `width` bits (up to 16), in bit 0; the bits above it are junk."""
    for shift in (8, 4, 2, 1):
        if shift < width:
            d.alu("shr", tmp, rd, shift)
            d.alu("xor", rd, rd, tmp)


def build(bit_cycles: int = 20, data_bits: int = 8, tolerance_ppm: int = 20000, parity: str = "none",
          stop_bits: int = 1) -> Description:
    if parity not in PARITIES:
        raise ValueError(f"parity must be one of {PARITIES}, got {parity!r}")
    if stop_bits not in (1, 2):
        raise ValueError(f"stop_bits must be 1 or 2, got {stop_bits}")
    P = bit_cycles
    s = slack(P, tolerance_ppm)
    n = data_bits + (parity != "none")
    d = Description("uart", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    line = d.line("line", owner="tx", idle=1)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    d.abort_to("frame")
    d.label("frame")
    # The start edge: unbounded for the receivers. With two stop bits it comes a bit after the
    # first stop bit ends, at the earliest: the line stays high for the second, which nobody
    # follows (the transmitter finishes the first's HOLD as it starts it, so a delay in its role
    # block would run during the first stop bit, not after it)
    gap = d.profile("STOP2", nom=P, min=0, max=INF) if stop_bits == 2 else None
    with d.only("tx"):
        d.pop("r0")
        if parity != "none":
            # r1 := r0's data bits with the parity bit above them
            d.alu("and", "r0", "r0", (1 << data_bits) - 1)
            d.alu("or", "r1", "r0", 0)
            fold_parity(d, "r1", "r2", data_bits)
            d.alu("and", "r1", "r1", 1)
            if parity == "odd":
                d.alu("xor", "r1", "r1", 1)
            d.alu("shl", "r1", "r1", data_bits)
            d.alu("or", "r1", "r1", "r0")
    d.cond("fall", line, owner="tx", prof=gap)
    d.hold(line, 0, owner="tx", prof=bit, abort=True)
    d.xfer(n, line, owner="tx", prof=bit, src="r0" if parity == "none" else "r1", dst="fifo", check=True)
    d.hold(line, 1, owner="tx", prof=bit, abort=True)   # the (first) stop bit
    d.br("frame")
    return d


def wire_word(word: int, data_bits: int = 8, parity: str = "none", **_) -> int:
    """What the receivers push for a transmitted word: its data bits, the parity bit above them."""
    word &= (1 << data_bits) - 1
    return word if parity == "none" else word | parity_bit(word, parity) << data_bits


def payload(rng, n: int, data_bits: int = 8, **_) -> dict[str, list[int]]:
    return {"tx": [rng.randrange(1 << data_bits) for _ in range(n)]}


SPEC = ProtocolSpec(
    name="uart",
    build=build,
    # At 2% the compiler needs P >= 19 (isa §6 T5-watch: the receiver's BR and ROLE_IF before the
    # next start edge). 347 is 115200 baud at the 40 MHz sign-off clock.
    defaults=dict(bit_cycles=20, data_bits=8, tolerance_ppm=20000, parity="none", stop_bits=1),
    space=dict(bit_cycles=[19, 20, 32, 347], data_bits=[5, 6, 7, 8], tolerance_ppm=[0, 5000, 20000],
               parity=["none", "even", "odd"], stop_bits=[1, 2]),
    payload=payload,
)
