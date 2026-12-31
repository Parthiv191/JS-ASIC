"""Reference for spi_ddr_exchange: every role bit-banged with RAW, in its own role block.

A clocked lane captures on one edge kind only, so DDR is polled: the target and the monitor wait
for each sck edge with RAW JPIN. The target takes R with POP, so it may not follow a timed step
after it (isa §6 T5-stall): no role has a timed step at all.
"""
from emu.desc import Description

H = 120          # 3 us between edges at 40 MHz
GAP = 400        # cs high, 10 us


def build():
    d = Description("spi_ddr_exchange", parties=("ctl", "tgt"))
    cs = d.line("cs", owner="ctl", idle=1)
    sck = d.line("sck", owner="ctl", idle=0)
    mosi = d.line("mosi", owner="ctl", idle=0)
    miso = d.line("miso", owner="tgt", idle=0)

    def put(line, reg, tag, msb=True):
        """line := reg's bit 15 (msb) or reg != 0, using r7 as scratch."""
        if msb:
            d.alu("shr", "r7", reg, 15)
            reg = "r7"
        d.br(f"{tag}_0", cond="z", reg=reg)
        d.raw_set(line, 1)
        d.br(f"{tag}_d")
        d.label(f"{tag}_0")
        d.raw_set(line, 0)
        d.label(f"{tag}_d")

    # ---- target: wait for cs low, answer, follow 16 edges by polling ----
    with d.only("tgt"):
        d.label("t_frame")
        d.raw_set(miso, 0)
        d.pop("r1")                       # R
        d.label("t_wcs")
        d.raw_jpin(cs, 1, "t_wcs")
        put(miso, "r1", "t_b15")
        d.li("r0", 0)
        d.li("r3", 8)
        d.label("t_pair")
        d.alu("shl", "r1", "r1", 1)       # the bit for the falling edge, ready before the rise
        d.alu("shr", "r4", "r1", 15)
        d.label("t_wr")
        d.raw_jpin(cs, 1, "t_frame")      # cs rose mid-frame: drop it
        d.raw_jpin(sck, 0, "t_wr")
        put(miso, "r4", "t_r", msb=False)
        d.raw_get("r2", mosi)
        d.alu("shl", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r2")
        d.alu("sub", "r3", "r3", 1)
        d.alu("shl", "r1", "r1", 1)       # the bit for the next rising edge
        d.alu("shr", "r4", "r1", 15)
        d.label("t_wf")
        d.raw_jpin(cs, 1, "t_frame")
        d.raw_jpin(sck, 1, "t_wf")
        d.br("t_last", cond="z", reg="r3")
        put(miso, "r4", "t_f", msb=False)
        d.label("t_last")
        d.raw_get("r2", mosi)
        d.alu("shl", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r2")
        d.br("t_pair", cond="nz", reg="r3")
        d.raw_set(miso, 0)                # after edge 16
        d.push("r0")
        d.label("t_wh")
        d.raw_jpin(cs, 0, "t_wh")
        d.br("t_frame")

    # ---- monitor: mosi after each edge, miso 1.4 us after the last event (the answer is in) ----
    with d.only("mon"):
        d.label("m_frame")
        d.label("m_wh")
        d.raw_jpin(cs, 0, "m_wh")
        d.label("m_wcs")
        d.raw_jpin(cs, 1, "m_wcs")
        d.li("r0", 0)
        d.li("r1", 0)
        d.li("r3", 16)
        d.label("m_edge")
        d.raw_delay(50)
        d.raw_get("r2", miso)
        d.alu("shl", "r1", "r1", 1)
        d.alu("or", "r1", "r1", "r2")
        d.alu("and", "r5", "r3", 1)       # odd count left: a falling edge next
        d.br("m_wf", cond="nz", reg="r5")
        d.label("m_wr")
        d.raw_jpin(cs, 1, "m_frame")
        d.raw_jpin(sck, 0, "m_wr")
        d.br("m_got")
        d.label("m_wf")
        d.raw_jpin(cs, 1, "m_frame")
        d.raw_jpin(sck, 1, "m_wf")
        d.label("m_got")
        d.raw_get("r2", mosi)
        d.alu("shl", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r2")
        d.alu("sub", "r3", "r3", 1)
        d.br("m_edge", cond="nz", reg="r3")
        d.push("r0")
        d.push("r1")
        d.br("m_frame")

    # ---- controller: RAW drives timed by RAW DELAY ----
    with d.only("ctl"):
        d.label("c_frame")
        d.pop("r1")                       # W
        d.raw_delay(GAP)
        put(mosi, "r1", "c_b15")  # just before cs falls
        d.raw_set(cs, 0)
        d.li("r0", 0)
        d.li("r3", 16)
        d.raw_delay(H - 12)
        d.label("c_edge")
        d.raw_get("r2", miso)             # just before the edge
        d.alu("shl", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r2")
        d.alu("and", "r5", "r3", 1)
        d.br("c_fall", cond="z", reg="r5")
        d.raw_set(sck, 0)                 # odd count left: falling
        d.br("c_done")
        d.label("c_fall")
        d.raw_set(sck, 1)
        d.label("c_done")
        d.alu("sub", "r3", "r3", 1)
        d.br("c_end", cond="z", reg="r3")
        d.raw_delay(H // 2 - 14)
        d.alu("shl", "r1", "r1", 1)
        put(mosi, "r1", "c_b")    # midway
        d.raw_delay(H // 2 - 20)
        d.br("c_edge")
        d.label("c_end")
        d.raw_delay(H)
        d.raw_set(cs, 1)
        d.raw_set(mosi, 0)
        d.push("r0")
        d.br("c_frame")
    return d
