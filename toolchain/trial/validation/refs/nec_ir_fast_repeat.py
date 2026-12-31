"""Reference for nec_ir_fast_repeat: tx bit-bangs with RAW SET and delays; rx and the monitor poll
the line in a role block and time each mark and space by counting (4 cycles a count), then
classify by the card's "a receiver takes it as" column. Timed steps would need a fixed sample
point for repeat-or-frame, and no point works for every legal repeat space and stop mark."""
from emu.desc import Description

US = 40                      # cycles per us


def build():
    d = Description("nec_ir_fast_repeat", parties=("tx", "rx"))
    ir = d.line("ir", owner="tx", idle=0)
    n = [0]

    def lab(tag):
        n[0] += 1
        return f"{tag}{n[0]}"

    # ---- receivers: r1 count, r3 word, r4 bits left, r5 last word, r6 have a last word, r0/r7 scratch
    def measure(level, again):
        """r1 := how long the line stays at `level` from now, in counts of 4 cycles."""
        d.li("r1", 0)
        d.label(again)
        d.alu("add", "r1", "r1", 1)
        d.raw_jpin(ir, level, again)

    def below(limit_us, target):
        """Branch to target if r1 < limit_us."""
        d.li("r7", limit_us * US // 4)
        d.alu("lt", "r0", "r1", "r7")
        d.br(target, cond="nz", reg="r0")

    with d.only("rx", "mon"):
        d.li("r6", 0)
        d.label("r_low")
        d.raw_jpin(ir, 1, "r_low")              # start from a low line
        d.label("r_rise")
        d.raw_jpin(ir, 0, "r_rise")             # a mark begins: is it a leader?
        d.label("r_lead")
        measure(1, "r_lm")
        below(1000, "r_rise")                   # under 1.0 ms: not a leader
        measure(0, "r_ls")
        below(250, "r_lead")                    # too short: the next mark may be a leader
        below(650, "r_rep")
        below(1500, "r_data")
        d.br("r_lead")
        # a repeat code: its stop mark has begun
        d.label("r_rep")
        d.br("r_low", cond="z", reg="r6")       # no full frame before it
        d.push("r5")
        d.br("r_low")
        # a full frame: 16 marks, each followed by its bit's space
        d.label("r_data")
        d.li("r3", 0)
        d.li("r4", 16)
        d.label("r_bit")
        measure(1, "r_bm")
        below(60, "r_lead")
        below(400, "r_bm_ok")
        d.br("r_lead_meas")
        d.label("r_bm_ok")
        measure(0, "r_bs")
        d.alu("shl", "r3", "r3", 1)
        below(300, "r_b0")
        below(1000, "r_b1")
        d.br("r_lead")                          # too long: whatever comes next may be a leader
        d.label("r_b1")
        d.alu("or", "r3", "r3", 1)
        d.label("r_b0")
        d.alu("sub", "r4", "r4", 1)
        d.br("r_bit", cond="nz", reg="r4")
        # the stop mark's rise ended bit 0's space
        d.push("r3")
        d.alu("or", "r5", "r3", 0)
        d.li("r6", 1)
        d.br("r_low")
        # a long mark where a bit mark was due: take it as a leader
        d.label("r_lead_meas")
        below(1000, "r_rise")
        measure(0, "r_ls2")
        below(250, "r_lead")
        below(650, "r_rep")
        below(1500, "r_data")
        d.br("r_lead")

    # ---- transmitter: r1 word, r5 last word, r6 have a last word, r2 repeat flag, r3/r4/r7 scratch
    def delay(us):
        cyc = us * US - 2                       # the RAW SET's own 2 cycles
        if cyc >= 4094:
            t = lab("t_d")
            d.li("r7", cyc // 4098)             # 4094 + SUB + BR
            d.label(t)
            d.raw_delay(4094)
            d.alu("sub", "r7", "r7", 1)
            d.br(t, cond="nz", reg="r7")
            cyc %= 4098
        if cyc > 0:
            d.raw_delay(cyc)

    def mark_space(space_us):
        d.raw_set(ir, 1)
        delay(150)
        d.raw_set(ir, 0)
        delay(space_us)

    with d.only("tx"):
        d.li("r6", 0)
        d.raw_delay(400)
        d.label("t_frame")
        d.pop("r1")
        d.alu("eq", "r2", "r1", "r5")
        d.alu("and", "r2", "r2", "r6")          # repeat iff a last word and the same
        d.alu("or", "r5", "r1", 0)
        d.li("r6", 1)
        d.raw_set(ir, 1)
        delay(1800)
        d.raw_set(ir, 0)
        d.br("t_full", cond="z", reg="r2")
        delay(450)
        d.br("t_stop")
        d.label("t_full")
        delay(900)
        d.li("r4", 16)
        d.label("t_bit")
        d.alu("shr", "r3", "r1", 15)
        d.alu("shl", "r1", "r1", 1)
        d.br("t_zero", cond="z", reg="r3")
        mark_space(450)
        d.br("t_next")
        d.label("t_zero")
        mark_space(150)
        d.label("t_next")
        d.alu("sub", "r4", "r4", 1)
        d.br("t_bit", cond="nz", reg="r4")
        d.label("t_stop")
        mark_space(2500)
        d.br("t_frame")
    return d
