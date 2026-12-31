from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_adb_talk")

WORDS = [0x2C, 0x2F, 0x2C, 0x2D, 0x2E, 0x2C]                  # host: Talk commands to address 2
REPLY = [0x1234, 0x6203, 0x0000, 0xFFFF, 0x8001, 0x7F80]      # dev: one reply per Talk to it
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "fast_host_slow_device"]


def frames(words, reply=REPLY):
    """Oracle frames: (command, reply or None); replies go to Talks for address 2 in order."""
    it = iter(reply)
    return [(w & 0xFF, next(it) if oracle.is_for_device(w & 0xFF) else None) for w in words]


def expect(words, reply=REPLY):        # dev pushes the command bytes addressed to it
    return [w & 0xFF for w in words if oracle.is_for_device(w & 0xFF)]


def expect_back(words, reply=REPLY):   # host pushes each reply word
    return [d for _, d in frames(words, reply) if d is not None]


def expect_mon(words, reply=REPLY):
    out = []
    for c, d in frames(words, reply):
        out.append(c)
        if d is not None:
            out.append(d)
    return out


def _span(words):
    return max(oracle.waveform(frames(words), p, 40_000_000)["adb"][-1][0] for p in PROFILE_NAMES)


TASK = Task(
    id="real_b_adb_talk",
    parties=("host", "dev"),
    sender="host",
    lines={"adb": "adb"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=frames,
    expect=expect,
    expect_mon=expect_mon,
    reply=REPLY,
    expect_back=expect_back,
    replay_oracle=False,
    od={"adb"},
    frame_words=(1, 1),
    allowed=set(),
    decode_opts={},
    tail=40_000,                        # 1 ms after the last stop bit
    max_ticks=_span(WORDS) + 200_000,         # the slowest host (2 ms between transactions), then 5 ms
    probe=lambda img: probe(img),
)

# Scenarios a clean chip-to-chip run can't show. `wire` = oracle.waveform(frames, profile, 40e6)
# with both parties on it; `stands_in_for` names the party the wire replaces (the chip plays the
# other one and the monitor); `push` = what each chip role must push.
PROBES = [
    dict(name="other_address",
         why="a Talk to address 3 gets no answer: dev stays silent and pushes nothing; the host "
             "times out after 300 us and goes on",
         frames=[(0x2C, 0xA55A), (0x3C, None), (0x2D, 0x0F0F)], profile="nominal",
         host_words=[0x2C, 0x3C, 0x2D], dev_words=[0xA55A, 0x0F0F],
         stands_in_for=["host", "dev"],
         push={"dev": [0x2C, 0x2D], "host": [0xA55A, 0x0F0F],
               "mon": [0x2C, 0xA55A, 0x3C, 0x2D, 0x0F0F]}),
    dict(name="slow_device",
         why="a device at the slow limits (260 us stop-to-start, 105 us cells, 40/70 us lows) "
             "must be read by the host",
         frames=[(0x2C, 0x9669), (0x2F, 0x0102)], profile="fast_host_slow_device",
         host_words=[0x2C, 0x2F], dev_words=[0x9669, 0x0102],
         stands_in_for=["dev"],
         push={"host": [0x9669, 0x0102], "mon": [0x2C, 0x9669, 0x2F, 0x0102]}),
    dict(name="fast_device",
         why="a device at the fast limits (140 us stop-to-start, 95 us cells, 30/60 us lows) "
             "must be read by the host",
         frames=[(0x2C, 0x9669), (0x2F, 0x0102)], profile="fast_limit",
         host_words=[0x2C, 0x2F], dev_words=[0x9669, 0x0102],
         stands_in_for=["dev"],
         push={"host": [0x9669, 0x0102], "mon": [0x2C, 0x9669, 0x2F, 0x0102]}),
    dict(name="fast_host",
         why="the device must read a host at the fast limits (776 us attention, 97 us cells, "
             "32/62 us lows)",
         frames=[(0x2C, 0x9669), (0x2E, 0x0102)], profile="fast_limit",
         host_words=[0x2C, 0x2E], dev_words=[0x9669, 0x0102],
         stands_in_for=["host"],
         push={"dev": [0x2C, 0x2E], "mon": [0x2C, 0x9669, 0x2E, 0x0102]}),
    dict(name="slow_host",
         why="the device must read a host at the slow limits (824 us attention, 103 us cells)",
         frames=[(0x2C, 0x9669), (0x2E, 0x0102)], profile="slow_limit",
         host_words=[0x2C, 0x2E], dev_words=[0x9669, 0x0102],
         stands_in_for=["host"],
         push={"dev": [0x2C, 0x2E], "mon": [0x2C, 0x9669, 0x2E, 0x0102]}),
]


ATT_LOW = 20_000         # a low this long or longer is an attention
TRANSACTION = 240_000    # 6 ms: a host transaction, the longest reply and the longest gap
STOP_EDGE = 20           # oracle.waveform: (0, 1), the attention's two edges, 8 bits' two, the stop's fall; then its rise


def _lows(trace, i):
    """(fall, rise) of every low on wire i, in run ticks (adb idles high and is open drain)."""
    e = trace.wire_edges[i]
    return [(e[k], e[k + 1] if k + 1 < len(e) else None) for k in range(0, len(e), 2)]


def _stop_rises(trace, i):
    """The rise ending each host stop bit: the 9th low after each attention."""
    lows, out, k = _lows(trace, i), [], 0
    while k < len(lows):
        f, r = lows[k]
        if r is not None and r - f >= ATT_LOW and k + 9 < len(lows) and lows[k + 9][1] is not None:
            out.append(lows[k + 9][1])
            k += 10
        else:
            k += 1
    return out


def _reply(frame, profile, seed):
    """The device's half of `frame` from the oracle, as (ticks after the host's stop rise, level)."""
    w = oracle.waveform([frame], profile, 40_000_000, rng_seed=seed)["adb"]
    t0 = w[STOP_EDGE][0]
    return [(t - t0, lv) for t, lv in w[STOP_EDGE + 1:]]


def _low_glitches(i, changes, t0):
    """Forced lows from (tick after t0, level) changes that start and end high."""
    from emu.model.system import Glitch
    out, fall = [], None
    for t, lv in changes:
        if lv == 0:
            fall = t
        elif fall is not None:
            out.append(Glitch(i, t0 + fall, t - fall, 0))
            fall = None
    return out


def probe(img):
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    from emu.trial import CLK, glitches, wire
    i = {ln.name: k for k, ln in enumerate(img.lines)}[TASK.lines["adb"]]
    bad = []
    for p in PROBES:
        n = len(p["frames"])
        ticks = n * TRANSACTION + 100_000
        side = p["stands_in_for"]
        if side == ["host", "dev"]:          # the chip in every role
            roles, names = [Role.P0, Role.P1, Role.MON], ["host", "dev", "mon"]
            gl = []
        elif side == ["dev"]:                # the host under test: the oracle's device answers its stop bits
            roles, names = [Role.P0, Role.MON], ["host", "mon"]
            gl = []
            for k in range(n + 1):           # each run finds one more stop bit to answer
                s = System([EngineSpec(img, r) for r in roles], glitches=gl)
                s.host_push(0, p["host_words"])
                rises = _stop_rises(s.run(ticks), i)
                if len(rises) <= k or k == n:
                    break
                gl = gl + _low_glitches(i, _reply(p["frames"][k], p["profile"], k), rises[k])
        else:                                # the device under test: the oracle's host, transactions 6 ms apart
            roles, names = [Role.P1, Role.MON], ["dev", "mon"]
            waves = [(0, 1)]
            for k, (cmd, _) in enumerate(p["frames"]):
                w = oracle.waveform([(cmd, None)], p["profile"], 40_000_000, rng_seed=k)["adb"]
                waves += [(t + k * TRANSACTION, lv) for t, lv in w[1:]]
            gl = glitches({"adb": waves}, img, TASK.lines, ticks)
        s = System([EngineSpec(img, r) for r in roles], glitches=gl)
        for k, r in enumerate(roles):
            if r == Role.P0:
                s.host_push(k, p["host_words"])
            elif r == Role.P1:
                s.host_push(k, p["dev_words"])
        t = s.run(ticks)
        frames, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
        if frames != p["frames"] or viol:
            bad.append(f"{p['name']}: the wire decodes to {frames}, {viol[:3]}")
        for name, et in zip(names, t.engines):
            if et.rx != p["push"][name]:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in p['push'][name]]}")
            if et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({str(e.kind) for e in et.violations})}")
    return bad
