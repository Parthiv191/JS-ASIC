"""Reactive Python stand-ins for the other party (any timing inside the card's windows), run
cycle by cycle against attempt.py's listener or talker, with attempt.py's monitor on the wire."""
import random
import sys
import importlib.util

from emu.compiler import compile_desc
from emu.isa import Role, TX_DEPTH
from emu.model.bus import resolve
from emu.model.system import EngineSpec, System

spec = importlib.util.spec_from_file_location("attempt", "attempt.py")
att = importlib.util.module_from_spec(spec)
spec.loader.exec_module(att)

US = 40
CLK, DATA = 0, 1
TOL = 0.02


class Dev:
    def __init__(self, rng, mode):
        self.rng, self.mode = rng, mode
        self.drv = [None, None]
        self.wire = [1, 1]
        self.t = 0
        self.probs = []
        self.gen = self.run()

    def u(self, lo, hi):
        if self.mode == "lo":
            x = lo if lo > 0 else 1
        elif self.mode == "hi":
            x = hi
        else:
            x = self.rng.uniform(lo, hi)
        return max(1, int(x * US))

    def check(self, name, dt, lo, hi):
        if not (lo * US * (1 - TOL) - 8 <= dt <= hi * US * (1 + TOL) + 8):
            self.probs.append(f"{name}: {dt / US:.2f} us not in {lo}-{hi} (t={self.t})")

    def pull(self, ln):
        self.drv[ln] = 0

    def rel(self, ln):
        self.drv[ln] = None

    def step(self, t, wire):
        self.t, self.wire = t, wire
        next(self.gen)

    # generator helpers (yield once per tick)
    def sleep(self, n):
        for _ in range(n):
            yield

    def until(self, ln, lv, limit=None):
        t0 = self.t
        while self.wire[ln] != lv:
            if limit is not None and self.t - t0 > limit:
                return None
            yield
        return self.t


class Talker(Dev):
    def __init__(self, rng, mode, words):
        self.words = list(words)
        super().__init__(rng, mode)

    def run(self):
        yield from self.sleep(self.u(200, 2000))
        msgs, cur = [], []
        for w in self.words:
            cur.append(w)
            if w & 0x100:
                msgs.append(cur); cur = []
        for m in msgs:
            self.pull(CLK); tm1 = self.t                                   # M1
            tdf = yield from self.until(DATA, 0)
            self.check("M2", tdf - tm1, 0, 1000)
            for w in m:
                yield from self.sleep(self.u(100, 1000))
                self.rel(CLK); tb1 = self.t                                # B1
                tb2 = yield from self.until(DATA, 1)
                self.check("B2", tb2 - tb1, 0, 2000)
                if w & 0x100:
                    ta = yield from self.until(DATA, 0)
                    self.check("EOI ack", ta - tb2, 200, 300)
                    tr = yield from self.until(DATA, 1)
                    self.check("EOI hold", tr - ta, 60, 100)
                    yield from self.sleep(self.u(0, 60))
                else:
                    yield from self.sleep(self.u(0, 150))
                self.pull(CLK)
                for k in range(8):
                    low, high = self.u(25, 200), self.u(20, 100)
                    s = min(self.u(1, 180), low - 20 * US - 2)
                    s = max(s, 41)
                    yield from self.sleep(s)
                    if w >> k & 1:
                        self.rel(DATA)
                    else:
                        self.pull(DATA)
                    yield from self.sleep(low - s)
                    self.rel(CLK)
                    yield from self.sleep(high)
                    self.pull(CLK); tf = self.t
                    if self.mode != "hi" and self.rng.random() < 0.5:      # C64: let data go between bits
                        yield from self.sleep(self.u(1, 3))
                        self.rel(DATA)
                yield from self.sleep(max(41, self.u(1, 20) - (self.t - tf)))
                self.rel(DATA)                                             # B5
                yield from self.sleep(4)
                tdf = yield from self.until(DATA, 0)
                self.check("B6", tdf - tf, 30, 1000)
            yield from self.sleep(self.u(100, 1000))
            self.rel(CLK); tc = self.t
            te = yield from self.until(DATA, 1)
            self.check("end data", te - tc, 0, 2000)
            yield from self.sleep(self.u(200, 2000))
        while True:
            yield


class Listener(Dev):
    def __init__(self, rng, mode):
        self.got = []
        super().__init__(rng, mode)

    def run(self):
        idle = 0
        while True:
            tm1 = yield from self.until(CLK, 0)
            self.check("M1 idle", tm1 - idle, 200, 2000)
            yield from self.sleep(self.u(0, 1000))
            self.pull(DATA); tdf = self.t                                  # M2
            while True:
                tb1 = yield from self.until(CLK, 1)
                self.check("B1", tb1 - tdf, 100, 1000)
                yield from self.sleep(self.u(0, 2000))
                self.rel(DATA); tb2 = self.t                               # B2
                yield from self.sleep(4)
                tf = yield from self.until(CLK, 0, limit=200 * US)
                eoi = 0
                if tf is None:
                    eoi = 1
                    yield from self.sleep(self.u(200, 300) - (self.t - tb2))
                    self.pull(DATA); ta = self.t
                    yield from self.sleep(self.u(60, 100))
                    self.rel(DATA); tr = self.t
                    yield from self.sleep(4)
                    tf = yield from self.until(CLK, 0)
                    self.check("clk after EOI", tf - tr, 0, 60)
                else:
                    self.check("B3", tf - tb2, 0, 150)
                byte = 0
                for k in range(8):
                    tr = yield from self.until(CLK, 1)
                    self.check(f"bit {k} low", tr - tf, 25, 200)
                    byte |= self.wire[DATA] << k
                    dl = self.wire[DATA]
                    while self.wire[CLK] == 1:
                        if self.wire[DATA] != dl:
                            self.probs.append(f"bit {k}: data changed while clk high (t={self.t})")
                            dl = self.wire[DATA]
                        yield
                    tf = self.t
                    self.check(f"bit {k} high", tf - tr, 20, 100)
                yield from self.sleep(self.u(30, 1000))
                self.pull(DATA); tdf = self.t                              # B6
                self.got.append(byte | eoi << 8)
                if eoi:
                    tc = yield from self.until(CLK, 1)
                    self.check("end clk", tc - tdf, 100, 1000)
                    yield from self.sleep(self.u(0, 2000))
                    self.rel(DATA)
                    yield from self.sleep(4)
                    idle = yield from self.until(DATA, 1)
                    break


def run(img, role, dev, words, ticks, slow=False):
    from emu.trial import off_by
    specs = [EngineSpec(img, role, clock=off_by(20000) if slow else (1, 1)), EngineSpec(img, Role.MON)]
    s = System(specs)
    engs = s.engines
    backlog = list(words) if role == Role.P0 else []
    lines = s.lines
    from emu.model.system import enabled
    for tick in range(ticks):
        while backlog and len(engs[0].tx) < TX_DEPTH:
            engs[0].tx.append(backlog.pop(0))
        wire, _ = resolve(lines, [engs[0].drv, engs[1].drv, dev.drv])
        dev.step(tick, wire)
        for e, sp in zip(engs, specs):
            if enabled(sp, tick):
                e.cycle(wire)
    return [list(e.rx) for e in engs], [[v.kind for v in e.events if v.violation] for e in engs]


if __name__ == "__main__":
    words = [0x12, 0x34, 0x1A5, 0x100, 0xFF, 0x00, 0x181, 0x1C3]
    img = compile_desc(att.build())
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    modes = sys.argv[2].split(",") if len(sys.argv) > 2 else ["lo", "hi", "rand"]
    for mode in modes:
        for slow in (False, True):
            rng = random.Random(seed)
            ticks = 2_500_000 if mode != "hi" else 6_000_000
            dev = Talker(rng, mode, words)
            rx, viol = run(img, Role.P1, dev, [], ticks, slow)
            print(f"our listener vs talker {mode} slow={slow}: listener ok={rx[0] == words} mon ok={rx[1] == words}",
                  viol, dev.probs[:5], "" if rx[0] == words else [hex(x) for x in rx[0]], flush=True)
            rng = random.Random(seed)
            dev = Listener(rng, mode)
            rx, viol = run(img, Role.P0, dev, words, ticks, slow)
            print(f"our talker vs listener {mode} slow={slow}: dev ok={dev.got == words} mon ok={rx[1] == words}",
                  viol, dev.probs[:5], "" if dev.got == words else [hex(x) for x in dev.got], flush=True)
