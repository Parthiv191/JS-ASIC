"""Reference for real_a_track2_clock_data_reader, from the card alone.

`cls` is a SELECT bus (card present = CS, active low): its rise ends a swipe for the receivers as
a bus exit, whatever the bit count. Every bit is a COND FALL and a COND RISE of `clk`, which the
receivers follow; they read `dat` with a RAW GET just after the fall. The reader sets `dat` in its
own role block in the high phase, and leaves the bit loop through a lead block (COND STOP, back to
the swipe's start).
"""
from emu.desc import Description
from emu.isa import INF

PERIOD, LOW, DCHG = 8000, 2560, 2720
LEAD = LAG = 40000


def build(tol=20000, fault=None):
    """`fault` plants a bug for the probes: nolrc, noparity, ndigits (no digit count check),
    impatient (a clk low over 3000 cycles, 75 us, aborts), sluggish (3300 cycles of work after
    each rise, so it misses a fast reader's next fall)."""
    d = Description("track2", parties=("reader", "panel"), tolerance_ppm=tol)
    cls = d.line("cls", owner="reader", idle=1)
    clk = d.line("clk", owner="reader", idle=1)
    dat = d.line("dat", owner="reader", idle=1)
    d.bus("select", cls)
    present = d.profile("PRESENT", nom=100, min=0, max=INF)
    lead = d.profile("LEAD", nom=LEAD, min=0, max=INF)
    low = d.profile("LOW", nom=LOW, min=0, max=3000 if fault == "impatient" else INF)
    high = d.profile("HIGH", nom=PERIOD - LOW, min=0, max=INF)
    lag = d.profile("LAG", nom=LAG, min=0, max=INF)

    # reader: r0/r1 the digits (r0 the queue), r2 the char's bits left to send (LSB next), r3 their
    #   count, r4 the next char's index, r5 the LRC, r6 the bits started, r7 a temp
    # panel, mon: r0 the bit, r1 the phase (0 zeros, 1 chars, 2 done or bad), r2 the char, r3 its
    #   bit count, r4 the char index, r5 the LRC, r6:r7 the digits
    d.abort_to("swipe")
    d.label("swipe")
    with d.only("panel", "mon"):
        d.li("r1", 0)
    with d.only("reader"):
        d.li("r7", 30)                   # cls high 3 ms (30 x 4000 cycles), start-up included
        d.label("gap")
        d.raw_delay(4000)
        d.alu("sub", "r7", "r7", 1)
        d.br("gap", cond="nz", reg="r7")
        d.pop("r0")
        d.pop("r1")
        for r in ("r3", "r4", "r5", "r6"):
            d.li(r, 0)
    d.cond("start", owner="reader", prof=present)

    def bit(fall_prof, k):
        d.cond("fall", clk, owner="reader", prof=fall_prof, abort=True)
        with d.only("panel", "mon"):
            d.raw_get("r0", dat)
        d.cond("rise", clk, owner="reader", prof=low, abort=True)
        if fault == "sluggish":
            with d.only("panel", "mon"):
                d.raw_delay(3300)
        reader_next(k)
        receiver(k)

    def reader_next(k):
        """The reader's next bit: 16 zeros, 11 chars of 5 bits, then zeros; dat set DCHG after the rise."""
        with d.only("reader"):
            d.alu("add", "r6", "r6", 1)
            d.alu("lt", "r7", "r6", 16)
            d.br(f"zero{k}", cond="nz", reg="r7")
            d.alu("lt", "r7", "r6", 16 + 55)
            d.br(f"zero{k}", cond="z", reg="r7")
            d.br(f"have{k}", cond="nz", reg="r3")
            # load char r4: 0 start sentinel, 1-8 digits, 9 end sentinel, 10 LRC
            d.br(f"ss{k}", cond="z", reg="r4")
            d.alu("lt", "r7", "r4", 9)
            d.br(f"dig{k}", cond="nz", reg="r7")
            d.alu("eq", "r7", "r4", 9)
            d.br(f"es{k}", cond="nz", reg="r7")
            d.alu("or", "r2", "r5", 0)       # the LRC
            d.br(f"par{k}", cond="always")
            d.label(f"ss{k}")
            d.li("r2", 0xB)
            d.br(f"lrc{k}", cond="always")
            d.label(f"es{k}")
            d.li("r2", 0xF)
            d.br(f"lrc{k}", cond="always")
            d.label(f"dig{k}")
            d.alu("shr", "r2", "r0", 12)
            d.alu("shl", "r0", "r0", 4)
            d.alu("eq", "r7", "r4", 4)
            d.br(f"lrc{k}", cond="z", reg="r7")
            d.alu("or", "r0", "r1", 0)       # digits 5-8 from word 1
            d.label(f"lrc{k}")
            d.alu("xor", "r5", "r5", "r2")
            d.label(f"par{k}")               # odd parity over the 4 bits, as bit 4
            d.alu("shr", "r7", "r2", 2)
            d.alu("xor", "r7", "r7", "r2")
            d.alu("shr", "r3", "r7", 1)
            d.alu("xor", "r7", "r7", "r3")
            d.alu("and", "r7", "r7", 1)
            d.alu("xor", "r7", "r7", 1)
            d.alu("shl", "r7", "r7", 4)
            d.alu("or", "r2", "r2", "r7")
            d.li("r3", 5)
            d.alu("add", "r4", "r4", 1)
            d.label(f"have{k}")
            d.alu("and", "r7", "r2", 1)
            d.alu("shr", "r2", "r2", 1)
            d.alu("sub", "r3", "r3", 1)
            d.br(f"one{k}", cond="nz", reg="r7")
            d.label(f"zero{k}")
            d.raw_delay(DCHG - 140)
            d.raw_set(dat, 1)
            d.br(f"set{k}", cond="always")
            d.label(f"one{k}")
            d.raw_delay(DCHG - 140)
            d.raw_set(dat, 0)
            d.label(f"set{k}")

    def receiver(k):
        with d.only("panel", "mon"):
            d.alu("xor", "r0", "r0", 1)      # dat low = 1
            d.br(f"p1{k}", cond="nz", reg="r1")
            d.br(f"end{k}", cond="z", reg="r0")
            d.li("r1", 1)                    # the first 1: bit 0 of the start sentinel
            d.li("r2", 1)
            d.li("r3", 1)
            for r in ("r4", "r5", "r6", "r7"):
                d.li(r, 0)
            d.br(f"end{k}", cond="always")
            d.label(f"p1{k}")
            d.alu("shl", "r0", "r0", "r3")
            d.alu("or", "r2", "r2", "r0")
            d.alu("add", "r3", "r3", 1)
            d.alu("eq", "r0", "r1", 1)
            d.br(f"end{k}", cond="z", reg="r0")      # done or bad: ignore the rest
            d.alu("eq", "r0", "r3", 5)
            d.br(f"end{k}", cond="z", reg="r0")
            if fault != "noparity":                  # odd parity over the 5 bits
                d.alu("shr", "r0", "r2", 2)
                d.alu("xor", "r0", "r0", "r2")
                d.alu("shr", "r3", "r0", 1)
                d.alu("xor", "r0", "r0", "r3")
                d.alu("shr", "r3", "r2", 4)
                d.alu("xor", "r0", "r0", "r3")
                d.alu("and", "r0", "r0", 1)
                d.br(f"bad{k}", cond="z", reg="r0")
            d.alu("and", "r2", "r2", 15)
            d.li("r3", 0)
            d.br(f"c0{k}", cond="z", reg="r4")
            d.alu("lt", "r0", "r4", 9)
            d.br(f"cd{k}", cond="nz", reg="r0")
            d.alu("eq", "r0", "r4", 9)
            d.br(f"c9{k}", cond="nz", reg="r0")
            if fault != "nolrc":                     # char 10, the LRC
                d.alu("eq", "r0", "r2", "r5")
                d.br(f"bad{k}", cond="z", reg="r0")
            d.push("r6")
            d.push("r7")
            d.li("r1", 2)
            d.br(f"end{k}", cond="always")
            d.label(f"c0{k}")
            d.alu("eq", "r0", "r2", 0xB)
            d.br(f"bad{k}", cond="z", reg="r0")
            d.br(f"next{k}", cond="always")
            d.label(f"c9{k}")
            d.alu("eq", "r0", "r2", 0xF)
            if fault == "ndigits":       # an end sentinel anywhere after the start ends the digits
                d.br(f"next{k}", cond="nz", reg="r0")
            else:
                d.br(f"bad{k}", cond="z", reg="r0")
            d.br(f"next{k}", cond="always")
            d.label(f"cd{k}")
            if fault == "ndigits":
                d.alu("eq", "r0", "r2", 0xF)
                d.br(f"esx{k}", cond="nz", reg="r0")
            d.alu("lt", "r0", "r2", 10)
            d.br(f"bad{k}", cond="z", reg="r0")
            d.alu("shr", "r0", "r7", 12)
            d.alu("shl", "r6", "r6", 4)
            d.alu("or", "r6", "r6", "r0")
            d.alu("shl", "r7", "r7", 4)
            d.alu("or", "r7", "r7", "r2")
            d.label(f"next{k}")
            d.alu("xor", "r5", "r5", "r2")
            d.alu("add", "r4", "r4", 1)
            d.li("r2", 0)
            d.br(f"end{k}", cond="always")
            if fault == "ndigits":
                d.label(f"esx{k}")
                d.li("r4", 9)
                d.br(f"next{k}", cond="always")
            d.label(f"bad{k}")
            d.li("r1", 2)
            d.label(f"end{k}")

    bit(lead, 0)
    d.label("loop")
    with d.lead("reader"):
        d.alu("eq", "r7", "r6", 87)
        d.br("more", cond="z", reg="r7")
        d.cond("stop", owner="reader", prof=lag)
        d.br("swipe", cond="always")
    d.label("more")
    bit(high, 1)
    d.br("loop", cond="always")
    return d
