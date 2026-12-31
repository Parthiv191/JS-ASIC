"""Reactive partners: a Python sink against the attempt's src (+ monitor), and a Python source
against the attempt's snk (+ monitor). Ticks = 40 MHz cycles."""
import random
import sys

from emu.compiler import compile_desc
from emu.isa import Role, TX_DEPTH
from emu.model.bus import resolve
from emu.model.engine import Engine

import attempt
import test_attempt as T

img = compile_desc(attempt.build())
IDX = {ln.name: i for i, ln in enumerate(img.lines)}


class Sink:
    def __init__(self, resp):
        self.resp, self.ack, self.cnt, self.got, self.cur, self.nib, self.at = resp, 0, 0, [], None, 0, None
        self.wait = resp()

    def tick(self, w):
        want = w[IDX["stb"]]          # ack follows stb after resp ticks
        if want != self.ack:
            self.cnt += 1
            if self.cnt >= self.wait:
                if want:
                    v = sum(w[IDX[f"d{k}"]] << k for k in range(4))
                    if w[IDX["fst"]]:
                        self.cur, self.nib = v, 1
                    elif self.cur is not None:
                        self.cur, self.nib = self.cur << 4 | v, self.nib + 1
                    if self.nib == 4:
                        self.got.append(self.cur)
                        self.cur, self.nib = None, 0
                self.ack = want
                self.cnt = 0
        else:
            self.cnt = 0
            self.wait = self.resp()
        return {"ack": self.ack}


class Source:
    def __init__(self, words, setup, resp):
        self.nibs = [((w >> (12 - 4 * k)) & 0xF, int(k == 0)) for w in words for k in range(4)]
        self.setup, self.resp = setup, resp
        self.lv = {n: 0 for n in ("d0", "d1", "d2", "d3", "fst", "stb")}
        self.state, self.t, self.i = "idle", 0, 0

    def tick(self, w):
        ack = w[IDX["ack"]]
        if self.t is not None:
            self.t -= 1
        if self.state == "idle" and self.i < len(self.nibs) and not ack:
            v, f = self.nibs[self.i]
            new = {f"d{k}": v >> k & 1 for k in range(4)} | {"fst": f}
            changed = any(self.lv[n] != x for n, x in new.items())
            self.lv.update(new)
            self.state, self.t = "setup", (self.setup() if changed else self.resp())
        elif self.state == "setup" and self.t <= 0:
            self.lv["stb"] = 1
            self.state = "wack"
            self.t = None
        elif self.state == "wack" and ack:
            if self.t is None:
                self.t = self.resp()
            if self.t <= 0:
                self.lv["stb"] = 0
                self.i += 1
                self.state, self.t = "wlow", self.resp()
        elif self.state == "wlow" and not ack:
            if self.t <= 0:
                self.state = "idle"
        return dict(self.lv)


def run(roles, ext, words, ticks):
    engines = [Engine(img, r, name=f"E{i}") for i, r in enumerate(roles)]
    got = [[] for _ in engines]
    backlog = list(words)
    ext_lv = {}
    for tick in range(ticks):
        for e, r in zip(engines, roles):
            if r == Role.P0:
                while backlog and len(e.tx) < TX_DEPTH:
                    e.tx.append(backlog.pop(0))
        wire, cont = resolve(img.lines, [e.drv for e in engines])
        assert not cont
        for n, v in ext_lv.items():
            wire[IDX[n]] = v
        ext_lv = ext.tick(wire)      # the device sees this tick's wire, drives from the next
        for i, e in enumerate(engines):
            e.cycle(wire)
            got[i].extend(e.rx)
            e.rx.clear()
    return engines, got


def main(seed=1, n=20):
    rng = random.Random(seed)
    words = [0xBEEF, 0x0000, 0xFFFF, 0x1111, 0x1234] + [rng.randrange(65536) for _ in range(6)]
    bad = 0
    cases = [lambda: 2, lambda: 3, lambda: 10, lambda: 400, lambda: rng.randint(2, 60)]
    for c in cases:
        sk = Sink(c)
        engines, got = run([Role.P0, Role.MON], sk, words, len(words) * 4 * 1200 + 2000)
        ok = sk.got == words and got[1] == words
        bad += not ok
        print("src vs sink", c(), "OK" if ok else f"FAIL sink={[hex(x) for x in sk.got]} mon={[hex(x) for x in got[1]]}")
    for s, c in [(lambda: 40, lambda: 2), (lambda: 41, lambda: 3), (lambda: 60, lambda: 20),
                 (lambda: rng.randint(40, 100), lambda: rng.randint(2, 50))]:
        src = Source(words, s, c)
        engines, got = run([Role.P1, Role.MON], src, words, len(words) * 4 * 400 + 2000)
        ok = got[0] == words and got[1] == words
        bad += not ok
        print("source vs snk", s(), c(), "OK" if ok else f"FAIL snk={[hex(x) for x in got[0]]} mon={[hex(x) for x in got[1]]}")
    # a slow sink (0.9 ms)
    sk = Sink(lambda: 36000)
    engines, got = run([Role.P0, Role.MON], sk, words[:2], 2 * 4 * 73000 + 2000)
    ok = sk.got == words[:2] and got[1] == words[:2]
    bad += not ok
    print("src vs 0.9 ms sink", "OK" if ok else f"FAIL {sk.got} {got[1]}")
    for e in engines:
        print(e.name, [ev for ev in e.events if ev.violation][:3])
    print("bad", bad)


if __name__ == "__main__":
    main()
