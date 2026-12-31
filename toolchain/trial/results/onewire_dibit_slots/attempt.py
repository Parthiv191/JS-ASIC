"""onewire_dibit_slots: a 1-Wire-style line whose slots carry two bits each, coded in the width
of the low pulse (6/16/26/36 us), a word = reset + 8 slots, MSB pair first.

Every role runs one loop, one low pulse per pass:

    COND FALL dq (master does, others follow; unbounded)
    [master] wait out the pulse's low width (RAW DELAYs chosen by branch)
    COND RISE dq meas=r3 (master does; others follow and measure the low in cycles)
    [slave, mon] classify r3: reset (>= 100 us), symbol (< 41 us), or bad; shift, push at 8
    [master] wait out the high time; after the 8th slot POP the next word
    BR loop

The receivers keep their state in registers and resynchronize on every reset, so a word cut
short, a stray slot or a bad pulse only costs that word.

Registers.
  master: r0 the word (shifted left 2 per slot), r1 slots left (0: the next pulse is a reset),
          r2 what this pulse is (0-3 a symbol, 4 a reset), r7 scratch.
  slave/mon: r3 the low measured (cycles), r4 the word, r5 slots since the reset (>= 8: not
          counting; starts invalid), r6 r7 scratch.
"""
from __future__ import annotations

from emu.desc import Description
from emu.isa import INF

US = 40                      # cycles per us at 40 MHz

# master's low widths and highs, us (nominal): slot period 50 us
LOW_US = (6, 16, 26, 36)
RESET_US = 240
RECOVERY_US = 60
PERIOD_US = 50
LAST_EXTRA_US = 20           # after slot 8: the high is 50 us - low + this (>= 20 us)

# master's instruction overhead on each path (cycles), measured on the model (test_attempt.py);
# each RAW DELAY is the target minus this, so every width is nominal to the cycle
LOW_OVH = {0: 20, 1: 20, 2: 20, 3: 18, 4: 10}
HIGH_OVH = {0: 26, 1: 26, 2: 26, 3: 26, 4: 14}
LAST_OVH = 20

# receiver thresholds, cycles of the receiver's own clock
T_01, T_10, T_11, T_BAD, T_RESET = 11 * US, 21 * US, 31 * US, 41 * US, 100 * US


def _delay(d: Description, n: int) -> None:
    """RAW DELAYs totalling n cycles (each 2..4094, even)."""
    n = max(2, n)
    n += n & 1
    while n > 0:
        k = min(n, 4094)
        if n - k == 1:
            k -= 2
        d.raw_delay(k)
        n -= k


def build(tolerance_ppm: int = 20000) -> Description:
    d = Description("onewire_dibit_slots", parties=("master", "slave"), tolerance_ppm=tolerance_ppm)
    dq = d.line("dq", "od", owner="master", idle=1)
    fallp = d.profile("FALL", nom=12 * US, min=0, max=INF)
    risep = d.profile("RISE", nom=2 * US, min=0, max=INF)

    # ---- start-up --------------------------------------------------------------------------
    with d.only("slave", "mon"):
        d.li("r4", 0)
        d.li("r5", 8)          # no word until a reset
    with d.only("master"):
        d.li("r1", 0)          # the first pulse is a reset
        d.li("r2", 4)
        d.pop("r0")            # with no data the master waits here, the line high

    # ---- one low pulse ---------------------------------------------------------------------
    d.label("loop")
    d.cond("fall", dq, owner="master", prof=fallp)
    with d.only("master"):
        d.br("m_slot", cond="nz", reg="r1")
        _delay(d, RESET_US * US - LOW_OVH[4])
        d.li("r2", 4)
        d.br("m_lowend")
        d.label("m_slot")
        d.alu("shr", "r2", "r0", 14)
        d.alu("shl", "r0", "r0", 2)
        d.alu("and", "r7", "r2", 2)
        d.br("m_lo_1x", cond="nz", reg="r7")
        d.alu("and", "r7", "r2", 1)
        d.br("m_lo_01", cond="nz", reg="r7")
        _delay(d, LOW_US[0] * US - LOW_OVH[0])
        d.br("m_lowend")
        d.label("m_lo_01")
        _delay(d, LOW_US[1] * US - LOW_OVH[1])
        d.br("m_lowend")
        d.label("m_lo_1x")
        d.alu("and", "r7", "r2", 1)
        d.br("m_lo_11", cond="nz", reg="r7")
        _delay(d, LOW_US[2] * US - LOW_OVH[2])
        d.br("m_lowend")
        d.label("m_lo_11")
        _delay(d, LOW_US[3] * US - LOW_OVH[3])
    d.label("m_lowend")
    d.cond("rise", dq, owner="master", prof=risep, meas="r3")

    # ---- receivers: classify the low ---------------------------------------------------------
    with d.only("slave", "mon"):
        d.alu("lt", "r6", "r3", T_RESET)
        d.br("r_notreset", cond="nz", reg="r6")
        d.li("r4", 0)          # a reset: a new word starts
        d.li("r5", 0)
        d.br("r_end")
        d.label("r_notreset")
        d.alu("lt", "r6", "r5", 8)
        d.br("r_end", cond="z", reg="r6")       # not in a word (or it is complete): ignore
        d.alu("lt", "r6", "r3", T_BAD)
        d.br("r_bad", cond="z", reg="r6")
        d.alu("lt", "r6", "r3", T_01)
        d.alu("lt", "r7", "r3", T_10)
        d.alu("add", "r6", "r6", "r7")
        d.alu("lt", "r7", "r3", T_11)
        d.alu("add", "r6", "r6", "r7")
        d.alu("xor", "r6", "r6", 3)             # 3 - (thresholds above the low) = the symbol
        d.alu("shl", "r4", "r4", 2)
        d.alu("or", "r4", "r4", "r6")
        d.alu("add", "r5", "r5", 1)
        d.alu("eq", "r6", "r5", 8)
        d.br("r_end", cond="z", reg="r6")
        d.push("r4")
        d.br("r_end")
        d.label("r_bad")
        d.li("r5", 8)          # a 41-100 us low: drop the word, wait for a reset
    d.label("r_end")

    # ---- master: the high after the pulse --------------------------------------------------------
    with d.only("master"):
        d.alu("eq", "r7", "r2", 4)
        d.br("m_wasreset", cond="nz", reg="r7")
        d.alu("sub", "r1", "r1", 1)
        d.br("m_last", cond="z", reg="r1")
        d.alu("and", "r7", "r2", 2)
        d.br("m_hi_1x", cond="nz", reg="r7")
        d.alu("and", "r7", "r2", 1)
        d.br("m_hi_01", cond="nz", reg="r7")
        _delay(d, (PERIOD_US - LOW_US[0]) * US - HIGH_OVH[0])
        d.br("m_highend")
        d.label("m_hi_01")
        _delay(d, (PERIOD_US - LOW_US[1]) * US - HIGH_OVH[1])
        d.br("m_highend")
        d.label("m_hi_1x")
        d.alu("and", "r7", "r2", 1)
        d.br("m_hi_11", cond="nz", reg="r7")
        _delay(d, (PERIOD_US - LOW_US[2]) * US - HIGH_OVH[2])
        d.br("m_highend")
        d.label("m_hi_11")
        _delay(d, (PERIOD_US - LOW_US[3]) * US - HIGH_OVH[3])
        d.br("m_highend")
        d.label("m_last")
        # after slot 8: at least 20 us high, then the next word (a POP that waits holds it high)
        _delay(d, (PERIOD_US - LOW_US[3] + LAST_EXTRA_US) * US - LAST_OVH)
        d.pop("r0")
        d.br("m_highend")
        d.label("m_wasreset")
        d.li("r1", 8)
        _delay(d, RECOVERY_US * US - HIGH_OVH[4])
    d.label("m_highend")
    d.br("loop")
    return d
