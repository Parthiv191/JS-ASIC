"""Reference for inv_quad_ppm: every edge is an unbounded COND; tx pads its data-dependent
edges with RAW DELAYs (branches cost the same taken or not), the receivers measure d with MEAS."""
from emu.desc import Description
from emu.isa import INF

PAD1 = 16     # tuned: fixed cycles tx spends from the ref fall to the data rise, less 120
PAD2 = 22     # tuned: fixed cycles from the data fall to the next ref rise, less 80


def build(pad1=None, pad2=None):
    p1 = PAD1 if pad1 is None else pad1
    p2 = PAD2 if pad2 is None else pad2
    d = Description("quad_ppm", parties=("tx", "rx"), tolerance_ppm=20000)
    line = d.line("line", owner="tx", idle=0)
    gap = d.profile("GAP", nom=1240, min=0, max=INF)
    shi = d.profile("SHI", nom=160)                     # start pulse checked high at 2 us
    sfall = d.profile("SFALL", nom=80, min=0, max=INF)
    lead = d.profile("LEAD", nom=160, min=0, max=INF)
    pw = d.profile("PW", nom=40, min=0, max=INF)
    now = d.profile("NOW", nom=0, min=0, max=INF)

    def pads(reg, base, mask_inv):
        with d.only("tx"):
            if base > 0:
                d.raw_delay(base)
            for bit, cyc in ((1, 120), (2, 240)):
                d.alu("and", "r7", reg, bit)
                lbl = f"s{len(d.steps)}"
                d.br(lbl, cond="z", reg="r7")
                d.raw_delay(cyc)
                d.label(lbl)
                d.nop()

    d.abort_to("frame")
    d.label("frame")
    with d.only("tx"):
        d.pop("r0")
    d.li("r6", 8)
    d.li("r4", 0)
    d.cond("rise", line, owner="tx", prof=gap)
    d.hold(line, 1, owner="tx", prof=shi, abort=True)
    d.cond("fall", line, owner="tx", prof=sfall)
    d.cond("rise", line, owner="tx", prof=lead)
    d.label("sym")
    with d.only("tx"):
        d.alu("shr", "r2", "r0", 14)
        d.alu("and", "r2", "r2", 3)          # v
        d.alu("xor", "r3", "r2", 3)          # 3 - v
        d.alu("shl", "r0", "r0", 2)
    d.cond("fall", line, owner="tx", prof=pw, meas="r1")
    pads("r2", 120 - p1, False)
    d.cond("rise", line, owner="tx", prof=now, meas="r2")
    d.cond("fall", line, owner="tx", prof=pw)
    with d.only("rx", "mon"):
        d.alu("add", "r1", "r1", "r2")       # d, ref rise to data rise
        d.li("r5", 3)
        for t in (220, 340, 460):
            d.alu("lt", "r7", "r1", t)
            d.alu("sub", "r5", "r5", "r7")
        d.alu("shl", "r4", "r4", 2)
        d.alu("or", "r4", "r4", "r5")
    d.alu("sub", "r6", "r6", 1)
    d.br("end", cond="z", reg="r6")
    pads("r3", 80 - p2, False)
    d.cond("rise", line, owner="tx", prof=now)
    d.br("sym")
    d.label("end")
    with d.only("rx", "mon"):
        d.push("r4")
    d.br("frame")
    return d
