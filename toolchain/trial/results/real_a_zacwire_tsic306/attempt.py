"""ZACwire, TSic 306 format: an 11-bit reading in two packets of start + 8 data bits (MSB first) +
even parity, T = 125 us (5000 cycles at 40 MHz), one push-pull line `zac` owned by `tsic`, idle 1.

Every bit is a COND FALL the sensor does (everyone re-anchors on it) and a 1-bit XFER of one bit
window, which the receivers sample at its middle: T/2 after the fall (high = 1, low = 0). The sensor
drives the XFER's bit from ZERO (the line is already low) and ends the low in its own role block,
which nobody follows: a RAW DELAY, and a RAW SET 1 after T/4 (a 1), T/2 (the start bit) or 3T/4 (a 0).

Timeline (sensor): POP the reading, then packet 1's start fall 60000 cycles (1.5 ms) after the end
of the previous reading's last window (or after start-up), 9 bit falls each one window after the
one before, packet 2's start fall two windows after packet 1's parity fall (one stop window), and
its 9 bits. A POP stall only lengthens the gap (T5-stall: the next step is the unbounded start fall).

Receivers (mcu, monitor): the start of a reading is an unbounded followed fall; the falls inside a
reading are bounded with ABORT, wide enough for any sender in the card's tolerance (T +-15 %, edges
+-5 % T, stop 0.5-2 T), so a receiver that has lost count times out in the >= 1 ms gap before the
next reading and starts over there (abort to the reading start). A reading is pushed as
packet1 << 8 | packet2 only when both packets have even parity.
"""
from emu.desc import MON, Description
from emu.isa import INF

T = 5000                # bit window, cycles at 40 MHz
GAP = 60000             # sender: high from the end of a reading to the next reading's first fall
RX = ("mcu", MON)

# Cycles the sensor spends from its COND FALL's action to the first cycle of the low-time RAW DELAY
# (XFER issue, ROLE_IF); measured on the model, so the lows come out at 1250 / 2500 / 3750.
OVH_START = 6
OVH_BIT = 8


def _parity9(d: Description, r: str, t: str) -> None:
    """t := XOR of the low 9 bits of r."""
    d.alu("shr", t, r, 8)
    d.alu("xor", t, t, r)
    d.alu("shr", "r7", t, 4)
    d.alu("xor", t, t, "r7")
    d.alu("shr", "r7", t, 2)
    d.alu("xor", t, t, "r7")
    d.alu("shr", "r7", t, 1)
    d.alu("xor", t, t, "r7")
    d.alu("and", t, t, 1)


def _sender_packet(d: Description, data_from_r0) -> None:
    """Sensor: r1 := the packet's 9 bits (8 data bits, then even parity), r2 := its first bit."""
    data_from_r0()                          # r1 := the 8 data bits
    d.alu("shr", "r6", "r1", 4)
    d.alu("xor", "r6", "r6", "r1")
    d.alu("shr", "r7", "r6", 2)
    d.alu("xor", "r6", "r6", "r7")
    d.alu("shr", "r7", "r6", 1)
    d.alu("xor", "r6", "r6", "r7")
    d.alu("and", "r6", "r6", 1)             # parity of the data
    d.alu("shl", "r1", "r1", 1)
    d.alu("or", "r1", "r1", "r6")           # 9 bits, MSB first from bit 8
    d.alu("shr", "r2", "r1", 8)
    d.alu("and", "r2", "r2", 1)
    d.alu("shl", "r1", "r1", 1)


def build() -> Description:
    d = Description("zacwire_tsic306", parties=("tsic", "mcu"), tolerance_ppm=20000)
    zac = d.line("zac", owner="tsic", idle=1)

    bit = d.profile("BIT", nom=T)                                   # one window, sampled at T/2
    first = d.profile("FIRST", nom=GAP, min=0, max=INF)             # a reading's first fall
    inpkt = d.profile("INPKT", nom=0, min=0, max=T)                 # the next bit's fall
    stop = d.profile("STOP", nom=T, min=0, max=4 * T)               # packet 2's start fall

    def packet(start_prof, idx: int, abort: bool) -> None:
        # start bit
        d.cond("fall", zac, owner="tsic", prof=start_prof, abort=abort)
        d.xfer(1, zac, owner="tsic", prof=bit, src="zero", dst="discard")
        with d.only("tsic"):
            d.raw_delay(T // 2 - OVH_START)
            d.raw_set(zac, 1)
        with d.only(*RX):
            d.li("r1", 0)
        d.li("r4", 9)
        # 8 data bits and the parity bit
        d.label(f"bits{idx}")
        d.cond("fall", zac, owner="tsic", prof=inpkt, abort=True)
        d.xfer(1, zac, owner="tsic", prof=bit, src="zero", dst="r3")
        with d.only("tsic"):
            d.raw_delay(T // 4 - OVH_BIT)
            d.br(f"one{idx}", cond="nz", reg="r2")
            d.raw_delay(T // 2)
            d.label(f"one{idx}")
            d.raw_set(zac, 1)
            d.alu("shr", "r2", "r1", 8)     # the next bit
            d.alu("and", "r2", "r2", 1)
            d.alu("shl", "r1", "r1", 1)
        with d.only(*RX):
            d.alu("shl", "r1", "r1", 1)
            d.alu("or", "r1", "r1", "r3")
        d.alu("sub", "r4", "r4", 1)
        d.br(f"bits{idx}", cond="nz", reg="r4")

    d.abort_to("reading")
    d.label("reading")
    with d.only("tsic"):
        d.pop("r0")                         # the 11-bit reading
        _sender_packet(d, lambda: (d.alu("shr", "r1", "r0", 8), d.alu("and", "r1", "r1", 7)))
    packet(first, 1, abort=False)
    with d.only(*RX):
        d.alu("or", "r0", "r1", 0)          # packet 1's 9 bits
    with d.only("tsic"):
        _sender_packet(d, lambda: d.alu("and", "r1", "r0", 0xFF))
    packet(stop, 2, abort=True)
    with d.only(*RX):
        _parity9(d, "r0", "r5")
        _parity9(d, "r1", "r6")
        d.alu("or", "r5", "r5", "r6")
        d.br("done", cond="nz", reg="r5")   # a parity error in either packet: no push
        d.alu("shr", "r0", "r0", 1)
        d.alu("shl", "r0", "r0", 8)
        d.alu("shr", "r1", "r1", 1)
        d.alu("or", "r0", "r0", "r1")
        d.push("r0")
    d.label("done")
    d.br("reading")
    return d
