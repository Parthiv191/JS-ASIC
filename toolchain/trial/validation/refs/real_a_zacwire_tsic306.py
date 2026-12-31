"""Reference for real_a_zacwire_tsic306: ZACwire, TSic 306 format, from the card alone.

Every bit is a COND FALL (the receivers re-anchor on it) and a 1-bit XFER of 5000 cycles that the
receivers sample at T/2. The sender shapes the low time in its own role block (RAW DELAY, RAW SET 1).
"""
from emu.desc import Description
from emu.isa import INF

T = 5000


def build(tol=20000, fault=None):
    """`fault` plants a bug for the probes: noparity, nopar2, early (sample at 1400), late (at 3300)."""
    n, P = {"early": (1, 2800), "late": (2, 2200)}.get(fault, (1, T))
    rest = T - n * P
    d = Description("zacwire", parties=("tsic", "mcu"), tolerance_ppm=tol)
    zac = d.line("zac", owner="tsic", idle=1)
    win = d.profile("WIN", nom=P)
    nxt = d.profile("NEXT", nom=rest, min=0, max=INF)       # the next bit's fall, right at the window's end
    stop = d.profile("STOP", nom=T + rest, min=0, max=INF)  # packet 2's start, one stop window later
    gap = d.profile("GAP", nom=60000 + rest, min=0, max=INF)       # 1.5 ms between readings

    # tsic: r0 the word, r1 the packet's byte, r2 the next bit, r6 the parity so far
    # mcu, mon: r3 the bit read, r4 the byte, r5 its parity, r0 packet 1, r7 packet 1's parity
    def window(prof, rise_reg, first=False):
        """One window: the fall, then the low time: T/2 for a start bit, else T/4 (1) or 3T/4 (0)."""
        d.cond("fall", zac, owner="tsic", prof=prof)
        d.xfer(n, zac, owner="tsic", prof=win, src="zero", dst="r3")
        if n == 2:
            with d.only("mcu", "mon"):
                d.alu("shr", "r3", "r3", 1)
        with d.only("tsic"):
            if rise_reg is None:
                d.raw_delay(T // 2 - 6)
            else:
                d.raw_delay(T // 4 - 8)
                lbl = f"one_{len(d.steps)}"
                d.br(lbl, cond="nz", reg=rise_reg)
                d.raw_delay(T // 2)
                d.label(lbl)
            d.raw_set(zac, 1)

    d.label("reading")
    with d.only("tsic"):
        d.pop("r0")
    for pk in (1, 2):
        window(gap if pk == 1 else stop, None)
        with d.only("tsic"):
            if pk == 1:
                d.alu("shr", "r1", "r0", 8)
            else:
                d.alu("and", "r1", "r0", 0xFF)
            d.alu("shr", "r2", "r1", 7)
            d.alu("or", "r6", "r2", 0)
        with d.only("mcu", "mon"):
            d.li("r4", 0)
            d.li("r5", 0)
        for j in range(7, -1, -1):
            window(nxt, "r2")
            with d.only("tsic"):
                if j > 0:
                    d.alu("shr", "r2", "r1", j - 1)
                    d.alu("and", "r2", "r2", 1)
                    d.alu("xor", "r6", "r6", "r2")
                else:
                    d.alu("or", "r2", "r6", 0)      # the parity bit: even
            with d.only("mcu", "mon"):
                d.alu("shl", "r4", "r4", 1)
                d.alu("or", "r4", "r4", "r3")
                d.alu("xor", "r5", "r5", "r3")
        window(nxt, "r2")                          # parity
        with d.only("mcu", "mon"):
            d.alu("xor", "r5", "r5", "r3")
            if pk == 1:
                d.alu("or", "r0", "r4", 0)
                d.alu("or", "r7", "r5", 0)
            else:
                if fault != "nopar2":
                    d.alu("or", "r7", "r7", "r5")
                if fault != "noparity":
                    d.br("drop", cond="nz", reg="r7")
                d.alu("shl", "r0", "r0", 8)
                d.alu("or", "r0", "r0", "r4")
                d.push("r0")
        d.label("drop") if pk == 2 else None
    d.br("reading")
    return d
