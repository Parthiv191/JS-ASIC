from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_track2_clock_data")

WORDS = [0x1234, 0x5678,      # first frame: 2 words, pushes 2
         0x0000, 0x0000,
         0x9081, 0x7265]


def _pairs(words):
    return [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2)]


def frames(words):
    return _pairs(words)


def expect(words):
    return list(words)


TASK = Task(
    id="real_a_track2_clock_data_reader",
    parties=("reader", "panel"),
    sender="reader",
    lines={"cls": "cls", "clk": "clk", "dat": "dat"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal_200us", "fast_limit", "slow_limit", "hand_swipe"],
    decode_opts=dict(profile="nominal_200us"),
    frames=frames,
    expect=expect,
    od=[],
    frame_words=(2, 0),
    allowed=[],
    tail=40_000,              # 1 ms
    max_ticks=11_200_000,     # slowest replay wire (slow_limit, 580 us bits) ~10.75M; a chip run at 200 us bits ~2.7M
)

# Scenarios a clean run can't show: replay oracle.waveform(frames, profile, 40e6) on cls/clk/dat;
# each tested role must push exactly "push".
PROBES = [
    dict(name="bad_lrc",
         why="the receiver must check the LRC",
         frames=[dict(w0=0x1234, w1=0x5678, bad_lrc=True), (0x2468, 0x1357)],
         profile="nominal_200us",
         test=("panel", "mon"),
         push={"panel": [0x2468, 0x1357], "mon": [0x2468, 0x1357]}),
    dict(name="bad_char_parity",
         why="the receiver must check every character's odd parity (here digit 4)",
         frames=[dict(w0=0x1234, w1=0x5678, bad_parity=4), (0x2468, 0x1357)],
         profile="nominal_200us",
         test=("panel", "mon"),
         push={"panel": [0x2468, 0x1357], "mon": [0x2468, 0x1357]}),
    dict(name="seven_digits",
         why="a swipe with 7 digits between the sentinels is not a valid 8-digit card",
         frames=[dict(w0=0, w1=0, digits=[1, 2, 3, 4, 5, 6, 7]), (0x9876, 0x5432)],
         profile="nominal_200us",
         test=("panel", "mon"),
         push={"panel": [0x9876, 0x5432], "mon": [0x9876, 0x5432]}),
    dict(name="hand_swipe",
         why="the bit period wanders 150-500 us from bit to bit; bit timers fail, strobe followers pass",
         frames=[(0x1234, 0x5678), (0x0000, 0x0000), (0x9999, 0x9999)],
         profile="hand_swipe", rng_seed=1,
         test=("panel", "mon"),
         push={"panel": [0x1234, 0x5678, 0x0000, 0x0000, 0x9999, 0x9999],
               "mon": [0x1234, 0x5678, 0x0000, 0x0000, 0x9999, 0x9999]}),
    dict(name="fast_reader",
         why="104-110 us bits with 22 us strobes and only 10 leading zeros",
         frames=[(0x1234, 0x5678), (0x0420, 0x1975)],
         profile="fast_limit",
         test=("panel", "mon"),
         push={"panel": [0x1234, 0x5678, 0x0420, 0x1975], "mon": [0x1234, 0x5678, 0x0420, 0x1975]}),
]
