"""ADB Talk: the host polls a keyboard at address 2 (card.md).

One open-drain line `adb`, idle high. 40 MHz cycles throughout (1 us = 40 cycles).

Every transaction has the same timed shape, whatever the command and whether the device answers
(isa §5 R2-branch: nothing read off the open-drain line may steer the timed path):

1. attention: the host pulls the line low with a RAW SET in its own role block, waits 800 us and
   releases it with a COND RISE it does (unbounded). The device and the monitor wait only for that
   rise, so they may come back from the reply window late and still catch the transaction.
2. sync and 8 command bits: host COND FALLs (each re-anchors the followers), then per bit a
   35 us low (XFER ZERO), a 30 us data slot sampled 50 us after the fall, and a 30.5 us high;
   the next fall 4.5 us later: a 100 us cell.
3. stop bit: the device makes it (a COND FALL 100 us after bit 0's, on its own clock re-anchored
   on that fall, then HOLD 0 for 65 us). The wire is the same as the host's would be. The device
   decides just before it whether to answer and POPs its reply word: a POP must be followed by
   an unbounded COND its doer makes (isa §6 T5-stall), and this is the only such COND the device
   can make in every transaction (it is silent otherwise, and it can't end a low the host made:
   R2-edge never knows the host's release under the device's low).
4. reply window: 256 us released, then 18 device bits (start 1, 16 data bits, stop 0), each a
   35 us slot (low when answering: its source register is 0, else 1), a 30 us data slot and a
   30.5 us released slot: a 95.5 us cell. A silent device sends ONES all the way, so the line
   stays high. The host and the monitor re-anchor each bit on its fall (RESYNC on the first
   slot), and decide from the start bit's first slot whether there was a reply.
5. the host waits ~440 us after a reply (the next attention starts 400 us-2 ms after the last
   release), or starts the next attention at once after no reply (about 1.96 ms after the stop).

No step is bounded, so nothing times out or aborts. The compiler can't see that the reply's
RESYNC re-anchors every bit (no COND there), so its drift bound (T1-sample) would refuse the
18-bit window at 2 %: `tolerance_ppm` is set lower for the compiler (as the library's DALI
does), and the model runs at 2 % are what check the timing.

Limits:
- The host needs a device on the bus to make its stop bit: alone, it waits for that fall.
- A silent device's window is as long as a reply (about 1.96 ms after the stop), so the device
  and a monitor catch the next attention only if its rise comes after that: an attention that
  starts 1.2 ms or more after a stop with no reply (this host waits ~1.96 ms; the card allows
  0.4-2 ms). After a reply any gap the card allows works.
"""
from __future__ import annotations

from emu.desc import Description
from emu.isa import INF

US = 40   # cycles per microsecond at 40 MHz


def build() -> Description:
    d = Description("adb_talk", parties=("host", "dev"), tolerance_ppm=7000)
    adb = d.line("adb", "od", owner="shared", idle=1)

    # profiles (cycles); the chip has 7
    now = d.profile("NOW", nom=0, min=0, max=INF)              # the attention's rise, when the host gets there
    sync = d.profile("SYNC", nom=65 * US, min=0, max=INF)       # bit 7's fall 65 us after the rise; the stop bit's low
    bitf = d.profile("BITF", nom=180, min=0, max=INF)           # the next fall, 100 us after the last
    gap = d.profile("GAP", nom=256 * US, min=0, max=INF)        # stop-to-start, released
    z = d.profile("Z", nom=35 * US, min=0, max=INF)             # a bit's leading low
    x2 = d.profile("X2", nom=30 * US)                           # its data slot (sampled at 50 us)
    x3 = d.profile("X3", nom=1220)                              # its high part (30.5 us)

    # Registers
    #   host: r0 the command (shifting), r1 the bit to send; r0 presence after the reply
    #   dev:  r2 the command heard, r5 the reply word (shifting), r6 0 = answer / 1 = silent,
    #         r1 the reply bit to send
    #   mon:  r2 the command heard, r0 presence, r4 the reply heard
    #   all:  r3 the bit sampled

    def delay(cycles: int, tag: str, reg: str = "r3") -> None:
        """RAW DELAYs for about `cycles` cycles, inside a role block."""
        n, rest = divmod(cycles, 4000)
        if n > 1:
            d.li(reg, n)
            d.label(f"dl_{tag}")
            d.raw_delay(4000)
            d.alu("sub", reg, reg, 1)
            d.br(f"dl_{tag}", cond="nz", reg=reg)
        elif n == 1:
            d.raw_delay(4000)
        if rest:
            d.raw_delay(rest)

    with d.only("host"):
        delay(500 * US, "boot")               # the first attention within 2 ms of the start
    d.label("txn")
    d.nop()
    # 1. attention
    with d.only("host"):
        d.pop("r0")                           # the command byte
        d.alu("and", "r0", "r0", 0xFF)
        d.alu("shr", "r1", "r0", 7)
        d.alu("shl", "r0", "r0", 1)
        d.raw_set(adb, 0)                     # attention: low 800 us
        delay(800 * US - 8, "att")
    d.cond("rise", adb, owner="host", prof=now)
    with d.only("dev", "mon"):
        d.li("r2", 0)
    # 2. sync and the command byte, MSB first
    for i in range(8):
        d.cond("fall", adb, owner="host", prof=sync if i == 0 else bitf)
        d.xfer(1, adb, owner="host", prof=z, src="zero")
        d.xfer(1, adb, owner="host", prof=x2, src="r1", dst="r3")
        with d.only("dev", "mon"):
            d.alu("shl", "r2", "r2", 1)
            d.alu("or", "r2", "r2", "r3")
        d.xfer(1, adb, owner="host", prof=x3, src="ones")
        if i < 7:
            with d.only("host"):
                d.alu("shr", "r1", "r0", 7)
                d.alu("and", "r1", "r1", 1)
                d.alu("shl", "r0", "r0", 1)
    # 3. the stop bit, made by the device, which decides here whether it answers
    with d.only("mon"):
        d.push("r2")
    with d.only("dev"):
        d.alu("shr", "r3", "r2", 4)
        d.alu("eq", "r3", "r3", 2)
        d.br("d_nopush", cond="z", reg="r3")
        d.push("r2")                          # a command to address 2
        d.label("d_nopush")
        d.alu("and", "r3", "r2", 0xFC)
        d.alu("eq", "r3", "r3", 0x2C)         # Talk to address 2, any register
        d.alu("xor", "r6", "r3", 1)
        d.br("d_silent", cond="nz", reg="r6")
        d.pop("r5")                           # the reply word
        d.br("d_ready")
        d.label("d_silent")
        d.li("r5", 0xFFFF)
        d.label("d_ready")
    d.cond("fall", adb, owner="dev", prof=bitf)
    d.hold(adb, 0, owner="dev", prof=sync)
    # 4. the reply window: released, then start bit, 16 data bits, stop bit
    d.xfer(1, adb, owner="dev", prof=gap, src="ones")
    d.xfer(1, adb, owner="dev", prof=z, src="r6", dst="r0", resync=True)    # start bit
    d.xfer(1, adb, owner="dev", prof=x2, src="ones")
    with d.only("host", "mon"):
        d.li("r4", 0)
    d.xfer(1, adb, owner="dev", prof=x3, src="ones")
    for i in range(16):
        with d.only("dev"):
            d.alu("shr", "r1", "r5", 15)
            d.alu("shl", "r5", "r5", 1)
            d.alu("or", "r5", "r5", "r6")
        d.xfer(1, adb, owner="dev", prof=z, src="r6", resync=True)
        d.xfer(1, adb, owner="dev", prof=x2, src="r1", dst="r3")
        with d.only("host", "mon"):
            d.alu("shl", "r4", "r4", 1)
            d.alu("or", "r4", "r4", "r3")
        d.xfer(1, adb, owner="dev", prof=x3, src="ones")
    # the reply's stop bit: low 65 us, then released
    d.xfer(1, adb, owner="dev", prof=z, src="r6", resync=True)
    d.xfer(1, adb, owner="dev", prof=x2, src="r6")
    d.xfer(1, adb, owner="dev", prof=x3, src="ones")
    # 5. report, and the host's wait before the next attention
    with d.only("mon"):
        d.br("m_done", cond="nz", reg="r0")
        d.push("r4")
        d.label("m_done")
    with d.only("host"):
        d.br("h_done", cond="nz", reg="r0")
        d.push("r4")
        delay(440 * US, "post")               # >= 400 us after the device lets go
        d.label("h_done")
    d.br("txn")
    return d
