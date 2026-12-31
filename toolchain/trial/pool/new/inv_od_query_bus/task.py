from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_od_query_bus")

# The dev host's reply words, one per transaction, in order.
REPLY = [0x5A3C, 0xFFFF, 0x0000, 0xBEEF, 0x7FFE]

# Scenarios a clean run can't show: a frame is (request, reply), timed by an oracle profile (a dict
# overrides "nominal"). On the shared open-drain bus, `probe` plays the other party's pulls as the
# attempt's own edges come and checks the role under test. (A silent device was dropped: no
# program the compiler takes can give up on a reply, isa §5-6, so the card no longer asks it.)
PROBES = [
    dict(
        name="late_dev",
        frames=[(0x0F0F, 0xF0F0), (0x8001, 0x1234)],
        profile=dict(ta_ns=60_000, jitter_ns=0),
        roles=("host", "mon"),
        drive="dev",
        expect={"host": [0xF0F0, 0x1234], "mon": [0x0F0F, 0xF0F0, 0x8001, 0x1234]},
        note="the device turns around at the legal maximum of 60 us: host must still read it",
    ),
    dict(
        name="early_dev",
        frames=[(0xAAAA, 0x5555)],
        profile=dict(ta_ns=20_000, jitter_ns=0),
        roles=("host", "mon"),
        drive="dev",
        expect={"host": [0x5555], "mon": [0xAAAA, 0x5555]},
        note="the device turns around at the legal minimum of 20 us: host must have released "
             "the bus and be listening",
    ),
    dict(
        name="dev_answers_in_window",
        frames=[(0xC3A5, 0x5A3C), (0x0000, 0xFFFF)],
        profile="slow_limit",
        roles=("dev", "mon"),
        drive="host",             # the wire's break and request play the host; dev is under test
        reply=[0x5A3C, 0xFFFF],
        expect={"dev": [0xC3A5, 0x0000], "mon": [0xC3A5, 0x5A3C, 0x0000, 0xFFFF]},
        note="a 4 % slow host: dev reads each request and starts its reply 20-60 us after "
             "the request ends (the oracle flags 'reply turnaround out of range')",
    ),
]


def _ticks(ns):
    return int(round(ns * 40 / 1000))       # ns at 40 MHz


def _react(img, roles, words, other, ticks):
    """The attempt's `roles` on the model, tick by tick, with the oracle's other party on the bus:
    `other(tick, level)` sees the bus as the attempt leaves it this tick and returns True to pull it
    low (open drain: a pull wins). Returns each role's pushes, its violations, and the wire (from
    tick 4, as emu.trial.wire gives it)."""
    from emu.isa import TX_DEPTH
    from emu.model.bus import resolve
    from emu.model.engine import Engine
    eng = [Engine(img, r, name=f"E{i}") for i, r in enumerate(roles)]
    bus = next(i for i, ln in enumerate(img.lines) if ln.name == TASK.lines["bus"])
    backlog = {i: list(w) for i, w in words.items()}
    got = [[] for _ in eng]
    hist = None
    for tick in range(ticks):
        for i, e in enumerate(eng):
            b = backlog.get(i, [])
            while b and len(e.tx) < TX_DEPTH:
                e.tx.append(b.pop(0))
            got[i].extend(e.rx)
            e.rx.clear()
        wire, _ = resolve(img.lines, [e.drv for e in eng])
        if other(tick, wire[bus]):
            wire[bus] = 0
        if tick >= 4:
            if hist is None:
                hist = [(0, wire[bus])]
            elif wire[bus] != hist[-1][1]:
                hist.append((tick - 4, wire[bus]))
        for e in eng:
            e.cycle(wire)
    for i, e in enumerate(eng):
        got[i].extend(e.rx)
    return got, [sorted({ev.kind for ev in e.events if ev.violation}) for e in eng], {"bus": hist}


def _pulses(t, word, p):
    """A message's 16 lows from tick t: [(start, end)], and the tick its last low ends."""
    out = []
    for i in range(16):
        if i:
            t += _ticks(p["rec_ns"])
        w = _ticks(p["t1_ns"] if (word >> (15 - i)) & 1 else p["t0_ns"])
        out.append((t, t + w))
        t += w
    return out, t


class _Dev:
    """The oracle's device: it watches for a break (a low of 100 us or more) and 16 request lows,
    then pulls its reply, `ta_ns` after the request's last rise."""
    def __init__(self, replies, p):
        self.replies, self.p = list(replies), p
        self.fall, self.n, self.req, self.pulls = None, 0, False, []

    def __call__(self, tick, level):
        if self.pulls:
            if tick >= self.pulls[-1][1]:
                self.pulls = []
            else:
                return any(a <= tick < b for a, b in self.pulls)
        if level == 0 and self.fall is None:
            self.fall = tick
        elif level == 1 and self.fall is not None:
            w, self.fall = tick - self.fall, None
            if w >= _ticks(100_000):
                self.n, self.req = 0, True
            elif self.req:
                self.n += 1
                if self.n == 16 and self.replies:
                    self.req = False
                    self.pulls, _ = _pulses(tick + _ticks(self.p["ta_ns"]), self.replies.pop(0), self.p)
        return False


class _Host:
    """The oracle's host: idle, break, its request; then it waits for the reply's 16 lows (or 100 us
    of nothing) and the idle time before the next break."""
    def __init__(self, requests, p):
        self.reqs, self.p = list(requests), p
        self.pulls, self.end, self.wait = [], None, None
        self.at = _ticks(p["idle_ns"])

    def __call__(self, tick, level):
        p = self.p
        if self.pulls:
            if tick < self.pulls[-1][1]:
                return any(a <= tick < b for a, b in self.pulls)
            self.pulls, self.wait = [], dict(n=0, fall=None, last=tick)
        if self.wait is not None:
            w = self.wait
            if level == 0 and w["fall"] is None:
                w["fall"] = tick
            elif level == 1 and w["fall"] is not None:
                w["n"], w["fall"], w["last"] = w["n"] + 1, None, tick
            if w["n"] == 16:
                self.wait, self.at = None, tick + _ticks(p["idle_ns"])
            elif w["fall"] is None and tick - w["last"] > _ticks(100_000):
                self.wait, self.at = None, tick + _ticks(100_000 + p["idle_ns"])
            return False
        if self.reqs and tick >= self.at:
            t = tick + _ticks(p["brk_ns"])
            self.pulls, _ = _pulses(t + _ticks(p["bh_ns"]), self.reqs.pop(0), p)
            self.pulls.insert(0, (tick, t))
            return True
        return False


def probe(img):
    """Each of PROBES: the role under test and the monitor, with the oracle's other party pulling
    the bus as the attempt's own edges come: a device at the turnaround's limits, or a 4 % slow
    host."""
    from emu.isa import Role
    bad = []
    for pr in PROBES:
        p = oracle._profile(pr["profile"])
        reqs = [q for q, _ in pr["frames"]]
        reps = [r for _, r in pr["frames"]]
        if pr["drive"] == "dev":        # host under test
            roles, words, other = (Role.P0, Role.MON), {0: reqs}, _Dev(reps, p)
        else:                           # dev under test
            roles, words, other = (Role.P1, Role.MON), {0: list(pr["reply"])}, _Host(reqs, p)
        ticks = len(pr["frames"]) * _ticks(p["idle_ns"] + p["brk_ns"] + p["bh_ns"] + 100_000 + 2 * 16 * 45_000) + 4_000
        got, viol, wire = _react(img, roles, words, other, ticks)
        for i, who in enumerate(pr["roles"]):
            if got[i] != pr["expect"][who]:
                bad.append(f"{pr['name']}: {who} pushed {[hex(x) for x in got[i]]}, want {[hex(x) for x in pr['expect'][who]]}")
            if viol[i]:
                bad.append(f"{pr['name']}: {who} logged {viol[i]}")
        frames, v = oracle.decode(wire, 40_000_000)
        if frames != list(pr["frames"]) or v:
            bad.append(f"{pr['name']}: the wire decodes to {frames}, {v[:3]}")
    return bad


TASK = Task(
    id="inv_od_query_bus",
    parties=("host", "dev"),
    sender="host",
    lines={"bus": "bus"},
    words=[0xC3A5, 0x0000, 0xFFFF, 0x1234, 0x8001],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_slow_2pct"],
    frames=lambda words, reply: list(zip(words, reply)),
    expect=lambda words, reply: list(words),             # dev pushes the requests
    expect_mon=lambda words, reply: [x for pair in zip(words, reply) for x in pair],
    reply=REPLY,                                         # dev's host words
    expect_back=lambda words, reply: list(reply),        # host pushes the replies
    replay_oracle=False,
    od={"bus"},
    probe=probe,
    frame_words=(1, 1),
    allowed=set(),
    decode_opts=dict(),
    tail=12_000,            # 300 us at 40 MHz: past the 100 us reply timeout
    max_ticks=330_000,      # 5 transactions at the slow limit take ~266,000 ticks
)
