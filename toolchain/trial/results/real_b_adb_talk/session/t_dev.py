"""The device (and a monitor) against a generated host: the host's lows are forced onto the line,
the device answers on its own."""
import random
import sys
sys.path.insert(0, ".")

import attempt
import t_run
from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System

US = 40
img = compile_desc(attempt.build())


def host_wave(cmds, p, rng):
    lows, t = [], 400 + 1000 * US
    for c in cmds:
        lows.append((t, int(p["att"] * US)))
        t += int(p["att"] * US) + int(p["sync"] * US)
        for b in range(8):
            bit = c >> (7 - b) & 1
            lows.append((t, int((p["h1"] if bit else p["h0"]) * US)))
            t += int(p["hcell"] * US)
        lows.append((t, int(p["hstop"] * US)))
        t += int(p["hstop"] * US)
        if c & 0xFC == 0x2C:
            t += int((260 + 18 * 105 + 450) * US)
        else:
            t += int(p["gap"] * US)
    return lows, t


for name, p in [("nominal", dict(att=800, sync=65, h1=35, h0=65, hcell=100, hstop=65, gap=1500)),
                ("short", dict(att=776, sync=63, h1=32, h0=62, hcell=97, hstop=62, gap=1300)),
                ("long", dict(att=824, sync=67, h1=38, h0=68, hcell=103, hstop=68, gap=2000))]:
    rng = random.Random(4)
    cmds = [0x2C, 0x3C, 0x2F, 0x5D, 0x2D, 0x2E]
    replies = [rng.randrange(65536) for c in cmds if c & 0xFC == 0x2C]
    lows, end = host_wave(cmds, p, rng)
    s = System([EngineSpec(img, Role.P1), EngineSpec(img, Role.MON)],
               glitches=[Glitch(0, a, n, 0) for a, n in lows])
    s.host_push(0, replies)
    t = s.run(end + 200_000)
    _, dev_want, mon_want = t_run.expect(cmds, replies)
    frames, probs = t_run.decode(t.wire_edges[0], start=4)
    it = iter(replies)
    wantf = [(c, next(it) if c & 0xFC == 0x2C else None) for c in cmds]
    ok = (t.engines[0].rx == dev_want and t.engines[1].rx == mon_want and not t.engines[0].violations
          and not t.engines[1].violations and frames == wantf)
    print(name, "OK" if ok else "FAIL", probs[:6], "" if ok else (t.engines[0].rx, t.engines[1].rx, frames))
