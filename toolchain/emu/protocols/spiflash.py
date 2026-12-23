"""SPI NOR flash, the 25-series command set (Winbond W25Q, Macronix MX25 and the like): a controller
(an MCU, party 0) and the flash (party 1).

Lines: CS# (the controller's, idle 1, a SELECT bus, isa §4.7: its fall is START, its rise STOP),
SCK (the controller's clock), MOSI (DI, the controller's) and MISO (DO, the flash's: a gated line,
driven only while the flash is selected, isa §2). SPI mode 0 (SCK idle low, both sides sample on
the rise) or mode 3 (SCK idle high, the same edges), MSB first. A command is one CS-low frame:

| Command | Opcode | Then on MOSI | Then on MISO |
|---|---|---|---|
| RDID (JEDEC ID) | 0x9F | | manufacturer, memory type, capacity |
| RDSR (status register 1) | 0x05 | | the status, again for every byte clocked |
| WREN, WRDI | 0x06, 0x04 | | |
| READ | 0x03 | a 24-bit address | data bytes until CS rises |
| PP (page program) | 0x02 | a 24-bit address, data bytes until CS rises | |
| SE (4 KB sector erase) | 0x20 | a 24-bit address | |

The status register: WIP (bit 0, busy) and WEL (bit 1, write enabled). WREN sets WEL and WRDI
clears it, unless the flash is busy. A PP (once a data byte is in) or an SE (once CS rises after
its address) with WEL set and the flash ready starts: the status reads WEL | WIP (0x03) for
`program_polls` or `erase_polls` RDSR commands, then 0x00 (WIP and WEL clear); with 0 polls it
reads 0x00 at once. Without WEL, or while busy, the flash ignores it. After a PP or an SE the
controller polls by itself: RDSR, one byte, until WIP reads 0.

Host words. The controller's host pushes per command a command word `n << 8 | opcode` (`command`
builds the words), then for READ, PP and SE the address as two words, A23-16 and A15-0, then for
PP its `n` data bytes, a word each. `n` (1-255, 0 meaning 256) is the bytes a READ or RDSR reads
or a PP writes; RDID always reads 3, and the others take none. The controller takes the command
word with CS high, so a POP stall ends at its own START (isa §6 T5-stall); the address and data
words come straight from its TX FIFO in bytes it clocks, so a slow host holds SCK, not the frame.
- The controller pushes every byte it reads: READ's data, RDSR's status (its own polls' too, so
  its host sees the busy time) and RDID's 3 bytes.
- The flash pushes the opcode, then for READ, PP and SE the address words, then PP's data bytes,
  every command as it came: an ignored PP too, and a frame cut short up to its last whole word
  (RDSR's and RDID's opcode it pushes once CS rises, the others' as they come).
- A monitor pushes the opcode, the address words and every data byte both ways.
- The flash serves READ's bytes from its TX FIFO (src = FIFO, isa §4.9's guidance for a target;
  empty, it sends 0xFF, as an erased flash reads, and logs UNDERRUN). It can't know where a READ
  ends, so it takes the word for the byte after the last when that byte would start, and CS's rise
  drops it: per READ of n bytes its host pushes the n bytes and one more (`served`). A READ that
  ends anywhere else (CS rising mid-address or mid-byte, a controller reading other than the n the
  host served, CS rising too soon after the last byte: Limits) leaves the flash's words out of step,
  and every later READ answers shifted, with nothing but its bus exits logged. The JEDEC ID
  (`jedec_id`, default the W25Q80DV's EF 40 14) is compiled in. Microwire's EEPROM serves
  compiled-in words instead (microwire.py); a flash's READ is a stream of any length from any
  address, and a host knows what it means the MCU to read.

How each side decodes. Every role branches on the opcode it clocked in, and every byte is a
clocked XFER with ABORT. A READ, PP or RDSR has as many bytes as the controller clocks: the
controller decides per byte in a lead block (isa §5 R3-lead) whether to clock one more or raise CS
and go back to the frame start; the flash and a monitor wait in the next byte, and CS's rise is a
bus exit for them (isa §4.7), back to the frame start too. A CS rise anywhere else in a frame is
also a bus exit: the frame is dropped from there on (a partial byte pushes nothing). The flash
starts a PP or SE and counts an RDSR's poll at the next frame start, in a role block, with CS high:
off the bytes' critical path, and a bus exit's frame start is the same one.

Sources: the Winbond W25Q80DV datasheet (instructions, status register; READ at up to 50 MHz, data
out 7 ns after SCK's fall, CS high 10 ns after a read and 50 ns after other commands, 5 ns CS
setup) and the Macronix MX25L8006E's, which agree on these seven commands; sigrok's spiflash
decoder knows the W25Q80DV by its RDID, EF 40 14.

Limits:
- Timing (tests/test_spiflash.py pins it): the shortest SCK half period the compiler accepts is 15
  cycles at 2% (1.33 MHz), 14 with no drift, set by how soon the flash must send a byte's first
  bit after the opcode (RDID's ID), the address (READ) or the last byte, against a controller that
  clocks without a pause (a W25Q80DV reads at up to 50 MHz). An MCU clocking back to back at 14
  loses an answer at some clock phase. The flash changes MISO EDGE_LAT cycles (75 ns) after SCK's
  fall, where a W25Q80DV takes 7 ns, so a controller sampling on SCK's rise needs a half period of
  4 cycles or more on top of its setup time. MOSI holds its last bit while the flash sends.
- CS: the flash needs CS low 5 cycles (125 ns) before the first SCK edge; CS low 5 cycles after a
  READ's last SCK edge, or it never takes the extra word (it takes it when it starts the next byte)
  and the next READ's bytes shift by one; and CS high plus that setup at least 35 cycles (875 ns)
  after a WREN or WRDI, 31 after an RDID, 27 after an RDSR, 25 after an SE, 24 after a READ and 20
  after a PP (its untimed work after a frame, at 2% drift). A W25Q80DV needs 5 ns of setup and of
  hold, and 10-50 ns high. The flash can't drop the extra word itself: a READ cut before it takes
  it and one after end in the same bus exit, and no instruction reads the TX FIFO's level. The
  compiler asks more of the library's controller: CS high `cs_cycles` >= 40 at 2% (1 µs; 39 with
  no drift), as it wants the flash waiting for the START by the time it is confirmed, not only by
  the first SCK edge.
- The flash keeps no memory: READ serves its host's words whatever the address, and PP and SE
  change nothing but the status. Busy counts RDSR commands, not time; within one RDSR frame the
  status doesn't change, so a controller that polls by clocking status bytes with CS held low
  never sees busy end (pinned with a strict xfail). While busy, it answers READ and RDID as when
  ready, where a real part ignores them; WREN, WRDI, PP and SE it ignores, as a real part does.
- A PP is taken once its first data byte is in, even if CS then rises mid-byte, an SE at the first
  CS rise after its address, and a WREN or WRDI at the first CS rise after its opcode, even after
  more clocks (a real part ignores all of these). An RDSR cut mid-byte still counts as a poll.
  RDID sends 3 bytes; a controller that clocks more reads MISO held at the last bit. Opcodes
  0x00-0x03 and 0x20-0x23 are taken as addressed by both sides (the controller sends the two
  address words; the flash and a monitor push the opcode and what came of the address), and the
  flash ignores every opcode but the seven above.
- A flash started with CS already low takes the rest of that frame as a command (its synchronizer
  starts at CS's idle 1, so it sees a START): a real part waits for CS to go high first.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

WRDI, PP, READ, RDSR, WREN, SE, RDID = 0x04, 0x02, 0x03, 0x05, 0x06, 0x20, 0x9F
OPS = {"rdid": RDID, "rdsr": RDSR, "wren": WREN, "wrdi": WRDI, "read": READ, "pp": PP, "se": SE}
ADDRESSED = (READ, PP, SE)
ADDR_MASK = 0xDC                   # opcodes with these bits clear take an address: 0x00-0x03, 0x20-0x23
WIP, WEL = 0x01, 0x02
JEDEC_ID = (0xEF, 0x40, 0x14)      # Winbond W25Q80DV
POLL = 1 << 8 | RDSR               # the controller's own status poll: RDSR, one byte
ID_REGS = ("r0", "r1", "r5")       # the flash's JEDEC ID bytes
PAD = 0xFF                         # `served`'s word for the byte after a READ's last


def command(op: str | int, addr: int | None = None, data: tuple[int, ...] | list[int] = (), n: int = 1) -> list[int]:
    """The controller's host words for one command: `op` a name in OPS or an opcode; `n` the bytes
    a READ or RDSR reads (1-256); `data` a PP's bytes (1-256)."""
    code = OPS[op] if isinstance(op, str) else op
    if not 0 <= code < 256:
        raise ValueError(f"opcode {code:#x}: one byte")
    if code == PP:
        n = len(data)
    elif data:
        raise ValueError("only PP takes data bytes")
    if (addr is not None) != (code & ADDR_MASK == 0):
        raise ValueError(f"opcode {code:#04x} {'needs' if code & ADDR_MASK == 0 else 'takes no'} address")
    if code in (READ, RDSR, PP) and not 1 <= n <= 256:
        raise ValueError("READ and RDSR read, PP writes, 1 to 256 bytes")
    if addr is not None and not 0 <= addr < 1 << 24:
        raise ValueError("a 24-bit address")
    if any(not 0 <= b < 256 for b in data):
        raise ValueError("data: bytes")
    words = [(n & 0xFF) << 8 | code if code in (READ, RDSR, PP) else code]
    if addr is not None:
        words += [addr >> 16, addr & 0xFFFF]
    return words + list(data)


def served(data: tuple[int, ...] | list[int]) -> list[int]:
    """The flash's host words for one READ: its bytes, and one more that CS's rise drops."""
    return list(data) + [PAD]


def build(half_cycles: int = 20, mode: int = 0, cs_cycles: int = 40, jedec_id: tuple[int, int, int] = JEDEC_ID,
          program_polls: int = 2, erase_polls: int = 4, tolerance_ppm: int = 20000) -> Description:
    H = half_cycles
    if mode not in (0, 3):
        raise ValueError("mode: 0 or 3")
    if len(jedec_id) != 3 or any(not 0 <= b < 256 for b in jedec_id):
        raise ValueError("jedec_id: 3 bytes")
    for n in (program_polls, erase_polls):
        if not 0 <= n <= 0x7FF:
            raise ValueError("program_polls, erase_polls: 0 to 2047")
    if not 2 <= half_cycles <= 0xFFFE:
        raise ValueError("half_cycles: a 16-bit profile")
    if not 1 <= cs_cycles <= 0xFFFE:
        raise ValueError("cs_cycles: a 16-bit profile")
    cpol = cpha = mode & 1
    d = Description("spiflash", parties=("ctl", "flash"), tolerance_ppm=tolerance_ppm)
    cs = d.line("cs", owner="ctl", idle=1)
    sck = d.line("sck", owner="ctl", idle=cpol)
    mosi = d.line("mosi", owner="ctl", idle=1)
    miso = d.line("miso", owner="flash", idle=1, gated=True)
    d.bus("select", cs)
    mo = d.lane("MO", mosi, clk=sck, cpol=cpol, cpha=cpha)
    mi = d.lane("MI", miso, clk=sck, cpol=cpol, cpha=cpha)
    half = d.profile("HALF", nom=H, min=0, max=INF)
    wait = d.profile("WAIT", nom=H, min=0, max=INF)          # CS fall to SCK, SCK to CS rise
    csh = d.profile("CSH", nom=cs_cycles, min=0, max=INF)    # CS high between commands

    # Registers. Every role: r2 the opcode (as the wire carried it), r3 scratch. The controller:
    # r0 the command word, r1 the bytes left, r6 1 while it polls the status after a PP or SE (a
    # monitor's r6 stays 0). The flash: r0, r1, r5 its JEDEC ID, r4 its status register (WEL,
    # WIP), r6 a PP or SE to start at the frame start (`pending`), r7 the status polls left busy.
    with d.only("ctl", "mon"):
        d.li("r6", 0)
    with d.only("flash"):
        for reg, b in zip(ID_REGS, jedec_id):
            d.li(reg, b)
        for reg in ("r2", "r4", "r6", "r7"):
            d.li(reg, 0)
    d.abort_to("frame")
    d.label("frame")
    with d.only("ctl"):
        d.br("poll", cond="nz", reg="r6")
        d.pop("r0")
        d.br("cmd")
        d.label("poll")
        d.li("r0", POLL)
        d.label("cmd")
        d.alu("shr", "r1", "r0", 8)
        d.alu("sub", "r1", "r1", 1)
        d.alu("and", "r1", "r1", 0xFF)                   # bytes after the first: n - 1, n = 0 is 256
    with d.only("flash"):                                # what the last command left to do
        d.br("f_rdsr", cond="z", reg="r6")
        d.alu("xor", "r3", "r4", WEL)                    # a PP or SE: only write-enabled and ready
        d.br("f_end", cond="nz", reg="r3")
        d.alu("shr", "r4", "r6", 12)
        d.alu("and", "r7", "r6", 0x7FF)
        d.br("f_end")
        d.label("f_rdsr")                                # an RDSR or RDID: its opcode for the host
        d.alu("xor", "r3", "r2", RDSR)
        d.br("f_poll", cond="z", reg="r3")
        d.alu("xor", "r3", "r2", RDID)
        d.br("f_end", cond="nz", reg="r3")
        d.push("r2")
        d.li("r2", 0)
        d.br("f_end")
        d.label("f_poll")                                # an RDSR: one poll less busy
        d.push("r2")
        d.li("r2", 0)
        d.br("f_end", cond="z", reg="r7")
        d.alu("sub", "r7", "r7", 1)
        d.br("f_end", cond="nz", reg="r7")
        d.li("r4", 0)                                    # ready: WIP and WEL clear
        d.label("f_end")
        d.li("r6", 0)
    d.cond("start", owner="ctl", prof=csh)
    d.xfer(8, mo, owner="ctl", prof=half, src="r0", dst="r2", msb_first=True, abort=True)

    def loop(tag: str, lane, owner: str, src: str, dst: str, polls: bool = False, after=None) -> None:
        """More bytes until CS rises: the controller clocks one more while r1 > 0, else raises CS
        and goes back to the frame start (with `polls`, to poll the status first). The others wait
        in the byte (the lead block's successor) and leave it on CS's rise, a bus exit."""
        d.label(f"{tag}_loop")
        with d.lead("ctl"):
            d.br(f"{tag}_more", cond="nz", reg="r1")
            if polls:
                d.li("r6", 1)
            d.cond("stop", owner="ctl", prof=wait)
            d.br("frame")
            d.label(f"{tag}_more")
            d.alu("sub", "r1", "r1", 1)
        d.xfer(8, lane, owner=owner, prof=half, src=src, dst=dst, msb_first=True, abort=True)
        if after:
            after()
        d.br(f"{tag}_loop")

    def end(push: bool = True, then=None) -> None:
        """CS rises; then the flash and a monitor push the opcode (with `push`), and `then`."""
        d.cond("stop", owner="ctl", prof=wait)
        if push:
            with d.only("flash", "mon"):
                d.push("r2")
        if then:
            then()
        d.br("frame")

    d.alu("xor", "r3", "r2", RDSR)
    d.br("rdsr", cond="z", reg="r3")
    d.alu("xor", "r3", "r2", RDID)
    d.br("rdid", cond="z", reg="r3")
    d.alu("and", "r3", "r2", ADDR_MASK)
    d.br("addr", cond="z", reg="r3")
    d.alu("xor", "r3", "r2", WREN)
    d.br("wren", cond="z", reg="r3")
    d.alu("xor", "r3", "r2", WRDI)
    d.br("wrdi", cond="z", reg="r3")
    end()                                                # any other opcode: ignored

    def flash_li(reg: str, v: int) -> None:
        with d.only("flash"):
            d.li(reg, v)

    def pending(polls: int) -> int:
        """A PP or SE for the frame start: the status it leaves, and its busy polls."""
        return (WEL | WIP if polls else 0) << 12 | 0x800 | polls   # 0x800: never 0

    def status_pushed() -> None:
        """The controller and a monitor push the status byte (r3); the controller polling after
        a PP or SE goes on while WIP is set."""
        with d.only("ctl", "mon"):
            d.push("r3")
            d.alu("and", "r6", "r6", "r3")

    # RDSR: the status register, for every byte clocked. The flash pushes the opcode once CS
    # rises (at the frame start), off the bytes' critical path, as RDID's.
    d.label("rdsr")
    with d.only("mon"):
        d.push("r2")
    d.xfer(8, mi, owner="flash", prof=half, src="r4", dst="r3", msb_first=True, abort=True)
    status_pushed()
    loop("rdsr", mi, "flash", "r4", "r3", after=status_pushed)

    # RDID: the JEDEC ID's three bytes
    d.label("rdid")
    d.xfer(8, mi, owner="flash", prof=half, src=ID_REGS[0], dst="r3", msb_first=True, abort=True)
    with d.only("mon"):
        d.push("r2")
    with d.only("ctl", "mon"):
        d.push("r3")
    for reg in ID_REGS[1:]:
        d.xfer(8, mi, owner="flash", prof=half, src=reg, dst="fifo", msb_first=True, abort=True)
    end(push=False)                                      # the flash pushes RDID's opcode at the frame start

    # READ, PP, SE: the 24-bit address, from the controller's TX FIFO
    d.label("addr")
    d.xfer(8, mo, owner="ctl", prof=half, src="fifo", dst="r3", msb_first=True, abort=True)
    with d.only("flash", "mon"):
        d.push("r2")
        d.push("r3")
    d.xfer(16, mo, owner="ctl", prof=half, src="fifo", dst="fifo", msb_first=True, abort=True)
    d.alu("xor", "r3", "r2", READ)
    d.br("read", cond="z", reg="r3")
    d.alu("xor", "r3", "r2", PP)
    d.br("pp", cond="z", reg="r3")
    d.alu("xor", "r3", "r2", SE)
    d.br("se", cond="z", reg="r3")
    end(push=False)                                      # 0x00, 0x01, 0x21-0x23: ignored

    d.label("se")
    with d.only("ctl"):
        d.li("r6", 1)
    end(push=False, then=lambda: flash_li("r6", pending(erase_polls)))

    # PP: data bytes from the controller's TX FIFO; the flash and a monitor push them
    d.label("pp")
    d.xfer(8, mo, owner="ctl", prof=half, src="fifo", dst="fifo", msb_first=True, abort=True)
    with d.only("flash"):
        d.li("r6", pending(program_polls))               # one byte in: the PP stands
    loop("pp", mo, "ctl", "fifo", "fifo", polls=True)

    # READ: bytes from the flash's TX FIFO; the controller and a monitor push them
    d.label("read")
    d.xfer(8, mi, owner="flash", prof=half, src="fifo", dst="fifo", msb_first=True, abort=True)
    loop("read", mi, "flash", "fifo", "fifo")

    # WREN, WRDI: set or clear WEL, unless busy
    for label, level in (("wren", WEL), ("wrdi", 0)):
        d.label(label)

        def latch(label=label, level=level) -> None:
            with d.only("mon"):
                d.push("r2")
            with d.only("flash"):
                d.push("r2")
                d.br(f"{label}_f", cond="nz", reg="r7")
                d.li("r4", level)
                d.label(f"{label}_f")
        end(push=False, then=latch)
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    ctl: list[int] = []
    flash: list[int] = []
    for _ in range(n):
        op = rng.choice(sorted(OPS))
        k = rng.randrange(1, 4)
        addr = rng.randrange(1 << 24) if OPS[op] in ADDRESSED else None
        data = [rng.randrange(256) for _ in range(k)] if op == "pp" else []
        ctl += command(op, addr, data, k)
        if op == "read":
            flash += served([rng.randrange(256) for _ in range(k)])
    return {"ctl": ctl, "flash": flash}


SPEC = ProtocolSpec(
    name="spiflash",
    build=build,
    # 20 is a 1 MHz SCK at 40 MHz; 15 the shortest at 2%
    defaults=dict(half_cycles=20, mode=0, cs_cycles=40, program_polls=2, erase_polls=4, tolerance_ppm=20000),
    space=dict(half_cycles=[15, 20, 200], mode=[0, 3], cs_cycles=[40, 400], program_polls=[0, 1, 2047],
               erase_polls=[0, 5], jedec_id=[JEDEC_ID, (0, 0, 0), (0xFF, 0xFF, 0xFF)], tolerance_ppm=[0, 20000]),
    payload=payload,
)
