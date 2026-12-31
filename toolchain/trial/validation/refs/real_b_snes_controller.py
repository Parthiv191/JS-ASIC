"""SNES pad / console: a reference attempt from the card alone.

The console raises latch (an unbounded COND, so the pad and monitor wait for it), holds it in a
role block (RAW DELAY, RAW SET 0), then clocks 16 bits on a cpol 1, cpha 0 lane: the console
samples on each clock fall, the pad launches the next bit on each rise. The pad and monitor
skip the console's block and start the XFER right after the latch rise, so the pad's bit 0 is on
`data` within a few cycles. The pad sends its host word from the FIFO (it is the levels), then
sets `data` high. The console and monitor push the complement of what they read.
"""
from emu.desc import Description
from emu.isa import INF


def build():
    d = Description("snes", parties=("pad", "console"), tolerance_ppm=20000)
    latch = d.line("latch", owner="console", idle=0)
    clock = d.line("clock", owner="console", idle=1)
    data = d.line("data", owner="pad", idle=1)
    lane = d.lane("L", data, clk=clock, cpol=1, cpha=0)
    gap = d.profile("GAP", nom=4200, min=0, max=INF)       # 105 us from the last clock rise (or the start)
    half = d.profile("HALF", nom=240, min=0, max=INF)      # 6 us halves
    d.label("poll")
    with d.only("console"):
        d.pop("r7")                                        # one host word per poll
    d.cond("rise", latch, owner="console", prof=gap)
    with d.only("console"):
        d.raw_delay(476)                                   # latch high 12 us
        d.raw_set(latch, 0)
    d.xfer(16, lane, owner="pad", prof=half, src="fifo", dst="r0", msb_first=True)
    with d.only("pad"):
        d.raw_set(data, 1)                                 # released after the 16th rise
    with d.only("console", "mon"):
        d.li("r1", 0xFFFF)
        d.alu("xor", "r0", "r0", "r1")                     # a low = pressed = 1
        d.push("r0")
    d.br("poll")
    return d
