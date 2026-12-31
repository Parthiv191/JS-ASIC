from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_cbm_iec_serial")

# Three messages; bit 8 marks each message's last byte (sent with EOI).
WORDS = [0x41, 0x42, 0x143, 0x1FF, 0x00, 0x55, 0xAA, 0x180, 0x0F, 0x1F0]
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "drive_like"]


def _span(words):
    return max(max(e[-1][0] for e in oracle.waveform(words, p, 40_000_000).values())
               for p in PROFILE_NAMES)


TASK = Task(
    id="real_b_cbm_iec_serial",
    parties=("talker", "listener"),
    sender="talker",
    lines={"clk": "clk", "data": "data"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=lambda words: list(words),          # one frame per byte: byte | EOI << 8
    expect=lambda words: list(words),          # the listener pushes the same words
    expect_mon=lambda words: list(words),
    expect_back=None,                          # the talker pushes nothing
    replay_oracle=False,
    od={"clk", "data"},
    frame_words=(1, 0),
    allowed=set(),
    decode_opts={},
    tail=80_000,                               # 2 ms for the last handshake and push
    max_ticks=_span(WORDS) + 400_000,
    probe=lambda img: probe(img),
)

# Scenarios a clean chip-to-chip run can't show. `wire` = oracle.waveform(frames, profile, 40e6)
# with both parties on it; `stands_in_for` names the party the wire replaces (the chip plays the
# other one and the monitor); `push` = what each chip role must push. A chip talker must also
# produce a wire that decodes with no violation.
PROBES = [
    dict(name="slow_listener",
         why="a listener at the slow limits (answers the start after 900 us, ready-for-data "
             "2 ms after ready-to-send, frame acknowledge 1 ms after the last bit): the talker "
             "must wait for each handshake",
         frames=[0x10, 0x20, 0x130], profile="slow_limit",
         stands_in_for=["listener"],
         push={"talker": [], "mon": [0x10, 0x20, 0x130]}),
    dict(name="fast_talker",
         why="a talker at the fast limits (clk pulled 2 us after ready-for-data, 25 us low / "
             "20 us high per bit, data set 4 us after clk falls): the listener must read it",
         frames=[0x10, 0xEF, 0x130, 0x1C3], profile="fast_limit",
         stands_in_for=["talker"],
         push={"listener": [0x10, 0xEF, 0x130, 0x1C3], "mon": [0x10, 0xEF, 0x130, 0x1C3]}),
    dict(name="slow_talker",
         why="a talker at the slow limits (150 us before a byte, 60 us after the EOI "
             "acknowledge, 200 us low / 100 us high per bit): the listener must not take a slow "
             "byte for an EOI, and must read the bits",
         frames=[0x10, 0xEF, 0x130, 0x1C3], profile="slow_limit",
         stands_in_for=["talker"],
         push={"listener": [0x10, 0xEF, 0x130, 0x1C3], "mon": [0x10, 0xEF, 0x130, 0x1C3]}),
]


# ---- the probe: the oracle's other party, at a profile's limits, answering the chip's edges
NS = 0.04                 # ticks per ns at 40 MHz
EOI_WAIT = 8000           # the listener takes clk high 200 us after its ready-for-data as an EOI
MARGIN = 120_000          # each run goes 3 ms past the simulated party's last action
ROUNDS = 80


def _t(p, key):
    return int(round(p[key] * NS))


def _edges(trace, i):
    """(tick, level) changes of wire i (idle high, open drain: the first change is a fall)."""
    return [(t, k % 2) for k, t in enumerate(trace.wire_edges[i])]


def _pulls(trace, eng, i):
    """(tick, pulled) changes of engine `eng`'s drive of line i."""
    out, last = [], None
    for tick, drv in enumerate(trace.engines[eng].drives):
        v = drv[i] == 0
        if v != last:
            if last is not None:
                out.append((tick, v))
            last = v
    return out


def _lows(changes, end):
    """[start, stop) intervals where a list of (tick, pulled) changes is pulled."""
    out, start = [], None
    for t, v in sorted(changes):
        if v and start is None:
            start = t
        elif not v and start is not None:
            out.append((start, t))
            start = None
    if start is not None:
        out.append((start, end))
    return out


def _listener(trace, ci, p, horizon):
    """The oracle's listener's data pulls, reacting to the chip talker's clk: (tick, pulled)."""
    clk = _edges(trace, ci)
    falls = [t for t, lv in clk if lv == 0]
    rises = [t for t, lv in clk if lv == 1]
    act = []

    def nxt(lst, after):
        return next((t for t in lst if t > after), None)

    f = nxt(falls, 0)
    while f is not None:                                  # a message
        act.append((f + _t(p, "lp"), True))
        eoi = False
        while True:
            r = nxt(rises, act[-1][0])                    # B1, after the listener's pull
            if r is None:
                return act
            u = r + _t(p, "rfd")
            act.append((u, False))                        # B2 (or the message's end)
            if eoi:
                break
            cf = nxt(falls, u)
            if cf is None or cf > u + EOI_WAIT:
                if u + EOI_WAIT > horizon and cf is None:
                    return act                            # not decided yet
                eoi = True
                a = u + _t(p, "tye")
                act += [(a, True), (a + _t(p, "tei"), False)]
                cf = nxt(falls, a + _t(p, "tei"))
                if cf is None:
                    return act
            fl = cf
            for _ in range(8):
                fl = nxt(falls, nxt(rises, fl) or horizon)
                if fl is None:
                    return act
            act.append((fl + _t(p, "tf"), True))          # B6
        f = nxt(falls, act[-1][0])
    return act


def _talker(trace, li, di, frames, p):
    """The oracle's talker's clk and data pulls, reacting to the chip listener's data drive:
    ({line: [(tick, pulled)]}, done)."""
    from emu.trial import OFFSET
    lst = _pulls(trace, li, di)
    pulls = [t for t, v in lst if v]
    rels = [t for t, v in lst if not v]
    clk, data = [], []

    def nxt(seq, after):
        return next((t for t in seq if t > after), None)

    t = OFFSET + _t(p, "lead")
    for mi, msg in enumerate(oracle.messages(frames)):
        if mi:
            t += _t(p, "idle")
        clk.append((t, True))                             # M1
        ref = nxt(pulls, t)
        if ref is None:
            return {"clk": clk, "data": data}, False
        for w in msg:
            b1 = ref + _t(p, "tbb")
            clk.append((b1, False))
            u = nxt(rels, b1)
            if u is None:
                return {"clk": clk, "data": data}, False
            if w & 0x100:
                a = nxt(pulls, u)
                ar = a and nxt(rels, a)
                if ar is None:
                    return {"clk": clk, "data": data}, False
                cf = ar + _t(p, "tr")
            else:
                cf = u + _t(p, "tne")
            clk.append((cf, True))
            fall = cf
            for k in range(8):
                rise = fall + _t(p, "ts")
                nf = rise + _t(p, "tv")
                if not (w >> k) & 1:
                    data += [(fall + _t(p, "dset"), True), (nf + _t(p, "rel"), False)]
                clk += [(rise, False), (nf, True)]
                fall = nf
            ref = nxt(pulls, fall)                        # B6
            if ref is None:
                return {"clk": clk, "data": data}, False
        b1 = ref + _t(p, "tbb")
        clk.append((b1, False))                           # the message's end
        u = nxt(rels, b1)
        if u is None:
            return {"clk": clk, "data": data}, False
        t = u
    return {"clk": clk, "data": data}, True


def probe(img):
    from emu.isa import Role
    from emu.model.system import EngineSpec, Glitch, System
    from emu.trial import CLK, wire
    idx = {ln.name: k for k, ln in enumerate(img.lines)}
    ci, di = idx[TASK.lines["clk"]], idx[TASK.lines["data"]]
    bad = []
    for p in PROBES:
        prof = oracle.PROFILES[p["profile"]]
        talker_test = p["stands_in_for"] == ["listener"]
        roles = [Role.P0, Role.MON] if talker_test else [Role.P1, Role.MON]
        names = ["talker", "mon"] if talker_test else ["listener", "mon"]

        def run(gl, ticks):
            s = System([EngineSpec(img, r) for r in roles], glitches=gl)
            if talker_test:
                s.host_push(0, p["frames"])
            return s.run(ticks)

        gl, last, horizon, t, done = [], None, MARGIN, None, False
        for _ in range(ROUNDS):
            t = run(gl, horizon)
            if talker_test:
                act = _listener(t, ci, prof, horizon)
                lows = {di: act}
                done = len(t.engines[1].rx) == len(p["frames"]) and act == last
            else:
                acts, done = _talker(t, 0, di, p["frames"], prof)
                lows = {ci: acts["clk"], di: acts["data"]}
                act = acts
            if act == last and (done or not talker_test):
                break
            last = act
            end = max((x for v in lows.values() for x, _ in v), default=0)
            horizon = end + MARGIN
            gl = [Glitch(i, a, b - a, 0) for i, ch in lows.items() for a, b in _lows(ch, horizon * 4)]
        else:
            bad.append(f"{p['name']}: the other party never finished ({ROUNDS} rounds)")
        frames, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
        if frames != p["frames"] or viol:
            bad.append(f"{p['name']}: the wire decodes to {[hex(x) for x in frames]}, {viol[:3]}")
        for name, et in zip(names, t.engines):
            if et.rx != p["push"][name]:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in p['push'][name]]}")
            if et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({str(e.kind) for e in et.violations})}")
    return bad
