"""Error cases, outside senders forced onto the wire: monitor and dev."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from emu.isa import Role
from emu.model.system import EngineSpec
from emu.trial import violations
from test_ext import IMG, run
import random

ONE = {"brk": 1, "low": 1, "gap": 1, "b2b": 1}


def msg(t, word, nbits=16):
    out = []
    for i in range(15, 15 - nbits, -1):
        ln = 1200 if (word >> i) & 1 else 400
        out.append((t, ln))
        t += ln + 400
    return out, t - 400


def frame(t, req, rep, cut_req=16, glitch_at=None):
    lows = [(t, 6000)]
    t += 6800
    l, t = msg(t, req, cut_req)
    lows += l
    if cut_req < 16:
        return lows, t + 10000, False
    t += 1200
    l, t = msg(t, rep)
    if glitch_at is not None:
        l.append((l[glitch_at][0] + l[glitch_at][1] + 150, 60))   # a 1.5 us glitch in a high
        l.sort()
    lows += l
    return lows, t + 5000, glitch_at is None


def case(name, parts):
    t, lows, want = 1000, [], []
    for p in parts:
        if p[0] == "stray":
            lows.append((t, p[1]))
            t += p[1] + 8000
            continue
        req, rep = p[1], p[2]
        fl, t, ok = frame(t, req, rep, **p[3])
        lows += fl
        if p[3].get("cut_req", 16) == 16:
            want.append(req)
            if ok:
                want.append(rep)
    tr = run([EngineSpec(IMG, Role.MON)], lows, t + 50000)
    et = tr.engines[0]
    print(name, "OK" if et.rx == want else "BAD", [hex(x) for x in et.rx], [hex(x) for x in want], violations(et))


case("stray before", [("stray", 400), ("f", 0x1234, 0xBEEF, {}), ("stray", 3000), ("f", 0x8001, 0x7FFE, {})])
case("cut request", [("f", 0x1234, 0xBEEF, {"cut_req": 7}), ("f", 0x8001, 0x7FFE, {}), ("f", 0xAAAA, 0x5555, {})])
case("glitch in reply", [("f", 0x1234, 0xBEEF, {"glitch_at": 4}), ("f", 0x8001, 0x7FFE, {}), ("f", 0xAAAA, 0x5555, {}), ("f", 0x0F0F, 0xF0F0, {})])
