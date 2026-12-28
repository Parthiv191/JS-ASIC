"""Protocol library: each protocol is one Description that runs in every role.

`slack` is the window convention: an edge `nom` cycles after the last anchor may move by
2·d·nom between two clocks each off by d, plus one cycle of quantization.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ..compiler import compile_desc
from ..desc import Description
from ..isa import Role, U
from ..model.system import EngineSpec, Glitch, System, Trace


def slack(nom: int, tolerance_ppm: int) -> int:
    return math.ceil(2 * tolerance_ppm * nom / 1e6) + 1


BIG = 65534             # the longest bounded wait (INF is 0xFFFF)


def fold_parity(d: Description, rd: str, tmp: str, width: int) -> None:
    """rd := the XOR of rd's low `width` bits (up to 16), in bit 0; the bits above it are junk."""
    for shift in (8, 4, 2, 1):
        if shift < width:
            d.alu("shr", tmp, rd, shift)
            d.alu("xor", rd, rd, tmp)


def raw_delays(d: Description, cycles: int) -> None:
    """RAW DELAYs of `cycles` cycles in all, each at most 4094 (4095 rounds up to 4096)."""
    for k in range(0, cycles, 4094):
        d.raw_delay(min(4094, cycles - k))


def even_up(n: int) -> int:
    return n + (n & 1)


def exact_wait(d: Description, n: int, reg: str, label: str) -> None:
    """Exactly n cycles (n even): RAW DELAYs, or past four of them a counted loop on `reg`, whose
    DELAY of 4092 with its ALU and BR makes 4096 a turn."""
    if n > 4 * 4094:
        turns = (n - U) // 4096
        d.li(reg, turns)
        d.label(label)
        d.raw_delay(4092)
        d.alu("sub", reg, reg, 1)
        d.br(label, "nz", reg)
        n -= U + turns * 4096
    raw_delays(d, n)


def delay(d: Description, cycles: int) -> None:
    """Untimed delays of `cycles` cycles (rounded up to even, U = 2): from 4100 cycles a loop
    on r0 (label `gap`), counting its own instructions."""
    cycles += cycles & 1
    if cycles >= 2 + 4098:
        n = (cycles - 2) // 4098                                # li, then n x (DELAY, sub, br)
        cycles -= 2 + 4098 * n
        delay_loop(d, "r0", n)
    raw_delays(d, cycles)


def delay_loop(d: Description, reg: str, n: int) -> None:
    d.li(reg, n)
    d.label("gap")
    d.raw_delay(4094)
    d.alu("sub", reg, reg, 1)
    d.br("gap", cond="nz", reg=reg)


def gap_delay(d: Description, cycles: int, reg: str) -> None:
    """At least `cycles` cycles: the loop's own instructions (on `reg`) come on top."""
    if cycles >= 4094:
        delay_loop(d, reg, cycles // 4094)
    raw_delays(d, cycles % 4094)


def path_cycles(d: Description, i0: int, i1: int, who: str, skip=frozenset()) -> int:
    """Cycles `who` spends running steps i0..i1 straight through: U (2) an instruction, a RAW
    DELAY its n rounded up to even, and a ROLE_IF (2) for each role block, run or skipped (isa
    §4.0). Adjacent steps of one block share its ROLE_IF, as the compiler lays them out. The RAW
    DELAYs at the indices in `skip` are left out."""
    n, prev = 0, None
    for i, s in enumerate(d.steps[i0:i1], i0):
        if s.block is None:
            prev = None
            n += 2
            continue
        if s.block != prev:
            n += 2
        prev = s.block
        if who in s.block and i not in skip:
            n += s.args["n"] + (s.args["n"] & 1) if s.kind == "raw_delay" else 2
    return n


@dataclass(frozen=True)
class ProtocolSpec:
    name: str
    build: Callable[..., Description]
    defaults: dict
    space: dict[str, list]                          # every point compiles (tested)
    payload: Callable[..., dict[str, list[int]]]    # (rng, n, **build params) -> words per party
    # A protocol whose receivers poll in a loop of untimed instructions (Wiegand) never goes
    # quiescent: the shared tests run it `run_ticks` with `quick` over `defaults` instead
    quick: dict = field(default_factory=dict)
    run_ticks: int | None = None


def run_roles(desc: Description, perm, payload: dict[str, list[int]], clocks=None, phases=None,
              glitches: list[Glitch] | tuple = (), max_ticks: int = 500_000) -> Trace:
    """Run one compiled image on len(perm) engines; engine i takes role perm[i].

    A P0/P1 engine gets the host words of the party it plays; a monitor gets none.
    """
    image = compile_desc(desc)
    specs = [EngineSpec(image, r, clock=(clocks or {}).get(i, (1, 1)), phase=(phases or {}).get(i, 0))
             for i, r in enumerate(perm)]
    s = System(specs, glitches=glitches)
    for i, r in enumerate(perm):
        if r != Role.MON:
            s.host_push(i, payload.get(desc.parties[int(r)], []))
    return s.run(max_ticks)


from . import (  # noqa: E402  (they use the helpers above)
    cec, dali, dmx512, em4100, hd44780, i2c, i2c_reg, i2s, j1850, jtag, lin, mdio, microwire, midi, nec,
    onewire, ps2, quadrature, rc5, sbus, sent, servo, sirc, spdif, spi, spiflash, swd, uart, usb_ls, wiegand,
    ws2812,
)

PROTOCOLS: dict[str, ProtocolSpec] = {m.SPEC.name: m.SPEC for m in (
    uart, spi, i2c, i2c_reg, ps2, onewire, dmx512, lin, jtag, mdio, ws2812, hd44780, wiegand, nec, rc5, swd,
    microwire, dali, i2s, cec, j1850, spdif, midi, spiflash, quadrature, servo, em4100, sirc, sbus, sent,
    usb_ls,
)}


def get(name: str) -> ProtocolSpec:
    try:
        return PROTOCOLS[name]
    except KeyError:
        raise KeyError(f"unknown protocol {name!r}; known: {', '.join(sorted(PROTOCOLS))}") from None
