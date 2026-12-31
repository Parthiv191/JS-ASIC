from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_snes_controller")

WORDS = [0x8000, 0x0001, 0xA5C3, 0xFFFF, 0x0000, 0x7FFE, 0x5A3C]   # pad's host: data levels, 1 = high
REPLY = [0x0000] * len(WORDS)                                      # console's host: one per poll
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "fast_console_slow_pad"]


def _span(words):
    return max(max(e[-1][0] for e in oracle.waveform(words, p, 40_000_000).values())
               for p in PROFILE_NAMES)


def buttons(words):
    """The pad's host gives levels (1 = high = released); the oracle and the pushes are buttons (1 = pressed)."""
    return [~w & 0xFFFF for w in words]


TASK = Task(
    id="real_b_snes_controller",
    parties=("pad", "console"),
    sender="pad",
    lines={"latch": "latch", "clock": "clock", "data": "data"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=lambda words, reply: buttons(words),
    expect=lambda words, reply: buttons(words),        # the console pushes the button words
    expect_mon=lambda words, reply: buttons(words),
    reply=REPLY,
    expect_back=lambda words, reply: [],               # the pad pushes nothing
    replay_oracle=False,
    od=set(),
    frame_words=(1, 1),
    allowed=set(),
    decode_opts={},
    tail=40_000,                               # 1 ms after the last clock rise
    max_ticks=_span(WORDS) + 100_000,         # the slowest legal console (1 ms between polls), then 2.5 ms
    probe=lambda img: probe(img),
)

# Scenarios a clean chip-to-chip run can't show. `wire` = oracle.waveform(frames, profile, 40e6),
# which has both parties on it; `stands_in_for` names the party the wire replaces (the chip
# plays the other one and the monitor). `push` = what each chip role must push; for a pad under
# test, its `data` replies must also decode with no violation. `frames` are buttons (1 = pressed).
PROBES = [
    dict(name="late_pad",
         why="the pad may settle as late as 2 us after each edge, with the console at its "
             "fastest (10 us latch, 4 us halves); the console must sample at the clock fall",
         frames=[0xA5C3, 0x3C5A, 0x8001], profile="fast_console_slow_pad",
         stands_in_for=["pad"],
         push={"console": [0xA5C3, 0x3C5A, 0x8001], "mon": [0xA5C3, 0x3C5A, 0x8001]}),
    dict(name="fastest_console",
         why="the pad must answer a console at the fastest legal timing, polls 100 us apart",
         frames=[0xA5C3, 0x3C5A, 0x8001], profile="fast_limit",
         stands_in_for=["console"],
         push={"pad": [], "mon": [0xA5C3, 0x3C5A, 0x8001]}),
    dict(name="slowest_console",
         why="the pad must hold each bit through the slowest legal console (8 us halves)",
         frames=[0xA5C3, 0x3C5A, 0x8001], profile="slow_limit",
         stands_in_for=["console"],
         push={"pad": [], "mon": [0xA5C3, 0x3C5A, 0x8001]}),
]

SETTLE = 80      # 2 us: the latest a pad may change `data` after a latch or clock rise


def _rises(changes):
    return [t for t, lv in changes[1:] if lv == 1]


def probe(img):
    from emu.isa import Role
    from emu.model.system import EngineSpec, Glitch, System
    from emu.trial import CLK, OFFSET, glitches, wire
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    bad = []
    for p in PROBES:
        levels = [~f & 0xFFFF for f in p["frames"]]          # what the pad's host gives
        if p["stands_in_for"] == ["pad"]:
            # the console under test: run 1 finds its edges, run 2 has a pad answering 2 us late
            def run(gl):
                s = System([EngineSpec(img, Role.P1), EngineSpec(img, Role.MON)], glitches=gl)
                s.host_push(0, [0] * len(levels))
                return s.run(TASK.max_ticks)
            first = wire(run([]), img, TASK.lines)
            lr, cr = _rises(first["latch"]), _rises(first["clock"])
            if len(lr) < len(levels) or len(cr) < 16 * len(levels):
                bad.append(f"{p['name']}: the console made {len(lr)} latch and {len(cr)} clock rises, "
                           f"want {len(levels)} and {16 * len(levels)}")
                continue
            data = [(0, 1)]                                 # the pad's levels, in wire ticks
            for f, w in enumerate(levels):
                bits = [(w >> (15 - k)) & 1 for k in range(16)]
                data.append((lr[f] + SETTLE, bits[0]))
                for k in range(16):
                    data.append((cr[16 * f + k] + SETTLE, bits[k + 1] if k < 15 else 1))
            gl, level, t0 = [], 1, 0
            for t, lv in data:
                if lv != level:
                    if level == 0:
                        gl.append(Glitch(idx[TASK.lines["data"]], t0 + 4, t - t0, 0))
                    level, t0 = lv, t
            t = run(gl)
            got = {"console": t.engines[0], "mon": t.engines[1]}
            frames, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
            if frames != p["frames"] or viol:
                bad.append(f"{p['name']}: the wire decodes to {[hex(x) for x in frames]}, {viol[:3]}")
        else:
            # the pad under test: the oracle's console on latch and clock
            waves = oracle.waveform(p["frames"], p["profile"], CLK, rng_seed=5)
            end = max(ch[-1][0] for ch in waves.values()) + OFFSET
            names = {k: v for k, v in TASK.lines.items() if k != "data"}
            s = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON)],
                       glitches=glitches(waves, img, names, 10 * end + TASK.tail))
            s.host_push(0, levels)
            t = s.run(end + TASK.tail)
            got = {"pad": t.engines[0], "mon": t.engines[1]}
            frames, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
            if frames != p["frames"] or viol:
                bad.append(f"{p['name']}: the pad's answers decode to {[hex(x) for x in frames]}, {viol[:3]}")
        for name, et in got.items():
            if et.rx != p["push"][name]:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in p['push'][name]]}")
            if et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({e.kind.name if hasattr(e.kind, 'name') else e.kind for e in et.violations})}")
    return bad



