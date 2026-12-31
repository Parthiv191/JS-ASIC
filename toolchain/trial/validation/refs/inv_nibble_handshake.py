"""Reference for inv_nibble_handshake. src and snk run the handshake as unbounded CONDs (src sets
the data with RAW SETs and a RAW DELAY for setup; snk reads them with RAW GETs before it acks).
The monitor can't follow edges 50 ns apart, so it polls: it keeps reading the data lines,
checking stb every 4 cycles, and takes the last reads when it sees stb high."""
from emu.desc import Description
from emu.isa import INF

SETUP = 60          # cycles from the last data change to stb rising (1.25 us is 50)


def build():
    d = Description("nibble_handshake", parties=("src", "snk"), tolerance_ppm=20000)
    dl = [d.line(f"d{i}", owner="src", idle=0) for i in range(4)]
    fst = d.line("fst", owner="src", idle=0)
    stb = d.line("stb", owner="src", idle=0)
    ack = d.line("ack", owner="snk", idle=0)
    now = d.profile("NOW", nom=0, min=0, max=INF)

    def take(b, f, word, cnt):
        """word/cnt from the nibble's bits (b: regs for d0..d3, overwritten) and fst; push a whole word."""
        nib, t = b[3], b[2]
        d.alu("shl", nib, b[3], 3)
        d.alu("shl", b[2], b[2], 2)
        d.alu("or", nib, nib, b[2])
        d.alu("shl", b[1], b[1], 1)
        d.alu("or", nib, nib, b[1])
        d.alu("or", nib, nib, b[0])
        lbl = f"nf{len(d.steps)}"
        d.br(lbl, cond="z", reg=f)
        d.li(word, 0)
        d.li(cnt, 0)
        d.label(lbl)
        d.alu("shl", word, word, 4)
        d.alu("or", word, word, nib)
        d.alu("add", cnt, cnt, 1)
        d.alu("eq", t, cnt, 4)
        skip = f"np{len(d.steps)}"
        d.br(skip, cond="z", reg=t)
        d.push(word)
        d.li(cnt, 0)
        d.label(skip)
        d.nop()

    # the monitor: a polling loop of its own, forever
    with d.only("mon"):
        regs = ["r0", "r1", "r2", "r3"]
        d.label("m_round")
        for i in range(4):
            d.raw_get(regs[i], dl[i])
        d.raw_get("r6", fst)
        d.label("m_poll")
        for i in range(4):
            d.raw_jpin(stb, 1, "m_hit")
            d.raw_get(regs[i], dl[i])
        d.raw_jpin(stb, 1, "m_hit")
        d.raw_get("r6", fst)
        d.raw_jpin(stb, 1, "m_hit")
        d.br("m_poll")
        d.label("m_hit")
        take(regs, "r6", "r4", "r5")
        d.label("m_stb")
        d.raw_jpin(stb, 1, "m_stb")        # stb falls only after ack rose
        d.label("m_ack")
        d.raw_jpin(ack, 1, "m_ack")
        d.br("m_round")

    d.label("frame")
    with d.only("src"):
        d.pop("r0")
    d.li("r7", 4)
    d.label("nib")
    with d.only("src"):
        for line, bit in ((fst, None), (dl[3], 15), (dl[2], 14), (dl[1], 13), (dl[0], 12)):
            if bit is None:
                d.alu("eq", "r1", "r7", 4)
            else:
                d.alu("shr", "r1", "r0", bit)
                d.alu("and", "r1", "r1", 1)
            one, nxt = f"o{len(d.steps)}", f"x{len(d.steps)}"
            d.br(one, cond="nz", reg="r1")
            d.raw_set(line, 0)
            d.br(nxt)
            d.label(one)
            d.raw_set(line, 1)
            d.label(nxt)
            d.nop()
        d.alu("shl", "r0", "r0", 4)
        d.raw_delay(SETUP)
    d.cond("rise", stb, owner="src", prof=now)
    with d.only("snk"):
        regs = ["r0", "r1", "r2", "r3"]
        for i in range(4):
            d.raw_get(regs[i], dl[i])
        d.raw_get("r6", fst)
        take(regs, "r6", "r4", "r5")
    d.cond("rise", ack, owner="snk", prof=now)
    d.cond("fall", stb, owner="src", prof=now)
    d.cond("fall", ack, owner="snk", prof=now)
    d.alu("sub", "r7", "r7", 1)
    d.br("nib", cond="nz", reg="r7")
    d.br("frame")
    return d
