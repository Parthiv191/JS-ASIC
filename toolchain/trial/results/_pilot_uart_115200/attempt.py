"""UART at 115200 baud, 8N1, on the 40 MHz clock.

Adapted from the library's UART (emu/protocols/uart.py, 8N1 case), with one change: the data
XFER doesn't CHK its edges. The card asks only that clean runs log no violation and that other
senders are read correctly; without CHK a foreign sender is read cleanly from about -4.5 % to
+5 % off rate (mid-bit sampling's own limit), where the CHK window (+-4.3 %) would log EDGE from
about +-3.5 % (with jitter) on.

40 MHz / 115200 = 347.2 cycles per bit; 347 is 0.06 % fast.

  tx:           POP a host word; COND FALL (the start edge; unbounded IDLE profile, so any gap);
                HOLD 0 (start bit); XFER 8 bits LSB first from r0; HOLD 1 (stop bit); loop.
  rx, monitor:  follow the same steps: anchor on the start edge, check the start bit's middle,
                sample each data bit at its middle and push the byte, check the stop bit's middle.
                A low start-bit middle (a glitch) or a low stop bit aborts back to the frame start
                to wait for the next start edge.
"""
from emu.desc import Description
from emu.protocols import slack

CLK_HZ = 40_000_000
BAUD = 115_200
P = round(CLK_HZ / BAUD)        # 347 cycles per bit
TOLERANCE_PPM = 20_000


def build() -> Description:
    s = slack(P, TOLERANCE_PPM)
    d = Description("uart", parties=("tx", "rx"), tolerance_ppm=TOLERANCE_PPM)
    line = d.line("line", owner="tx", idle=1)
    bit = d.profile("BIT", nom=P, min=P - s, max=P + s)
    d.abort_to("frame")
    d.label("frame")
    with d.only("tx"):
        d.pop("r0")                                   # the next host word (stalls while none)
    d.cond("fall", line, owner="tx")                  # start edge: IDLE profile, waits forever
    d.hold(line, 0, owner="tx", prof=bit, abort=True)                  # start bit
    d.xfer(8, line, owner="tx", prof=bit, src="r0", dst="fifo")        # data, LSB first
    d.hold(line, 1, owner="tx", prof=bit, abort=True)                  # stop bit
    d.br("frame")
    return d
