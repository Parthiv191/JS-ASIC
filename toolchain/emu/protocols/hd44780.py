"""HD44780 character LCD, 4-bit bus, write only: a controller sending commands and characters.

RS, E and D4-D7 are push-pull lines the controller drives; RW is tied low on the board. The LCD
latches RS and D4-D7 as E falls. Each frame here is one E pulse: the controller sets RS and
D4-D7, raises E `nibble` cycles after the last fall, and drops it `pulse` cycles later. At the
40 MHz sign-off clock the defaults are E high for 500 ns (the datasheet asks 230 ns at 5 V, 450 ns
at 3 V) and 2 µs low between a byte's nibbles, and the controller waits `gap` cycles (default
2400, 60 µs) before each host word.

- The controller's host pushes `(RS << 8) | byte` words: RS 0 for a command, 1 for a character.
  A byte goes as two nibbles, the high one first; with `NIBBLE` (0x200) set only the high nibble
  goes. The controller takes each word with a POP, sets the lines with RAW SET in its own role
  block (a branch per bit, isa §5 R3-raw-drive), and makes E's edges with COND RISE and FALL, so
  a POP stall ends at its own rising edge (isa §6 T5-stall).
- The LCD and a monitor read D7-D4, then RS, with RAW GET once they see E fall, and keep the LCD's
  own state: from power-on it is in 8-bit mode, where each pulse is a whole instruction (D7-D4
  its top half; on a 4-bit bus the bottom half isn't wired), until a function set with DL = 0
  (nibble 0x2, RS 0) puts it in 4-bit mode, where nibbles pair, high first, until a function set
  with DL = 1 (0x3X) puts it back. So the 4-bit start-up works: 0x3, 0x3, 0x3, 0x2 as single
  nibbles, with the waits the datasheet asks (over 4.1 ms after the first, 100 µs after the
  second) left to the host, which pushes each word when it's due. `four_bit` starts them in 4-bit
  mode instead, for an LCD set up before they start.
- They push `(RS << 8) | byte` for a byte in 4-bit mode (RS as at the low nibble), and
  `NIBBLE | (RS << 8) | nibble << 4` for an 8-bit-mode instruction: the controller's host words,
  when it starts the LCD up.

Times, at 40 MHz, for the LCD and a monitor (tests/test_hd44780.py drives them with waveforms built
apart from the library): E may be high for as little as 50 ns, and the lines may change while it
is high; E low for 800 ns between a byte's nibbles (their work after the high nibble) and 1.7 µs
after a pulse that ends an instruction; D7-D4 held for 300 ns after E falls, RS 400 ns, where the datasheet asks 10 ns. So
the datasheet's shortest E cycles (500 ns at 5 V, 1 µs at 3 V) are too quick for them, as is an
MCU that sets the next nibble's lines at once after dropping E: Peter Fleury's AVR `lcd.c`
(the next nibble, and all data lines high after a byte, 60-190 ns after the fall, with E low
about 250 ns between nibbles) and bare-metal code like it are misread with nothing logged.
Arduino's LiquidCrystal, LiquidCrystal_I2C and drivers that wait a µs or more are fine.

Limits: write only, so the controller never reads the busy flag; it keeps to fixed times instead.
Most commands take 37 µs at the LCD's typical 270 kHz oscillator, 52.6 µs at its slowest
(190 kHz), so `gap` defaults to 60 µs. Clear display and return home take 1.52 ms typical, up to
about 2.2 ms: the host pushes the next word only after that time (the tests don't: the receivers
don't model the busy time). The LCD and a monitor don't resynchronize: one started mid-session,
between a byte's nibbles or after the start-up, pairs nibbles wrongly with nothing logged
(`four_bit` assumes it starts at a byte's high nibble).
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

RS = 0x100
NIBBLE = 0x200


def build(pulse: int = 20, nibble: int = 80, gap: int = 2400, four_bit: bool = False,
          tolerance_ppm: int = 20000) -> Description:
    d = Description("hd44780", parties=("ctl", "lcd"), tolerance_ppm=tolerance_ppm)
    rs = d.line("rs", owner="ctl", idle=0)
    e = d.line("e", owner="ctl", idle=0)
    data = [d.line(f"d{k}", owner="ctl", idle=0) for k in (4, 5, 6, 7)]
    nib_p = d.profile("NIB", nom=nibble, min=0, max=INF)
    pulse_p = d.profile("PULSE", nom=pulse, min=0, max=INF)

    # Registers. The controller: r0 the word, r6 1 while its low nibble is still to go, r1 the
    # lines to set (bit 4 RS, bits 3-0 D7-D4), r2 scratch. The LCD and a monitor: r7 1 when a
    # high nibble comes next (4-bit mode), r1 the high nibble's D7 D6 (bit 2 set: one is held)
    # and r3 its D5 D4, and r0, r2, r4, r5, r6 the lines read (D7, D6, D5, D4, RS).
    with d.only("ctl"):
        d.li("r6", 0)   # registers keep their values across RUN (isa §1): no low nibble pending
    with d.only("lcd", "mon"):
        d.li("r7", 1 if four_bit else 0)
        d.li("r1", 0)
    d.label("frame")
    with d.only("ctl"):
        d.br("ctl_low", cond="nz", reg="r6")
        for k in range(0, gap, 4095):
            d.raw_delay(min(4095, gap - k))
        d.pop("r0")
        d.alu("and", "r6", "r0", NIBBLE)
        d.alu("eq", "r6", "r6", 0)                 # 1: the low nibble goes next
        d.alu("shr", "r1", "r0", 4)                # RS in bit 4, the high nibble in bits 3-0
        d.br("ctl_set")
        d.label("ctl_low")
        d.li("r6", 0)
        d.alu("and", "r1", "r0", 0xF)
        d.alu("shr", "r2", "r0", 4)
        d.alu("and", "r2", "r2", 0x10)
        d.alu("or", "r1", "r1", "r2")
        d.label("ctl_set")
        for line, bit in [(rs, 4)] + [(data[k], k) for k in (3, 2, 1, 0)]:
            d.alu("and", "r2", "r1", 1 << bit)
            d.br(f"{line.name}_0", cond="z", reg="r2")
            d.raw_set(line, 1)
            d.br(f"{line.name}_set")
            d.label(f"{line.name}_0")
            d.raw_set(line, 0)
            d.label(f"{line.name}_set")        # the next line's AND, or the block's exit
    d.cond("rise", e, owner="ctl", prof=nib_p)
    d.cond("fall", e, owner="ctl", prof=pulse_p)
    with d.only("lcd", "mon"):
        for reg, k in zip(("r0", "r2", "r4", "r5"), (3, 2, 1, 0)):
            d.raw_get(reg, data[k])                # D7, D6, D5, D4, as soon as E has fallen
        d.br("lcd_high", cond="nz", reg="r7")
        d.raw_get("r6", rs)
        d.alu("shl", "r0", "r0", 3)
        d.alu("shl", "r2", "r2", 2)
        d.alu("shl", "r4", "r4", 1)
        d.alu("or", "r0", "r0", "r2")
        d.alu("or", "r0", "r0", "r4")
        d.alu("or", "r0", "r0", "r5")              # r0 := the nibble
        d.alu("shl", "r6", "r6", 8)                # RS
        d.alu("and", "r2", "r1", 4)
        d.br("lcd_low", cond="nz", reg="r2")
        # 8-bit mode: the nibble is a whole instruction's top half
        d.alu("shl", "r0", "r0", 4)
        d.alu("or", "r0", "r0", "r6")
        d.alu("or", "r0", "r0", NIBBLE)
        d.push("r0")
        d.alu("eq", "r7", "r0", NIBBLE | 0x20)     # a function set with DL = 0: 4-bit mode
        d.br("lcd_done")
        d.label("lcd_low")                         # 4-bit mode, the low nibble: the byte
        d.alu("and", "r1", "r1", 3)
        d.alu("shl", "r1", "r1", 6)
        d.alu("shl", "r3", "r3", 4)
        d.alu("or", "r0", "r0", "r1")
        d.alu("or", "r0", "r0", "r3")
        d.alu("or", "r0", "r0", "r6")
        d.push("r0")
        d.li("r1", 0)
        d.alu("and", "r2", "r0", 0x1F0)
        d.alu("eq", "r2", "r2", 0x30)              # a function set with DL = 1: 8-bit mode
        d.alu("xor", "r7", "r2", 1)
        d.br("lcd_done")
        d.label("lcd_high")                        # 4-bit mode, the high nibble: kept
        d.alu("shl", "r1", "r0", 1)
        d.alu("or", "r1", "r1", "r2")
        d.alu("or", "r1", "r1", 4)
        d.alu("shl", "r3", "r4", 1)
        d.alu("or", "r3", "r3", "r5")
        d.li("r7", 0)
        d.label("lcd_done")
    d.br("frame")
    return d


def start_up(rng=None) -> list[int]:
    """The 4-bit start-up from power-on: three function sets to 8 bits and one to 4 bits as single
    nibbles (the host waits between them), then function set (2 lines), display on, entry mode."""
    return [NIBBLE | 0x30, NIBBLE | 0x30, NIBBLE | 0x30, NIBBLE | 0x20, 0x28, 0x0C, 0x06]


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    """The start-up, a clear, then characters."""
    words = start_up() + [0x01 if i == 0 else RS | rng.randrange(0x20, 0x7F) for i in range(n)]
    return {"ctl": words, "lcd": []}


SPEC = ProtocolSpec(
    name="hd44780",
    build=build,
    defaults=dict(pulse=20, nibble=80, gap=2400, four_bit=False, tolerance_ppm=20000),
    space=dict(pulse=[3, 20, 40], nibble=[64, 80, 200], gap=[1600, 4000], four_bit=[False, True],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
