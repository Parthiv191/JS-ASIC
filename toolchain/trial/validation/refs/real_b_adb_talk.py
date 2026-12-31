"""ADB Talk: a reference attempt from the card alone.

Every role works in its own role block with RAW instructions, as the library's Wiegand
receivers do: a party drives `adb` with RAW SET between exact RAW DELAY waits, and a receiver
polls it with RAW JPIN and samples each bit 50 us after its falling edge with RAW GET. Nothing
is a timed step, so no role follows another's timeline, and the reply (or none) needs no branch
outside a role block. Every untimed instruction takes 2 cycles; the waits count them.
"""
import itertools

from emu.desc import Description

CELL, LOW1, LOW0 = 4000, 1400, 2600       # 100, 35 and 65 us
ATT, SYNC, GAP = 32000, 2600, 16800       # 800 us, 65 us, 420 us
TLT = 8000                                # 200 us
NO_REPLY_TURNS = 2000                     # 6 cycles a turn: 300 us
ATT_TURNS = 20000 // 6                    # a low this many 6-cycle turns or longer is an attention
SAMPLE = 2000                             # 50 us after a fall


def build():
    d = Description("adb_talk", parties=("host", "dev"), tolerance_ppm=20000)
    adb = d.line("adb", "od", owner="host", idle=1)
    names = itertools.count()

    def wait(n):
        assert n >= 0 and n % 2 == 0, n
        while n > 0:
            d.raw_delay(min(4094, n))
            n -= min(4094, n)

    def wait_level(level):
        """Poll until adb reads `level`."""
        k = next(names)
        d.label(f"poll{k}")
        d.raw_jpin(adb, level, f"got{k}")
        d.br(f"poll{k}")
        d.label(f"got{k}")

    def send_bits(reg, count, cnt):
        """`count` bits from reg's top bits, MSB first: a fall each CELL, low LOW1 or LOW0. Starts
        with the fall; leaves 2 cycles before the next fall is due (its RAW SET's start)."""
        k = next(names)
        d.li(cnt, count)
        d.label(f"bit{k}")
        d.raw_set(adb, 0)                       # t0
        d.alu("shr", "r1", reg, 15)             # t0+2
        d.br(f"one{k}", "nz", "r1")             # t0+4
        wait(LOW0 - 6)
        d.raw_set(adb, 1)                       # t0+LOW0
        d.br(f"join{k}")
        d.label(f"one{k}")
        wait(LOW1 - 6)
        d.raw_set(adb, 1)                       # t0+LOW1
        wait(LOW0 + 2 - LOW1 - 2)
        d.label(f"join{k}")                     # t0+LOW0+4
        d.alu("shl", reg, reg, 1)
        d.alu("sub", cnt, cnt, 1)
        wait(CELL - LOW0 - 4 - 4 - 2)
        d.br(f"bit{k}", "nz", cnt)              # the next fall at t0+CELL

    def stop_bit():
        d.raw_set(adb, 0)
        wait(LOW0 - 2)
        d.raw_set(adb, 1)

    def read_bits(reg, count, cnt):
        """At a falling edge just seen: `count` bits into reg (shifted in at the bottom), each
        sampled SAMPLE after its fall; ends having seen the fall after the last bit."""
        k = next(names)
        d.li(reg, 0)
        d.li(cnt, count)
        d.label(f"rd{k}")
        wait(SAMPLE - 12)
        d.raw_get("r4", adb)
        d.alu("shl", reg, reg, 1)
        d.alu("or", reg, reg, "r4")
        d.alu("sub", cnt, cnt, 1)
        wait_level(1)
        wait_level(0)
        d.br(f"rd{k}", "nz", cnt)

    d.label("frame")
    # ---- the host sends a command: r0 the command, r2 the count
    with d.only("host"):
        wait(GAP)                               # the line released >= 400 us
        d.pop("r0")
        d.raw_set(adb, 0)
        wait(ATT - 2)
        d.raw_set(adb, 1)
        wait(SYNC - 2 - 4)
        d.alu("shl", "r0", "r0", 8)             # the command's bit 7 at bit 15
        send_bits("r0", 8, "r2")
        stop_bit()
    # ---- the device and a monitor find the attention and read the command into r5
    with d.only("dev", "mon"):
        d.label("att")
        wait_level(0)
        d.li("r3", 0)
        d.label("low")
        d.raw_jpin(adb, 1, "rose")
        d.alu("add", "r3", "r3", 1)
        d.br("low")
        d.label("rose")
        d.alu("lt", "r4", "r3", ATT_TURNS)
        d.br("att", "nz", "r4")                 # a shorter low isn't an attention
        wait_level(0)
        read_bits("r5", 8, "r2")                # ends at the stop bit's fall
        wait_level(1)
        d.alu("and", "r5", "r5", 0xFF)
    with d.only("mon"):
        d.push("r5")
    # ---- the host and a monitor wait up to 300 us for a reply, and read it into r5
    with d.only("host", "mon"):
        d.li("r3", NO_REPLY_TURNS)
        d.label("wreply")
        d.raw_jpin(adb, 0, "reply")
        d.alu("sub", "r3", "r3", 1)
        d.br("wreply", "nz", "r3")
        d.br("no_reply")
        d.label("reply")
        read_bits("r5", 17, "r2")               # the start bit falls off the top
        wait_level(1)
        d.push("r5")
    d.label("no_reply")
    # ---- the device answers a Talk to address 2
    with d.only("dev"):
        d.alu("shr", "r4", "r5", 2)
        d.alu("xor", "r4", "r4", 0b1011)
        d.br("silent", "nz", "r4")
        d.push("r5")
        d.pop("r6")
        wait(TLT - 14)
        d.li("r0", 0x8000)                      # the start bit, a 1
        send_bits("r0", 1, "r2")
        send_bits("r6", 16, "r2")
        stop_bit()
    d.label("silent")
    d.br("frame")
    return d
