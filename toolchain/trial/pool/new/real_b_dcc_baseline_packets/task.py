from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_dcc_baseline")

WORDS = [0x0360, 0x0461, 0xFF00, 0x0000, 0x7F3F, 0x8001, 0xC0FF]
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "typical_booster"]


def _span(words):
    """Ticks the slowest profile's wire takes, at 40 MHz."""
    return max(oracle.waveform(words, p, 40_000_000)["track"][-1][0] for p in PROFILE_NAMES)


def _worst(words):
    """Ticks the slowest station the card allows takes: 61 and 200 us halves, 20-one preambles,
    a stream per packet, 3 ms before the first and 3 ms high and low between streams."""
    worst = dict(half1=61000, half0=200000, preamble=20, lead=3000000, hold=3000000, idle=3000000,
                 jitter=0, per_packet=True)
    return oracle.waveform(words, worst, 40_000_000)["track"][-1][0]


TASK = Task(
    id="real_b_dcc_baseline_packets",
    parties=("station", "decoder"),
    sender="station",
    lines={"track": "track"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=lambda words: list(words),
    expect=lambda words: list(words),
    od=set(),
    frame_words=(1, 0),
    allowed=set(),
    decode_opts={},
    tail=80_000,                       # 2 ms for the last push after the stream's hold
    max_ticks=_worst(WORDS) + 200_000,  # the slowest legal station, then 5 ms
    probe=lambda img: probe(img),
)

# Scenarios a clean frame can't show. `wire` = oracle.waveform(frames, profile, 40e6);
# the wire stands in for `station`; `push` = what each receiving role must push.
PROBES = [
    dict(name="bad_error_byte",
         why="a packet whose error byte is wrong must be dropped; reception resumes after it",
         frames=[0x0360, {"word": 0x0461, "xor": 0x00}, 0x0562], profile="nominal",
         push={"decoder": [0x0360, 0x0562], "mon": [0x0360, 0x0562]},
         allowed=["error byte is not the XOR of the packet"]),
    dict(name="ten_preamble_ones",
         why="a receiver must accept a preamble of 10 ones (the sender minimum is 14)",
         frames=[{"word": 0x0123, "preamble": 10}, {"word": 0x0456, "preamble": 10}],
         profile="nominal",
         push={"decoder": [0x0123, 0x0456], "mon": [0x0123, 0x0456]},
         allowed=["preamble shorter than the sender minimum"]),
    dict(name="receiver_limit_short",
         why="halves of 52 us and 90 us (receiver limits) must still be read",
         frames=[0x0A55, 0x0BAA], profile="rx_limit_short",
         push={"decoder": [0x0A55, 0x0BAA], "mon": [0x0A55, 0x0BAA]},
         allowed=["one-half outside the sender's range",
                  "zero-half outside the sender's range"]),
    dict(name="receiver_limit_long",
         why="halves of 64 us and 200 us (receiver limits) must still be read",
         frames=[0x0A55, 0x0BAA], profile="rx_limit_long",
         push={"decoder": [0x0A55, 0x0BAA], "mon": [0x0A55, 0x0BAA]},
         allowed=["one-half outside the sender's range"]),
]


ROLES = {"decoder": 1, "mon": 2}


def probe(img):
    """Each PROBES scenario: the oracle's station forced onto `track`, into the decoder and a
    monitor alone; each must push `push` and log no violation."""
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    from emu.trial import CLK, OFFSET, glitches
    bad = []
    for p in PROBES:
        waves = oracle.waveform(p["frames"], p["profile"], CLK, rng_seed=3)
        end = max(ch[-1][0] for ch in waves.values()) + OFFSET
        roles = [Role(ROLES[n]) for n in p["push"]]
        s = System([EngineSpec(img, r) for r in roles], glitches=glitches(waves, img, TASK.lines, 10 * end + TASK.tail))
        t = s.run(end + TASK.tail)
        for name, et in zip(p["push"], t.engines):
            if et.rx != p["push"][name]:
                bad.append(f"{p['name']}: {name} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in p['push'][name]]}")
            if et.violations:
                bad.append(f"{p['name']}: {name} logged {sorted({str(e.kind) for e in et.violations})}")
    return bad
