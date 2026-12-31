from pathlib import Path
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import CLK, OFFSET, Task, glitches, load, wire

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_modbus_rtu_06")

WORDS = [0x0001, 0x0003,      # first frame: 2 words a side, pushes 2 (monitor 4)
         0xA55A, 0xFFFF,
         0x8000, 0x0000]


def _pairs(words):
    return [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2)]


def frames(words, reply=None):
    return [(17, r, v) for r, v in _pairs(words)]


def expect(words, reply=None):            # slave pushes each request's register, value
    return list(words)


def expect_back(words, reply=None):       # master pushes each echo reply's register, value
    return list(words)


def expect_mon(words, reply=None):        # request then reply, per exchange
    out = []
    for r, v in _pairs(words):
        out += [r, v, r, v]
    return out


TASK = Task(
    id="real_a_modbus_rtu_write_register",
    parties=("master", "slave"),
    sender="master",
    lines={"mtx": "mtx", "stx": "stx"},
    words=WORDS,
    reply=list(WORDS),        # slave host: the echo words, 2 per exchange
    oracle=oracle,
    profiles=["nominal_19200_8e1", "fast_limit_19200_8e1", "slow_limit_19200_8e1",
              "usb_rs485_adapter_19200_8e1"],
    decode_opts=dict(profile="nominal_19200_8e1"),
    frames=frames,
    expect=expect,
    expect_back=expect_back,
    expect_mon=expect_mon,
    replay_oracle=False,
    od=set(),
    frame_words=(2, 2),
    allowed=set(),
    tail=200_000,             # 5 ms
    max_ticks=1_950_000,      # the roles run: nominal 1.80M ticks, the sender 2 % slow 1.83M
    probe=lambda img: probe(img),
)

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40e6).
# "test" names the roles under test: those roles get the other lines replayed from the wire
# (for the master: its own request comes from its host words; replay stx so the reply starts
# the stated time after the master's request ends). "push" is what each tested role must push,
# "reply" the tested slave's host words, "sends" the frames the oracle must decode from the
# tested role's own line (slave: the replies it sends; none = it stays idle).
PROBES = [
    dict(name="request_bad_crc",
         why="the slave must check the CRC: no push and no reply for a corrupt request",
         frames=[dict(addr=17, reg=0x0010, value=0x1111, bad_crc=True), (17, 0x0020, 0x2222)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0020, 0x2222],
         push={"slave": [0x0020, 0x2222], "mon": [0x0020, 0x2222, 0x0020, 0x2222]},
         sends={"slave": "exactly one reply, the echo of 0x0020/0x2222, 2.0-20 ms after the second request"}),
    dict(name="request_bad_parity",
         why="a parity error in any character makes the frame invalid even if the CRC is right",
         frames=[dict(addr=17, reg=0x0011, value=0x0001, bad_parity=4), (17, 0x0021, 0x0002)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0021, 0x0002],
         push={"slave": [0x0021, 0x0002], "mon": [0x0021, 0x0002, 0x0021, 0x0002]},
         sends={"slave": "exactly one reply, the echo of 0x0021/0x0002"}),
    dict(name="other_address",
         why="the slave answers only address 17",
         frames=[dict(addr=18, reg=0x0030, value=0x3333), (17, 0x0031, 0x3334)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0031, 0x3334],
         push={"slave": [0x0031, 0x3334], "mon": [0x0031, 0x3334, 0x0031, 0x3334]},
         sends={"slave": "exactly one reply, the echo of 0x0031/0x3334"}),
    dict(name="broadcast",
         why="address 0 is a broadcast: the slave acts on it (pushes) but must not reply",
         frames=[(0, 0x0040, 0x4444), (17, 0x0041, 0x4445)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0041, 0x4445],
         push={"slave": [0x0040, 0x4444, 0x0041, 0x4445],
               "mon": [0x0040, 0x4444, 0x0041, 0x4445, 0x0041, 0x4445]},
         sends={"slave": "exactly one reply, the echo of 0x0041/0x4445 (none after the broadcast)"}),
    dict(name="reply_bad_crc",
         why="the master must check the reply's CRC",
         frames=[dict(addr=17, reg=0x0050, value=0x5555, reply_bad_crc=True)],
         profile="nominal_19200_8e1",
         test=("master", "mon"),
         words=[0x0050, 0x5555],
         push={"master": [], "mon": [0x0050, 0x5555]},
         sends={"master": "the request 0x0050/0x5555"}),
    dict(name="slow_reply",
         why="a slave may take up to 20 ms to answer; the master must still read it",
         frames=[dict(addr=17, reg=0x0060, value=0x6666, reply_delay_ns=19_000_000)],
         profile="nominal_19200_8e1",
         test=("master", "mon"),
         words=[0x0060, 0x6666],
         push={"master": [0x0060, 0x6666], "mon": [0x0060, 0x6666, 0x0060, 0x6666]},
         sends={"master": "the request 0x0060/0x6666"}),
]


ROLES = {"master": Role.P0, "slave": Role.P1, "mon": Role.MON}
NS = CLK / 1e9


def _bad_sends(t, img, want, keep):
    """What is wrong with the tested party's own line: the decoded exchanges against `want`, and
    the violations the decoder reports that `keep` picks (the tested party's)."""
    got, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
    out = [] if got == want else [f"the wire decodes as {got}, want {want}"]
    return out + sorted({m for _, m in viol if keep(m)})


def _slave(img, p):
    """The oracle's requests forced onto mtx; the slave answers on stx."""
    waves = oracle.waveform(p["frames"], p["profile"], CLK, rng_seed=3)
    end = waves["mtx"][-1][0] + OFFSET
    s = System([EngineSpec(img, ROLES[r]) for r in p["test"]],
               glitches=glitches({"mtx": waves["mtx"]}, img, TASK.lines, 10 * end))
    s.host_push(0, list(p["reply"]))
    t = s.run(end + 1_000_000)          # 25 ms: room for a reply up to 20 ms late
    want, _ = oracle.decode(waves, CLK)
    bad = _bad_sends(t, img, want, lambda m: m.startswith("stx") or "reply" in m)
    return t, [f"{p['name']}: the slave's replies: {b}" for b in bad]


def _master(img, p):
    """The master's request, and the oracle's reply forced onto stx the profile's (or the
    frame's) delay after that request ends: one run finds the end, the second has the reply."""
    names = [ln.name for ln in img.lines]
    stx = names.index(TASK.lines["stx"])

    def run(gl):
        s = System([EngineSpec(img, ROLES[r]) for r in p["test"]], glitches=gl)
        s.host_push(0, list(p["words"]))
        return s.run(2_000_000)
    t = run([])
    w = wire(t, img, TASK.lines)
    chars = oracle._chars(oracle._Line(w["mtx"], 1 / NS), "mtx", [])
    if len(chars) < 8:
        return t, [f"{p['name']}: the master sent {len(chars)} characters, not a request"]
    mine = chars[7]["end"] * NS + 4                       # run ticks, as `wire` counts from tick 4
    waves = oracle.waveform(p["frames"], p["profile"], CLK, rng_seed=3)
    d = oracle._norm(p["frames"][0])
    theirs = (100_000 + 8 * oracle.CHAR_BITS * oracle.PROFILES[p["profile"]]["bit_ns"]) * NS
    shift = round(mine - theirs)
    ch = waves["stx"]
    gl = [Glitch(stx, a + shift, b - a, 0) for (a, v), (b, _) in zip(ch, ch[1:]) if v == 0]
    t = run(gl)
    want = [(17, d["reg"], d["value"])] if not d["reply_bad_crc"] else []
    bad = _bad_sends(t, img, want, lambda m: m.startswith("mtx") or "request" in m)
    return t, [f"{p['name']}: the master's request: {b}" for b in bad]


def probe(img):
    bad = []
    for p in PROBES:
        t, wrong = (_master if "master" in p["test"] else _slave)(img, p)
        bad += wrong
        for name, et in zip(p["test"], t.engines):
            if et.rx != p["push"][name]:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in p['push'][name]]}")
            if p["name"] in CLEAN and et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({e.kind for e in et.violations})}")
    return bad


CLEAN = {"other_address", "broadcast", "slow_reply"}    # every frame on the wire valid
