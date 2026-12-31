"""DCC baseline packets, a reference attempt from the card alone.

Every bit starts with a rising edge (its first half high, its second low). Every role follows
that rise (an unbounded COND), holds 58 us, and then takes one 38 us slot (an unclocked 1-bit
XFER) whose sample lands 77 us after the rise: low there is a 1 (its second half has begun),
high a 0. The station drives the slot's level from the bit it sends. The slot's value is the
wire's (a push-pull line), so every role branches on it alike: a 1 ends at the next rise, a 0
falls, then rises. Every role tracks the packet's framing from those values (clean registers),
so the station's stream end (a 0 slot right after an end bit) takes the same path everywhere.
The station sends each packet as its own stream.
"""
from emu.desc import Description
from emu.isa import INF

HALF1, HALF0 = 2320, 4000       # 58 us, 100 us
SLOT = 1520                     # 38 us, sampled 19 us in: 77 us after the bit's rise
PRE = 16


def build():
    d = Description("dcc", parties=("station", "decoder"), tolerance_ppm=20000)
    track = d.line("track", owner="station", idle=0)
    gap = d.profile("GAP", nom=42000, min=0, max=INF)               # a stream's first rise: >= 1 ms idle
    hold1 = d.profile("H1", nom=HALF1)
    slot = d.profile("SLOT", nom=SLOT)
    rise1 = d.profile("R1", nom=2 * HALF1 - HALF1 - SLOT, min=0, max=INF)   # a 1's end
    fall0 = d.profile("F0", nom=HALF0 - HALF1 - SLOT, min=0, max=INF)       # a 0's middle
    rise0 = d.profile("R0", nom=HALF0, min=0, max=INF)                      # a 0's end
    endp = d.profile("END", nom=40000, min=0, max=INF)                      # >= 1 ms high after a stream

    # every role: r3 the slot, r6 the bit's place in the packet (0: looking for a preamble),
    # r7 the preamble's ones then the error byte, r1 address << 8 | instruction, r4 scratch.
    # the station: r0 preamble bits left, r5 and r2 the packet's other bits, MSB first
    d.label("stream")
    with d.only("station"):
        d.pop("r0")
        d.alu("shr", "r5", "r0", 8)                 # A
        d.alu("and", "r2", "r0", 0xFF)              # D
        d.alu("xor", "r4", "r5", "r2")              # X
        d.alu("shl", "r5", "r5", 7)
        d.alu("shr", "r0", "r2", 2)
        d.alu("or", "r5", "r5", "r0")               # 0 A 0 D7..D2
        d.alu("shl", "r2", "r2", 14)
        d.alu("shl", "r4", "r4", 5)
        d.alu("or", "r2", "r2", "r4")
        d.alu("or", "r2", "r2", 0x10)               # D1 D0 0 X 1, then 0: the stream's end
        d.li("r0", PRE)
    d.li("r6", 0)
    d.li("r7", 0)
    d.cond("rise", track, owner="station", prof=gap)
    d.hold(track, 1, owner="station", prof=hold1)  # every rise: the HOLD follows at once (T5-overrun)
    d.label("bit")
    with d.only("station"):                        # r4 := the slot's level: 0 for a 1 bit
        d.br("pre", "nz", "r0")
        d.alu("shr", "r4", "r5", 15)
        d.alu("xor", "r4", "r4", 1)
        d.alu("shl", "r5", "r5", 1)
        d.alu("shr", "r1", "r2", 15)
        d.alu("or", "r5", "r5", "r1")
        d.alu("shl", "r2", "r2", 1)
        d.br("gen")
        d.label("pre")
        d.alu("sub", "r0", "r0", 1)
        d.li("r4", 0)
        d.label("gen")
    d.xfer(1, track, owner="station", prof=slot, src="r4", dst="r3")
    d.br("zero", "nz", "r3")

    # ---- a 1
    with d.only("station"):
        d.raw_set(track, 0)                         # restates the slot's level
    d.br("hunt1", "z", "r6")
    d.alu("eq", "r4", "r6", 27)
    d.br("end1", "nz", "r4")
    d.alu("eq", "r4", "r6", 9)
    d.br("bad1", "nz", "r4")
    d.alu("eq", "r4", "r6", 18)
    d.br("bad1", "nz", "r4")
    d.alu("lt", "r4", "r6", 19)
    d.br("ad1", "nz", "r4")
    d.alu("shl", "r7", "r7", 1)
    d.alu("or", "r7", "r7", 1)
    d.br("next1")
    d.label("ad1")
    d.alu("shl", "r1", "r1", 1)
    d.alu("or", "r1", "r1", 1)
    d.label("next1")
    d.alu("add", "r6", "r6", 1)
    d.br("rise1")
    d.label("end1")
    with d.only("decoder", "mon"):
        d.alu("shr", "r4", "r1", 8)
        d.alu("xor", "r4", "r4", "r1")
        d.alu("xor", "r4", "r4", "r7")
        d.alu("and", "r4", "r4", 0xFF)
        d.br("pushed", "nz", "r4")                  # a wrong error byte: dropped
        d.push("r1")
    d.label("pushed")
    d.label("bad1")
    d.li("r6", 0)
    d.li("r7", 0)
    d.br("rise1")
    d.label("hunt1")
    d.alu("add", "r7", "r7", 1)
    d.label("rise1")
    d.cond("rise", track, owner="station", prof=rise1)
    d.hold(track, 1, owner="station", prof=hold1)
    d.br("bit")

    # ---- a 0, or the station's stream end (a 0 right after an end bit)
    d.label("zero")
    with d.only("station"):
        d.raw_set(track, 1)
    d.alu("or", "r4", "r6", "r7")
    d.br("end0", "z", "r4")
    d.br("pkt0", "nz", "r6")
    d.alu("lt", "r4", "r7", 10)                     # looking: a start bit after 10 ones or more
    d.br("short0", "nz", "r4")
    d.li("r6", 1)
    d.li("r7", 0)
    d.li("r1", 0)
    d.br("fall0")
    d.label("short0")
    d.li("r7", 0)
    d.br("fall0")
    d.label("pkt0")
    d.alu("eq", "r4", "r6", 27)
    d.br("bad0", "nz", "r4")                        # the end bit is a 1
    d.alu("eq", "r4", "r6", 9)
    d.br("next0", "nz", "r4")
    d.alu("eq", "r4", "r6", 18)
    d.br("next0", "nz", "r4")
    d.alu("lt", "r4", "r6", 19)
    d.br("ad0", "nz", "r4")
    d.alu("shl", "r7", "r7", 1)
    d.br("next0")
    d.label("ad0")
    d.alu("shl", "r1", "r1", 1)
    d.label("next0")
    d.alu("add", "r6", "r6", 1)
    d.br("fall0")
    d.label("bad0")
    d.li("r6", 0)
    d.li("r7", 0)
    d.label("fall0")
    d.cond("fall", track, owner="station", prof=fall0)
    d.cond("rise", track, owner="station", prof=rise0)
    d.hold(track, 1, owner="station", prof=hold1)
    d.br("bit")
    d.label("end0")
    d.cond("fall", track, owner="station", prof=endp)
    d.br("stream")
    return d
