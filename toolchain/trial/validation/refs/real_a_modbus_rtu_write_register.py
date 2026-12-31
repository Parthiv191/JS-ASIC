"""Reference for real_a_modbus_rtu_write_register, from the card alone.

Each character is a COND FALL (its start edge, unbounded: any gap) and an 11-bit XFER (start, 8 data
bits LSB first, even parity, stop) sampled at each bit's middle. Every role checks every character
(parity, stop bit) and feeds the CRC unit (CRC-16/MODBUS) from what it read, so the sender's CRC bytes
and every role's verdict come from clean registers, and all roles take the same branch: reply or not.
The waits (2.5 ms) are RAW DELAY loops in the waiting party's role block before an unbounded COND.
"""
from emu.desc import Description
from emu.isa import INF

P = 2083                 # 19200 baud at 40 MHz
WAIT = 25                # x 4000 cycles: 2.5 ms


def build(tol=20000, fault=None):
    """`fault` plants a bug for the probes: nocrc (no CRC check), noparity (no parity check),
    anyaddr (the slave answers every address), bcast (the slave answers broadcasts too),
    hasty (the slave replies 1 ms after the request)."""
    d = Description("modbus", parties=("master", "slave"), tolerance_ppm=tol)
    mtx = d.line("mtx", owner="master", idle=1)
    stx = d.line("stx", owner="slave", idle=1)
    d.crc(width=16, poly=0x8005, init=0xFFFF, xorout=0, lsb_first=True)
    bit = d.profile("BIT", nom=P)
    start = d.profile("START", nom=0, min=0, max=INF)

    # all: r0 the character read, r3 r4 the register and value read, r6 the frame's flags (bit 0
    #   bad, bit 1 address isn't 17, bit 2 address isn't 0), r5 r7 temps, r1 the CRC once 6 bytes are in
    # the sender: r1 r2 its register and value (from its host)
    def wait(party, n):
        with d.only(party):
            lbl = f"w_{party}_{len(d.steps)}"
            d.li("r7", n)
            d.label(lbl)
            d.raw_delay(4000)
            d.alu("sub", "r7", "r7", 1)
            d.br(lbl, cond="nz", reg="r7")

    def fold(rd, tmp):
        for sh in (8, 4, 2, 1):
            d.alu("shr", tmp, rd, sh)
            d.alu("xor", rd, rd, tmp)

    def frame(line, owner, first_prof):
        """8 characters on `line`, one loop pass each; r6's bits 8 up count them."""
        tag = line.name
        d.crc_reset()
        d.li("r6", 0)
        d.label(f"char_{tag}")
        with d.only(owner):              # the next byte into r0: 17, 6, then r1:r2 shifted out
            d.alu("shr", "r7", "r6", 8)
            d.br(f"s0_{tag}", cond="z", reg="r7")
            d.alu("eq", "r7", "r7", 1)
            d.br(f"s1_{tag}", cond="nz", reg="r7")
            d.alu("shr", "r0", "r1", 8)
            d.alu("shl", "r1", "r1", 8)
            d.alu("shr", "r5", "r2", 8)
            d.alu("or", "r1", "r1", "r5")
            d.alu("shl", "r2", "r2", 8)
            d.br(f"sp_{tag}")
            d.label(f"s0_{tag}")
            d.li("r0", 17)
            d.br(f"sp_{tag}")
            d.label(f"s1_{tag}")
            d.li("r0", 6)
            d.label(f"sp_{tag}")             # r7 := 10 bits: data, even parity, stop
            d.alu("or", "r7", "r0", 0)
            fold("r7", "r5")
            d.alu("and", "r7", "r7", 1)
            d.alu("shl", "r7", "r7", 8)
            d.alu("or", "r7", "r7", "r0")
            d.alu("or", "r7", "r7", 0x200)
        d.cond("fall", line, owner=owner, prof=first_prof)
        d.xfer(1, line, owner=owner, prof=bit, src="zero")            # the start bit
        d.xfer(10, line, owner=owner, prof=bit, src="r7", dst="r0")
        with d.only(owner):
            d.raw_set(line, 1)           # it is the stop bit already: for the compiler's level tracking
        # every role: check the character, feed the CRC, keep bytes 2-5 in r3:r4
        d.alu("shr", "r5", "r0", 9)
        d.alu("xor", "r5", "r5", 1)
        d.alu("or", "r6", "r6", "r5")            # stop bit low
        if fault != "noparity":
            d.alu("and", "r7", "r0", 0x1FF)
            fold("r7", "r5")
            d.alu("and", "r7", "r7", 1)
            d.alu("or", "r6", "r6", "r7")        # odd count of ones: parity error
        d.alu("and", "r0", "r0", 0xFF)
        d.crc_feed("r0", 8)
        d.alu("shr", "r7", "r6", 8)
        d.alu("lt", "r5", "r7", 6)
        d.br(f"idx_{tag}", cond="z", reg="r5")
        d.alu("shl", "r3", "r3", 8)
        d.alu("shr", "r5", "r4", 8)
        d.alu("or", "r3", "r3", "r5")
        d.alu("shl", "r4", "r4", 8)
        d.alu("or", "r4", "r4", "r0")
        d.label(f"idx_{tag}")
        d.br(f"a0_{tag}", cond="z", reg="r7")
        d.alu("eq", "r5", "r7", 1)
        d.br(f"f1_{tag}", cond="nz", reg="r5")
        d.alu("eq", "r5", "r7", 5)
        d.br(f"next_{tag}", cond="z", reg="r5")
        d.crc_get("r1")                  # byte 5 in: the CRC, low byte first in r1's top
        d.alu("shl", "r5", "r1", 8)
        d.alu("shr", "r1", "r1", 8)
        d.alu("or", "r1", "r1", "r5")
        d.br(f"next_{tag}")
        d.label(f"a0_{tag}")
        d.alu("ne", "r7", "r0", 17)
        d.alu("shl", "r7", "r7", 1)
        d.alu("or", "r6", "r6", "r7")
        d.alu("ne", "r7", "r0", 0)
        d.alu("shl", "r7", "r7", 2)
        d.alu("or", "r6", "r6", "r7")
        d.br(f"next_{tag}")
        d.label(f"f1_{tag}")
        d.alu("ne", "r7", "r0", 6)
        d.alu("or", "r6", "r6", "r7")
        d.label(f"next_{tag}")
        d.alu("add", "r6", "r6", 0x100)
        d.alu("shr", "r7", "r6", 8)
        d.alu("ne", "r7", "r7", 8)
        d.br(f"char_{tag}", cond="nz", reg="r7")
        d.alu("and", "r6", "r6", 0xFF)
        d.crc_get("r7")                  # the CRC bytes fed too: 0 when it matches
        if fault != "nocrc":
            d.alu("ne", "r7", "r7", 0)
            d.alu("or", "r6", "r6", "r7")

    d.label("exchange")
    wait("master", WAIT)                 # 2.5 ms after start-up or the last frame
    with d.only("master"):
        d.pop("r1")
        d.pop("r2")
    frame(mtx, "master", start)
    with d.only("slave", "mon"):         # a valid request to 17 or 0
        d.alu("and", "r7", "r6", 1)
        d.br("no_push", cond="nz", reg="r7")
        d.alu("and", "r7", "r6", 6)
        d.alu("xor", "r7", "r7", 6)
        d.br("no_push", cond="z", reg="r7")
        d.push("r3")
        d.push("r4")
        d.label("no_push")
    d.alu("and", "r7", "r6", 1 if fault in ("anyaddr", "bcast") else 3)
    if fault == "bcast":                 # answers 17 and 0 alike
        d.alu("and", "r7", "r6", 6)
        d.alu("eq", "r7", "r7", 6)
        d.alu("and", "r5", "r6", 1)
        d.alu("or", "r7", "r7", "r5")
    d.br("exchange", cond="nz", reg="r7")
    wait("slave", 10 if fault == "hasty" else WAIT)
    with d.only("slave"):
        d.pop("r1")
        d.pop("r2")
    frame(stx, "slave", start)
    with d.only("master", "mon"):        # a valid reply
        d.alu("and", "r7", "r6", 1)
        d.br("done", cond="nz", reg="r7")
        d.push("r3")
        d.push("r4")
        d.label("done")
    d.br("exchange")
    return d
