"""Reference for uart_inverted_msb12_sum: the library UART's shape, inverted, 12 bits MSB first,
in packets of 4 with a 12-bit sum check."""
from emu.desc import Description, INF

P = 160                     # 4.000 us at 40 MHz
SLACK = 8                   # 2 * 2% * P + 1


def build():
    d = Description("uart_inverted_msb12_sum", parties=("tx", "rx"))
    line = d.line("line", owner="tx", idle=0)
    bit = d.profile("BIT", nom=P, min=P - SLACK, max=P + SLACK)
    next_char = d.profile("NEXT", nom=0, min=0, max=INF)
    next_packet = d.profile("PACKET", nom=8 * P, min=0, max=INF)
    d.abort_to("packet")
    d.label("packet")
    d.li("r5", 0)                                   # the running sum, in every role
    for ci in range(4):
        with d.only("tx"):
            if ci < 3:
                d.pop("r0")
                d.alu("and", "r0", "r0", 0xFFF)
                d.alu("add", "r5", "r5", "r0")
            else:
                d.li("r0", 0)
                d.alu("sub", "r0", "r0", "r5")
                d.alu("and", "r0", "r0", 0xFFF)     # C
            d.alu("xor", "r1", "r0", 0xFFF)         # a 1 is sent low
        d.cond("rise", line, owner="tx", prof=next_packet if ci == 0 else next_char)
        d.hold(line, 1, owner="tx", prof=bit, abort=True)                  # start
        d.xfer(12, line, owner="tx", prof=bit, src="r1", dst="r2", msb_first=True, check=True)
        d.hold(line, 0, owner="tx", prof=bit, abort=True)                  # stop
        with d.only("rx", "mon"):
            d.alu("xor", "r2", "r2", 0xFFF)
            if ci < 3:
                d.push("r2")
            d.alu("add", "r5", "r5", "r2")
    with d.only("rx", "mon"):
        d.alu("and", "r5", "r5", 0xFFF)
        d.li("r6", 0)
        d.br("sum_ok", cond="z", reg="r5")
        d.li("r6", 0xFFFF)
        d.label("sum_ok")
        d.push("r6")
    d.br("packet")
    return d
