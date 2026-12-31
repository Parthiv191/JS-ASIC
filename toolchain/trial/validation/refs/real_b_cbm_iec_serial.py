"""Commodore IEC serial bus, a reference attempt from the card alone.

Every role works in its own role block with RAW instructions (as the library's Wiegand
receivers do): a party pulls or releases a line with RAW SET between exact RAW DELAY waits, and
waits for the other party's handshake by polling with RAW JPIN. The listener tells an EOI by
polling `clk` for 200 us after its ready-for-data; a monitor by which line falls first. Nothing
is a timed step, so the EOI needs no branch outside a role block. Untimed instructions take 2
cycles each.
"""
import itertools

from emu.desc import Description

EOI_TURNS = 8000 // 6          # 200 us of 6-cycle polls


def build():
    d = Description("iec", parties=("talker", "listener"), tolerance_ppm=20000)
    clk = d.line("clk", "od", owner="talker", idle=1)
    data = d.line("data", "od", owner="shared", idle=1)
    names = itertools.count()

    def wait(n):
        assert n >= 0 and n % 2 == 0, n
        while n > 0:
            d.raw_delay(min(4094, n))
            n -= min(4094, n)

    def until(line, level):
        k = next(names)
        d.label(f"p{k}")
        d.raw_jpin(line, level, f"g{k}")
        d.br(f"p{k}")
        d.label(f"g{k}")

    def read_byte(reg, cnt):
        """At a clk fall: 8 bits LSB first, each data's level just after clk rises; ends at the
        8th bit's clk fall."""
        k = next(names)
        d.li(reg, 0)
        d.li(cnt, 8)
        d.label(f"rb{k}")
        until(clk, 1)
        d.raw_get("r4", data)
        d.alu("shr", reg, reg, 1)
        d.alu("shl", "r4", "r4", 7)
        d.alu("or", reg, reg, "r4")
        d.alu("sub", cnt, cnt, 1)
        until(clk, 0)
        d.br(f"rb{k}", "nz", cnt)

    # ---- the talker: r0 the word, r3 its EOI bit, r1 scratch, r2 the bit count
    with d.only("talker"):
        d.label("t_msg")
        wait(8800)                              # the bus idle 220 us
        d.pop("r0")
        d.raw_set(clk, 0)                       # M1
        until(data, 0)                          # M2
        d.label("t_byte")
        wait(4800)                              # B1 120 us after data fell
        d.raw_set(clk, 1)
        until(data, 1)                          # B2
        d.alu("and", "r3", "r0", 0x100)
        d.br("t_now", "z", "r3")
        until(data, 0)                          # the EOI acknowledgement
        until(data, 1)
        wait(800)
        d.br("t_pull")
        d.label("t_now")
        wait(1600)                              # B3 40 us after ready-for-data
        d.label("t_pull")
        d.raw_set(clk, 0)
        d.li("r2", 8)
        d.label("t_bit")
        wait(400)                               # data 10 us after clk fell
        d.alu("and", "r1", "r0", 1)
        d.br("t_one", "nz", "r1")
        d.raw_set(data, 0)
        d.br("t_set")
        d.label("t_one")
        d.raw_set(data, 1)
        d.nop()
        d.label("t_set")
        wait(2800 - 400 - 10)                   # clk low 70 us
        d.raw_set(clk, 1)
        wait(1600 - 2)                          # clk high 40 us
        d.raw_set(clk, 0)
        d.alu("shr", "r0", "r0", 1)
        d.alu("sub", "r2", "r2", 1)
        d.br("t_bit", "nz", "r2")
        wait(200)                               # B5 5 us after the last fall
        d.raw_set(data, 1)
        until(data, 1)                          # seen released (a 0 bit was the talker's own pull)
        until(data, 0)                          # B6
        d.br("t_end", "nz", "r3")
        d.pop("r0")
        d.br("t_byte")
        d.label("t_end")                        # the message's end: as B1, B2
        wait(4800)
        d.raw_set(clk, 1)
        until(data, 1)
        d.br("t_msg")
    # ---- the listener: r5 the byte, r6 its EOI bit, r2 the bit count, r3 the EOI timer
    with d.only("listener"):
        d.label("l_msg")
        until(clk, 0)                           # M1
        wait(800)
        d.raw_set(data, 0)                      # M2, 20 us on
        d.label("l_byte")
        until(clk, 1)                           # B1
        wait(1200)
        d.raw_set(data, 1)                      # B2, 30 us on
        d.li("r3", EOI_TURNS)
        d.label("l_wait")
        d.raw_jpin(clk, 0, "l_plain")
        d.alu("sub", "r3", "r3", 1)
        d.br("l_wait", "nz", "r3")
        wait(1600)                              # clk high 200 us: EOI, acknowledged at ~240 us
        d.raw_set(data, 0)
        wait(3200)                              # for 80 us
        d.raw_set(data, 1)
        d.li("r6", 0x100)
        until(clk, 0)
        d.br("l_bits")
        d.label("l_plain")
        d.li("r6", 0)
        d.label("l_bits")
        read_byte("r5", "r2")
        wait(1600)
        d.raw_set(data, 0)                      # B6, 40 us after the last fall
        d.alu("or", "r5", "r5", "r6")
        d.push("r5")
        d.br("l_byte", "z", "r6")
        until(clk, 1)                           # the message's end
        wait(1200)
        d.raw_set(data, 1)
        d.br("l_msg")
    # ---- a monitor: as the listener, but an EOI is data falling before clk does
    with d.only("mon"):
        d.label("m_msg")
        until(clk, 0)
        until(data, 0)
        d.label("m_byte")
        until(clk, 1)
        until(data, 1)
        d.label("m_wait")
        d.raw_jpin(clk, 0, "m_plain")
        d.raw_jpin(data, 0, "m_eoi")
        d.br("m_wait")
        d.label("m_eoi")
        d.li("r6", 0x100)
        until(data, 1)
        until(clk, 0)
        d.br("m_bits")
        d.label("m_plain")
        d.li("r6", 0)
        d.label("m_bits")
        read_byte("r5", "r2")
        d.alu("or", "r5", "r5", "r6")
        d.push("r5")
        d.br("m_byte", "z", "r6")
        until(clk, 1)
        until(data, 1)
        d.br("m_msg")
    d.halt()
    return d
