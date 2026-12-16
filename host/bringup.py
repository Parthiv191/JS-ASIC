"""FPGA bring-up checks, one per layer of architecture §5, over the Basys 3 harness's bridge.

    python bringup.py --port COM5 id       # layer 2: host port (ID, VERSION, SCRATCH)
    python bringup.py --port COM5 gpio     # layer 3: GPIO override drives Pmod JB
    python bringup.py --port COM5 sram     # layer 4: program SRAM write and read back
    python bringup.py --port COM5 engine   # layer 5: one engine runs a tiny program
    python bringup.py --port COM5 loopback # layer 6: LOOPBACK, the two engines talk on-chip (F2)
    python bringup.py --port COM5 library  # layer 6: every library protocol in LOOPBACK, both ways
    python bringup.py --port COM5 random --programs 1000   # layer 6: random programs in LOOPBACK
    python bringup.py --port COM5 fuzz --programs 200      # layer 6: random programs with the fuzz unit
    python bringup.py --port COM5 campaign --device unlock --iters 30000   # demo 13: a fuzz campaign
    python bringup.py --port COM5 campaign-table           # demo 13: learning vs baseline, 5 seeds
    python bringup.py --port COM5 campaign-external --device hang   # demo 13: fuzz a microcontroller
    python bringup.py --port COM5 uart-tx  # layer 7: the library UART sends to a device (M1)
    python bringup.py --port COM5 uart-rx  # layer 7: the library UART receives from a device
    python bringup.py --port COM5 i2c-read --addr 0x50 --reg 0x00 --n 2   # demo step 8
    python bringup.py --port COM5 spi-jedec                               # demo step 10
    python bringup.py --port COM5 i2c-target       # F5: a microcontroller writes 2 bytes to 0x5A
    python bringup.py --port COM5 i2c-target-read  # F5: it reads 2 bytes from 0x5A: 68 A5
    python bringup.py --port COM5 spi-target       # F7: it sends a 4-byte SPI frame; MISO 5E A5 3C 81
    python bringup.py --port COM5 monitor --link uart   # F8: follow a link (uart, spi, i2c)
    python bringup.py --port COM5 debug    # F10: the capture log, DBG_HALT and readback (LOOPBACK)
    python bringup.py --port COM5 measure --n 6 --widths 10,100,1000   # F9: pulse widths on JB pin 1
    python bringup.py --port COM5 measure-latency --n 6   # F9: a device's answers to JB pin 2, on JB pin 1

Layer 1 (TESTMODE) needs no PC: see README.md. The device layers check the values the Arduino peer
(fpga/arduino/jsasic_peer) sends; `--any` takes any, for a real device. Each check prints what it saw and exits 1 on the
first mismatch. `--repeat N` runs the layers N times (verification.md §4 asks 100 in a row),
printing only the first run's checks and any failure. `all` runs layers 2-6 (`random` and `fuzz` aside),
which need nothing on Pmod JB.
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

from emu_host import ID, RUN, SCRATCH, SOFT_RESET, STATUS, TX_DEPTH, VERSION, Chip

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "toolchain"))

PIN_CTRL, PINS, PIN_OE, PIN_OUT, PIN_OE_SET = 0x0B, 0x0C, 0x0D, 0x0E, 0x0F
PROGRAM = 0x1000


QUIET = False   # set after the first of --repeat's runs: print failures only


def check(what: str, got, want) -> None:
    ok = got == want
    if not ok or not QUIET:
        print(f"{'ok  ' if ok else 'FAIL'} {what}: {got!r}" + ("" if ok else f" (want {want!r})"))
    if not ok:
        sys.exit(1)


def layer_id(chip: Chip) -> None:
    check("ID", chip.read(ID, 1), [0x5E])
    print(f"     VERSION {chip.read(VERSION, 1)[0]:#04x}")
    for v in (0x00, 0xFF, 0xA5, 0x5A):
        chip.write(SCRATCH, [v])
        check(f"SCRATCH {v:#04x}", chip.read(SCRATCH, 1), [v])


def layer_gpio(chip: Chip) -> None:
    """GPIO override drives every JB pin; PINS reads them back (led[15:8] show them too)."""
    chip.write(PIN_CTRL, [0b01])
    chip.write(PIN_OE_SET, [0xFF])
    for v in (0x55, 0xAA, 0x0F, 0xF0, 0x00, 0xFF):
        chip.write(PIN_OUT, [v])
        time.sleep(0.01)
        check(f"PINS after PIN_OUT {v:#04x}", chip.read(PINS, 1), [v])
    check("PIN_OE", chip.read(PIN_OE, 1), [0xFF])
    chip.write(PIN_OE_SET, [0x00])
    chip.write(PIN_CTRL, [0b00])
    check("PINS released (pull-ups)", chip.read(PINS, 1), [0xFF])


def layer_sram(chip: Chip) -> None:
    chip.write(RUN, [0])
    rng = random.Random(1)
    data = bytes(rng.randrange(256) for _ in range(2048))
    chip.write(PROGRAM, data)
    got = bytes(chip.read(PROGRAM, len(data)))
    bad = [i for i in range(len(data)) if got[i] != data[i]]
    check(f"program SRAM, {len(data)} bytes: mismatched bytes", bad[:8], [])


def layer_engine(chip: Chip) -> None:
    """LI and ALU, then HALT: engine 0's registers and status after the run."""
    from emu.compiler import compile_desc
    from emu.desc import Description
    from emu.isa import Role
    d = Description("hello", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.li("r0", 0x1234)
    d.li("r1", 0x0FF0)
    d.alu("xor", "r2", "r0", "r1")
    d.halt()
    chip.load(compile_desc(d, check_timing=False))
    chip.set_role(0, Role.P0)
    chip.run(0b01)
    time.sleep(0.05)
    st = chip.status(0)
    check("halted", st["halted"], 1)
    check("r0-r2", chip.regs(0)[:3], [0x1234, 0x0FF0, 0x1234 ^ 0x0FF0])


def layer_uart_tx(chip: Chip, text: bytes = b"Hello from the JS-ASIC engine\r\n") -> None:
    """The library UART (115200 baud at 40 MHz) as tx on engine 0, on IO0 (JB pin 1): the PC
    streams `text` into TXDATA. The microcontroller receives on IO0 (3.3 V, 8N1, ground shared)
    and should print `text`. fpga/sim's test_uart_tx_sends_the_host_bytes_on_io0 runs this path."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("uart").build(bit_cycles=347)))
    chip.set_role(0, Role.P0)
    chip.run(0b01)
    print(f"     sending {text!r} on IO0 (JB pin 1) at 115200 8N1")
    chip.tx_stream(0, list(text))
    for _ in range(100):                  # the last word leaves the FIFO, then its 87 us frame
        if chip.fifo_counts(0)[0] == 0:
            break
        time.sleep(0.01)
    time.sleep(0.001)
    check("TX drained", chip.fifo_counts(0)[0], 0)
    st = chip.status(0)
    check("violations", st["viol"], 0)
    check("running, stalled on POP for the next byte", (st["running"], st["halted"]), (1, 0))
    print("     the microcontroller should have printed the text above")


UART_RX_BYTES = [0x4A, 0x53, 0x00, 0xFF]   # what fpga/arduino/jsasic_peer and fpga/sim's sender send


def layer_uart_rx(chip: Chip, n: int = 4, wait: float = 5.0, expect="peer") -> list[int]:
    """The library UART (115200 baud at 40 MHz) as rx on engine 0: line 0 is JB pin 0 (IO0).
    Have the microcontroller send `n` bytes to IO0 (3.3 V, 8N1); they arrive in RX, and the
    first `n` must be UART_RX_BYTES (the Arduino peer's), or `expect`'s; None: any. Returns them."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("uart").build(bit_cycles=347)))
    chip.set_role(0, Role.P1)
    chip.run(0b01)
    print(f"     waiting {wait:.0f} s for {n} bytes on IO0 (JB pin 1)...")
    t0 = time.time()
    while time.time() - t0 < wait:
        if chip.fifo_counts(0)[1] >= n:
            break
        time.sleep(0.1)
    words = chip.rx_pop(0, chip.fifo_counts(0)[1])
    print(f"     received {[hex(w) for w in words]}")
    st = chip.status(0)
    check("violations", st["viol"], 0)
    check("bytes received", len(words) >= n, True)
    if expect is not None:
        check("the bytes sent", words[:n], list(UART_RX_BYTES if expect == "peer" else expect)[:n])
    return words


def load_fresh(chip: Chip, image) -> None:
    """SOFT_RESET both engines (stopped, FIFOs and VIOL cleared), then load `image`. Layer 7's runs
    leave engine 0 running after the script exits, so without it the next layer would start with
    the last one's RX words and VIOL bits."""
    chip.write(SOFT_RESET, [0b11])
    chip.load(image)


def settle(chip: Chip, reads: int = 10) -> None:
    """A few more host reads, so the transaction that pushed the last RX word (its last ACK, data
    phase, STOP or CS rise) is over before VIOL is read: about 1 ms on the board, 0.7 ms in
    fpga/sim, where time.sleep takes no simulated time."""
    for _ in range(reads):
        chip.status(0)


def wait_rx(chip: Chip, n: int, wait: float, done=lambda words: False, engine: int = 0) -> list[int]:
    """Pop `engine`'s RX until `n` words, `done(words)`, or `wait` seconds."""
    words: list[int] = []
    t0 = time.time()
    while len(words) < n and not done(words) and time.time() - t0 < wait:
        k = chip.fifo_counts(engine)[1]
        if k:
            words += chip.rx_pop(engine, k)
        else:
            time.sleep(0.01)
    return words


# Layer 6's cases (verification.md §4, F2): (protocol, build parameters, what it is, host words
# by party, at most TX_DEPTH = 4 each, so all go into TXDATA before RUN). Speeds at 40 MHz.
SPI_TOKEN = 0
LOOPBACK_CASES = (
    [("uart", dict(bit_cycles=347), "UART 115200 baud", {"tx": [0x4A, 0x53, 0x00, 0xFF]}),
     ("uart", dict(bit_cycles=19), "UART 2.1 Mbaud", {"tx": [0xA5, 0x3C, 0x81, 0x7E]})]
    + [("spi", dict(half_cycles=h, cpol=m >> 1, cpha=m & 1), f"SPI mode {m}, {20 / h:.1f} MHz",
        {"ctl": [SPI_TOKEN, 0xA5], "per": [0x3C]}) for h in (25, 10) for m in range(4)]
    + [("i2c", dict(half_cycles=h), f"I2C write, {khz}", {"ctl": [0x5A << 1, 0xA5]})
       for h, khz in ((200, "100 kHz"), (52, "385 kHz"), (20, "1 MHz"))]
    + [("i2c_reg", dict(half_cycles=200), "I2C register read, ACK", {"ctl": [0x5A << 1, 0x10, 0x5A << 1 | 1]}),
       ("i2c_reg", dict(half_cycles=200), "I2C register read, NACK (address 0x50)",
        {"ctl": [0x50 << 1, 0x10, 0x50 << 1 | 1]})]
)


def loopback_case(chip: Chip, name: str, params: dict, words: dict, roles, wait: float, loopback: bool = True):
    """One library image on both engines, engine e playing roles[e], with PIN_CTRL.loopback set:
    every pad released, each engine seeing the other's drives inside the chip and undriven lines
    reading 1 (architecture §2). The sender's host words go into its TXDATA before RUN; each
    engine's RX must hold what the model's run of the same two roles, engine 1 a clk behind
    (isa §4.0), pushes. Returns [(rx, model rx, VIOL)] per engine."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get, run_roles
    desc = get(name).build(**params)
    parties = {Role.P0: desc.parties[0], Role.P1: desc.parties[1]}   # each role's party
    model = run_roles(desc, roles, {parties[r]: list(words.get(parties[r], [])) for r in roles},
                      phases={1: 1})
    for k, et in enumerate(model.engines):
        if et.events:
            raise AssertionError(f"{name} {params}: the model's engine {k} logs {et.events}")
    want = [list(et.rx) for et in model.engines]
    chip.write(SOFT_RESET, [0b11])                    # both engines stopped, their FIFOs empty
    chip.load(compile_desc(desc))
    for e, r in enumerate(roles):
        chip.set_role(e, r)
    chip.write(PIN_CTRL, [0b10 if loopback else 0b00])
    for e, r in enumerate(roles):
        if words.get(parties[r]):
            chip.tx_push(e, words[parties[r]])
    chip.run(0b11)
    got = [[], []]
    t0 = time.time()
    while any(len(got[e]) < len(want[e]) for e in (0, 1)) and time.time() - t0 < wait:
        moved = False
        for e in (0, 1):
            k = chip.fifo_counts(e)[1]
            if k:
                got[e] += chip.rx_pop(e, k)
                moved = True
        if not moved:
            time.sleep(0.001)
    chip.run(0)
    for e in (0, 1):                                  # anything more than the model pushed
        k = chip.fifo_counts(e)[1]
        if k:
            got[e] += chip.rx_pop(e, k)
    out = [(got[e], want[e], chip.status(e)["viol"]) for e in (0, 1)]
    chip.write(PIN_CTRL, [0b00])
    return out


def layer_loopback(chip: Chip, cases=None, wait: float = 2.0) -> None:
    """Layer 6 (architecture §5; verification.md §4, F2): LOOPBACK, two engines on one image.
    Each of the library's UART, SPI (modes 0-3), I2C write and I2C register read (ACK, NACK) cases
    runs both ways, engine 0 as P0 and engine 1 as P1, then swapped. Nothing on Pmod JB is driven
    or needed."""
    from emu.isa import Role
    chip.write(PIN_CTRL, [0b10])
    check("STATUS.loopback with PIN_CTRL.loopback set", chip.read(STATUS, 1)[0] >> 5 & 1, 1)
    chip.write(PIN_CTRL, [0b00])
    for name, params, what, words in (LOOPBACK_CASES if cases is None else cases):
        for roles in ((Role.P0, Role.P1), (Role.P1, Role.P0)):
            res = loopback_case(chip, name, params, words, roles, wait)
            way = "engine 0 -> 1" if roles[0] == Role.P0 else "engine 1 -> 0"
            check(f"{what}, {way}: RX (engine 0, engine 1)", [r[0] for r in res], [r[1] for r in res])
            check(f"{what}, {way}: VIOL (engine 0, engine 1)", [r[2] for r in res], [0, 0])


# Layer 6's random programs (verification.md §4, F2): emu/gen's, with both parties on the chip
RANDOM_SEED = 50_000   # clear of co-sim's seeds (3000 + 100 k, 7000 + 100 k) and the campaigns'
FAMILIES = ("lines", "i2c")


def placed(r, seed: int):
    """(image, rng) for emu/gen's recipe `r` with both parties on the chip, or None when the
    compiler rejects it or a party needs more than TX_DEPTH host words (every word goes into
    TXDATA before RUN). As co-sim's random programs: the lines declared in a drawn order, on drawn
    pins. `rng` goes on to draw the rest of the case."""
    from dataclasses import replace
    from emu.gen.check import compile_recipe
    img, rejected = compile_recipe(r)
    need = max(r.loops * sum(sum(x[0] == "pop" for x in f.prep) + (f.src == "fifo")
                             for f in r.frames if f.owner == p) for p in ("a", "b"))
    if rejected is not None or need > TX_DEPTH:
        return None
    rng = random.Random(seed)
    r = replace(r, order=tuple(rng.sample(range(len(r.lines)), len(r.lines))))
    img, rejected = compile_recipe(r)
    if rejected is not None:
        raise AssertionError(f"recipe {seed}: the line order {r.order} changed the verdict")
    return replace(img, lines=[replace(ln, pin=p) for ln, p in zip(img.lines, rng.sample(range(8), len(img.lines)))]), rng


def random_case(seed: int, family: str):
    """The random program for `seed` from emu/gen's `family`, placed (`placed`), with P0 on a
    drawn engine and both engines on the board's one clock, engine 1 a clk behind (isa §4.0):
    (image, roles, host words per engine, the model's trace), or None when `placed` refuses it
    or the model's run doesn't settle or has two engines driving one push-pull line. Under
    LOOPBACK an undriven line reads 1, as in the model (bus.PULL)."""
    from emu.gen.check import FAMILIES as GEN
    from emu.isa import Role
    p = placed(GEN[family](seed), seed)
    if p is None:
        return None
    img, rng = p
    roles = (Role.P0, Role.P1) if rng.random() < 0.5 else (Role.P1, Role.P0)
    words = [[rng.randrange(0x10000) for _ in range(TX_DEPTH)] for _ in roles]
    case = two_engine_case(img, roles, words)
    return case if case[3].quiescent and not case[3].contention else None


def two_engine_case(img, roles, words, fuzz=None):
    """(image, roles, host words per engine, the model's trace) for one image on both engines,
    engine e playing roles[e], engine 1 a clk behind (isa §4.0): the board's one clock. The host
    reads RX only after the run, as `both_run` does, so a 9th word overflows (isa §4.9). `fuzz`:
    engine 0's fuzz unit (a model FuzzUnit, set up), which the run changes."""
    from emu.model.system import EngineSpec, System
    s = System([EngineSpec(img, roles[0], fuzz=fuzz), EngineSpec(img, roles[1], phase=1, engine=1)],
               host_reads_rx=False)
    for e in (0, 1):
        s.host_push(e, list(words[e]))
    return img, roles, words, s.run(400_000)


# Every library protocol, as co-sim's two-engine tests run it (test/cosim/test_cosim.py's
# TWO_CASES): (protocol, build parameters, host words by role), at most TX_DEPTH each.
def library_cases() -> dict:
    from emu.isa import Role
    from emu.protocols.hd44780 import NIBBLE, RS
    from emu.protocols.mdio import read_header, write_header
    from emu.protocols.onewire import READ_ROM, default_rom
    P0, P1 = Role.P0, Role.P1
    uart = {P0: [0xA4, 0x3C, 0x00, 0xFF]}
    return {
        "uart": ("uart", dict(bit_cycles=20), uart),
        "uart_8o2": ("uart", dict(bit_cycles=20, parity="odd", stop_bits=2), uart),
        "spi_mode0": ("spi", dict(cpol=0, cpha=0, words=2), {P0: [0, 0xA4, 0x3C], P1: [0x5A, 0xC3]}),
        "spi_mode3": ("spi", dict(cpol=1, cpha=1, words=2), {P0: [0, 0xA4, 0x3C], P1: [0x5A, 0xC3]}),
        "i2c": ("i2c", dict(data_bytes=2, ldelay=12), {P0: [0x5A << 1, 0xA4, 0x3C]}),
        "i2c_reg": ("i2c_reg", dict(data_bytes=2), {P0: [0x5A << 1, 0x44, 0x5A << 1 | 1]}),
        "ps2": ("ps2", dict(half_cycles=49), {P0: [0x00, 0xFF, 0x1C, 0xF0]}),
        "onewire": ("onewire", dict(us=4, rbytes=7, rom=tuple(default_rom())[:7]), {P0: [READ_ROM]}),
        "ws2812": ("ws2812", dict(period=41, leds=1, reset=200), {P0: [0xA5, 0x00, 0xFF]}),
        "hd44780": ("hd44780", dict(pulse=3, nibble=64, gap=200), {P0: [NIBBLE | 0x30, NIBBLE | 0x20, 0x28, RS | 0x48]}),
        "jtag": ("jtag", dict(half_cycles=23), {P0: [0xFFFF, 0xFFFF, 0x1234, 0xABCD]}),
        "mdio_read": ("mdio", dict(op="read", half_cycles=19), {P0: [read_header(1, 2), read_header(2, 3), read_header(1, 3)]}),
        "mdio_write": ("mdio", dict(op="write", half_cycles=17), {P0: [write_header(1, 4), 0xBEEF, write_header(5, 4), 0x1234]}),
        "dmx512": ("dmx512", dict(bit_cycles=40, slots=4, first=2, count=2), {P0: [0x11, 0xA4, 0x3C, 0xFF]}),
        "lin": ("lin", dict(bit_cycles=64), {P0: [0x3D, 0x01], P1: [0xA4, 0x00, 0xFF, 0x3C]}),
    }


def library_case(case: str, first):
    """co-sim's two-engine case `case` with engine 0 playing `first` (P0 or P1)."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    name, params, host = library_cases()[case]
    roles = (first, Role.P1 if first == Role.P0 else Role.P0)
    return two_engine_case(compile_desc(get(name).build(**params)), roles, [host.get(r, []) for r in roles])


def layer_library(chip: Chip, cases=None) -> None:
    """Layer 6, the whole library (verification.md §4, F2): each protocol co-sim runs on two
    engines, both ways, under LOOPBACK, with what the host sees after the run (`both_run`) checked
    against the model. `cases`: a subset of library_cases() by name (fpga/sim runs one)."""
    from emu.isa import Role
    for case in (library_cases() if cases is None else cases):
        for first in (Role.P0, Role.P1):
            c = library_case(case, first)
            check(f"{case}, engine 0 as {first.name}: what differs from the model", both_run(chip, *c), [])


def both_run(chip: Chip, img, roles, words, trace, margin: int = 256, polls: int = 10_000,
             before_load=None) -> list[str]:
    """One image on both engines under LOOPBACK, then what the host sees, as co-sim checks
    it after a run: each engine's RX FIFO, r0-r7, the TX words it never popped, HALTED, VIOL and
    FIRST_VIOL, against the model's trace; and for an engine that halts, NOW, which stops at the
    HALT's start cycle (engine.v), so the board checks timing to the clk there. Waits until each engine has halted or its NOW (which
    counts clks from the RUN, and stops at a HALT) is past the model's run, so it holds in fpga/sim
    too, where sleeping takes no simulated time. `before_load(chip)` runs after the reset, before
    the image goes in (the fuzz unit's setup). Returns what differs."""
    from emu.cosim import status
    chip.write(SOFT_RESET, [0b11])
    if before_load is not None:
        before_load(chip)
    chip.load(img)
    for e, r in enumerate(roles):
        chip.set_role(e, r)
    chip.write(PIN_CTRL, [0b10])
    for e in (0, 1):
        chip.tx_push(e, words[e])
    chip.run(0b11)
    for e in (0, 1):
        for _ in range(polls):
            if chip.status(e)["halted"] or chip.now(e) >= trace.ticks + margin:
                break
    diffs = []
    for e, et in enumerate(trace.engines):
        want = status(trace, e, img)
        st = chip.status(e)
        tx_left, rx_n = chip.fifo_counts(e)
        got = {"RX": chip.rx_pop(e, rx_n) if rx_n else [], "r0-r7": chip.regs(e), "TX left": tx_left,
               "HALTED": st["halted"], "VIOL": st["viol"]}
        exp = {"RX": list(et.rx), "r0-r7": list(et.regs), "TX left": et.tx_left,
               "HALTED": int(et.halted), "VIOL": want.viol}
        if want.first is not None:
            got["FIRST_VIOL"], exp["FIRST_VIOL"] = chip.first_viol(e), want.first
        if et.halt_cycle is not None:
            got["NOW at HALT"], exp["NOW at HALT"] = chip.now(e), et.halt_cycle
        diffs += [f"engine {e} {k}: {got[k]!r}, the model {exp[k]!r}" for k in exp if got[k] != exp[k]]
    chip.run(0)
    chip.write(PIN_CTRL, [0b00])
    return diffs


def layer_random(chip: Chip, programs: int = 100, seed: int = RANDOM_SEED, families=FAMILIES) -> dict:
    """Layer 6, random (verification.md §4, F2): `programs` of emu/gen's random two-party programs
    from `seed` on, the lines and bus families in turn, both parties on the chip under LOOPBACK,
    each checked against the model's run (`both_run`). Stops at the first that differs. Returns
    a tally of what was compared."""
    tally = {"programs": 0, "RX words": 0, "registers": 0, "halted": 0, "with VIOL": 0}
    s = seed
    while tally["programs"] < programs:
        fam = families[s % len(families)]
        case = random_case(s, fam)
        if case is not None:
            img, roles, words, t = case
            diffs = both_run(chip, *case)
            way = f"engine 0 as {roles[0].name}"
            if diffs or not QUIET and tally["programs"] < 4:
                check(f"random program {s} ({fam}, {way}): what differs from the model", diffs, [])
            tally["programs"] += 1
            tally["RX words"] += sum(len(et.rx) for et in t.engines)
            tally["registers"] += 16
            tally["halted"] += sum(et.halted for et in t.engines)
            tally["with VIOL"] += any(et.events for et in t.engines)
            if QUIET or tally["programs"] >= 4:
                print(f"\r     {tally['programs']} of {programs} (seed {s})", end="", flush=True)
        s += 1
    print()
    print(f"ok   random programs from seed {seed}, each matching the model: {tally}")
    return tally


# The fuzz unit (architecture §4's 0x4000 registers, column 2's layout), as test/cosim/fz.py sets
# it up and reads it back, for 32 slots
FZ, COL2 = 0x4000, 0x3000
FZ_CTRL, FZ_STATUS, FZ_LEN, FZ_MODE, LFSR_SEED = 0x00, 0x01, 0x02, 0x03, 0x04
FINDINGS_COUNT, FZ_MASK, FINDING, STAGE_SEL, STAGE_DATA, SLOT_SEL, SLOT_META = 0x06, 0x08, 0x0C, 0x14, 0x15, 0x16, 0x18
ST_BUSY, ST_READY, ST_LOST, ST_ARMED = 1, 2, 4, 8
NSLOTS, K_BASE, LP_BASE, BM_BASE = 32, 0x110, 0x120, 0x180
FZ_KIND = {"new": 1, "hang": 2, "hang not saved": 3}
IRQ = 0x06   # the global IRQ register: bit 2, a fuzz unit finding
FUZZ_SEED = 60_000


def fz_draw(seed: int):
    """test/cosim/fz.py's draw: a configuration and seed slots, (data, energy, pinned) by slot."""
    from emu.fuzz.unit import ENERGY_MAX, SLOT_BYTES, FuzzConfig
    rng = random.Random(seed)
    cfg = FuzzConfig(seed=rng.randint(1, 0xFFFF), length=rng.randint(1, SLOT_BYTES),
                     length_mode=rng.choice(("fixed", "wire")), mask=rng.getrandbits(32) | 1,
                     bitmap_bits=rng.choice((1024, 2048, 4096)))
    n = NSLOTS if rng.random() < 1 / 3 else rng.randint(NSLOTS // 2, NSLOTS - 1)
    seeds = {}
    for slot in rng.sample(range(NSLOTS), n):
        data = bytes(rng.randrange(256) for _ in range(rng.randint(1, SLOT_BYTES)))
        seeds[slot] = (data, rng.randint(1, ENERGY_MAX), rng.random() < 0.15)
    return cfg, seeds


def fz_wait_idle(chip: Chip) -> None:
    for _ in range(100):
        if not chip.read(FZ + FZ_STATUS, 1)[0] & ST_BUSY:
            return
    raise AssertionError("the fuzz unit stays busy")


def fz_setup(chip: Chip, cfg, seeds: dict) -> None:
    """FZ_CTRL's clear and reset, then the configuration registers and the seed slots (raw data,
    then SLOT_META). The reset matters on the board, where one program follows another without a
    chip reset: only it clears the findings, the iteration count, token_lost, armed and the IRQ
    (architecture §4). The unit runs the clear, sets ready, then the reset."""
    from emu.fuzz.unit import SLOT_BYTES
    chip.write(FZ + FZ_CTRL, [0b11])
    for _ in range(100):
        if chip.read(FZ + FZ_STATUS, 1)[0] & ST_READY:
            break
    else:
        raise AssertionError("FZ_STATUS.ready never set")
    fz_wait_idle(chip)
    chip.write(FZ + FZ_LEN, [cfg.length])
    chip.write(FZ + FZ_MODE, [(cfg.length_mode == "wire") | ((cfg.bitmap_bits // 1024).bit_length() - 1) << 1])
    chip.write(FZ + LFSR_SEED, [cfg.seed & 0xFF, cfg.seed >> 8])
    chip.write(FZ + FZ_MASK, list(cfg.mask.to_bytes(4, "little")))
    for slot, (data, energy, pinned) in seeds.items():
        chip.write(COL2 + 4 * 8 * slot, bytes(data) + bytes(SLOT_BYTES - len(data)))
        chip.write(FZ + SLOT_SEL, [slot])
        chip.write(FZ + SLOT_META, [len(data), energy | pinned << 4])
        fz_wait_idle(chip)


def fz_compare(chip: Chip, unit) -> list[str]:
    """What differs between the chip's fuzz unit and the model's after a run, as co-sim compares it
    over the host port (test/cosim/fz.py): the IRQ register's bit 2, LFSR[31:16], the findings
    (the count and the ring's raw words), FZ_STATUS's armed and token_lost, the staged message
    once a fz.next has staged one, the corpus (K's nonempty, pinned and energy bits, the lengths,
    the data) and the bitmap."""
    fz_wait_idle(chip)
    bad = []
    irq = chip.read(IRQ, 1)[0]
    if bool(irq >> 2 & 1) != (unit.findings_count > 0):
        bad.append(f"IRQ register {irq:#x}, model findings {unit.findings_count}")
    b = chip.read(FZ + LFSR_SEED, 2)
    if (b[0] | b[1] << 8) != unit.lfsr >> 16:
        bad.append(f"LFSR[31:16] {b[0] | b[1] << 8:#06x}, model {unit.lfsr >> 16:#06x}")
    b, b2 = chip.read(FZ + FINDINGS_COUNT, 2), bytes(chip.read(FZ + FINDING, 8))
    got = (b[0] | b[1] << 8, [int.from_bytes(b2[4 * i:4 * i + 4], "little") for i in range(2)])
    n, words = unit.findings_count, [0, 0]
    for k, f in enumerate(unit.log[-2:]):      # the last two findings: numbers n - len .. n - 1
        num = n - len(unit.log[-2:]) + k
        words[num & 1] = FZ_KIND[f.kind] << 24 | (0x3F if f.slot is None else f.slot) << 16 | f.iteration & 0xFFFF
    if got != (n & 0xFFFF, words):
        bad.append(f"findings {got}, model {(n & 0xFFFF, words)}")
    st = chip.read(FZ + FZ_STATUS, 1)[0]
    if bool(st & ST_ARMED) != unit.armed or bool(st & ST_LOST) != getattr(unit, "token_lost", False):
        bad.append(f"FZ_STATUS {st:#x}, model armed {unit.armed}")
    if unit.stats.iterations:
        staged = []
        for i in range(unit.msg_len):
            chip.write(FZ + STAGE_SEL, [i])
            staged += chip.read(FZ + STAGE_DATA, 1)
        if bytes(staged) != unit.staged():
            bad.append(f"STAGE_DATA {bytes(staged).hex()}, model {unit.staged().hex()}")
    kb = bytes(chip.read(COL2 + 4 * K_BASE, NSLOTS))
    lp = bytes(chip.read(COL2 + 4 * LP_BASE, 2 * NSLOTS))
    for k in range(NSLOTS):
        key, ln, phys = kb[k], lp[2 * k] & 0x3F, lp[2 * k + 1] & 0x3F
        g = (ln, bool(key & 0x20), key & 0xF, bool(key & 0x10),
             bytes(chip.read(COL2 + 4 * 8 * phys, ln)) if ln else b"")
        w = (unit.length[k], unit.length[k] != 0, unit.energy[k], unit.pinned[k], bytes(unit.data[k][:unit.length[k]]))
        if g != w:
            bad.append(f"slot {k}: {g}, model {w}")
    bm = bytes(chip.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    if bm != bytes(unit.bitmap):
        bad.append(f"the bitmap differs in {sum(a != b for a, b in zip(bm, unit.bitmap))} bytes")
    return bad


def fuzz_case(seed: int):
    """The random program for `seed` from emu/gen's fz family, placed (`placed`), the fuzzing party
    on engine 0 (the only one with the unit, isa §4.6) and its peer on engine 1, and the unit's
    configuration and seed slots drawn (fz_draw): (image, roles, words, the model's trace, cfg,
    seeds, the model's unit after the run), or None when `placed` refuses it, the run doesn't
    settle or has contention, or no fz.next runs."""
    from emu.fuzz.unit import FuzzUnit
    from emu.gen.randdesc import random_fz_recipe
    from emu.isa import Role
    r = random_fz_recipe(seed)
    p = placed(r, seed)
    if p is None:
        return None
    img, rng = p
    roles = (Role.P0, Role.P1) if r.fz == "a" else (Role.P1, Role.P0)
    words = [[rng.randrange(0x10000) for _ in range(TX_DEPTH)] for _ in roles]
    cfg, seeds = fz_draw(seed)
    unit = FuzzUnit(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, data, energy, pinned)
    img, roles, words, t = two_engine_case(img, roles, words, fuzz=unit)
    if not t.quiescent or t.contention or not unit.stats.iterations:
        return None
    return img, roles, words, t, cfg, seeds, unit


def layer_fuzz(chip: Chip, programs: int = 50, seed: int = FUZZ_SEED) -> dict:
    """Layer 6, the fuzz unit (verification.md §4, F2): `programs` of emu/gen's fz-family programs
    from `seed` on, both parties on the chip under LOOPBACK, the unit set up with a drawn
    configuration and seed slots; what the host sees of each engine (`both_run`) and of the unit
    (`fz_compare`) after the run against the model. Stops at the first that differs."""
    tally = {"programs": 0, "fz.next": 0, "findings": 0, "saves": 0}
    s = seed
    while tally["programs"] < programs:
        case = fuzz_case(s)
        if case is not None:
            img, roles, words, t, cfg, seeds, unit = case
            diffs = both_run(chip, img, roles, words, t, before_load=lambda c: fz_setup(c, cfg, seeds))
            diffs += fz_compare(chip, unit)
            if diffs or not QUIET and tally["programs"] < 4:
                check(f"fz program {s} (engine 0 as {roles[0].name}): what differs from the model", diffs, [])
            tally["programs"] += 1
            tally["fz.next"] += unit.stats.iterations
            tally["findings"] += unit.findings_count
            tally["saves"] += sum(f.kind == "new" for f in unit.log)
            if QUIET or tally["programs"] >= 4:
                print(f"\r     {tally['programs']} of {programs} (seed {s})", end="", flush=True)
        s += 1
    print()
    print(f"ok   fz programs from seed {seed}, each matching the model: {tally}")
    return tally


CAMPAIGN_SEEDS = (0xACE1, 0x5EED, 0x1D2C, 0xBEEF, 0x7A3B)   # stage 1's (emu/fuzz/campaign.py)
_ORACLES: dict = {}


def chip_corpus(chip: Chip) -> dict[int, bytes]:
    """The fuzz unit's corpus as the chip holds it: slot -> message, for each nonempty slot."""
    kb = bytes(chip.read(COL2 + 4 * K_BASE, NSLOTS))
    lp = bytes(chip.read(COL2 + 4 * LP_BASE, 2 * NSLOTS))
    out = {}
    for k in range(NSLOTS):
        ln, phys = lp[2 * k] & 0x3F, lp[2 * k + 1] & 0x3F
        if kb[k] & 0x20 and ln:
            out[k] = bytes(chip.read(COL2 + 4 * 8 * phys, ln))
    return out


def campaign_run(chip: Chip, device: str, iters: int, seed: int, baseline: bool = False,
                 wait: float = 120.0, polls: int = 1_000_000, seeds: dict | None = None,
                 every: int | None = None) -> dict:
    """One fuzz campaign on the chip (bus-fuzzer.md §4, demo step 13): emu/fuzz/onchip.py's looping
    image, engine 0 the fuzzer and engine 1 the device under LOOPBACK, the unit set up as stage 1
    sets it (one all-zero seed; `baseline`: that seed in all 32 slots, pinned, so the unit never
    learns; or `seeds`, slot -> (data, energy, pinned)). Then the unit against the model's run of
    the same campaign (fz_compare). `every`: run it in chunks of that many iterations, the unit
    carrying on from one to the next, and compare the whole unit after each, which gives the
    coverage curve (`curve`: iteration, coverage, corpus slots, findings) as the chip measured it.
    Returns what it saw; stops at the first chunk that differs."""
    from emu.fuzz import onchip
    from emu.fuzz.devices import DEVICES
    from emu.isa import Role
    dev = DEVICES[device]()
    cfg = onchip.config(dev, seed)
    seeds = seeds or onchip.zero_seeds(dev, pinned=baseline)
    if device not in _ORACLES:
        _ORACLES[device] = onchip.Oracle(dev)
    oracle = _ORACLES[device]
    every = every or iters
    chunks = [every] * (iters // every) + ([iters % every] if iters % every else [])
    images = {n: onchip.compile_loop(dev, n) for n in set(chunks)}
    chip.write(SOFT_RESET, [0b11])
    fz_setup(chip, cfg, seeds)
    found, curve, diffs, unit, secs = [], [], [], None, 0.0
    clk = 0 if max(chunks) <= 8_000 else None   # NOW is 24 bits: 2^24 clk is ~10K iterations
    for n in chunks:
        chip.write(SOFT_RESET, [0b11])      # both engines from pc 0; the unit carries on
        chip.load(images[n])
        chip.set_role(0, Role.P0)
        chip.set_role(1, Role.P1)
        chip.write(PIN_CTRL, [0b10])
        t0 = time.time()
        chip.run(0b11)
        for _ in range(polls):   # polls, not time: fpga/sim takes no simulated time to sleep
            if chip.status(0)["halted"] or time.time() - t0 > wait:
                break
        secs += time.time() - t0
        halted = chip.status(0)["halted"]
        if clk is not None and halted:
            clk += chip.now(0)   # engine 0's clks from RUN to its HALT, frozen there
        chip.run(0)
        unit = onchip.run(oracle, n, cfg, seeds, unit=unit,
                          on_iter=lambda it, u, msg, seen: found or not dev.reached(msg) or found.append(it))
        diffs = [] if halted else [f"engine 0 still running after {time.time() - t0:.0f} s"]
        diffs += [f"after iteration {unit.stats.iterations}: {d}" for d in fz_compare(chip, unit)]
        curve.append((unit.stats.iterations, unit.coverage, len(unit.corpus()), unit.findings_count))
        if diffs:
            break
    corpus = chip_corpus(chip)
    chip.run(0)
    chip.write(PIN_CTRL, [0b00])
    planted = {k: m for k, m in corpus.items() if dev.reached(m)}
    return {"device": device, "seed": seed, "baseline": baseline, "iters": iters, "secs": secs, "clk": clk,
            "diffs": diffs, "found": found[0] if found else None, "planted": planted,
            "coverage": unit.coverage, "saves": unit.stats.saves, "hangs": unit.stats.hangs,
            "findings": unit.findings_count, "curve": curve}


def layer_campaign(chip: Chip, device: str = "unlock", iters: int = 30_000, seed: int = CAMPAIGN_SEEDS[0],
                   baseline: bool = False, every: int | None = None) -> dict:
    """Demo step 13 on the chip: one fuzz campaign against a device with a planted behaviour
    (emu/fuzz/devices.py), its unit checked against the model after the run (corpus, bitmap,
    findings, LFSR, staged message, status), and whether the corpus on the chip holds a message
    that reaches the planted state."""
    r = campaign_run(chip, device, iters, seed, baseline, every=every)
    what = "baseline (every slot pinned)" if baseline else "learning"
    if every:
        print("     iteration  coverage  corpus  findings   (the chip, each matching the model)")
        for it, cov, slots, nf in r["curve"]:
            print(f"     {it:9}  {cov:8}  {slots:6}  {nf:8}")
    print(f"     {device}, seed {seed:#06x}, {what}: {iters} iterations on the chip in {r['secs']:.2f} s"
          " (host polling included)")
    if r["clk"]:
        print(f"     engine 0's NOW at each HALT, summed: {r['clk']:,} clk, {r['clk'] / iters:.0f} a iteration; "
              f"{iters * 40e6 / r['clk']:,.0f} iterations a second at 40 MHz")
    check("the fuzz unit against the model's run (what differs)", r["diffs"], [])
    print(f"     coverage {r['coverage']} fingerprints, {r['findings']} findings, {r['saves']} saves, "
          f"{r['hangs']} hangs; the planted behaviour first reached at iteration {r['found']}")
    if r["planted"]:
        k, m = next(iter(r["planted"].items()))
        print(f"ok   the corpus on the chip reaches it: slot {k}, {m.hex(' ')}")
    else:
        print(f"     no corpus slot on the chip reaches it")
    return r


def campaign_external(chip: Chip, device: str, iters: int, seed: int, baseline: bool = False,
                      every: int | None = None, wait: float = 300.0, seeds: dict | None = None,
                      polls: int = 1_000_000) -> dict:
    """Demo step 13 against real firmware: the campaign's looping image with the device outside
    the chip (onchip.build(external=True): SCK 1 MHz, a 1 ms RDY timeout), engine 0 alone on Pmod JB
    (SCK JB1, MOSI JB2, MISO JB3, CS JB4, RDY JB7), the device fpga/arduino/fuzz_target playing
    `device`. No model to compare with: what the chip found is read from it, chunk by chunk
    (`every`): the bitmap's coverage, the corpus, the findings, and which corpus slots reach the
    planted state by emu/fuzz/devices.py's own state machine, which the sketch copies."""
    from emu.fuzz import onchip
    from emu.fuzz.devices import DEVICES
    from emu.fuzz.unit import FuzzUnit
    from emu.isa import Role
    dev = DEVICES[device]()
    cfg = onchip.config(dev, seed)
    seeds = seeds or onchip.zero_seeds(dev, pinned=baseline)
    bits = FuzzUnit(cfg).bitmap_bits
    every = every or iters
    chunks = [every] * (iters // every) + ([iters % every] if iters % every else [])
    images = {n: onchip.compile_loop(dev, n, external=True) for n in set(chunks)}
    chip.write(SOFT_RESET, [0b11])
    fz_setup(chip, cfg, seeds)
    done, curve, secs, halted = 0, [], 0.0, 1
    for n in chunks:
        chip.write(SOFT_RESET, [0b11])
        chip.load(images[n])
        chip.set_role(0, Role.P0)
        chip.write(PIN_CTRL, [0b00])
        t0 = time.time()
        chip.run(0b01)
        for _ in range(polls):   # polls, not time: fpga/sim takes no simulated time to sleep
            if chip.status(0)["halted"] or time.time() - t0 > wait:
                break
        secs += time.time() - t0
        halted = chip.status(0)["halted"]
        chip.run(0)
        if not halted:
            break
        done += n
        fz_wait_idle(chip)
        cov = sum(bin(b).count("1") for b in chip.read(COL2 + 4 * BM_BASE, bits // 8))
        nf = chip.read(FZ + FINDINGS_COUNT, 2)
        curve.append((done, cov, len(chip_corpus(chip)), nf[0] | nf[1] << 8))
    corpus = chip_corpus(chip)
    kb = bytes(chip.read(COL2 + 4 * K_BASE, NSLOTS))
    return {"device": device, "seed": seed, "baseline": baseline, "iters": done, "secs": secs,
            "halted": bool(halted), "curve": curve, "corpus": corpus,
            "pinned": {k for k in corpus if kb[k] & 0x10},
            "planted": {k: m for k, m in corpus.items() if dev.reached(m)}}


def layer_campaign_external(chip: Chip, device: str = "unlock", iters: int = 30_000,
                            seed: int = CAMPAIGN_SEEDS[0], baseline: bool = False, every: int | None = 1000) -> dict:
    """Demo step 13 with the chip fuzzing a microcontroller (fpga/arduino/fuzz_target, set to the
    same `device`): the coverage curve and the corpus the chip built, and whether it holds a
    message that reaches the planted behaviour (a hang input is saved pinned)."""
    r = campaign_external(chip, device, iters, seed, baseline, every)
    what = "baseline (every slot pinned)" if baseline else "learning"
    print(f"     {device} on the microcontroller, seed {seed:#06x}, {what}: {r['iters']} iterations in {r['secs']:.1f} s")
    print("     iteration  coverage  corpus  findings")
    for it, cov, slots, nf in r["curve"]:
        print(f"     {it:9}  {cov:8}  {slots:6}  {nf:8}")
    check("engine 0 finished every iteration", r["halted"], True)
    # with no device (or a dead one) every iteration is one finding, its RDY timeout's hang; a
    # hang aborts before fz.end, so a live device's iterations can't all be findings
    nf = r["curve"][-1][3] if r["curve"] else 0
    check("the device answered: not every iteration a hang", r["iters"] > 0 and nf == r["iters"] & 0xFFFF, False)
    for k, m in sorted(r["corpus"].items()):
        # the baseline pins every seed slot and never saves, so its pins aren't hangs
        hang = k in r["pinned"] and not baseline
        tags = [t for t, on in (("pinned: a hang", hang), ("reaches the planted state", k in r["planted"])) if on]
        print(f"     slot {k:2}: {m.hex(' ')}" + (f"   <- {', '.join(tags)}" if tags else ""))
    print(("ok   the chip found it: " if r["planted"] else "     not found: ")
          + f"{len(r['planted'])} corpus slot(s) reach {device}'s planted behaviour")
    return r


def layer_campaign_table(chip: Chip, iters: int = 30_000, devices=None, seeds=CAMPAIGN_SEEDS) -> list[dict]:
    """bus-fuzzer.md §7.3's table, run on the chip: per device and seed, learning against the
    baseline. A cell is the iteration the planted behaviour was first reached (- if not), then the
    coverage. Every run is also checked against the model, as layer_campaign checks one."""
    from emu.fuzz.devices import DEVICES
    rows = []
    for device in devices or DEVICES:
        for baseline in (False, True):
            cells = []
            for seed in seeds:
                r = campaign_run(chip, device, iters, seed, baseline)
                check(f"{device} {seed:#06x} {'baseline' if baseline else 'learning'}: what differs from the model",
                      r["diffs"], [])
                cells.append(r)
                rows.append(r)
            hit = sum(c["found"] is not None for c in cells)
            print(f"| {device}, {'baseline' if baseline else 'learning'} | "
                  + " | ".join(f"{c['found'] if c['found'] is not None else '–'} / {c['coverage']}" for c in cells)
                  + f" | {hit}/{len(cells)} |")
    return rows


# The device layers check the values that fpga/arduino/jsasic_peer sends (fpga/sim's device models
# send the same; host/test_peer.py checks them against the sketch), not only how many came: on SPI
# and I2C the chip's profiles are unbounded and carry no CHK, so a slipped bit shows only as a wrong
# value. `expect=PEER` is that; None skips it, for a real device (`--any`).
PEER = "peer"
PEER_JEDEC = (0xEF, 0x40, 0x18)              # spi-flash: a W25Q128's ID
PEER_WRITE = (0x12, 0x34)                    # i2c-ctl-write's bytes to 0x5A
PEER_READ_REG = 0x0F                         # i2c-ctl-read's register
PEER_SPI_FRAME = (0x9F, 0x01, 0x80, 0x7E)    # spi-ctl's MOSI
PEER_MONITOR = {"uart": (0x4A, 0x53, 0x00, 0xFF),            # monitor-uart: what uart-rx gets
                "spi": (0xFF9F, 0xEF00, 0x4000, 0x1800),     # monitor-spi: a JEDEC ID read, (MISO << 8) | MOSI
                "i2c": (0x10, 0xD3, 0xD2)}                   # monitor-i2c: register 10 of the EEPROM at 0x50


def peer_eeprom(reg: int, n: int) -> list[int]:
    """The peer's I2C EEPROM at 0x50 (i2c-eeprom), as fpga/sim's: byte i is C3 xor i, 64 bytes."""
    return [0xC3 ^ ((reg + k) & 63) for k in range(n)]


def check_values(what: str, got, expect) -> None:
    if expect is not None:
        check(what, list(got), list(expect))


def layer_i2c_read(chip: Chip, addr: int = 0x50, reg: int = 0x00, n: int = 1, wait: float = 2.0,
                   expect=PEER) -> list[int]:
    """The library I2C register read (100 kHz at 40 MHz) as the controller on engine 0: SDA is IO0
    (JB pin 1) and SCL is IO1 (JB pin 2), open drain, with 2.2-4.7 kOhm pull-ups to 3.3 V (most
    sensor breakouts have them; the FPGA's own are too weak). Reads `n` (1-4) bytes from register
    `reg` of the device at 7-bit address `addr`: an EEPROM (0x50) gives its data, a sensor its
    WHO_AM_I (demo step 8). NACK (0x100) means no device answered that address. Returns the bytes."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    from emu.protocols.i2c_reg import NACK
    load_fresh(chip, compile_desc(get("i2c_reg").build(half_cycles=200, data_bytes=n)))
    chip.set_role(0, Role.P0)
    chip.run(0b01)
    chip.tx_push(0, [addr << 1, reg, addr << 1 | 1])
    words = wait_rx(chip, n, wait, done=lambda w: NACK in w)
    settle(chip)
    print(f"     device 0x{addr:02X}, register 0x{reg:02X}: {[hex(w) for w in words]}")
    check("violations", chip.status(0)["viol"], 0)
    check("the device ACKed", NACK not in words, True)
    check("bytes read", len(words), n)
    check_values("the bytes read", words[:n], peer_eeprom(reg, n) if expect == PEER else expect)
    return words


def layer_spi_jedec(chip: Chip, wait: float = 2.0, expect=PEER) -> list[int]:
    """The library SPI (mode 0, 1 MHz at 40 MHz) as the controller on engine 0: CS is IO0 (JB pin 1),
    SCK IO1 (pin 2), MOSI IO2 (pin 3), MISO IO3 (pin 4). Sends an SPI flash's JEDEC ID command
    (0x9F) and reads three bytes: manufacturer, memory type, capacity (demo step 10). Each RX
    word is (MISO << 8) | MOSI. Returns the three ID bytes."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("spi").build(half_cycles=20, words=4)))
    chip.set_role(0, Role.P0)
    chip.run(0b01)
    chip.tx_stream(0, [0, 0x9F, 0, 0, 0])   # the frame token, the command, three dummy bytes
    words = wait_rx(chip, 4, wait)
    ident = [w >> 8 for w in words[1:4]]
    print(f"     JEDEC ID: {' '.join(f'{b:02X}' for b in ident)} (manufacturer, type, capacity)")
    check("violations", chip.status(0)["viol"], 0)
    check("bytes read", len(words), 4)
    # not 00 or FF (nothing answered), nor 9F (the command echoed back: a reply written too late)
    check("a manufacturer answered (not 00, FF or 9F)", ident[0] not in (0x00, 0xFF, 0x9F), True)
    check_values("the ID", ident, PEER_JEDEC if expect == PEER else expect)
    return ident


I2C_TARGET_VALUES = (0x68, 0xA5)           # what i2c-target-read serves (0x68: a common WHO_AM_I)


def layer_i2c_target(chip: Chip, addr: int = 0x5A, n: int = 2, wait: float = 10.0, expect=PEER) -> list[int]:
    """F5, the chip as an I2C target: the library I2C write's target (100 kHz at 40 MHz) on engine 0
    at 7-bit address `addr`, SDA IO0 (JB pin 1) and SCL IO1 (pin 2), open drain, with 2.2-4.7 kOhm
    pull-ups to 3.3 V. Have the microcontroller write `n` (1-4) bytes to `addr`: the chip ACKs, and
    the bytes arrive in RX. Returns them."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("i2c").build(half_cycles=200, data_bytes=n, address=addr)))
    chip.set_role(0, Role.P1)
    chip.run(0b01)
    print(f"     waiting {wait:.0f} s for the microcontroller to write {n} bytes to 0x{addr:02X}...")
    words = wait_rx(chip, n, wait)
    settle(chip)
    print(f"     received {[hex(w) for w in words]}")
    check("violations", chip.status(0)["viol"], 0)
    check("bytes received", len(words), n)
    check_values("the bytes written", words[:n], PEER_WRITE[:n] if expect == PEER else expect)
    return words


def layer_i2c_target_read(chip: Chip, addr: int = 0x5A, wait: float = 10.0, expect=PEER) -> int:
    """F5, the chip as an I2C target that serves a register read: the library I2C register read's
    target (100 kHz at 40 MHz) on engine 0 at `addr`, pins as `i2c-target`. Have the
    microcontroller read 2 bytes from any register of `addr` with a repeated START: it should get
    I2C_TARGET_VALUES (0x68, 0xA5). The chip never stretches SCL (isa §4.3). The register number arrives in RX;
    returns it."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("i2c_reg").build(half_cycles=200, data_bytes=len(I2C_TARGET_VALUES),
                                                address=addr, values=I2C_TARGET_VALUES)))
    chip.set_role(0, Role.P1)
    chip.run(0b01)
    print(f"     waiting {wait:.0f} s for the microcontroller to read {len(I2C_TARGET_VALUES)} bytes "
          f"from 0x{addr:02X}; it should get {[hex(v) for v in I2C_TARGET_VALUES]}...")
    words = wait_rx(chip, 1, wait)
    settle(chip)
    print(f"     register {[hex(w) for w in words]}")
    check("violations", chip.status(0)["viol"], 0)
    check("a register number arrived", len(words), 1)
    check_values("the register", words[:1], [PEER_READ_REG] if expect == PEER else expect)
    return words[0]


SPI_TARGET_REPLY = (0x5E, 0xA5, 0x3C, 0x81)   # what spi-target answers on MISO


def layer_spi_target(chip: Chip, wait: float = 10.0, expect=PEER) -> list[int]:
    """F7, the chip as an SPI peripheral: the library SPI (mode 0) on engine 0, CS IO0 (JB pin 1),
    SCK IO1 (pin 2), MOSI IO2 (pin 3), MISO IO3 (pin 4), MISO driven only while CS is low. Have the
    microcontroller, as the controller at 1 MHz or slower, send one 4-byte frame: the chip answers
    SPI_TARGET_REPLY (5E A5 3C 81) on MISO, and the MOSI bytes arrive in RX. Returns them. The
    microcontroller's printout shows whether MISO reached it."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    load_fresh(chip, compile_desc(get("spi").build(half_cycles=20, words=len(SPI_TARGET_REPLY))))
    chip.set_role(0, Role.P1)
    chip.tx_push(0, list(SPI_TARGET_REPLY))
    chip.run(0b01)
    print(f"     waiting {wait:.0f} s for a 4-byte frame from the microcontroller...")
    words = wait_rx(chip, len(SPI_TARGET_REPLY), wait)
    settle(chip)
    print(f"     MOSI {[hex(w & 0xFF) for w in words]}, MISO as sent {[hex(w >> 8) for w in words]}")
    check("violations", chip.status(0)["viol"], 0)
    check("bytes received", len(words), len(SPI_TARGET_REPLY))
    # the RX word's MISO is the chip's own readback, its TX word whatever the wire did (isa §4.3):
    # the microcontroller's printout is what checks the wire
    check("MISO words the chip sent", [w >> 8 for w in words], list(SPI_TARGET_REPLY))
    check_values("the MOSI bytes", [w & 0xFF for w in words], PEER_SPI_FRAME if expect == PEER else expect)
    return [w & 0xFF for w in words]


# F8: what the chip monitors, as (library protocol, build parameters, the link, words per transaction)
MONITOR_LINKS = {
    "uart": ("uart", dict(bit_cycles=347), "UART 115200 8N1 on IO0 (JB pin 1)", 4),
    "spi": ("spi", dict(half_cycles=20, words=4),
            "SPI mode 0, 1 MHz, 4-byte frames: CS IO0, SCK IO1, MOSI IO2, MISO IO3 (JB pins 1-4)", 4),
    "i2c": ("i2c_reg", dict(half_cycles=200, data_bytes=2),
            "an I2C register read of 2 bytes at 100 kHz: SDA IO0, SCL IO1 (JB pins 1, 2)", 3),
}


def layer_monitor(chip: Chip, link: str = "uart", n: int | None = None, wait: float = 10.0,
                  expect=PEER) -> list[int]:
    """F8, the chip as a monitor (MON) on engine 0: it follows a link between two other devices
    (MONITOR_LINKS) without driving it, and pushes what it sees into RX: UART bytes; SPI
    (MISO << 8) | MOSI per byte; I2C the register number, then the bytes read. The first `n`
    words (default one transaction's: 4, 4, 3) must be the Arduino peer's (PEER_MONITOR), or
    `expect`'s; None skips that, for a link between real devices. Returns them."""
    from emu.compiler import compile_desc
    from emu.isa import Role
    from emu.protocols import get
    name, params, what, per = MONITOR_LINKS[link]
    n = n or per
    load_fresh(chip, compile_desc(get(name).build(**params)))
    chip.set_role(0, Role.MON)
    chip.run(0b01)
    print(f"     monitoring {what}: waiting {wait:.0f} s for {n} words...")
    words = wait_rx(chip, n, wait)
    settle(chip)
    print(f"     saw {[hex(w) for w in words]}")
    check("violations", chip.status(0)["viol"], 0)
    check("words seen", len(words), n)
    want = PEER_MONITOR[link] if expect == PEER else expect
    check_values("the words sent", words[:n], None if want is None else list(want)[:n])
    return words



DBG_HALT, MEM2_MODE, CAP_CTRL, CAP_COUNT, CAP_LOST = 0x08, 0x0A, 0x10, 0x12, 0x14
RESUME_CLK = 2   # a DBG_HALT resume refetches the stopped word: one fetch slot (architecture §5)
CAPTURE_CASES = (("i2c_reg", 1), ("uart", 1))   # library case, the engine captured (the follower)


def capture_run(chip: Chip, case: str, engine: int) -> list[str]:
    """A LOOPBACK library run (both_run) with the capture writer on `engine` (MEM2_MODE 1,
    CAP_CTRL enable), then column 2's records and CAP_LOST against the model's (emu/capture.py).
    The first record's Δt counts from the CAP_CTRL write, before the image goes in, so it isn't
    checked, nor the TIME_EXT records that carry it when it is 4096 clk or more."""
    from emu.capture import T_TIME_EXT, parse, records, same
    from emu.isa import Role
    img, roles, words, t = library_case(case, Role.P0)
    want, want_lost = records(t, engine, img, roles[engine])
    diffs = both_run(chip, img, roles, words, t, before_load=lambda c: (
        c.write(MEM2_MODE, [1]), c.write(CAP_CTRL, [1 | engine << 1])))
    chip.write(CAP_CTRL, [0])
    b = chip.read(CAP_COUNT, 2)
    n = b[0] | b[1] << 8
    raw = bytes(chip.read(COL2, 4 * n)) if n else b""
    got = parse(int.from_bytes(raw[4 * i:4 * i + 4], "little") for i in range(n))
    while got and got[0][0] == T_TIME_EXT:
        got.pop(0)
    b = chip.read(CAP_LOST, 2)
    lost = b[0] | b[1] << 8
    chip.write(MEM2_MODE, [0])
    if not same(got, want) or lost != want_lost:
        diffs.append(f"engine {engine}'s records (CAP_LOST {lost}): {got}, the model's (CAP_LOST {want_lost}): {want}")
    return diffs


def count_image(iters: int, delay: int = 1000):
    """F10's DBG_HALT program: r1 counts `iters` rounds of a RAW DELAY, then HALT."""
    from emu.compiler import compile_desc
    from emu.desc import Description
    d = Description("count", parties=("a", "b"))
    d.li("r1", 0)
    d.label("loop")
    d.raw_delay(delay)
    d.alu("add", "r1", "r1", 1)
    d.alu("ne", "r3", "r1", iters)
    d.br("loop", "nz", "r3")
    d.halt()
    return compile_desc(d)


def debug_halt_run(chip: Chip, iters: int = 2000) -> list[str]:
    """DBG_HALT and readback (architecture §5; decisions 12-02): engine 0 runs count_image; the
    host sets DBG_HALT mid-run. The engine must read halted and not running at a PC inside the
    loop, with r0-r7, PC and NOW the same on a second read (its time is frozen); then DBG_HALT
    clears, and the run must end as the model's: r0-r7, and NOW at HALT, which the pause moves by
    exactly RESUME_CLK (time freezes while halted; the resume's refetch of the stopped word takes
    one fetch slot, architecture §5). Returns what differs."""
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    img = count_image(iters)
    t = System([EngineSpec(img, Role.P0)]).run(10 * 1000 * iters + 10_000)
    et = t.engines[0]
    load_fresh(chip, img)
    chip.set_role(0, Role.P0)
    chip.run(0b01)
    chip.write(DBG_HALT, [0b01])
    diffs = []
    st = chip.status(0)
    for _ in range(100):
        if st["halted"]:
            break
        st = chip.status(0)
    first = (st, chip.regs(0), chip.now(0))
    if first[1][1] >= iters:
        diffs.append(f"the run ended before DBG_HALT landed (r1 {first[1][1]}): raise iters")
    second = (chip.status(0), chip.regs(0), chip.now(0))
    if not (st["halted"] and not st["running"]):
        diffs.append(f"under DBG_HALT: {st}")
    if first != second:
        diffs.append(f"a DBG_HALT engine moved: {first}, then {second}")
    print(f"     DBG_HALT landed at pc {st['pc']}, r1 {first[1][1]} of {iters}, NOW {first[2]}; "
          "the same on a second read")
    chip.write(DBG_HALT, [0b00])
    for _ in range(10_000):
        if chip.status(0)["halted"] and chip.regs(0)[1] == iters:
            break
    got = {"r0-r7": chip.regs(0), "NOW at HALT": chip.now(0), "VIOL": chip.status(0)["viol"]}
    want = {"r0-r7": list(et.regs), "NOW at HALT": et.halt_cycle + RESUME_CLK, "VIOL": 0}
    diffs += [f"after resuming, {k}: {got[k]!r}, the model {want[k]!r}" for k in want if got[k] != want[k]]
    chip.run(0)
    return diffs


def layer_debug(chip: Chip, iters: int = 2000) -> None:
    """F10 (architecture §5's debug, Core): the capture log on LOOPBACK runs, each record against
    the model's (an I2C register read, engine 1 the target: BUS, DATA and MEAS records; a UART
    frame), then DBG_HALT and readback on a running engine (debug_halt_run)."""
    for case, engine in CAPTURE_CASES:
        check(f"capture of {case}, engine {engine}: what differs from the model", capture_run(chip, case, engine), [])
    check("DBG_HALT, readback, resume: what differs from the model", debug_halt_run(chip, iters), [])


MEASURE_TOL_PPM = 20_000   # the description's tolerance: 2 %, plus MEASURE_SLACK cycles
MEASURE_SLACK = 2
PEER_LAG_CLK = 80   # 2 us: how late the Arduino peer's latency answers may be, past 2 % + MEASURE_SLACK.
#     On the board (12-15) it answered 0.9-1.6 us late (its poll's exit and CS write, past LATENCY_FIX), and its
#     poll of SCK, about 6 of its cycles a pass, adds up to 0.4 us more: 2049-2051 clk for 50 us, 3 of 300 runs
#     over 2 % + 2 clk. The chip's MEAS is exact in co-sim and in `measure-loop`; this is the peer's error


RX_DEPTH = 8   # RX FIFO words per engine (architecture §1)


def measure_image(batch: int = RX_DEPTH):
    """F9's program: engine 0 (the meter) follows a pulse source on IO0 (JB pin 1, idle low):
    each rise, then the fall with COND MEAS (isa §4.2), m = the high time in clk, pushed to RX;
    `batch` pulses, then HALT. Never more than RX holds, so RX can't overflow however slowly the
    host pops: on the board a host read takes up to 16 ms (the USB serial chip's latency timer),
    and a meter that ran on overflowed RX on pulses 4 ms apart (12-13). The model measures 2 clk
    and up exactly; MEAS saturates at 0xFFFF (1.64 ms at 40 MHz)."""
    from emu.compiler import compile_desc
    from emu.desc import Description
    from emu.isa import INF
    assert 1 <= batch <= RX_DEPTH
    d = Description("measure", parties=("meter", "src"), tolerance_ppm=MEASURE_TOL_PPM)
    p = d.line("p", owner="src", idle=0)
    w = d.profile("WIDTH", nom=40, min=0, max=INF)
    d.li("r2", batch)             # also T5-startup: not watching an idle-0 line at instruction 0
    d.label("loop")
    d.cond("rise", p, owner="src", prof=w)
    d.cond("fall", p, owner="src", prof=w, meas="r1")
    with d.only("meter"):
        d.push("r1")
    d.alu("sub", "r2", "r2", 1)
    d.br("loop", cond="nz", reg="r2")
    d.halt()
    return compile_desc(d)


def run_meter(chip: Chip, image, n: int, batch: int, wait: float) -> list[int]:
    """F9's meters: `image` on engine 0 as P0 measures `batch` and halts; the host pops them and
    runs it again (RUN 0 -> 1, also after a HALT: architecture §4) until it has `n` words, or
    `wait` seconds pass. Returns the first `n`."""
    from emu.isa import Role
    load_fresh(chip, image)
    chip.set_role(0, Role.P0)
    words: list[int] = []
    t0 = time.time()
    while len(words) < n and time.time() - t0 < wait:
        chip.run(0b00)
        chip.run(0b01)
        words += wait_rx(chip, batch, wait - (time.time() - t0))
    words = words[:n]
    settle(chip)
    return words


def check_measured(chip: Chip, words: list[int], n: int, want_us, what: str, late: int = 0) -> None:
    """No violations, `n` words, and each within 2 % plus MEASURE_SLACK clk of one of `want_us`
    (any order, repeating; None: any), or up to `late` clk more above it."""
    check("violations", chip.status(0)["viol"], 0)
    check(f"{what} measured", len(words), n)
    if want_us:
        want = [round(40 * u) for u in want_us]
        tol = [x * MEASURE_TOL_PPM // 1_000_000 + MEASURE_SLACK for x in want]
        off = [w for w in words if not any(-t <= w - x <= t + late for x, t in zip(want, tol))]
        more = f" (+{late} clk late)" if late else ""
        check(f"{what} within 2 % + {MEASURE_SLACK} clk{more} of {list(want_us)} us", off, [])


def layer_measure(chip: Chip, n: int = 3, widths_us=None, wait: float = 10.0) -> list[int]:
    """F9 (MEASURE L1, demo step 12): the high time of `n` pulses on JB pin 1, measured by the
    chip in 25 ns cycles (COND MEAS). `widths_us`: the widths the source makes, in any order and
    repeating; each measurement must match one within 2 % plus 2 cycles. The meter measures up
    to RX_DEPTH pulses a run and halts (run_meter). Returns the cycles."""
    batch = min(n, RX_DEPTH)
    print(f"     measuring {n} pulses on JB pin 1, {batch} a run: waiting {wait:.0f} s...")
    words = run_meter(chip, measure_image(batch), n, batch, wait)
    print("     high times: " + ", ".join(f"{w} clk = {w / 40:.3f} us" for w in words))
    check_measured(chip, words, n, widths_us, "pulses")
    return words


LATENCY_US = (50, 200, 1000)   # the Arduino peer's latency mode answers after these, in turn
LATENCY_GAP = 4000             # clk from an answer's fall to the next request: the device's time to wait again


def latency_image(batch: int = RX_DEPTH):
    """F9's response latency: engine 0 (the meter) raises a request on IO1 (JB pin 2) and a
    device answers with a rise on IO0 (JB pin 1); the follow COND RISE's MEAS (isa §4.2) is the
    latency from the request in clk, pushed to RX. Then the meter lowers its request and waits for
    the answer to fall. A first request isn't timed, since the device may not be waiting for it
    yet; then `batch` are, then HALT, as measure_image."""
    from emu.compiler import compile_desc
    from emu.desc import Description
    from emu.isa import INF
    assert 1 <= batch <= RX_DEPTH
    d = Description("latency", parties=("meter", "dev"), tolerance_ppm=MEASURE_TOL_PPM)
    ans = d.line("ans", owner="dev", idle=0)
    req = d.line("req", owner="meter", idle=0)
    gap = d.profile("GAP", nom=LATENCY_GAP, min=0, max=INF)
    lat = d.profile("LAT", nom=40, min=0, max=INF)
    d.li("r2", batch)             # also T5-startup: not watching an idle-0 line at instruction 0

    def request(meas):
        d.cond("rise", req, owner="meter", prof=gap)
        d.cond("rise", ans, owner="dev", prof=lat, **({"meas": "r1"} if meas else {}))
        if meas:
            with d.only("meter"):
                d.push("r1")
        d.cond("fall", req, owner="meter", prof=gap)
        d.cond("fall", ans, owner="dev", prof=gap)
    request(False)
    d.label("loop")
    request(True)
    d.alu("sub", "r2", "r2", 1)
    d.br("loop", cond="nz", reg="r2")
    d.halt()
    return compile_desc(d)


def layer_measure_latency(chip: Chip, n: int = 3, lats_us=LATENCY_US, wait: float = 10.0) -> list[int]:
    """F9 (MEASURE L1, demo step 12), response latency: engine 0 requests on JB pin 2 and times
    a device's answer on JB pin 1 (the Arduino peer's `latency` mode), `n` times. Each must match
    one of `lats_us` within 2 % plus 2 cycles, or up to PEER_LAG_CLK later: the Arduino peer's own
    reaction and poll. Returns the cycles."""
    batch = min(n, RX_DEPTH)
    print(f"     timing {n} answers on JB pin 1 to requests on JB pin 2, {batch} a run: waiting {wait:.0f} s...")
    words = run_meter(chip, latency_image(batch), n, batch, wait)
    print("     latencies: " + ", ".join(f"{w} clk = {w / 40:.3f} us" for w in words))
    check_measured(chip, words, n, lats_us, "latencies", late=PEER_LAG_CLK)
    return words

MEASURE_LOOP_CLK = (3, 40, 400, 4000)   # the pulses' high times: 75 ns (the shortest T5-watch allows) to 100 us
MEASURE_LOOP_LAT = (40, 400)            # the response latencies, from the meter's request to the answer


def measure_loop_image(widths=MEASURE_LOOP_CLK, lats=MEASURE_LOOP_LAT):
    """F9 with no source on the board: one description in both roles under LOOPBACK. The src
    party owns line p and does its CONDs (a COND's owner drives its edge, isa §4.2), so it makes
    a pulse `w` clk high after a 200 clk gap; the meter follows the same CONDs, the fall with MEAS,
    and pushes each high time to RX. Then response latency: the meter raises its own line req, the
    src answers with p's rise `l` clk later (a width's profile), and the meter's MEAS on that rise
    is the latency from its request. The model gives every word exactly."""
    from emu.compiler import compile_desc
    from emu.desc import Description
    from emu.isa import INF
    d = Description("measure_loop", parties=("meter", "src"), tolerance_ppm=MEASURE_TOL_PPM)
    p = d.line("p", owner="src", idle=0)
    req = d.line("req", owner="meter", idle=0)
    gap = d.profile("GAP", nom=200, min=0, max=INF)
    highs = {w: d.profile(f"W{i}", nom=w, min=0, max=INF) for i, w in enumerate(widths)}
    d.nop()                       # T5-startup: not watching an idle-0 line at instruction 0
    for w in widths:
        d.cond("rise", p, owner="src", prof=gap)
        d.cond("fall", p, owner="src", prof=highs[w], meas="r1")
        with d.only("meter"):
            d.push("r1")
    for lat in lats:
        d.cond("rise", req, owner="meter", prof=gap)
        d.cond("rise", p, owner="src", prof=highs[lat], meas="r1")
        with d.only("meter"):
            d.push("r1")
        d.cond("fall", req, owner="meter", prof=gap)
        d.cond("fall", p, owner="src", prof=gap)
    d.halt()
    return compile_desc(d)


def layer_measure_loop(chip: Chip) -> None:
    """F9 (MEASURE L1) on the chip alone: measure_loop_image on both engines under LOOPBACK, each
    engine the meter in turn; what the host sees (both_run: RX, registers, NOW at HALT) against
    the model, so every high time and latency must be the model's to the clk, and the model's are
    the widths and latencies the src made."""
    from emu.isa import Role
    img = measure_loop_image()
    for meter in (0, 1):
        roles = (Role.P0, Role.P1) if meter == 0 else (Role.P1, Role.P0)
        case = two_engine_case(img, roles, [[], []])
        check(f"engine {meter} measuring engine {1 - meter}'s pulses: what differs from the model",
              both_run(chip, *case), [])
        got = list(case[3].engines[meter].rx)
        k = len(MEASURE_LOOP_CLK)
        if not QUIET:
            print(f"     high times: " + ", ".join(f"{w} clk" for w in got[:k]) +
                  "; response latencies: " + ", ".join(f"{w} clk" for w in got[k:]))
        check("the model's words are the widths and latencies", got, list(MEASURE_LOOP_CLK + MEASURE_LOOP_LAT))


LAYERS = {"id": layer_id, "gpio": layer_gpio, "sram": layer_sram, "engine": layer_engine,
          "loopback": layer_loopback, "uart-tx": layer_uart_tx, "uart-rx": layer_uart_rx, "i2c-read": layer_i2c_read,
          "spi-jedec": layer_spi_jedec, "i2c-target": layer_i2c_target,
          "i2c-target-read": layer_i2c_target_read, "spi-target": layer_spi_target, "monitor": layer_monitor,
          "measure": layer_measure, "measure-latency": layer_measure_latency,
          "measure-loop": layer_measure_loop, "debug": layer_debug,
          "library": layer_library, "random": layer_random,
          "fuzz": layer_fuzz, "campaign": layer_campaign, "campaign-table": layer_campaign_table,
          "campaign-external": layer_campaign_external}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True, help="the Basys 3's USB-UART, e.g. COM5")
    ap.add_argument("layer", choices=list(LAYERS) + ["all"])
    num = lambda x: int(x, 0)
    ap.add_argument("--addr", type=num, default=None,
                    help="i2c-read: the 7-bit device address (0x50); i2c-target, i2c-target-read: the chip's (0x5A)")
    ap.add_argument("--reg", type=num, default=0x00, help="i2c-read: the register")
    ap.add_argument("--n", type=int, default=None,
                    help="i2c-read: bytes to read (1-4, 1); i2c-target: bytes written (1-4, 2); monitor: words "
                         "(1-4, one transaction's); measure: pulses (3)")
    ap.add_argument("--link", choices=list(MONITOR_LINKS), default="uart", help="monitor: the link")
    ap.add_argument("--widths", default=None,
                    help="measure: the source's pulse widths in us, e.g. 10,100,1000; "
                         "measure-latency: the device's latencies (50,200,1000)")
    ap.add_argument("--repeat", type=int, default=1, help="run the layers this many times in a row")
    ap.add_argument("--any", action="store_true",
                    help="uart-rx, i2c-read, spi-jedec, i2c-target, i2c-target-read, spi-target, monitor: a real "
                         "device, so any values (by default each must be what fpga/arduino/jsasic_peer sends)")
    ap.add_argument("--programs", type=int, default=100, help="random: how many random programs")
    ap.add_argument("--seed", type=num, default=None,
                    help="random, fuzz: the first recipe seed; campaign: the LFSR seed (0xACE1)")
    ap.add_argument("--device", default="unlock",
                    help="campaign: unlock, leak, hang or magic (campaign-table runs every device, both ways)")
    ap.add_argument("--iters", type=int, default=30_000, help="campaign, campaign-table: iterations per run")
    ap.add_argument("--baseline", action="store_true", help="campaign: every slot pinned, so nothing is learnt")
    ap.add_argument("--every", type=int, default=None,
                    help="campaign: run in chunks this long, checking the unit and printing coverage after each")
    args = ap.parse_args()
    if args.n is not None and not (1 <= args.n <= (64 if args.layer.startswith("measure") else 4)):
        ap.error("--n: 1-4 (measure, measure-latency: 1-64)")
    chip = Chip.open(args.port)
    global QUIET
    for run in range(args.repeat):
        QUIET = run > 0
        if QUIET:
            print(f"\r--- run {run + 1} of {args.repeat}", end="", flush=True)
        for name in (["id", "gpio", "sram", "engine", "loopback", "library"] if args.layer == "all" else [args.layer]):
            if not QUIET:
                print(f"--- {name}")
            want = None if args.any else PEER   # the device layers: the Arduino peer's values, or any
            if name == "i2c-read":
                LAYERS[name](chip, 0x50 if args.addr is None else args.addr, args.reg, args.n or 1, expect=want)
            elif name == "i2c-target":
                LAYERS[name](chip, 0x5A if args.addr is None else args.addr, args.n or 2, expect=want)
            elif name == "i2c-target-read":
                LAYERS[name](chip, 0x5A if args.addr is None else args.addr, expect=want)
            elif name == "monitor":
                LAYERS[name](chip, args.link, args.n, expect=want)
            elif name in ("uart-rx", "spi-jedec", "spi-target"):
                LAYERS[name](chip, expect=want)
            elif name == "measure":
                LAYERS[name](chip, args.n or 3,
                             [float(x) for x in args.widths.split(",")] if args.widths else None)
            elif name == "measure-latency":
                LAYERS[name](chip, args.n or 3,
                             [float(x) for x in args.widths.split(",")] if args.widths else LATENCY_US)
            elif name == "random":
                LAYERS[name](chip, args.programs, RANDOM_SEED if args.seed is None else args.seed)
            elif name == "fuzz":
                LAYERS[name](chip, args.programs, FUZZ_SEED if args.seed is None else args.seed)
            elif name == "campaign":
                LAYERS[name](chip, args.device, args.iters,
                             CAMPAIGN_SEEDS[0] if args.seed is None else args.seed, args.baseline, args.every)
            elif name == "campaign-table":
                LAYERS[name](chip, args.iters)
            elif name == "campaign-external":
                LAYERS[name](chip, args.device, args.iters,
                             CAMPAIGN_SEEDS[0] if args.seed is None else args.seed, args.baseline, args.every or 1000)
            else:
                LAYERS[name](chip)
    print(("\n" if args.repeat > 1 else "") + f"all checks passed ({args.repeat} run{'s' * (args.repeat > 1)})")


if __name__ == "__main__":
    main()
