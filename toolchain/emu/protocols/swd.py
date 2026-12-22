"""SWD (Arm Serial Wire Debug, ADIv5 SW-DP protocol version 1): a debug probe's register reads or
writes (`op`) through a target's debug port.

SWCLK is the host's clock, push-pull, idling low. SWDIO is one line both drive in turn; here it
is open-drain with a pull-up: a party pulls it low for a 0 and releases it for a 1 (below). A
packet, LSB first in each field:

| Field | Bits | Driven by |
|---|---|---|
| request: Start 1, APnDP, RnW, A[2:3], Parity (even over the four), Stop 0, Park 1 | 8 | host |
| turnaround: nobody drives | 1 | |
| ACK: OK is 1 0 0 on the wire (0b001) | 3 | target |
| read: 32 data bits, Parity, turnaround | 34 | target |
| write: turnaround, 32 data bits, Parity | 34 | host |

then `idle` idle cycles (SWDIO low, host; sigrok's decoder, which finds requests by their
pattern, wants 7 or more after a read, tests/test_sigrok.py). After its start each
image sends a line reset (64 cycles with SWDIO high), the JTAG-to-SWD switch 0xE79E and a second
line reset (`switch`), and at least 2 idle cycles: what an SWJ-DP needs after power-up.

ADIv5 has the host change SWDIO after SWCLK falls and the target sample it on the rise, and the
target change it on the rise and the host sample it on the next rise. One lane carries every bit
here (isa §5 R1-od-lane allows one clocked lane with OD data), a cpol 0, cpha 1 lane on (SWDIO,
SWCLK): whoever sends a bit launches it after SWCLK's rise, and every party samples it at the
fall. So the target's bits change as ADIv5 has them, and the host samples them mid-bit (Arm's
CMSIS-DAP samples just before the next rise, OpenOCD's bitbang driver at the fall: the same
bit). The host's bits change `ldelay` cycles after the rise (50 ns at the default 2) rather
than at the fall: a target sampling on the next rise gets that much hold time and nearly a whole
period of setup, and sigrok reads them there too. Counting SWCLK rises from a packet's first,
the bit launched at rise `k` is: request 1-8, turnaround 9, ACK 10-12, then a read's data
13-44, parity 45, turnaround 46, or a write's turnaround 13, data 14-45, parity 46; then idle.

Open drain: real SWD drives SWDIO push-pull from whichever side owns it, and the turnarounds
keep the two apart. This chip has no switched push-pull line (isa §2: SWITCHED is reserved), so
each party pulls SWDIO low for a 0 and releases it for a 1, which the pull-up ADIv5 asks for on
SWDIO makes 1. Against a push-pull partner that keeps the same turnarounds there's no contention
either way; but a 1 rises at the pull-up's pace, not a driver's, which bounds SWCLK: 10 kΩ and
20 pF make a 0.2 µs time constant, 2.5 of them in a 1 MHz SWCLK's half period. So a board needs
an external pull-up of about 10 kΩ or less: a target's internal one (about 40 kΩ, 0.8 µs at 20 pF)
reaches a 1 too late at 1 MHz. The fastest SWCLK is about 1 / (2 × 2.5 R C).

What the hosts push and pull:

- The host's host pushes the request byte (`request()`; any byte, so a malformed one can be
  sent), then for a write the data, low half first. The host takes them with POPs before the
  request, which it clocks, so a stall ends at its own first edge (isa §6 T5-stall). It works
  out a write's data parity itself.
- The target's register value is compiled into the image (`value`), as `mdio`'s is: a target
  can't POP in time for a clock it doesn't drive. It answers OK to a well-formed request: Start
  1, even parity over APnDP, RnW, A2, A3 and the parity bit, Stop 0, Park 1, and RnW as `op`.
  To anything else it doesn't answer and leaves SWDIO released for the packet: the host reads
  ACK 0b111, and a read's data and parity as all 1s, a parity error. It answers the next
  well-formed request; real silicon may stay silent after a protocol error until a line reset
  (not checked against ADIv5's text).
- Every party, each role alike, pushes each packet as it was on the wire: the request byte, the
  data's low half, its high half, then `status` = the ACK as read (bits 0-2, LSB first: OK = 1,
  no answer = 7) | 8 when the parity bit isn't the data's even parity. So the host and a monitor
  flag a bad read, and the target and a monitor a bad write.

Limits:
- One operation per image (`op`), as every party's steps are fixed: a branch on what SWDIO
  carried isn't allowed outside a role block (isa §5 R2-branch: an open-drain line can differ
  from what was sent). The host sends every packet whole, data phase included, whatever the ACK:
  a real host stops after WAIT, FAULT or no answer and retries or resets the line. The library
  target answers only OK (no WAIT or FAULT, no ORUNDETECT), serves `value` for every register
  and keeps nothing written; a write with a bad parity is pushed with the flag (a real target
  sets WDATAERR and drops it).
- The target and a monitor count SWCLK rises from their start: they expect exactly this
  start-up, then packets `idle` cycles apart, and no line reset between them. A host that sends
  a line reset or a different number of idle cycles puts them out of step for good. So they work
  with this library's host only, not a real probe: OpenOCD's switch sequence alone is 136 bits
  (56 high, 0xE79E, 56 high, 8 low), and probes' idle counts vary. Protocol
  version 2 (multi-drop, TARGETSEL) and turnarounds other than 1 (DLCR) aren't modelled.
- The target samples the host's bits at SWCLK's fall (its synchronizer sees SWCLK and SWDIO
  together). A host that changes SWDIO at or just after the fall, as ADIv5's own timing allows
  (likely OpenOCD's bitbang and FTDI drivers and PIO-based probes, not checked), races it and from
  about 25 ns after the fall is read one bit late; one that changes it well before the fall
  (CMSIS-DAP) or after the rise (this library's host) doesn't. Sampling on the rise instead would
  move a similar race onto this host's reads.
- Speed: between the host's XFERs the target and a monitor get one half period each for their
  own work (checking the request, folding the data's parity, pushing), at most six instructions
  a gap; at 2% the compiler accepts `half_cycles` from 15 (1.33 MHz SWCLK at 40 MHz), where
  probes commonly run SWD at 1-4 MHz.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

OPS = ("read", "write")
DEFAULT_IDCODE = 0x2BA01477      # a Cortex-M3/M4 SW-DP's IDCODE
ACK_OK, ACK_NONE = 0b001, 0b111  # as read, LSB first: OK is 1 0 0 on the wire
SWITCH = 0xE79E                  # JTAG-to-SWD, sent LSB first
PARITY4 = 0x6996                 # bit i is the parity of i: (PARITY4 >> x) & 1 for a nibble x


def parity(v: int) -> int:
    return bin(v).count("1") & 1


def request(apndp: int, rnw: int, addr: int) -> int:
    """The 8-bit request for an access to `addr` (0x0, 0x4, 0x8 or 0xC) of the DP (`apndp` 0) or
    the selected AP (1), as the host's host pushes it: bit 0 is the first on the wire."""
    if apndp not in (0, 1) or rnw not in (0, 1) or addr not in (0x0, 0x4, 0x8, 0xC):
        raise ValueError("APnDP and RnW are 0 or 1, and the address 0x0, 0x4, 0x8 or 0xC")
    a = addr >> 2
    return 1 | apndp << 1 | rnw << 2 | a << 3 | parity(apndp << 3 | rnw << 2 | a) << 5 | 1 << 7


def build(op: str = "read", half_cycles: int = 20, value: int = DEFAULT_IDCODE, idle: int = 2,
          ldelay: int = 2, switch: bool = True, tolerance_ppm: int = 20000) -> Description:
    if op not in OPS:
        raise ValueError(f"op is 'read' or 'write', not {op!r}")
    if not 0 <= value < 1 << 32:
        raise ValueError("a register value is 32 bits")
    if not 1 <= idle <= 16:
        raise ValueError("idle is 1 to 16 cycles")
    if ldelay < 1:
        raise ValueError("ldelay is 1 or more: with 0 the host's bit would change with SWCLK's rise, "
                         "where a target samples it")
    H = half_cycles
    read = op == "read"
    d = Description(f"swd_{op}", parties=("host", "target"), tolerance_ppm=tolerance_ppm)
    swclk = d.line("swclk", owner="host", idle=0)
    swdio = d.line("swdio", "od", owner="shared", idle=1)
    lane = d.lane("L", swdio, clk=swclk, cpol=0, cpha=1, ldelay=ldelay)
    half = d.profile("HALF", nom=H, min=0, max=INF)
    framing = 0x81 | read << 2       # Start, RnW, Stop and Park of a request for this target (mask 0xC5)

    # Registers, every party: r5 the request read back, r4 the ACK, r1 and r2 the data's low and
    # high half, r3 the parity bit (a read's with the turnaround above it), r7 the status, r6
    # PARITY4, r0 scratch. The host's r0 is the request it sends; the target's r1-r4 are what it
    # sends (its value; the ACK), and its r0 is 0 from the request's check to the data when it
    # answers. Every party reads back each bit and pushes the packet as it was on the wire, each
    # word as soon as it has it, and folds the data to a nibble in r7 as it arrives. A follower's
    # XFER ends when it sees SWCLK fall after its last bit, and its next one has to start before
    # it sees the next rise: each gap between XFERs holds six of the target's or a monitor's
    # instructions at the shortest half period, so their work is spread over the gaps.
    def host_takes(first: bool = False) -> None:
        """The host takes the next packet's words and works out a write's data parity: its own
        time, as the next XFER is its own, on its own clock."""
        with d.only("host"):
            d.pop("r0")
            if not read:
                d.pop("r1")
                d.pop("r2")
                d.alu("xor", "r7", "r1", "r2")
                d.alu("shr", "r3", "r7", 8)
                d.alu("xor", "r7", "r7", "r3")
                d.alu("shr", "r3", "r7", 4)
                d.alu("xor", "r7", "r7", "r3")
                d.alu("shr", "r3", "r6", "r7")
                d.alu("and", "r3", "r3", 1)
            if first:
                d.li("r7", SWITCH)

    d.li("r6", PARITY4)
    if read:
        with d.only("target"):
            d.li("r1", value & 0xFFFF)
            d.li("r2", value >> 16)
            d.li("r3", parity(value) | 2)          # the parity bit, then the turnaround (released)
    host_takes(first=True)
    for _ in range(4):                             # line reset: 64 cycles high
        d.xfer(16, lane, owner="host", prof=half, src="ones")
    if switch:
        d.xfer(16, lane, owner="host", prof=half, src="r7")
        for _ in range(4):
            d.xfer(16, lane, owner="host", prof=half, src="ones")
    d.xfer(max(2, idle), lane, owner="host", prof=half, src="zero")

    d.label("frame")
    d.xfer(8, lane, owner="host", prof=half, src="r0", dst="r5")         # request
    with d.only("target"):                         # r0 := 0 for a request it answers: even parity ...
        d.li("r4", ACK_OK)
        d.alu("shr", "r7", "r5", 4)
        d.alu("xor", "r0", "r5", "r7")
        d.alu("shr", "r0", "r6", "r0")
        d.alu("and", "r0", "r0", 1)
    d.xfer(1, lane, owner="host", prof=half, src="ones")                  # turnaround
    with d.only("target"):
        d.alu("and", "r7", "r5", 0xC5)             # ... and Start, RnW, Stop and Park as they should be
        d.alu("xor", "r7", "r7", framing)
        d.alu("or", "r0", "r0", "r7")
        d.br("answer", cond="z", reg="r0")
        d.li("r4", ACK_NONE)                       # no answer: SWDIO stays released
    d.label("answer")
    d.xfer(3, lane, owner="target", prof=half, src="r4", dst="r4")       # ACK
    d.push("r5")
    if read:
        with d.only("target"):
            d.br("sent", cond="z", reg="r0")
            d.li("r1", 0xFFFF)
            d.li("r2", 0xFFFF)
            d.li("r3", 0b11)
        d.label("sent")
    else:
        d.xfer(1, lane, owner="host", prof=half, src="ones")              # turnaround
    owner = "target" if read else "host"
    d.xfer(16, lane, owner=owner, prof=half, src="r1", dst="r1")         # data, low half
    d.push("r1")
    d.alu("shr", "r0", "r1", 8)
    d.alu("xor", "r7", "r1", "r0")
    if read:
        with d.only("target"):
            d.li("r1", value & 0xFFFF)
    d.xfer(16, lane, owner=owner, prof=half, src="r2", dst="r2")         # data, high half
    d.push("r2")
    d.alu("xor", "r7", "r7", "r2")
    d.alu("shr", "r0", "r2", 8)
    d.alu("xor", "r7", "r7", "r0")                 # bits 0-7: the four bytes' xor
    if read:
        with d.only("target"):
            d.li("r2", value >> 16)
        d.xfer(2, lane, owner="target", prof=half, src="r3", dst="r3")   # parity, turnaround
    else:
        d.xfer(1, lane, owner="host", prof=half, src="r3", dst="r3")     # parity
    d.alu("shr", "r0", "r7", 4)
    d.alu("xor", "r7", "r7", "r0")                 # bits 0-3: the eight nibbles' xor
    d.alu("shr", "r7", "r6", "r7")                 # bit 0: the data's parity
    d.alu("xor", "r7", "r7", "r3")                 # bit 0: 1 when the parity bit is wrong
    if read:
        with d.only("target"):
            d.li("r3", parity(value) | 2)
    d.xfer(idle, lane, owner="host", prof=half, src="zero")
    d.alu("and", "r7", "r7", 1)
    d.alu("shl", "r7", "r7", 3)
    d.alu("or", "r7", "r7", "r4")                  # r7 := status
    d.push("r7")
    host_takes()
    d.br("frame")
    return d


def payload(rng, n: int, op: str = "read", **_) -> dict[str, list[int]]:
    rnw = op == "read"
    host: list[int] = []
    for _ in range(n):
        host.append(request(rng.randrange(2), rnw, rng.choice((0x0, 0x4, 0x8, 0xC))))
        if not rnw:
            host += [rng.randrange(1 << 16), rng.randrange(1 << 16)]
    return {"host": host, "target": []}


SPEC = ProtocolSpec(
    name="swd",
    build=build,
    # 20 is a 1 MHz SWCLK at 40 MHz; at 2% the compiler accepts 15 (1.33 MHz) and up
    defaults=dict(op="read", half_cycles=20, value=DEFAULT_IDCODE, idle=2, ldelay=2, switch=True,
                  tolerance_ppm=20000),
    space=dict(op=["read", "write"], half_cycles=[15, 20, 200], value=[DEFAULT_IDCODE, 0, 0xFFFFFFFF],
               idle=[1, 2, 16], ldelay=[1, 2, 8], switch=[True, False], tolerance_ppm=[0, 20000]),
    payload=payload,
)
