from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_nibble_handshake")

_LINES = ("d0", "d1", "d2", "d3", "fst", "stb", "ack")

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40_000_000);
# a dict profile overrides the "nominal" one. The oracle's wire times both parties; a probe
# drives the other party's lines from it and checks the role under test.
PROBES = [
    dict(
        name="slow_sink",
        frames=[0xBEEF],
        profile=dict(ack_rise_ns=900_000, ack_fall_ns=900_000, jitter_ns=0),
        roles=("src", "mon"),
        drive=("ack",),           # the sink's line comes from the wire; src is under test
        expect={"src": [], "mon": [0xBEEF]},
        note="the sink takes 0.9 ms for each ack edge: src must wait at steps 2 and 4, "
             "never raise stb with ack high nor drop it before ack; its wire decodes "
             "with no violation",
    ),
    dict(
        name="instant_sink",
        frames=[0x1234, 0x7777],
        profile=dict(ack_rise_ns=50, ack_fall_ns=50, jitter_ns=0),
        roles=("src", "mon"),
        drive=("ack",),
        expect={"src": [], "mon": [0x1234, 0x7777]},
        note="the sink answers 50 ns (2 ticks, the card's least) after each stb edge: src must still keep setup "
             "and wait for ack low before the next stb",
    ),
    dict(
        name="fast_source",
        frames=[0x0F0F, 0xF0F0, 0x0000],
        profile="fast_limit",
        roles=("snk", "mon"),
        drive=("d0", "d1", "d2", "d3", "fst", "stb"),   # the source's lines come from the wire
        expect={"snk": [0x0F0F, 0xF0F0, 0x0000], "mon": [0x0F0F, 0xF0F0, 0x0000]},
        note="1 us setup and 50 ns responses: snk must latch each nibble on stb and "
             "acknowledge it (its ack replaces the wire's)",
    ),
    dict(
        name="slow_source",
        frames=[0xA5A5],
        profile=dict(su_ns=200_000, stb_fall_ns=900_000, next_ns=300_000, jitter_ns=0),
        roles=("snk", "mon"),
        drive=("d0", "d1", "d2", "d3", "fst", "stb"),
        expect={"snk": [0xA5A5], "mon": [0xA5A5]},
        note="the source holds stb for 0.9 ms after ack and pauses between nibbles: "
             "snk keeps ack high until stb falls and counts each nibble once",
    ),
]


def _ticks(ns):
    return max(1, -(-ns * 40 // 1000))        # ns at 40 MHz, rounded up


def _react(img, roles, words, other, ticks):
    """The attempt's `roles` on the model, tick by tick, with the oracle's other half on the
    lines it owns: `other(tick, wire)` sees the wire as the attempt drives it this tick (by line
    name) and returns the levels of the other party's lines. Returns each role's pushes, its
    violations, and the wire (by line name, from tick 4, as emu.trial.wire gives it)."""
    from emu.isa import TX_DEPTH
    from emu.model.bus import resolve
    from emu.model.engine import Engine
    eng = [Engine(img, r, name=f"E{i}") for i, r in enumerate(roles)]
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    backlog = {i: list(w) for i, w in words.items()}
    got = [[] for _ in eng]
    hist = {}
    for tick in range(ticks):
        for i, e in enumerate(eng):
            b = backlog.get(i, [])
            while b and len(e.tx) < TX_DEPTH:
                e.tx.append(b.pop(0))
            got[i].extend(e.rx)
            e.rx.clear()
        wire, _ = resolve(img.lines, [e.drv for e in eng])
        for n, v in other(tick, {n: wire[i] for n, i in idx.items()}).items():
            wire[idx[n]] = v
        if tick >= 4:
            for n, i in idx.items():
                ch = hist.setdefault(n, [(0, wire[i])])
                if wire[i] != ch[-1][1]:
                    ch.append((tick - 4, wire[i]))
        for e in eng:
            e.cycle(wire)
    for i, e in enumerate(eng):
        got[i].extend(e.rx)
    return got, [sorted({ev.kind for ev in e.events if ev.violation}) for e in eng], hist


class _Sink:
    """The oracle's sink: ack follows stb, `rise` and `fall` ticks after each of its edges."""
    def __init__(self, rise, fall):
        self.rise, self.fall, self.ack, self.due, self.stb = rise, fall, 0, None, 0

    def __call__(self, tick, w):
        if w["stb"] != self.stb:
            self.stb = w["stb"]
            self.due = (tick + (self.rise if self.stb else self.fall), self.stb)
        if self.due and tick >= self.due[0]:
            self.ack, self.due = self.due[1], None
        return {"ack": self.ack}


class _Source:
    """The oracle's source: each nibble's data, `su` ticks later stb, `stb_fall` after it sees ack
    rise stb falls, `next` after it sees ack fall the next nibble's data (`word_gap` more before a
    word's first nibble), as oracle.waveform times them."""
    def __init__(self, frames, p):
        self.nibs = [((w >> (12 - 4 * i)) & 0xF, int(i == 0)) for w in frames for i in range(4)]
        self.p = {k: _ticks(v) if v else 0 for k, v in p.items()}
        self.lv = {n: 0 for n in ("d0", "d1", "d2", "d3", "fst", "stb")}
        self.state, self.at, self.k = "data", self.p["lead_ns"], 0

    def __call__(self, tick, w):
        p = self.p
        if self.state == "data" and self.k < len(self.nibs) and tick >= self.at:
            nib, f = self.nibs[self.k]
            self.lv.update({f"d{i}": nib >> i & 1 for i in range(4)}, fst=f)
            self.state, self.at = "setup", tick + p["su_ns"]
        elif self.state == "setup" and tick >= self.at:
            self.lv["stb"], self.state = 1, "wait_ack"
        elif self.state == "wait_ack" and w["ack"] == 1:
            self.state, self.at = "hold", tick + p["stb_fall_ns"]
        elif self.state == "hold" and tick >= self.at:
            self.lv["stb"], self.state = 0, "wait_low"
        elif self.state == "wait_low" and w["ack"] == 0:
            self.k += 1
            gap = p["word_gap_ns"] if self.k % 4 == 0 else 0
            self.state, self.at = "data", tick + p["next_ns"] + gap
        return dict(self.lv)


def probe(img):
    """Each of PROBES: the role under test and the monitor against the oracle's other half,
    answering on the wire as the attempt's own edges come (the card's limits)."""
    from emu.isa import Role
    bad = []
    for pr in PROBES:
        p = dict(oracle.PROFILES["nominal"] if isinstance(pr["profile"], dict) else oracle.PROFILES[pr["profile"]])
        if isinstance(pr["profile"], dict):
            p.update(pr["profile"])
        p["jitter_ns"] = 0
        n = len(pr["frames"])
        if "ack" in pr["drive"]:          # src under test, against a sink
            roles, words = (Role.P0, Role.MON), {0: list(pr["frames"])}
            other = _Sink(_ticks(p["ack_rise_ns"]), _ticks(p["ack_fall_ns"]))
            ticks = 4 * n * (other.rise + other.fall + 2_000) + 4_000
        else:                             # snk under test, against a source
            roles, words = (Role.P1, Role.MON), {}
            other = _Source(pr["frames"], p)
            ticks = 4 * n * sum(_ticks(p[k]) + 2_000 for k in ("su_ns", "stb_fall_ns", "next_ns", "word_gap_ns")) + 4_000
        got, viol, wire = _react(img, roles, words, other, ticks)
        names = ("src" if roles[0] == Role.P0 else "snk", "mon")
        for i, who in enumerate(names):
            if got[i] != pr["expect"][who]:
                bad.append(f"{pr['name']}: {who} pushed {[hex(x) for x in got[i]]}, want {[hex(x) for x in pr['expect'][who]]}")
            if viol[i]:
                bad.append(f"{pr['name']}: {who} logged {viol[i]}")
        frames, v = oracle.decode(wire, 40_000_000)
        if frames != list(pr["frames"]) or v:
            bad.append(f"{pr['name']}: the wire decodes to {[hex(x) for x in frames]}, {v[:3]}")
    return bad


TASK = Task(
    id="inv_nibble_handshake",
    parties=("src", "snk"),
    sender="src",
    lines={n: n for n in _LINES},
    words=[0xBEEF, 0x7777, 0x0000, 0x1234, 0xFEDC],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_typical"],
    frames=lambda words: list(words),
    expect=lambda words: list(words),
    reply=[],                           # snk's host gives no words; snk answers on ack
    expect_back=lambda words: [],       # src pushes nothing
    replay_oracle=False,
    od=set(),
    probe=probe,
    frame_words=(1, 0),
    allowed=set(),
    decode_opts=dict(),
    tail=4_000,             # 100 us at 40 MHz
    max_ticks=20_000,       # roles runs the attempt's own src and snk: a reference takes ~3,600 ticks for the 5 words; a polling monitor runs all of it
)
