"""The campaign on the chip (bus-fuzzer.md §4, demo step 13): engine 0 fuzzes engine 1, both
running one looping image, with no host in the loop.

Stage 1 (`campaign.py`) runs each iteration on a fresh model `System`, the TX FIFO standing in
for `src = FZ`. Here the same devices run as the chip runs them:

- **The loop.** ctrl (engine 0, the fuzzer) runs `fz.next`, sends the staged bytes with
  `XFER src = FZ`, follows the device's RDY and replies (the auto-tokens), and runs `fz.end`; the
  device (engine 1) answers from its state table. ctrl counts `iters` iterations in r6 and
  halts; the device is left waiting for the next START.
- **The bus.** SPI with a ready line, as stage 1, under SELECT (isa §4.7): CS rising is a STOP,
  and every device step has ABORT, so a STOP mid-frame is a bus exit back to the frame start,
  where the device waits for the next START: the reset prefix of §4.
- **A hang.** A device state in `halt` makes the device stall (`Timing.hang` cycles) before RDY,
  past ctrl's RDY timeout: ctrl's bounded RDY wait (with ABORT) times out, a fatal abort while
  armed. At `abort_pc` ctrl waits out the stall and raises CS (a COND STOP); the device, waiting
  for SCK by then, bus-exits to `abort_pc`, where the STOP's flag completes its COND STOP at once.

`Oracle` runs one iteration of the image per distinct device `key` on the model (the fuzz unit
replaced by a probe that stages the given message and records what reaches the unit), and
`run` drives the model's `FuzzUnit` from it: the whole campaign at stage 1's speed. A test
checks it against the looping image run whole on the model, with the real unit attached.

`build(external=True)` is campaign-external's image: the device is a microcontroller outside the
chip (fpga/arduino/fuzz_target, the same state machines), so only engine 0 runs it, as ctrl, on
Pmod JB. Its SCK and RDY bound suit the microcontroller (`EXT_*`), and its dev party is a stub.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass

from ..compiler import compile_desc
from ..desc import Description
from ..image import Image
from ..isa import INF, Role
from ..model.system import EngineSpec, System
from ..protocols import slack
from .devices import DEVICES, H, LEAK_RDY_MAX, RDY_MAX, TableDevice
from .unit import ENERGY_MAX, SLOTS, FuzzConfig, FuzzUnit

ITER_REG = "r6"
HANG_MARGIN = 64        # the stall past ctrl's RDY timeout, and ctrl's wait past the stall
# A device outside the chip (fpga/arduino/fuzz_target): SCK 1 MHz, which an AVR in SPI peripheral
# mode takes with room (fosc/4 at most); a hang is no RDY within 1 ms; after one, ctrl raises CS
# 10 us on, which resets the device.
EXT_HALF = 20
EXT_RDY_MAX = 40_000
EXT_RECOVER = 400


@dataclass(frozen=True)
class Timing:
    rdy_nom: int
    rdy_max: int        # ctrl's RDY timeout (the profile's max)
    hang: int           # the stalled device's delay before RDY
    recover: int        # ctrl's wait at abort_pc before it raises CS
    half: int = H       # SCK's half period


def timing(dev: TableDevice, external: bool = False) -> Timing:
    if external:
        # RDY's nominal is a half period, as for the on-chip devices that answer at once; only
        # its bound matters to ctrl. No stall: a hang is the real device's, in the sketch.
        return Timing(EXT_HALF, EXT_RDY_MAX, 0, EXT_RECOVER, half=EXT_HALF)
    if dev.delay:
        nom, mx = H, LEAK_RDY_MAX
    else:
        nom = dev._rdy_nom()
        mx = RDY_MAX * nom
    hang = mx + HANG_MARGIN
    return Timing(nom, mx, hang, hang + HANG_MARGIN)


def build(dev: TableDevice, iters: int, ppm: int = 20000, external: bool = False) -> Description:
    """The looping campaign image for `dev`: `iters` iterations, then ctrl halts. `external`: the
    device is outside the chip (fpga/arduino/fuzz_target, on JB pins 1-4 and 7 as IO0-IO4), so
    only engine 0 runs the image: SCK 1 MHz, a 1 ms RDY timeout, and the dev party a stub that
    replies 0 (the real device's behaviour is the sketch's, the same state machines)."""
    if not 1 <= iters < 0xFFFF:
        raise ValueError("iters must be 1..65534 (r6 counts them)")
    if external and dev.length % 2:
        # the frame would end with RDY high, and ctrl's wait for its fall has no bound
        raise ValueError("an external device's length must be even")
    t = timing(dev, external)
    h = t.half
    d = Description(f"{dev.name}_loop", parties=("ctrl", "dev"), tolerance_ppm=ppm)
    sck = d.line("sck", owner="ctrl", idle=0)
    mosi = d.line("mosi", owner="ctrl", idle=0)
    miso = d.line("miso", owner="dev", idle=0)
    cs = d.line("cs", owner="ctrl", idle=1)
    rdy = d.line("rdy", owner="dev", idle=0)
    d.bus("select", cs)
    half = d.profile("HALF", nom=h, min=max(1, h - slack(h, ppm)), max=INF)
    su = d.profile("CS_SU", nom=2 * h)
    wait = d.profile("WAIT", nom=h, min=0, max=INF)
    rp = d.profile("RDY", nom=t.rdy_nom, min=1, max=t.rdy_max)
    out_l = d.lane("out", data=mosi, clk=sck)
    in_l = d.lane("in", data=miso, clk=sck)
    d.li(ITER_REG, iters)
    d.br("frame")
    # abort_pc. ctrl comes here after a hang, with CS still low: it waits out the stalled device
    # and ends the frame. The device, in its next step by then, bus-exits here, and its COND STOP
    # completes at once on the STOP flag that sent it (isa §4.7).
    d.abort_to("cut")
    d.label("cut")
    with d.only("ctrl"):
        d.raw_delay(t.recover)
    d.cond("stop", owner="ctrl", prof=wait)
    d.label("frame")
    with d.only("dev"):
        d.raw_set(rdy, 0)                # a bus exit may leave RDY high
        d.li("r2", 0)
    with d.only("ctrl"):                 # registers are tainted at abort_pc (R2-branch): ctrl counts alone
        d.br("more", "nz", ITER_REG)
        d.halt()
        d.label("more")
        d.alu("sub", ITER_REG, ITER_REG, 1)
        d.fz_next("r0")
    d.cond("start", owner="ctrl", prof=wait)
    d.hold(cs, 0, owner="ctrl", prof=su)
    for i in range(dev.length):
        d.xfer(8, out_l, owner="ctrl", prof=half, src="fz", dst="r1", msb_first=True, abort=True)
        with d.only("dev"):
            if external:
                d.li("r4", 0)
            else:
                dev._logic(d, i, stall=t.hang)
        d.cond("rise" if i % 2 == 0 else "fall", rdy, owner="dev", prof=rp, abort=True)
        d.xfer(8, in_l, owner="dev", prof=half, src="r4", dst="r5", msb_first=True, abort=True)
    d.cond("stop", owner="ctrl", prof=wait)
    with d.only("ctrl"):
        d.fz_end("r1")
    if dev.length % 2:
        d.cond("fall", rdy, owner="dev", prof=wait)
    d.br("frame")
    return d


def compile_loop(dev: TableDevice, iters: int, ppm: int = 20000, external: bool = False) -> Image:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # a device that is late by design (delays, stalls) is compiled without the T rules, as
        # in stage 1: they would rightly flag its OVERRUN. An external one is a stub here.
        return compile_desc(build(dev, iters, ppm, external),
                            check_timing=external or not (dev.delay or dev.halt))


# ---- the model: the whole loop, and the oracle ------------------------------------------
MAX_TICKS_PER_ITER = 20_000


def load(unit: FuzzUnit, seeds: dict) -> FuzzUnit:
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, bytes(data), energy, pinned)
    return unit


def zero_seeds(dev: TableDevice, pinned: bool = False) -> dict:
    """Stage 1's corpus: one all-zero seed in slot 0 at energy 15. `pinned` gives the baseline
    the chip can run: the seed in all 32 slots, pinned, so nothing is ever saved or evicted and
    every message is a mutation of the seed (bus-fuzzer.md §3: new with every slot pinned is
    logged with no slot)."""
    if pinned:
        return {k: (bytes(dev.length), ENERGY_MAX, True) for k in range(SLOTS)}
    return {0: (bytes(dev.length), ENERGY_MAX, False)}


def config(dev: TableDevice, seed: int, **kw) -> FuzzConfig:
    return FuzzConfig(seed=seed, length=dev.length, **kw)


def run_model(dev: TableDevice, iters: int, cfg: FuzzConfig, seeds: dict, image: Image | None = None):
    """The looping image run whole on the model, engine 0 with `cfg`'s unit loaded with `seeds`:
    (the unit after the run, the trace)."""
    img = image or compile_loop(dev, iters)
    unit = load(FuzzUnit(cfg), seeds)
    s = System([EngineSpec(img, Role.P0, fuzz=unit), EngineSpec(img, Role.P1, engine=1)])
    tr = s.run(MAX_TICKS_PER_ITER * (iters + 1))
    if not tr.quiescent:
        raise RuntimeError(f"{dev.name}: the loop did not settle in {MAX_TICKS_PER_ITER * (iters + 1)} ticks")
    return unit, tr


@dataclass(frozen=True)
class Seen:
    """What one iteration gives the fuzz unit: its src = FZ reads, tokens, event kinds, and
    whether it ended in a hang (a fatal abort while armed) instead of fz.end."""
    reads: int
    tokens: tuple[int, ...]
    events: tuple[str, ...]
    hang: bool


class _Probe(FuzzUnit):
    """Stands in for the unit for one iteration: fz.next stages `msg` as is; records the rest."""

    def __init__(self, cfg: FuzzConfig, msg: bytes):
        super().__init__(cfg)
        self.msg, self.reads, self.toks, self.kinds, self.hung, self.ended = bytes(msg), 0, [], [], False, False

    def next(self) -> int:
        self.staging[:len(self.msg)] = self.msg
        self.msg_len, self._rd, self.armed = len(self.msg), 0, True
        self.stats.iterations += 1
        return self.msg_len

    def read_byte(self) -> int:
        self.reads += 1
        return super().read_byte()

    def tok(self, b: int) -> None:
        if self.armed:
            self.toks.append(b & 0xFF)

    def event(self, kind: str) -> None:
        if self.armed:
            self.kinds.append(kind)

    def end(self) -> int:
        self.ended, self.armed = self.armed or self.ended, False
        return 0

    def abort(self) -> None:
        self.hung, self.armed = self.hung or self.armed, False


def key(dev: TableDevice, msg: bytes) -> tuple:
    """What the device's behaviour depends on, byte by byte: its state, and the rule byte that
    matched (None for its default). The compare chain's length depends on that, which moves RDY
    for a device that is late by design (`delay`). Ends at a halt (stall) state, after which
    ctrl has aborted."""
    s, out = 0, []
    for b in msg[:dev.length]:
        r = dev.rules.get(s, {})
        out.append((s, b if b in r else None))
        s = r.get(b, dev.default.get(s, 0))
        if s in dev.halt:
            break
    return tuple(out)


class Oracle:
    """One iteration of the looping image per distinct `key`, on the model, cached."""

    def __init__(self, dev: TableDevice, cfg: FuzzConfig | None = None, ppm: int = 20000):
        self.dev, self.cfg = dev, cfg or config(dev, 1)
        self.image = compile_loop(dev, 1, ppm)
        self.cache: dict[tuple, Seen] = {}
        self.runs = 0

    def simulate(self, msg: bytes) -> Seen:
        self.runs += 1
        probe = _Probe(self.cfg, msg)
        s = System([EngineSpec(self.image, Role.P0, fuzz=probe), EngineSpec(self.image, Role.P1, engine=1)])
        tr = s.run(MAX_TICKS_PER_ITER * 2)
        if not tr.quiescent or probe.hung == probe.ended:
            raise RuntimeError(f"{self.dev.name}: {msg.hex()}: settled {tr.quiescent}, "
                               f"hang {probe.hung}, fz.end {probe.ended}")
        return Seen(probe.reads, tuple(probe.toks), tuple(probe.kinds), probe.hung)

    def observe(self, msg: bytes) -> Seen:
        k = key(self.dev, msg)
        seen = self.cache.get(k)
        if seen is None:
            seen = self.cache[k] = self.simulate(msg)
        return seen


def run(oracle: Oracle, iters: int, cfg: FuzzConfig, seeds: dict, on_iter=None,
        unit: FuzzUnit | None = None) -> FuzzUnit:
    """The campaign at stage 1's speed: the model's unit driven by `oracle`, iteration by iteration,
    as the looping image drives it. `on_iter(it, unit, msg, seen)` after each, `it` counting from
    the campaign's start. `unit`: carry on with it for `iters` more (`cfg` and `seeds` unused), as
    the chip does when the image is run again without resetting the unit."""
    if (cfg.length_mode, cfg.length) != ("fixed", oracle.dev.length):
        raise ValueError(f"the loop sends {oracle.dev.length} bytes in fixed mode: FZ_LEN {cfg.length}, "
                         f"{cfg.length_mode} mode would change what the device sees, which the oracle "
                         "doesn't model")
    unit = unit or load(FuzzUnit(cfg), seeds)
    for _ in range(iters):
        unit.next()
        it = unit.stats.iterations
        msg = unit.staged()
        seen = oracle.observe(msg)
        for _ in range(seen.reads):
            unit.read_byte()
        for t in seen.tokens:
            unit.tok(t)
        for k in seen.events:
            unit.event(k)
        if seen.hang:
            unit.abort()
        else:
            unit.end()
        if on_iter is not None:
            on_iter(it, unit, msg, seen)
    return unit


__all__ = ["build", "compile_loop", "timing", "Timing", "ITER_REG", "run_model", "Oracle", "Seen", "key", "run",
           "config", "zero_seeds", "load"]
