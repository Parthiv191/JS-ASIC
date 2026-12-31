"""Reference for inv_od_query_bus. The bus is a shared open-drain line. Every edge is an unbounded
COND: host's break and request, which dev and the monitor follow and measure (a HOLD 0 with ABORT
checks the break is long), then dev's reply, which host and the monitor follow and measure. A 1's
longer low is a RAW DELAY before its rise (branches cost the same taken or not)."""
from emu.desc import Description
from emu.isa import INF

CAL_H = 13    # tuned: host's fixed cycles from a bit's fall to its rise's COND start
CAL_D = 14    # tuned: the same for dev


def build(cal_h=None, cal_d=None):
    ch = CAL_H if cal_h is None else cal_h
    cd = CAL_D if cal_d is None else cal_d
    d = Description("od_query_bus", parties=("host", "dev"), tolerance_ppm=20000)
    bus = d.line("bus", "od", owner="shared", idle=1)
    gap = d.profile("GAP", nom=4200, min=0, max=INF)    # idle after the reply: 100 us at least
    brk = d.profile("BRK", nom=4000)                  # a HOLD 0: checked low 50 us into the break
    brk_end = d.profile("BRKEND", nom=2000, min=0, max=INF)
    bh = d.profile("BH", nom=800, min=0, max=INF)
    t0 = d.profile("T0", nom=400, min=0, max=INF)     # a 0's low; a 1's is padded
    rec = d.profile("REC", nom=400, min=0, max=INF)
    ta = d.profile("TA", nom=1200, min=0, max=INF)

    def send_bit(word, c):
        """The sender (in its own block): r1 := word's top bit, word <<= 1, and a 1's extra 20 us."""
        d.alu("shr", "r1", word, 15)
        d.alu("shl", word, word, 1)
        skip = f"z{len(d.steps)}"
        d.br(skip, cond="z", reg="r1")
        d.raw_delay(800 + 400 - c)
        d.label(skip)
        d.nop()

    d.abort_to("frame")
    d.label("frame")
    with d.only("host"):
        d.pop("r0")
    d.li("r7", 16)
    d.cond("fall", bus, owner="host", prof=gap)                 # the break
    d.hold(bus, 0, owner="host", prof=brk, abort=True)
    d.cond("rise", bus, owner="host", prof=brk_end)
    d.li("r4", 0)
    d.cond("fall", bus, owner="host", prof=bh)
    d.label("qbit")
    with d.only("host"):
        send_bit("r0", ch)
    d.cond("rise", bus, owner="host", prof=t0, meas="r2")
    with d.only("dev", "mon"):
        d.alu("lt", "r3", "r2", 800)        # 20 us: a 1 from 0.5 us of its low on
        d.alu("xor", "r3", "r3", 1)
        d.alu("shl", "r4", "r4", 1)
        d.alu("or", "r4", "r4", "r3")
    d.alu("sub", "r7", "r7", 1)
    d.br("qdone", cond="z", reg="r7")
    d.cond("fall", bus, owner="host", prof=rec)
    d.br("qbit")
    d.label("qdone")
    with d.only("dev", "mon"):
        d.push("r4")
    # the reply: dev's, which host and the monitor follow and measure
    with d.only("dev"):
        d.pop("r0")
    d.li("r7", 16)
    d.cond("fall", bus, owner="dev", prof=ta)
    d.label("rbit")
    with d.only("dev"):
        send_bit("r0", cd)
    d.cond("rise", bus, owner="dev", prof=t0, meas="r2")
    with d.only("host", "mon"):
        d.alu("lt", "r3", "r2", 800)
        d.alu("xor", "r3", "r3", 1)
        d.alu("shl", "r4", "r4", 1)
        d.alu("or", "r4", "r4", "r3")
    d.alu("sub", "r7", "r7", 1)
    d.br("rdone", cond="z", reg="r7")
    d.cond("fall", bus, owner="dev", prof=rec)
    d.br("rbit")
    d.label("rdone")
    with d.only("host", "mon"):
        d.push("r4")
    d.br("frame")
    return d
