"""Random host activity during a run: where the reference model is silent.

Each case loads a random program (emu/gen) on both engines with LOOPBACK, starts them, and then
sends random host frames at random times: RUN stops and starts, DBG_HALT, SOFT_RESET, FIFO pushes
and pops, VIOL clears, register writes, mode switches and reads, and in a build with the Plus debug
commands (make's DBG) those too. There is no model for this, so the
oracle is the invariant checker in tb.v: a case fails if any invariant fired during it. The case
number is the seed; CHAOS=<n> sets how many run, CHAOS_FROM=<k> where they start."""

import os
import random
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import ClockCycles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "toolchain"))

from chip import (DBG, E_REG_DATA, E_REG_SEL, E_ROLE, E_RXDATA, E_TXDATA, E_VIOL, ENG0, GL, LOOPBACK, PIN_CTRL, RUN,
                  SOFT_RESET, Host, reset)

CASES = int(os.environ.get("CHAOS", "12"))
FIRST = int(os.environ.get("CHAOS_FROM", "0"))
ACTIONS = 48
DBG_HALT, DBG_STEP, MEM2_MODE, CAP_CTRL = 0x08, 0x09, 0x0A, 0x10
E_BREAK, E_EXEC = 0x10, 0x20


def image(k):
    """The first recipe from seed 1000 + 100 k that the compiler accepts, families in turn."""
    from emu.gen.check import FAMILIES, compile_recipe
    draw = FAMILIES[("lines", "i2c", "fz")[k % 3]]
    seed = 1000 + 100 * k
    while True:
        img, rejected = compile_recipe(draw(seed))
        if rejected is None:
            return seed, img
        seed += 1


def hits(dut):
    return int(dut.u_inv.total.value)


async def act(host, rng):
    """One random host frame. Returns its name for the failure message."""
    e = ENG0 + 0x100 * rng.randrange(2)
    kind = rng.choice(["run", "run", "halt", "halt", "reset", "push", "push", "pop", "pop", "viol", "reg",
                       "mem2", "cap", "read", "read"] + (["step", "step", "exec", "exec", "break"] if DBG else []))
    if kind == "run":
        v = rng.randrange(4)
        await host.write(RUN, [v])
        return f"RUN={v}"
    if kind == "halt":
        v = rng.randrange(4)
        await host.write(DBG_HALT, [v])
        return f"DBG_HALT={v}"
    if kind == "reset":
        v = rng.randrange(1, 4)
        await host.write(SOFT_RESET, [v])
        return f"SOFT_RESET={v}"
    if kind == "push":
        n = rng.randrange(1, 4)
        await host.write(e + E_TXDATA, [rng.randrange(256) for _ in range(2 * n)])
        return f"push {n}"
    if kind == "pop":
        n = rng.randrange(1, 5)   # odd counts leave a lone low byte
        await host.read(e + E_RXDATA, n)
        return f"pop {n} bytes"
    if kind == "viol":
        await host.write(e + E_VIOL, [rng.randrange(256), rng.randrange(256)])
        return "VIOL clear"
    if kind == "reg":
        await host.write(e + E_REG_SEL, [rng.randrange(8)])
        await host.write(e + E_REG_DATA, [rng.randrange(256), rng.randrange(256)])
        return "reg write"
    if kind == "mem2":
        v = rng.randrange(2)
        await host.write(MEM2_MODE, [v])
        return f"MEM2_MODE={v}"
    if kind == "cap":
        v = rng.randrange(4)
        await host.write(CAP_CTRL, [v])
        return f"CAP_CTRL={v}"
    if kind == "step":
        v = rng.randrange(1, 4)
        await host.write(DBG_STEP, [v])
        return f"DBG_STEP={v}"
    if kind == "exec":
        w = rng.randrange(16) << 27 | rng.getrandbits(27)   # any built or reserved opcode
        await host.write_words(e + E_EXEC, [w])
        return f"DBG_EXEC {w:#010x}"
    if kind == "break":
        pc = rng.randrange(48)
        await host.write(e + E_BREAK, [pc, rng.choice([0, 0x80, 0x80])])
        return f"BREAK_PC={pc}"
    a, n = rng.randrange(0x40), rng.randrange(1, 9)
    await host.read(e + a, n)
    return f"read {a:#x}+{n}"


@cocotb.test(skip=GL)
@cocotb.parametrize(k=list(range(FIRST, FIRST + CASES)))
async def test_chaos(dut, k):
    seed, img = image(k)
    rng = random.Random(k)
    await reset(dut)
    host = Host(dut)
    tables, program = img.host_writes()
    await host.write(RUN, [0])
    await host.write(*tables)
    await host.write(*program)
    await host.write(ENG0 + E_ROLE, [rng.randrange(3)])
    await host.write(ENG0 + 0x100 + E_ROLE, [rng.randrange(3)])
    await host.write(PIN_CTRL, [LOOPBACK])
    before = hits(dut)
    await host.write(RUN, [3])
    done = []
    for _ in range(ACTIONS):
        await ClockCycles(dut.clk, rng.randrange(1, 60))
        done.append(await act(host, rng))
        assert hits(dut) == before, (f"case {k} (recipe {seed}): an invariant fired after {done[-1]} "
                                     f"(action {len(done)}: {', '.join(done[-6:])}); grep the log for INV")
    await host.write(RUN, [0])
    await ClockCycles(dut.clk, 8)
    assert hits(dut) == before, f"case {k} (recipe {seed}): an invariant fired at the final stop"
