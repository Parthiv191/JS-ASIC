"""inv_od_query_bus: one-wire open-drain request/reply bus (card.md).

Written from nothing (no library protocol called or copied); the technique of timing a variable
symbol with a COND done late after a RAW DELAY in the sender's role block, and of measuring each
symbol with COND + MEAS, follows the library's J1850 VPW.

One OD line `bus`, idle high, owned by both parties (`shared`). Times in cycles at 40 MHz.

Frame (every role runs it):
- host: POP the request word (a stall here holds the bus idle: the break is its own unbounded
  COND, isa §6 T5-stall).
- break: host's FALL >= 110 us after the last reply bit (idle >= 100 us), HOLD 0 sampled by the
  receivers at 46 us and 97 us (ABORT: a low that isn't a break sends them back to wait for
  the next fall), the RISE at 150 us.
- request falls are bounded at 50 us of high with ABORT (dev and monitor drop a cut request and
  wait for the next break; the dev doesn't answer it). Reply falls are unbounded: the host may
  not abort (its restart is its own break, isa §6 T5-abort), and it waits for a reply as long as
  it likes.
- request: 16 bits from host, MSB first. Each bit: FALL (20 us after the break, then 10 us after
  the previous bit's rise), RISE 10 us (0) or 30 us (1) after the fall. The receivers measure the
  high before each fall (r4) and each low (r3) with MEAS, so a bit is read from the low's length
  to the cycle, re-anchored on every edge.
- dev: push the request (if clean), POP its reply word (the dev's next timed step is its own
  unbounded COND, so a stall only delays its answer), turn around 30 us after the last rise.
- reply: 16 bits from dev, the same way; host and monitor push it (if clean).

Decoding: low < 5 us or >= 45 us, or a high inside a message over 50 us, marks the message bad
and it isn't pushed. A pulse outside a transaction is a fall the receivers take for a break; the
HOLD samples catch it as not low and abort to wait for the next fall.
"""
from __future__ import annotations

from emu.desc import Description
from emu.isa import INF

US = 40                       # cycles per µs at 40 MHz
BIT0 = 10 * US                # 400
BIT1 = 30 * US                # 1200
GAP = 10 * US                 # high between bits
BRK = 150 * US                # 6000
BRK_TO_BIT = 20 * US          # 800
TURN = 30 * US                # 1200
IDLE_GAP = 110 * US           # host: from the reply's last rise to the next break (>= 100 us)
BRK_S1 = 3680                 # first break HOLD: sampled at its middle, 46 us
BRK_S2 = 10 * US              # second: sampled at 92 + 5 = 97 us (a 100 us break on a 2 % slow clock)

# receive windows (cycles)
LOW_MIN = 5 * US              # under it: glitch
LOW_ONE = 20 * US             # from it: a 1
LOW_MAX = 45 * US             # from it: invalid
HIGH_MAX = 50 * US            # a high above it inside a message cuts it


def build() -> Description:
    d = Description("inv_od_query_bus", parties=("host", "dev"), tolerance_ppm=20000)
    bus = d.line("bus", "od", owner="shared", idle=1)

    p400 = d.profile("P400", nom=BIT0, min=0, max=INF)        # a bit's low (its rise) / the break's 2nd sample
    # the falls inside a message: a high over 50 us cuts it short (TIMEOUT, ABORT: wait for a break)
    gap = d.profile("GAP", nom=GAP, min=0, max=HIGH_MAX)
    first = d.profile("FIRST", nom=BRK_TO_BIT, min=0, max=HIGH_MAX)  # break end -> first request bit
    turn = d.profile("TURN", nom=TURN, min=0, max=INF)        # request end -> first reply bit
    idle = d.profile("IDLE_GAP", nom=IDLE_GAP, min=0, max=INF)  # reply end -> next break
    s1 = d.profile("BRK_S1", nom=BRK_S1)
    brk_end = d.profile("BRK_END", nom=BRK - BRK_S1 - BRK_S2, min=0, max=INF)

    # Registers: r0 the word (the sender's, shifted out at bit 15; a receiver's, shifted in at
    # bit 0); r1 bits to go; r2 the sender's bit; r3 the low (MEAS); r4 the high before it (MEAS,
    # 0 for the first bit, whose gap is r6); r5 the receiver's error flag; r6 the first gap;
    # r7 scratch.
    def message(tag: str, sender: str, rcv: tuple[str, ...], first_prof, first_abort: bool) -> None:
        d.li("r1", 16)
        d.li("r4", 0)
        d.li("r5", 0)
        with d.only(sender):
            d.alu("shr", "r2", "r0", 15)
            d.alu("shl", "r0", "r0", 1)
        d.cond("fall", bus, owner=sender, prof=first_prof, meas="r6", abort=first_abort)
        d.br(f"{tag}_low")
        d.label(f"{tag}_bit")
        with d.only(sender):
            d.alu("shr", "r2", "r0", 15)
            d.alu("shl", "r0", "r0", 1)
        d.cond("fall", bus, owner=sender, prof=gap if first_abort else p400, meas="r4", abort=first_abort)
        d.br(f"{tag}_low")          # the same path to the rise as the first bit's
        d.label(f"{tag}_low")
        with d.only(sender):
            # a 1: wait so that the rise (a COND done late, unbounded) comes 30 us after the fall
            d.br(f"{tag}_short", cond="z", reg="r2")
            d.raw_delay(LONG_DELAY)
        d.label(f"{tag}_short")
        d.cond("rise", bus, owner=sender, prof=p400, meas="r3")
        with d.only(*rcv):
            d.alu("lt", "r7", "r3", LOW_ONE)
            d.alu("xor", "r7", "r7", 1)
            d.alu("shl", "r0", "r0", 1)
            d.alu("or", "r0", "r0", "r7")
            d.alu("sub", "r7", "r3", LOW_MIN)
            d.alu("lt", "r7", "r7", LOW_MAX - LOW_MIN)
            d.alu("xor", "r7", "r7", 1)
            d.alu("or", "r5", "r5", "r7")
            d.alu("lt", "r7", "r4", HIGH_MAX + 1)
            d.alu("xor", "r7", "r7", 1)
            d.alu("or", "r5", "r5", "r7")
        d.alu("sub", "r1", "r1", 1)
        d.br(f"{tag}_bit", cond="nz", reg="r1")

    def push_if_clean(roles: tuple[str, ...], tag: str) -> None:
        with d.only(*roles):
            d.br(f"{tag}_nopush", cond="nz", reg="r5")
            d.push("r0")
        d.label(f"{tag}_nopush")

    d.abort_to("frame")
    d.label("frame")
    with d.only("host"):
        d.pop("r0")
    # the break
    d.cond("fall", bus, owner="host", prof=idle)
    d.hold(bus, 0, owner="host", prof=s1, abort=True)
    d.hold(bus, 0, owner="host", prof=p400, abort=True)
    d.cond("rise", bus, owner="host", prof=brk_end)
    message("rq", "host", ("dev", "mon"), first, True)
    push_if_clean(("dev", "mon"), "rq")
    with d.only("dev"):
        d.pop("r0")
    message("rp", "dev", ("host", "mon"), turn, False)   # the host waits for a reply as long as it likes
    push_if_clean(("host", "mon"), "rp")
    d.br("frame")
    return d


# The sender's path from a bit's FALL (its action at t) to the RISE: the RISE starts at
# t + 2 (issue) + BR (2) + ROLE_IF (2) + BR not taken (2) + the delay, and acts at its start.
LONG_DELAY = BIT1 - 8
