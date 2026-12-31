from pathlib import Path
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import CLK, OFFSET, Task, glitches, load, wire

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_biss_c")

# The oracle's frames are (w0, w1) = (MT << 8 | nE << 1 | nW, ST). The host words are the 26 data
# bits in wire order (the card): word 0 = MT << 8 | ST >> 8, word 1 = (ST & 0xFF) << 2 | nE << 1 | nW.


def to_host(w0, w1):
    return [(w0 & 0xFF00) | w1 >> 8, (w1 & 0xFF) << 2 | (w0 & 3)]


def to_oracle(h0, h1):
    return ((h0 & 0xFF00) | (h1 & 3), (h0 & 0xFF) << 8 | (h1 >> 2) & 0xFF)


# encoder words, 2 per read
READS = [(0x0103, 0x1234),      # first frame: enc 2 words, master 1 word, pushes 2
         (0x0003, 0x0000),
         (0xFF02, 0xFFFF),
         (0x8001, 0xA5C3),
         (0x0000, 0x8000)]
WORDS = [w for r in READS for w in to_host(*r)]


def _pairs(words):
    return [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2)]


def frames(words, reply=None):
    return [to_oracle(*p) for p in _pairs(words)]


def expect(words, reply=None):            # master pushes both words of every read
    return list(words)


def expect_back(words, reply=None):       # the encoder pushes nothing
    return []


def expect_mon(words, reply=None):
    return list(words)


TASK = Task(
    id="real_a_biss_c_position_read",
    parties=("enc", "master"),
    sender="enc",
    lines={"ma": "ma", "slo": "slo"},
    words=WORDS,
    reply=[0x0000] * (len(WORDS) // 2),   # master host: one "do a read" word per read
    oracle=oracle,
    profiles=["nominal_500k", "fast_encoder_500k", "slow_encoder_500k", "fast_master_500k",
              "busy_encoder_500k"],
    decode_opts=dict(profile="nominal_500k"),
    frames=frames,
    expect=expect,
    expect_back=expect_back,
    expect_mon=expect_mon,
    replay_oracle=False,
    od=set(),
    frame_words=(2, 1),
    allowed=set(),
    tail=4_000,               # 100 us
    max_ticks=70_000,         # the roles run: 5 reads 275 us apart, 1.38 ms (55 000 ticks)
    probe=lambda img: probe(img),
)

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40e6).
# "test": the roles under test. Lines the tested role does not own come from the wire; for a tested
# master, `slo` must be played by a reactive encoder that follows the master's own MA rising edges
# with the frame's bits and the profile's delays (the oracle's waveform shows what it sends per
# rising edge). "push": what each tested role must push. "reply": the tested master's host words.
# For a tested master, oracle.decode of the resulting wire must report no
# "MA ..." / "frames start ..." violation.
PROBES = [
    dict(name="bad_crc",
         why="the master must check the inverted CRC-6 and drop the read",
         frames=[dict(w0=0x0103, w1=0x1234, bad_crc=True), (0x0203, 0x5678)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x0203, 0x5678], "mon": [0x0203, 0x5678]}),
    dict(name="busy_encoder",
         why="a slow encoder sends 8 busy 0s after ACK; the master keeps clocking until STR",
         frames=[dict(w0=0x7F01, w1=0x0F0F, busy=8), dict(w0=0x0002, w1=0xF0F0, busy=3)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x7F01, 0x0F0F, 0x0002, 0xF0F0], "mon": [0x7F01, 0x0F0F, 0x0002, 0xF0F0]}),
    dict(name="long_timeout",
         why="an encoder may hold SLO low for 40 us after STP; the master must wait for SLO high",
         frames=[dict(w0=0x0001, w1=0x1111, timeout_ns=39_000), dict(w0=0x0002, w1=0x2222, timeout_ns=39_000)],
         profile="slow_encoder_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x0001, 0x1111, 0x0002, 0x2222], "mon": [0x0001, 0x1111, 0x0002, 0x2222]}),
    dict(name="fast_master",
         why="the encoder must keep up with an MA phase of 830 ns and a 256 us cycle",
         frames=[(0x0103, 0x1234), (0xFF02, 0xFFFF), (0x8001, 0xA5C3)],
         profile="fast_master_500k",
         test=("enc",),
         words=[0x0103, 0x1234, 0xFF02, 0xFFFF, 0x8001, 0xA5C3],
         push={"enc": []},
         sends={"enc": "oracle.decode of ma (replayed) + the encoder's slo gives the 3 frames and no violation"}),
    dict(name="no_ack",
         why="with no encoder answering (SLO stays high) the master must push nothing",
         frames=[dict(w0=0x0001, w1=0x0001, no_ack=True)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000],
         push={"master": [], "mon": []}),
]


# The probes. PROBES above give frames in the oracle's form; `push` and `words` are converted to host words.
ROLES = {"enc": Role.P0, "master": Role.P1, "mon": Role.MON}


def _host(pairs):
    return [w for i in range(0, len(pairs), 2) for w in to_host(pairs[i], pairs[i + 1])]


def _encoder(rises_by_frame, frames, profile):
    """A reactive encoder: slo's (tick, level) changes for the master's rises, frame by frame,
    as the oracle's waveform has them (its delay and timeout taken at the profile's middle)."""
    p = oracle.PROFILES[profile]
    out = []
    for f, rises in zip(frames, rises_by_frame):
        d = oracle._norm(f)
        busy = d["busy"] if d["busy"] is not None else p["busy"][0]
        bits = oracle.data_bits(d["w0"], d["w1"])
        c = oracle.crc6(bits) ^ 0x3F ^ (0x04 if d["bad_crc"] else 0)
        seq = [None, 0] + [0] * busy + [1, d["cds"]] + bits + [(c >> (5 - k)) & 1 for k in range(6)] + [0]
        if d["no_ack"]:
            seq = [None] + [1] * (len(seq) - 1)
        dl = round(sum(p["slo_delay_ns"]) / 2 * CLK / 1e9)
        to = round((d["timeout_ns"] if d["timeout_ns"] is not None else sum(p["timeout_ns"]) / 2) * CLK / 1e9)
        for k, r in enumerate(rises[:len(seq)]):
            if seq[k] is not None:
                out.append((r + dl, seq[k]))
        if rises:
            out.append((rises[-1] + to, 1))
    lv, ch = 1, []
    for t, v in sorted(out):
        if v != lv:
            ch.append((t, v))
            lv = v
    return ch


def _rises(t, img):
    """The master's MA rises, grouped by frame (a frame starts at a fall after 5 us of MA high)."""
    edges = t.wire_edges[[ln.name for ln in img.lines].index(TASK.lines["ma"])]
    out, lv, last_rise = [], 1, None
    for e in edges:
        lv ^= 1
        if lv == 0 and (last_rise is None or e - last_rise > oracle.FRAME_END_NS * CLK // 10**9):
            out.append([])
        if lv == 1 and out:
            out[-1].append(e)
            last_rise = e
    return out


def _master(img, p):
    """The master and the monitor against the reactive encoder: run until its answers match the
    master's edges (each run's MA rises give the next run's SLO)."""
    slo_i = [ln.name for ln in img.lines].index(TASK.lines["slo"])
    reply = p["reply"]
    ch = []
    for _ in range(20):
        gl = [Glitch(slo_i, a, b - a, 0) for (a, v), (b, _) in zip(ch, ch[1:] + [(10**8, 1)]) if v == 0]
        s = System([EngineSpec(img, ROLES[r]) for r in p["test"]], glitches=gl)
        s.host_push(0, list(reply))
        t = s.run(40_000 * (len(p["frames"]) + 1))
        new = _encoder(_rises(t, img), p["frames"], p["profile"])
        if new == ch:
            return t, []
        ch = new
    return t, [f"{p['name']}: the master's edges never settled against the reactive encoder"]


def probe(img):
    bad = []
    for p in PROBES:
        if p["test"] == ("enc",):
            waves = oracle.waveform(p["frames"], p["profile"], CLK, rng_seed=3)
            end = max(ch[-1][0] for ch in waves.values()) + OFFSET
            s = System([EngineSpec(img, Role.P0)], glitches=glitches({"ma": waves["ma"]}, img, TASK.lines, 10 * end + TASK.tail))
            s.host_push(0, _host(p["words"]))
            t = s.run(end + TASK.tail)
            got, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
            want = [oracle._norm(f) for f in p["frames"]]
            want = [(f["w0"], f["w1"]) for f in want]
            if got != want:
                bad.append(f"{p['name']}: the encoder's frames decode as {got}, want {want}")
            if viol:
                bad.append(f"{p['name']}: the encoder's wire: {sorted({m for _, m in viol})}")
            ets = t.engines
        else:
            t, wrong = _master(img, p)
            bad += wrong
            _, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
            mv = sorted({m for _, m in viol if m.startswith("MA") or "frames start" in m})
            if mv:
                bad.append(f"{p['name']}: the master's MA: {mv}")
            ets = t.engines
        for name, et in zip(p["test"], ets):
            want = _host(p["push"][name])
            if et.rx != want:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in want]}")
            if et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({e.kind for e in et.violations})}")
    return bad
