"""Reference for onewire_dibit_slots: every low pulse is a COND FALL and a COND RISE the master
does; the receivers measure the low with MEAS and classify it in their role block. The master
times each low and high with RAW DELAY in its own block, before a COND of nominal 0 (unbounded,
so it never overruns)."""
from emu.desc import Description

US = 40
OVH = 10                     # the master's instructions around a delay, roughly


def build():
    d = Description("onewire_dibit_slots", parties=("master", "slave"))
    dq = d.line("dq", "od", owner="master", idle=1)
    n = [0]

    def delay(us, extra=0):
        cyc = us * US - OVH - extra
        if cyc >= 4094:
            n[0] += 1
            t = f"dly{n[0]}"
            d.li("r7", cyc // 4098)
            d.label(t)
            d.raw_delay(4094)
            d.alu("sub", "r7", "r7", 1)
            d.br(t, cond="nz", reg="r7")
            cyc %= 4098
        if cyc > 0:
            d.raw_delay(cyc)

    def tree(reg, prefix, durations, end):
        """Branch on reg = 0..3 to a delay of durations[reg] us, then to end (master only)."""
        for k in range(3):
            d.br(f"{prefix}{k}", cond="z", reg=reg)
            d.alu("sub", reg, reg, 1)
        for k in (3, 2, 1, 0):
            if k < 3:
                d.label(f"{prefix}{k}")
            delay(durations[k])
            d.br(end)

    with d.only("slave", "mon"):
        d.li("r5", 100)                          # no reset seen yet: push nothing
    d.label("word")
    with d.only("master"):
        d.pop("r1")
    d.li("r4", 9)                                # the reset, then 8 slots
    d.label("pulse")
    d.cond("fall", dq, owner="master")
    with d.only("master"):                       # the low
        d.alu("eq", "r6", "r4", 9)
        d.br("m_reset", cond="nz", reg="r6")
        d.alu("shr", "r3", "r1", 14)             # this slot's symbol
        d.alu("shl", "r1", "r1", 2)
        d.alu("or", "r6", "r3", 0)
        tree("r6", "m_low", (6, 16, 26, 36), "m_low_end")
        d.label("m_reset")
        delay(240)
        d.label("m_low_end")
    d.cond("rise", dq, owner="master", meas="r2")
    with d.only("slave", "mon"):                 # r2: the low, in cycles
        d.li("r7", 100 * US)
        d.alu("lt", "r6", "r2", "r7")
        d.br("f_slot", cond="nz", reg="r6")
        d.li("r3", 0)                            # a reset
        d.li("r5", 0)
        d.br("f_end")
        d.label("f_slot")
        d.li("r7", 41 * US)
        d.alu("lt", "r6", "r2", "r7")
        d.br("f_sym", cond="nz", reg="r6")
        d.li("r5", 100)                          # 41-100 us: neither
        d.br("f_end")
        d.label("f_sym")
        d.li("r0", 0)
        for th in (11, 21, 31):
            d.li("r7", th * US)
            d.alu("lt", "r6", "r2", "r7")
            d.alu("xor", "r6", "r6", 1)
            d.alu("add", "r0", "r0", "r6")
        d.alu("shl", "r3", "r3", 2)
        d.alu("or", "r3", "r3", "r0")
        d.alu("add", "r5", "r5", 1)
        d.alu("eq", "r6", "r5", 8)
        d.br("f_end", cond="z", reg="r6")
        d.push("r3")
        d.label("f_end")
    with d.only("master"):                       # the high after it
        d.alu("eq", "r6", "r4", 9)
        d.br("m_recov", cond="nz", reg="r6")
        d.alu("eq", "r6", "r4", 1)
        d.br("m_last", cond="nz", reg="r6")
        tree("r3", "m_high", (44, 34, 24, 14), "m_high_end")
        d.label("m_recov")
        delay(60)
        d.br("m_high_end")
        d.label("m_last")
        delay(50)
        d.label("m_high_end")
    d.alu("sub", "r4", "r4", 1)
    d.br("pulse", cond="nz", reg="r4")
    d.br("word")
    return d
