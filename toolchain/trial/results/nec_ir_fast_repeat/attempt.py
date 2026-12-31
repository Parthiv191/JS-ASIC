"""nec_ir_fast_repeat: NEC-style pulse-distance IR, active high, ~1/5 NEC timing, one 16-bit word
MSB first, with a short repeat code for a word equal to the one before.

Written from nothing (no library protocol is called or copied).

How it works: every edge on `ir` is an unbounded COND (min 0, max INF), so no receiver ever
times out or logs EARLY. The tx makes each edge at tb + nom (6000 cycles = 150 us) or, where an
interval is longer, after RAW DELAYs in a tx-only block (an unbounded COND done late acts at
once and never overruns). The receivers (rx and the monitor) MEAS every interval: the space
before each rise and the mark before each fall, and decode them in an rx/mon block with ALU
compares and branches (any branch is legal inside a role block). So the timed structure is the
same loop for every role -- rise, fall, again -- and all the decisions are untimed.

Wire (40 MHz, 1 us = 40 cycles):
  leader mark 72000 (1.8 ms), leader space 36000 (900 us) or 18000 (450 us, repeat),
  bit mark / stop mark 6000 (150 us), 0-space 6000, 1-space 18000, gap before a frame ~2.5 ms.

Registers.
  tx:  r0 last word sent, r1 shift register (MSB out first), r2 marks left in the frame,
       r3 1 once a word has been sent, r4 1 for a repeat code, r5 the popped word (and the
       RISE's MEAS, which tx ignores), r6 1 while the next fall ends the leader mark (and the gap
       loop counter), r7 scratch (and the FALL's MEAS).
  rx/mon: r5 the space before this rise (MEAS), r7 the mark before this fall (MEAS), r2 state
       (0 idle, 1 leader mark seen, 2 reading data), r3 the word being read, r4 bits read,
       r0 the word of the last full frame, r6 1 once r0 holds one, r1 scratch.
"""
from emu.desc import Description
from emu.isa import INF

MARK = 6000          # 150 us: a bit/stop mark, a 0's space, and the nom of every COND
LEADER = 72000       # 1.8 ms
FULL_SPACE = 36000   # 900 us
REP_SPACE = 18000    # 450 us
ONE_SPACE = 18000    # 450 us
GAP = 88000          # 2.2 ms after the stop mark (at least 2 ms)


def _delay(d: Description, n: int) -> None:
    """RAW DELAYs totalling n cycles (each 1..4095, rounded up to even by the chip)."""
    while n > 0:
        k = min(n, 4094)
        d.raw_delay(k)
        n -= k


def build() -> Description:
    d = Description("nec_ir_fast_repeat", parties=("tx", "rx"), tolerance_ppm=20000)
    ir = d.line("ir", owner="tx", idle=0)
    edge = d.profile("EDGE", nom=MARK, min=0, max=INF)

    # ---------------------------------------------------------------- top of the per-mark loop
    d.label("top")
    with d.only("tx"):
        d.br("a_end", cond="nz", reg="r2")        # mid-frame: the space was timed after the fall
        # a new frame: the line has been low since the last stop mark; keep it low 2.2 ms more
        # (at least 2 ms), or 0.5 ms before the first frame (r3 still 0)
        d.li("r6", GAP // 4000)
        d.br("gap", cond="nz", reg="r3")
        d.li("r6", 5)
        d.label("gap")
        d.raw_delay(4000)
        d.alu("sub", "r6", "r6", 1)
        d.br("gap", cond="nz", reg="r6")
        d.pop("r5")
        d.alu("eq", "r4", "r5", "r0")             # the same word as the last one sent...
        d.alu("and", "r4", "r4", "r3")            # ...and there was one: a repeat code
        d.alu("or", "r0", "r5", 0)
        d.alu("or", "r1", "r5", 0)
        d.li("r3", 1)
        d.alu("shl", "r7", "r4", 4)
        d.li("r2", 18)                            # leader, 16 bits, stop
        d.alu("sub", "r2", "r2", "r7")            # or leader, stop (2)
        d.li("r6", 1)                             # the next mark is the leader
        d.label("a_end")
        d.nop()

    # a mark begins: it ends the space before it
    d.cond("rise", ir, owner="tx", prof=edge, meas="r5")

    with d.only("rx", "mon"):
        # r5: the space that just ended, in units of 16 cycles (0.4 us)
        d.br("r_end", cond="z", reg="r2")         # idle: nothing to read
        d.alu("shr", "r5", "r5", 4)
        d.alu("sub", "r1", "r2", 1)
        d.br("r_data", cond="nz", reg="r1")
        # the space after a leader mark: 250 us..650 us repeat, 650 us..1.5 ms a full frame
        d.alu("lt", "r1", "r5", 625)              # 250 us
        d.br("r_bad", cond="nz", reg="r1")
        d.alu("lt", "r1", "r5", 1625)             # 650 us
        d.br("r_rep", cond="nz", reg="r1")
        d.alu("lt", "r1", "r5", 3750)             # 1.5 ms
        d.br("r_bad", cond="z", reg="r1")
        d.li("r2", 2)                             # a full frame: this mark is bit 15's
        d.li("r3", 0)
        d.li("r4", 0)
        d.br("r_end")
        d.label("r_rep")                          # a repeat code: this is its stop mark
        d.br("r_bad", cond="z", reg="r6")         # no full frame before it: nothing to repeat
        d.push("r0")
        d.br("r_bad")
        d.label("r_data")                         # a bit's space: under 300 us a 0, to 1 ms a 1
        d.alu("lt", "r7", "r5", 2500)             # 1.0 ms
        d.br("r_bad", cond="z", reg="r7")
        d.alu("lt", "r1", "r5", 750)              # 300 us
        d.alu("xor", "r1", "r1", 1)
        d.alu("shl", "r3", "r3", 1)
        d.alu("or", "r3", "r3", "r1")
        d.alu("add", "r4", "r4", 1)
        d.alu("eq", "r1", "r4", 16)
        d.br("r_end", cond="z", reg="r1")
        d.push("r3")                              # bit 0's space ended: the stop mark has come
        d.alu("or", "r0", "r3", 0)
        d.li("r6", 1)
        d.label("r_bad")
        d.li("r2", 0)
        d.label("r_end")
        d.nop()

    with d.only("tx"):
        d.br("b_end", cond="z", reg="r6")         # the leader mark: 1.8 ms in all
        _delay(d, LEADER - 30)                    # the FALL's nom runs alongside, not after
        d.label("b_end")
        d.nop()

    # the mark ends
    d.cond("fall", ir, owner="tx", prof=edge, meas="r7")

    with d.only("rx", "mon"):
        # r7: the mark that just ended, in units of 16 cycles
        d.alu("shr", "r7", "r7", 4)
        d.alu("lt", "r1", "r7", 2500)             # 1.0 ms or more: a leader mark
        d.br("f_short", cond="nz", reg="r1")
        d.li("r2", 1)
        d.br("f_end")
        d.label("f_short")
        d.alu("lt", "r1", "r7", 150)              # 60 us
        d.br("f_bad", cond="nz", reg="r1")
        d.alu("lt", "r1", "r7", 1000)             # under 400 us
        d.br("f_end", cond="nz", reg="r1")
        d.label("f_bad")
        d.li("r2", 0)
        d.label("f_end")
        d.nop()

    with d.only("tx"):
        # time the space after this mark: the next RISE acts at max(now, fall + MARK), so a delay
        # here sets the whole space, and with none it is MARK (a 0)
        d.alu("sub", "r2", "r2", 1)
        d.br("c_bit", cond="z", reg="r6")
        d.li("r6", 0)                             # the leader's space
        d.br("c_rep", cond="nz", reg="r4")
        _delay(d, FULL_SPACE - ONE_SPACE)
        d.br("c_rep")
        d.label("c_bit")
        d.br("c_end", cond="z", reg="r2")         # the stop mark: the gap is timed at the top
        d.alu("shr", "r7", "r1", 15)              # this bit, MSB first
        d.alu("shl", "r1", "r1", 1)
        d.br("c_end", cond="z", reg="r7")         # a 0: the RISE's nom alone
        d.label("c_rep")                          # a 1, or a repeat code's leader space
        _delay(d, ONE_SPACE - 28)
        d.label("c_end")
        d.nop()

    d.br("top")
    return d
