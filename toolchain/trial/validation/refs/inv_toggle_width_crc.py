"""Reference for inv_toggle_width_crc: every transition is an unbounded COND. tx times a 1's long
run with a RAW DELAY before the COND (branches cost the same taken or not); the receivers measure
each run with MEAS, feed each bit to the CRC unit (CRC-16/XMODEM) and push when the residue is 0."""
from emu.desc import Description
from emu.isa import INF

T = 160
CAL = (24, 20)    # tuned: the fixed cycles tx spends from an edge to the next FALL's, RISE's start


def build(cal=None):
    cal = CAL if cal is None else cal
    d = Description("toggle_width_crc", parties=("tx", "rx"), tolerance_ppm=20000)
    line = d.line("line", owner="tx", idle=1)
    d.crc(width=16, poly=0x1021, init=0x0000, xorout=0, lsb_first=False)
    gap = d.profile("GAP", nom=1000, min=0, max=INF)
    sync = d.profile("SYNC", nom=3 * T, min=0, max=INF)
    run = d.profile("RUN", nom=T, min=0, max=INF)

    def tx_bit(c):
        """tx: the next bit (r0's top, r1 shifted in behind it), and for a 1 a wait of a unit."""
        with d.only("tx"):
            d.alu("shr", "r2", "r0", 15)
            d.alu("shl", "r0", "r0", 1)
            d.alu("shr", "r3", "r1", 15)
            d.alu("or", "r0", "r0", "r3")
            d.alu("shl", "r1", "r1", 1)
            skip = f"z{len(d.steps)}"
            d.br(skip, cond="z", reg="r2")
            d.raw_delay(2 * T - c)
            d.label(skip)
            d.nop()

    def rx_bit():
        """rx, mon: the run in r2 to a bit: crc, the shift pair r4:r5, bad runs into r7."""
        with d.only("rx", "mon"):
            d.alu("lt", "r3", "r2", 80)          # under 2 us: a glitch
            d.alu("or", "r7", "r7", "r3")
            d.alu("lt", "r3", "r2", 400)         # 10 us or more: too long
            d.alu("xor", "r3", "r3", 1)
            d.alu("or", "r7", "r7", "r3")
            d.alu("lt", "r3", "r2", 240)         # 6 us: 1T or 2T
            d.alu("xor", "r3", "r3", 1)
            d.crc_feed("r3", 1)
            d.alu("shl", "r4", "r4", 1)
            d.alu("shr", "r2", "r5", 15)
            d.alu("or", "r4", "r4", "r2")
            d.alu("shl", "r5", "r5", 1)
            d.alu("or", "r5", "r5", "r3")

    d.label("frame")
    with d.only("tx"):
        d.pop("r0")
        d.crc_reset()
        d.crc_feed("r0", 16)
        d.crc_get("r1")
    with d.only("rx", "mon"):
        d.crc_reset()
        d.li("r7", 0)
    d.li("r6", 16)
    d.cond("fall", line, owner="tx", prof=gap)
    d.cond("rise", line, owner="tx", prof=sync, meas="r2")
    with d.only("rx", "mon"):
        d.alu("lt", "r3", "r2", 400)             # the sync: 10-14 us
        d.alu("or", "r7", "r7", "r3")
        d.alu("lt", "r3", "r2", 560)
        d.alu("xor", "r3", "r3", 1)
        d.alu("or", "r7", "r7", "r3")
    d.label("pair")
    tx_bit(cal[0])
    d.cond("fall", line, owner="tx", prof=run, meas="r2")
    rx_bit()
    tx_bit(cal[1])
    d.cond("rise", line, owner="tx", prof=run, meas="r2")
    rx_bit()
    d.alu("sub", "r6", "r6", 1)
    d.br("pair", cond="nz", reg="r6")
    with d.only("rx", "mon"):
        d.crc_get("r3")
        d.alu("or", "r3", "r3", "r7")
        d.br("frame_end", cond="nz", reg="r3")
        d.push("r4")
        d.label("frame_end")
        d.nop()
    d.br("frame")
    return d
