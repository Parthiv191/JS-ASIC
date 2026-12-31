"""Reference for real_a_biss_c_position_read (host words: the 26 data bits in wire order), from the card.

One clocked lane (data `slo`, clock `ma`, cpol 1, cpha 0): the master captures at each fall, the
encoder launches after each rise. The frame is a run of XFERs the master clocks back to back: the
header (idle, LAT, ACK), the STR search one bit at a time, CDS, 16 + 10 data bits straight from the
encoder's TX FIFO (src = FIFO, as a clock follower can't POP), and the CRC, which the encoder
works out from what it sent. After the last rise the encoder pulls `slo` low (STP) and raises it
20 us later; the master waits for that rise.
"""
from emu.desc import Description
from emu.isa import INF

H = 38                  # MA half period: 950 ns low; high 1000-1150 ns between XFERs


def build(tol=20000, fault=None):
    """`fault` plants a bug for the probes: nocrc (master ignores the CRC), impatient (master
    clocks on after STP without waiting for SLO high), nobusy (master takes a 0 after ACK as STR
    missing at once: no busy bits), sluggish (encoder's CRC 10 cycles slower, so C5 comes 500 ns after its rise)."""
    d = Description("biss", parties=("enc", "master"), tolerance_ppm=tol)
    ma = d.line("ma", owner="master", idle=1)
    slo = d.line("slo", owner="enc", idle=1)
    lane = d.lane("biss", data=slo, clk=ma, cpol=1, cpha=0, ldelay=0)
    d.crc(width=6, poly=0x03, init=0, xorout=0x3F)
    clk = d.profile("CLK", nom=H, min=0, max=INF)
    tout = d.profile("TOUT", nom=800, min=0, max=INF)          # STP to SLO high: 20 us

    # all: r3 the header bits, r4 a bit read, r6 the STR count; r1, r2 the data words, r5 the CRC
    # master: r7 the host's "do a read" word
    d.label("read")
    with d.only("master"):
        if fault == "impatient":         # SLO not awaited, and the next read 20 us after STP
            d.raw_delay(800)
        else:
            d.raw_delay(3600)            # the next f1 7200 cycles after SLO high: reads 275 us apart
            d.raw_delay(3600)
        d.pop("r7")
    d.li("r3", 0b011)                    # f1 idle 1, f2 LAT 1, f3 ACK 0 (LSB first)
    d.xfer(3, lane, owner="enc", prof=clk, src="r3", dst="r3")
    d.alu("xor", "r6", "r3", 0b011)
    d.br("abandon", cond="nz", reg="r6")
    d.li("r6", 1 if fault == "nobusy" else 9)
    d.label("str")
    d.xfer(1, lane, owner="enc", prof=clk, src="ones", dst="r4")
    d.br("got", cond="nz", reg="r4")
    d.alu("sub", "r6", "r6", 1)
    d.br("str", cond="nz", reg="r6")
    d.br("abandon")
    d.label("got")
    d.xfer(1, lane, owner="enc", prof=clk, src="zero", dst="r4")         # CDS
    d.xfer(16, lane, owner="enc", prof=clk, src="fifo", dst="r1", msb_first=True)
    with d.only("enc"):
        d.crc_reset()
        d.crc_feed("r1", 16)
    d.xfer(10, lane, owner="enc", prof=clk, src="fifo", dst="r2", msb_first=True)
    with d.only("enc"):
        d.crc_feed("r2", 10)
        if fault == "sluggish":
            d.raw_delay(10)
        d.crc_get("r5")
    d.xfer(6, lane, owner="enc", prof=clk, src="r5", dst="r5", msb_first=True)   # ends with STP's rise
    with d.only("enc"):
        d.raw_set(slo, 0)                # STP, then the timeout
    with d.only("master", "mon"):
        d.br("drop", cond="nz", reg="r4")                # CDS must be 0
        d.crc_reset()
        d.crc_feed("r1", 16)
        d.crc_feed("r2", 10)
        d.crc_get("r6")
        d.alu("eq", "r6", "r6", "r5")
        if fault != "nocrc":
            d.br("drop", cond="z", reg="r6")
        d.push("r1")
        d.push("r2")
    d.label("drop")
    if fault == "impatient":
        d.br("read")
    d.cond("rise", slo, owner="enc", prof=tout)
    d.br("read")

    # no ACK, or no STR by f12: 40 us, and SLO high, before the next read
    d.label("abandon")
    with d.only("master"):               # the others wait in the next header
        d.raw_delay(3000)                # 75 us: with the 7200 before f1, reads stay 250 us apart
        d.label("wait")
        d.raw_jpin(slo, 1, "high")
        d.br("wait")
        d.label("high")
        d.nop()
    d.br("read")
    return d
