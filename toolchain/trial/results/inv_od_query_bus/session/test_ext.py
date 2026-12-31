"""Independent senders forced onto the wire: the monitor, dev and host against them."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import violations
import attempt

IMG = compile_desc(attempt.build())


def msg_lows(t, word, k, rng, j):
    """Low pulses (start, len) of a 16-bit message starting its first fall at t; returns (lows, end)."""
    out = []
    for i in range(15, -1, -1):
        b = (word >> i) & 1
        ln = round((1200 if b else 400) * k["low"] + rng.uniform(-j, j))
        out.append((t, ln))
        t += ln
        if i:
            t += round(400 * k["gap"] + rng.uniform(-j, j))
    return out, t


def frame(t, req, rep, k, rng, j, turn):
    lows = []
    bl = round(6000 * k["brk"] + rng.uniform(-j, j))
    lows.append((t, bl))
    t += bl + round(800 * k["b2b"] + rng.uniform(-j, j))
    l1, t = msg_lows(t, req, k, rng, j)
    lows += l1
    t += turn
    l2, t = msg_lows(t, rep, k, rng, j)
    return lows + l2, t


def run(specs, glitches, ticks, pushes=()):
    s = System(specs, glitches=[Glitch(0, a, n, 0) for a, n in glitches])
    for r, w in pushes:
        s.host_push(r, w)
    return s.run(ticks)


def main():
    rng = random.Random(5)
    bad = 0
    J = 10   # 250 ns
    for trial in range(40):
        k = {x: rng.choice([0.96, 1.0, 1.04, rng.uniform(0.96, 1.04)]) for x in ("brk", "low", "gap", "b2b")}
        n = 3
        req = [rng.randrange(65536) for _ in range(n)]
        rep = [rng.randrange(65536) for _ in range(n)]
        # monitor alone against a whole oracle transaction set
        t, lows = 1000, []
        for a, b in zip(req, rep):
            turn = rng.choice([800, 1200, 2400, round(rng.uniform(800, 2400))])
            fl, t = frame(t, a, b, k, rng, J, turn)
            lows += fl
            t += rng.choice([4000, 4100, 20000])
        clk = rng.choice([(1, 1), (49, 50), (50, 51)])
        tr = run([EngineSpec(IMG, Role.MON, clock=clk)], lows, t + 50000)
        et = tr.engines[0]
        want = [w for p in zip(req, rep) for w in p]
        if et.rx != want or violations(et):
            bad += 1
            print("MON", trial, k, clk, [hex(x) for x in et.rx], [hex(x) for x in want], violations(et))
        # dev alone against an outside host: it must push the requests and answer in 20-60 us
        t, lows, ends = 1000, [], []
        for a in req:
            bl = round(6000 * k["brk"] + rng.uniform(-J, J))
            lows.append((t, bl))
            t += bl + round(800 * k["b2b"] + rng.uniform(-J, J))
            l1, t = msg_lows(t, a, k, rng, J)
            lows += l1
            ends.append(t)
            t += 30000   # room for the reply
        tr = run([EngineSpec(IMG, Role.P1, clock=clk), EngineSpec(IMG, Role.MON)], lows, t + 50000,
                 pushes=[(0, rep)])
        dv, mn = tr.engines
        edges = tr.wire_edges[0]
        turns = [min(e for e in edges if e > end + 5) - end for end in ends]
        if dv.rx != req or violations(dv) or mn.rx != want or violations(mn) or not all(780 <= x <= 2420 for x in turns):
            bad += 1
            print("DEV", trial, k, clk, [hex(x) for x in dv.rx], [hex(x) for x in mn.rx], violations(dv), violations(mn), turns)
    print("bad", bad)


if __name__ == "__main__":
    main()
