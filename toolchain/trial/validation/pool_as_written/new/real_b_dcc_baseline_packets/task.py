from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_dcc_baseline")

WORDS = [0x0360, 0x0461, 0xFF00, 0x0000, 0x7F3F, 0x8001, 0xC0FF]
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "typical_booster"]


def _span(words):
    """Ticks the slowest profile's wire takes, at 40 MHz."""
    return max(oracle.waveform(words, p, 40_000_000)["track"][-1][0] for p in PROFILE_NAMES)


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
    od=[],
    frame_words=(1, 0),
    allowed=[],
    decode_opts={},
    tail=80_000,                       # 2 ms for the last push after the stream's hold
    max_ticks=_span(WORDS) + 400_000,  # slowest wire + 10 ms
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
