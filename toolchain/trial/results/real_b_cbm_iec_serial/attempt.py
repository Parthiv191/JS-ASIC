"""Commodore serial bus (IEC) byte transfer with EOI: talker -> listener, plus a monitor.

Written from scratch: no library protocol is called or copied.

Why the raw tier. Every role of a description runs the same timed steps (isa §5: outside role
blocks a branch may only test clean registers, and anything read off an open-drain line or
popped is tainted). IEC's shape depends on the data: the last byte of a message has the EOI
handshake (an extra pulse on `data`, made by the listener, only when the talker withholds
its `clk` fall), and a message start/end inserts M1/M2 and the idle bus. A lead block can't
carry timed steps without a bus (R3-lead: no timed step on a path to its fall-through exit),
and RAW drives next to timed steps are refused wherever a waiting party could take them for a
step's edge (R2-edge). So each role is one role block that loops forever, bit-banging with RAW
SET/REL, polling with RAW JPIN and timing with RAW DELAY. Polling reacts within a few cycles
(~0.1-0.3 us), far inside the card's microsecond windows, and the monitor becomes a decoder that
follows the wire's events in order, whatever their timing inside the card's windows.

Host words: talker pops one per byte (bits 7-0 the byte, bit 8 EOI); listener and monitor push
the byte with bit 8 = EOI.
"""
from emu.desc import Description

US = 40                     # cycles per microsecond at 40 MHz

# Each time sits well inside its window, with room for the 2 % between the two clocks.
TIMING = dict(
    # talker (cycles)
    IDLE_BEFORE_M1=250 * US,   # bus idle 200 us - 2 ms before M1 (also after the run starts)
    B1_AFTER_FALL=150 * US,    # B1: 100-1000 us after data fell (M2 or B6)
    B3_AFTER_B2=10 * US,       # B3: 0-150 us after B2
    CLK_AFTER_ACK=10 * US,     # 0-60 us after the EOI acknowledge's release
    DATA_SETUP=5 * US,         # data set >= 1 us after clk fell
    CLK_LOW=40 * US,           # 25-200 us (data >= 20 us before the rise)
    CLK_HIGH=35 * US,          # 20-100 us
    B5_AFTER_FALL=5 * US,      # 1-20 us after the 8th fall
    # listener (cycles)
    M2_AFTER_M1=20 * US,       # 0-1000 us
    B2_AFTER_B1=10 * US,       # 0-2000 us
    EOI_WATCH=205 * US,        # clk not fallen this long after B2: EOI (the card's 200 us)
    EOI_ACK_AT=240 * US,       # pull data 200-300 us after B2
    EOI_ACK_HOLD=80 * US,      # for 60-100 us
    B6_AFTER_FALL=60 * US,     # 30-1000 us after the 8th fall
)

WATCH_LOOP = 6              # cycles per iteration of the EOI watch: JPIN, ALU, BR
SETTLE = 4                  # a drive of one's own reaches one's own input after EDGE_LAT (3)


def build(**timing) -> Description:
    """`timing` overrides TIMING (for tests at the windows' edges); the card's build() is the default."""
    t = dict(TIMING, **timing)
    IDLE_BEFORE_M1, B1_AFTER_FALL, B3_AFTER_B2, CLK_AFTER_ACK = (t[k] for k in (
        "IDLE_BEFORE_M1", "B1_AFTER_FALL", "B3_AFTER_B2", "CLK_AFTER_ACK"))
    DATA_SETUP, CLK_LOW, CLK_HIGH, B5_AFTER_FALL = (t[k] for k in (
        "DATA_SETUP", "CLK_LOW", "CLK_HIGH", "B5_AFTER_FALL"))
    M2_AFTER_M1, B2_AFTER_B1, EOI_WATCH, EOI_ACK_AT, EOI_ACK_HOLD, B6_AFTER_FALL = (t[k] for k in (
        "M2_AFTER_M1", "B2_AFTER_B1", "EOI_WATCH", "EOI_ACK_AT", "EOI_ACK_HOLD", "B6_AFTER_FALL"))

    d = Description("iec", parties=("talker", "listener"), tolerance_ppm=20000)
    clk = d.line("clk", "od", owner="talker", idle=1)
    data = d.line("data", "od", owner="shared", idle=1)

    def delay(n: int) -> None:
        """RAW DELAY n cycles in all (n <= 0: none)."""
        while n > 0:
            k = min(n, 4094)
            d.raw_delay(k)
            n -= k

    def wait(line, level: int, tag: str) -> None:
        """Poll until `line` reads `level` (each turn 4 cycles)."""
        d.label(tag)
        d.raw_jpin(line, level, tag + "_ok")
        d.br(tag)
        d.label(tag + "_ok")

    # ================================================================== talker
    # r0 the host word, r1 the byte being shifted out, r2 EOI, r4 scratch, r5 bit count
    with d.only("talker"):
        d.label("t_msg")
        d.pop("r0")
        delay(IDLE_BEFORE_M1)
        d.raw_set(clk, 0)                                  # M1
        wait(data, 0, "t_m2")                              # M2
        d.label("t_byte")
        d.alu("and", "r1", "r0", 0xFF)
        d.alu("shr", "r2", "r0", 8)
        d.alu("and", "r2", "r2", 1)
        delay(B1_AFTER_FALL)
        d.raw_rel(clk)                                     # B1: ready to send
        wait(data, 1, "t_b2")                              # B2: listener ready for data
        d.br("t_b3", cond="z", reg="r2")
        # EOI: leave clk released; the listener acknowledges with a pulse on data
        wait(data, 0, "t_ack0")
        wait(data, 1, "t_ack1")
        delay(CLK_AFTER_ACK - B3_AFTER_B2)
        d.label("t_b3")
        delay(B3_AFTER_B2)
        d.raw_set(clk, 0)                                  # B3
        d.li("r5", 8)
        d.label("t_bit")
        delay(DATA_SETUP)
        d.alu("and", "r4", "r1", 1)
        d.br("t_zero", cond="z", reg="r4")
        d.raw_rel(data)
        d.br("t_set")
        d.label("t_zero")
        d.raw_set(data, 0)
        d.label("t_set")
        d.alu("shr", "r1", "r1", 1)
        d.alu("sub", "r5", "r5", 1)
        delay(CLK_LOW - DATA_SETUP - 14)
        d.raw_rel(clk)                                     # data valid
        delay(CLK_HIGH - 2)
        d.raw_set(clk, 0)
        d.br("t_bit", cond="nz", reg="r5")
        delay(B5_AFTER_FALL)
        d.raw_rel(data)                                    # B5
        delay(SETTLE)
        wait(data, 0, "t_b6")                              # B6: frame acknowledge
        d.br("t_next", cond="z", reg="r2")
        # the message ends: release clk as for B1, wait for the listener to let data go
        delay(B1_AFTER_FALL)
        d.raw_rel(clk)
        wait(data, 1, "t_end")
        d.br("t_msg")
        d.label("t_next")
        d.pop("r0")
        d.br("t_byte")

    # ================================================================== listener
    # r0 the byte read, r2 EOI, r4 scratch, r5 bit count, r6 watch counter
    with d.only("listener"):
        d.label("l_msg")
        wait(clk, 0, "l_m1")                               # M1
        delay(M2_AFTER_M1)
        d.raw_set(data, 0)                                 # M2: listener present
        d.label("l_byte")
        wait(clk, 1, "l_b1")                               # B1
        delay(B2_AFTER_B1)
        d.raw_rel(data)                                    # B2: ready for data
        delay(SETTLE)
        wait(data, 1, "l_b2")                              # the wire, not only our drive
        d.li("r2", 0)
        d.li("r0", 0)
        d.li("r6", (EOI_WATCH - 6) // WATCH_LOOP)
        d.label("l_watch")
        d.raw_jpin(clk, 0, "l_bits")                       # B3: a byte follows
        d.alu("sub", "r6", "r6", 1)
        d.br("l_watch", cond="nz", reg="r6")
        # clk still high 200 us after B2: EOI. Acknowledge it
        d.li("r2", 1)
        delay(EOI_ACK_AT - EOI_WATCH)
        d.raw_set(data, 0)
        delay(EOI_ACK_HOLD)
        d.raw_rel(data)
        wait(clk, 0, "l_eoiclk")                           # the talker pulls clk
        d.label("l_bits")
        d.li("r5", 8)
        d.label("l_bit")
        wait(clk, 1, "l_rise")
        d.raw_get("r4", data)                              # the bit, right after clk rose
        d.alu("shl", "r4", "r4", 7)
        d.alu("shr", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r4")
        d.alu("sub", "r5", "r5", 1)
        wait(clk, 0, "l_fall")
        d.br("l_bit", cond="nz", reg="r5")
        delay(B6_AFTER_FALL)
        d.raw_set(data, 0)                                 # B6: frame acknowledge
        d.alu("shl", "r4", "r2", 8)
        d.alu("or", "r4", "r4", "r0")
        d.push("r4")
        d.br("l_byte", cond="z", reg="r2")
        # the message ends: the talker releases clk, then the listener releases data
        wait(clk, 1, "l_end")
        delay(B2_AFTER_B1)
        d.raw_rel(data)
        delay(SETTLE)
        d.br("l_msg")

    # ================================================================== monitor
    # r0 the byte read, r2 EOI, r4 scratch, r5 bit count, r6 watch counter
    with d.only("mon"):
        d.label("m_msg")
        wait(clk, 0, "m_m1")                               # M1
        wait(data, 0, "m_m2")                              # M2
        d.label("m_byte")
        wait(clk, 1, "m_b1")                               # B1
        wait(data, 1, "m_b2")                              # B2
        d.li("r2", 0)
        d.li("r0", 0)
        d.li("r6", (EOI_WATCH - 6) // WATCH_LOOP)
        d.label("m_watch")
        d.raw_jpin(clk, 0, "m_bits")                       # B3
        d.alu("sub", "r6", "r6", 1)
        d.br("m_watch", cond="nz", reg="r6")
        d.li("r2", 1)                                      # EOI
        wait(clk, 0, "m_eoiclk")
        d.label("m_bits")
        d.li("r5", 8)
        d.label("m_bit")
        wait(clk, 1, "m_rise")
        d.raw_get("r4", data)
        d.alu("shl", "r4", "r4", 7)
        d.alu("shr", "r0", "r0", 1)
        d.alu("or", "r0", "r0", "r4")
        d.alu("sub", "r5", "r5", 1)
        wait(clk, 0, "m_fall")
        d.br("m_bit", cond="nz", reg="r5")
        wait(data, 1, "m_b5")                              # B5 (or data already released)
        wait(data, 0, "m_b6")                              # B6
        d.alu("shl", "r4", "r2", 8)
        d.alu("or", "r4", "r4", "r0")
        d.push("r4")
        d.br("m_byte", cond="z", reg="r2")
        wait(clk, 1, "m_end1")                             # message end: clk, then data released
        wait(data, 1, "m_end2")
        d.br("m_msg")
    return d
