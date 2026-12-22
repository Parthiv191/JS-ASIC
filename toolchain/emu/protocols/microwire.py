"""Microwire as a 93Cxx serial EEPROM speaks it (93C46, 93C56, 93C66, 93C76, 93C86), x16
organisation: a controller (party 0) and the EEPROM (party 1).

Lines: CS (active high, the controller's, idle 0), SK (the controller's clock, idle 0), DI
(controller to EEPROM, idle 0) and DO (the EEPROM's, idle 1). The EEPROM samples DI on SK's rise
and changes DO after it, so DI is a cpol 0, cpha 0 lane (the controller changes it on SK's fall)
and DO a cpol 0, cpha 1 lane (the EEPROM changes it on the rise, the controller samples on the
fall).

An instruction, MSB first, with CS high: a start bit (1), a 2-bit opcode and `addr_bits` address
bits (6 on a 93C46, 8 on a 93C56/66, 10 on a 93C76/86):

| Instruction | Opcode | Address | Then |
|---|---|---|---|
| READ | 10 | the word's | the EEPROM sends a dummy 0, then the word's 16 bits |
| WRITE | 01 | the word's | the controller sends 16 data bits; CS low; status check |
| ERASE | 11 | the word's | CS low; status check |
| EWEN, EWDS, ERAL, WRAL | 00 | top two bits 11, 00, 10, 01 | WRAL: 16 data bits. ERAL, WRAL: CS low; status check |

- The dummy 0 goes on DO with A0 on DI, in one duplex step: the EEPROM drives it from SK's fall
  before A0's rise (a 93Cxx from A0's rise, so half a bit earlier), until the word's first bit.
- The status check: after a WRITE, ERASE, ERAL or WRAL, CS goes low, then high, and every role
  polls DO's level: from 10 cycles after CS's rise, up to POLLS status bits (unclocked 1-bit XFERs
  the EEPROM sends, so the same in every role), each sampled mid-bit. The first high bit is ready:
  then CS goes low. All POLLS low: CS goes low and high again and the poll starts over, as often
  as it takes. There's no edge to wait for, so a busy that ends at any time, or never starts (a
  93Cxx that started no write, as when write-disabled or done already, or no EEPROM at all),
  never leaves a role waiting.
- The EEPROM pulls DO low (busy) when CS falls at the end of the instruction, so it is busy from
  the status CS rise on, well inside a 93C46's tSV (250 ns); it sends `busy_cycles` rounded up to
  whole status bits low, then high. A status bit is 20 cycles, or `busy_cycles` / (POLLS - 1)
  rounded up if longer (`status_bits`), so the first bit is sampled 20 cycles (500 ns) or more
  after CS's rise.

Host words. An instruction word is what goes on DI: the start bit, the opcode and the address,
right-aligned (`instr`), so a 93C46 READ of word 5 is 0x185.
- The controller's host pushes per instruction the instruction word, then for WRITE and WRAL the
  data word (`host_words`). The controller sends a 1 for the start bit whatever the word's top
  bit holds. It takes both words with CS low, so a POP stall ends at its own CS rise (isa §6
  T5-stall).
- What each party pushes into RX: the controller the word it read (READ only); the EEPROM the
  instruction word, then for WRITE and WRAL the data word; a monitor the instruction word, then
  the data word for READ, WRITE and WRAL.
- The EEPROM serves `values` (1, 2 or 4 words), compiled into the image: the word at address a is
  values[a % len(values)]. It can't POP in time for a clock it doesn't drive (as mdio's PHY).

Limits:
- DO is push-pull and always driven: high whenever the EEPROM isn't sending or busy, and low from
  a WRITE's, ERASE's, ERAL's or WRAL's CS fall until ready. A 93Cxx's DO is high impedance with CS
  low, but DO can't be a gated line, as a SELECT bus needs an active-low CS (isa §5 S-bus), and an
  open-drain DO fails the compiler: the dummy 0's duplex lane and the DO lane would be two clocked
  lanes with an OD data line (R1-od-lane). So two devices can't share DO, and DO can't be tied to
  DI (the 93Cxx's 3-wire hookup).
- The status poll: a busy that a part starts more than 20 cycles after the status CS rise (past
  the first status bit) is missed and read as ready; a 93Cxx shows it within tSV (10 cycles). A
  monitor samples each status bit mid-bit, so it needs CS high 16 cycles (400 ns) after DO rises
  to see ready before CS falls; this library's controller keeps it high longer, and the EEPROM
  needs none.
- The EEPROM keeps no written word (it serves `values` throughout) and doesn't track EWEN/EWDS: a
  WRITE or ERASE while write-disabled still shows busy. It pushes what was written for its host.
- It skips 0s before the start bit, as a 93Cxx does, then expects whole instructions and a status
  check after each WRITE, ERASE, ERAL and WRAL: it has no bus detector (no SELECT bus), so CS
  falling mid-instruction leaves it in the instruction. A controller that waits out the write time
  with CS low instead of polling, or polls with CS still high from the write, loses the next
  instruction: the EEPROM takes its CS rise as the status check and holds DO low for `busy_cycles`
  meanwhile, so a READ there returns 0x0000 with a realistic busy time (pinned with a strict
  xfail). Busy is counted from the status check, not from the end of the write. There's no
  sequential read (a READ is 16 data bits) and no x8 organisation.
- Every rule above is fixed per role, as mdio's: the steps branch only on what DI and DO carried
  (push-pull lines, so the same in every role, isa §5 R2-branch).
- Timing (tests/test_microwire.py pins it): the EEPROM changes DO `EDGE_LAT` cycles (75 ns at 40
  MHz) after SK's rise, inside a 93C46's 250 ns. The shortest SK half period the compiler accepts
  is 11 cycles at 2% (1.8 MHz; a 93C46 runs to 2 MHz at 5 V, 1 MHz at 2.5 V), set by the EEPROM's
  work between steps. That holds against this library's EEPROM only: the controller sees DO
  `EDGE_LAT` cycles late, so it samples about H - 3 cycles after SK's rise (200 ns at H = 11), and
  a real part's DO is valid only tPD after the rise (93C46: 250 ns at 5 V, about 400 ns for
  low-voltage parts). Against a real EEPROM take H >= tPD / 25 ns + 3 + drift: about 14 (1.4 MHz)
  at 5 V, 20 (1 MHz) for a 400 ns part. After an instruction's last CS fall the EEPROM needs CS
  low for 27 cycles (675 ns) after a READ, 17 (425 ns) after a WRITE or WRAL and 15 (375 ns) after
  the others, where a 93C46 needs 250 ns: a controller that raises CS sooner loses the
  instruction.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

READ, WRITE, ERASE, EXT = 0b10, 0b01, 0b11, 0b00
EWEN, EWDS, ERAL, WRAL = 0b11, 0b00, 0b10, 0b01       # the top two address bits of an EXT
OPS = {"read": (READ, None), "write": (WRITE, None), "erase": (ERASE, None),
       "ewen": (EXT, EWEN), "ewds": (EXT, EWDS), "eral": (EXT, ERAL), "wral": (EXT, WRAL)}
HAS_DATA = ("write", "wral")
BUSY = ("write", "erase", "eral", "wral")
DEFAULT_VALUES = (0x3C5A, 0x0001, 0x8000, 0xFFFF)
VALUE_REGS = ("r5", "r6", "r7", "r0")
POLLS, POLL_MIN = 12, 20        # status bits per CS rise, and their shortest length


def instr(op: str, addr: int = 0, addr_bits: int = 6) -> int:
    """The instruction word: start bit, opcode, address. EWEN, EWDS, ERAL and WRAL set the
    address's top two bits themselves; `addr` gives the rest."""
    code, sub = OPS[op]
    if sub is not None:
        addr = sub << (addr_bits - 2) | (addr & ((1 << (addr_bits - 2)) - 1))
    if not 0 <= addr < 1 << addr_bits:
        raise ValueError(f"address {addr} doesn't fit {addr_bits} bits")
    return 1 << (addr_bits + 2) | code << addr_bits | addr


def host_words(op: str, addr: int = 0, data: int | None = None, addr_bits: int = 6) -> list[int]:
    """What the controller's host pushes for one instruction."""
    if (data is not None) != (op in HAS_DATA):
        raise ValueError(f"{op} {'needs' if op in HAS_DATA else 'takes no'} data word")
    return [instr(op, addr, addr_bits)] + ([data] if data is not None else [])


def status_bits(busy_cycles: int) -> tuple[int, int]:
    """The status bits' length in cycles, and how many of them the EEPROM sends low (busy)."""
    poll = max(POLL_MIN, -(-busy_cycles // (POLLS - 1)))
    return poll, -(-busy_cycles // poll)


def values_for(values: tuple[int, ...] | None = None, **_) -> tuple[int, ...]:
    vals = tuple(DEFAULT_VALUES if values is None else values)
    if len(vals) not in (1, 2, 4) or any(not 0 <= v < 1 << 16 for v in vals):
        raise ValueError("values: 1, 2 or 4 words of 16 bits")
    return vals


def build(half_cycles: int = 20, addr_bits: int = 6, values: tuple[int, ...] | None = None,
          busy_cycles: int = 200, cs_cycles: int = 40, tolerance_ppm: int = 20000) -> Description:
    A, H = addr_bits, half_cycles
    vals = values_for(values)
    if not 6 <= A <= 10:
        raise ValueError("addr_bits: 6 (93C46) to 10 (93C86)")
    if not 0 <= busy_cycles <= (POLLS - 1) * 0xFFFE or not 1 <= cs_cycles <= 0xFFFE:
        raise ValueError(f"busy_cycles: 0 to {(POLLS - 1) * 0xFFFE}; cs_cycles: a 16-bit profile")
    d = Description("microwire", parties=("ctl", "eeprom"), tolerance_ppm=tolerance_ppm)
    cs = d.line("cs", owner="ctl", idle=0)
    sk = d.line("sk", owner="ctl", idle=0)
    di = d.line("di", owner="ctl", idle=0)
    do = d.line("do", owner="eeprom", idle=1)
    din = d.lane("DI", di, clk=sk, cpol=0, cpha=0)
    dout = d.lane("DO", do, clk=sk, cpol=0, cpha=1)
    a0 = d.lane("A0", di, clk=sk, cpol=0, cpha=0, data2=do)  # A0 on DI, the dummy 0 on DO
    half = d.profile("HALF", nom=H, min=0, max=INF)
    wait = d.profile("WAIT", nom=H, min=0, max=INF)          # CS rise to SK, SK to CS fall
    csl = d.profile("CSL", nom=cs_cycles, min=0, max=INF)    # CS low between instructions
    stat = d.profile("STATUS", nom=10)                       # CS rise to the first status bit
    poll, busy_bits = status_bits(busy_cycles)
    pol = d.profile("POLL", nom=poll)                        # one status bit

    # Registers. Every role: r2 the opcode, r3 the address (a READ's top A-1 bits first), r4 A0
    # (with the dummy) then the instruction word, r1 scratch then the data word. The controller,
    # what it sends: r5 the opcode, r3 the address's top two bits, r6 the address >> 1, r0 and
    # r4 the instruction word, r7 the data. The EEPROM: `values` in r5, r6, r7, r0, and r4 0 at
    # each instruction's start: the duplex A0 step sends r4's bit 0 on DI and on DO.
    with d.only("eeprom"):
        for reg, v in zip(VALUE_REGS, vals):
            d.li(reg, v)
        d.li("r4", 0)                                    # sent as the dummy
    d.label("frame")
    with d.only("ctl"):
        d.pop("r0")
        d.alu("shr", "r5", "r0", A)
        d.alu("shr", "r6", "r0", 1)
        d.alu("shr", "r3", "r0", A - 2)
        d.alu("or", "r4", "r0", 0)
        d.alu("shr", "r1", "r0", A - 2)
        d.alu("and", "r1", "r1", 0xF)
        d.alu("xor", "r1", "r1", EXT << 2 | WRAL)
        d.br("pop_data", cond="z", reg="r1")
        d.alu("and", "r1", "r5", 3)
        d.alu("xor", "r1", "r1", WRITE)
        d.br("popped", cond="nz", reg="r1")
        d.label("pop_data")
        d.pop("r7")
        d.label("popped")
    d.cond("rise", cs, owner="ctl", prof=csl)
    d.label("start")                                     # skip 0s before the start bit
    d.xfer(1, din, owner="ctl", prof=half, src="ones", dst="r2")
    d.br("start", cond="z", reg="r2")
    d.xfer(2, din, owner="ctl", prof=half, src="r5", dst="r2", msb_first=True)
    d.alu("xor", "r1", "r2", READ)
    d.br("read", cond="z", reg="r1")

    def status(tag: str) -> None:
        """CS low (the EEPROM pulls DO low: busy), then high; 10 cycles on, DO's level in POLLS
        bits of `poll` cycles, every role sampling each mid-bit and going on at the first high one
        (ready). The EEPROM sends `busy_bits` 0s, then 1s. All low: CS low and high again, and poll
        again. Then CS low."""
        d.label(f"poll_{tag}")
        d.cond("fall", cs, owner="ctl", prof=wait)
        if busy_bits:
            with d.only("eeprom"):
                d.raw_set(do, 0)                         # busy from CS's rise
        d.cond("rise", cs, owner="ctl", prof=csl)
        d.hold(cs, 1, owner="ctl", prof=stat)            # the first bit at tSV (250 ns)
        for k in range(POLLS):
            d.xfer(1, do, owner="eeprom", prof=pol, src="zero" if k < busy_bits else "ones", dst="r4")
            d.br(f"ready_{tag}", cond="nz", reg="r4")
        d.br(f"poll_{tag}")
        d.label(f"ready_{tag}")
        d.cond("fall", cs, owner="ctl", prof=wait)

    def pushes(code: int, data: bool) -> None:
        """The EEPROM and a monitor push the instruction word (opcode `code`, the address in r3),
        then with `data` the data word (r1). Then the next instruction."""
        with d.only("eeprom", "mon"):
            d.li("r4", (4 | code) << A)
            d.alu("or", "r4", "r4", "r3")
            d.push("r4")
            if data:
                d.push("r1")
            d.li("r4", 0)                                # the EEPROM's next dummy
        d.br("frame")

    # WRITE and ERASE: the address, then a WRITE's data
    d.br("ext", cond="z", reg="r2")
    d.xfer(A, din, owner="ctl", prof=half, src="r0", dst="r3", msb_first=True)
    d.alu("xor", "r1", "r2", WRITE)
    d.br("write", cond="z", reg="r1")
    status("erase")
    pushes(ERASE, False)
    d.label("write")
    d.xfer(16, din, owner="ctl", prof=half, src="r7", dst="r1", msb_first=True)
    status("write")
    pushes(WRITE, True)

    # EXT: the address's top two bits tell EWEN, EWDS, ERAL and WRAL apart; then a WRAL's data
    d.label("ext")
    d.xfer(2, din, owner="ctl", prof=half, src="r3", dst="r3", msb_first=True)
    d.alu("xor", "r1", "r3", WRAL)
    d.br("wral", cond="z", reg="r1")
    d.xfer(A - 2, din, owner="ctl", prof=half, src="r0", dst="r4", msb_first=True)
    d.alu("xor", "r1", "r3", ERAL)
    d.alu("shl", "r3", "r3", A - 2)
    d.alu("or", "r3", "r3", "r4")                       # r3 := the address
    d.br("eral", cond="z", reg="r1")
    d.cond("fall", cs, owner="ctl", prof=wait)           # EWEN, EWDS
    pushes(EXT, False)
    d.label("eral")
    status("eral")
    pushes(EXT, False)
    d.label("wral")
    d.xfer(A - 2, din, owner="ctl", prof=half, src="r0", dst="r4", msb_first=True)
    d.xfer(16, din, owner="ctl", prof=half, src="r7", dst="r1", msb_first=True)
    d.alu("shl", "r3", "r3", A - 2)
    d.alu("or", "r3", "r3", "r4")
    status("wral")
    pushes(EXT, True)

    # READ: the address's top A-1 bits; A0 with the dummy 0 on DO (a duplex step: DO is a PP data
    # line, so it holds the 0 until the word's first bit); then the word, picked by A1 and A0
    d.label("read")
    d.xfer(A - 1, din, owner="ctl", prof=half, src="r6", dst="r3", msb_first=True)
    n = len(vals)

    def a0_and_word(base: int, tag: str) -> None:
        d.xfer(1, a0, owner="ctl", prof=half, src="r4", dst="r4", msb_first=True)  # r4 := dummy << 1 | A0
        if n >= 2:
            d.br(f"odd{tag}", cond="nz", reg="r4")
        d.xfer(16, dout, owner="eeprom", prof=half, src=VALUE_REGS[base], dst="r1", msb_first=True)
        if n >= 2:
            d.br("read_end")
            d.label(f"odd{tag}")
            d.xfer(16, dout, owner="eeprom", prof=half, src=VALUE_REGS[base + 1], dst="r1", msb_first=True)
            d.br("read_end")

    if n == 4:
        d.alu("and", "r1", "r3", 1)
        d.br("a1", cond="nz", reg="r1")
        a0_and_word(0, "0")
        d.label("a1")
        a0_and_word(2, "1")
    else:
        a0_and_word(0, "")
    d.label("read_end")
    d.cond("fall", cs, owner="ctl", prof=wait)

    def read_word() -> None:
        """r4 := the instruction word: r3 the top A-1 address bits, r4 the dummy and A0."""
        d.alu("and", "r4", "r4", 1)
        d.alu("shl", "r3", "r3", 1)
        d.alu("or", "r3", "r3", "r4")
        d.li("r4", (4 | READ) << A)
        d.alu("or", "r4", "r4", "r3")
        d.push("r4")

    with d.only("eeprom"):
        d.raw_set(do, 1)                                 # DO high with CS low
        read_word()
        d.li("r4", 0)
    with d.only("ctl"):
        d.push("r1")                                     # the word read
    with d.only("mon"):
        read_word()
        d.push("r1")
    d.br("frame")
    return d


def payload(rng, n: int, addr_bits: int = 6, **_) -> dict[str, list[int]]:
    ops = ["read", "read", "write", "erase", "ewen", "ewds", "eral", "wral"]
    ctl: list[int] = []
    for _ in range(n):
        op = rng.choice(ops)
        ctl += host_words(op, rng.randrange(1 << addr_bits), rng.randrange(1 << 16) if op in HAS_DATA else None,
                          addr_bits)
    return {"ctl": ctl, "eeprom": []}


SPEC = ProtocolSpec(
    name="microwire",
    build=build,
    # 20 is a 1 MHz SK at 40 MHz (a 93C46 runs to 2 MHz at 5 V)
    defaults=dict(half_cycles=20, addr_bits=6, busy_cycles=200, cs_cycles=40, tolerance_ppm=20000),
    space=dict(half_cycles=[20, 40, 200], addr_bits=[6, 8, 10], values=[(0x1234,), (0, 0xFFFF), DEFAULT_VALUES],
               busy_cycles=[0, 1, 200, 40000], tolerance_ppm=[0, 20000]),
    payload=payload,
)
