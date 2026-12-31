from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_snes_controller")

WORDS = [0x8000, 0x0001, 0xA5C3, 0xFFFF, 0x0000, 0x7FFE, 0x5A3C]   # pad's host: buttons
REPLY = [0x0000] * len(WORDS)                                      # console's host: one per poll
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "fast_console_slow_pad"]


def _span(words):
    return max(max(e[-1][0] for e in oracle.waveform(words, p, 40_000_000).values())
               for p in PROFILE_NAMES)


TASK = Task(
    id="real_b_snes_controller",
    parties=("pad", "console"),
    sender="pad",
    lines={"latch": "latch", "clock": "clock", "data": "data"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=lambda words: list(words),
    expect=lambda words: list(words),          # the console pushes the button words
    expect_mon=lambda words: list(words),
    reply=REPLY,
    expect_back=lambda words: [],              # the pad pushes nothing
    replay_oracle=False,
    od=[],
    frame_words=(1, 1),
    allowed=[],
    decode_opts={},
    tail=40_000,                               # 1 ms after the last clock rise
    max_ticks=_span(WORDS) + 400_000,
)

# Scenarios a clean chip-to-chip run can't show. `wire` = oracle.waveform(frames, profile, 40e6),
# which has both parties on it; `stands_in_for` names the party the wire replaces (the chip
# plays the other one and the monitor). `push` = what each chip role must push; for a pad under
# test, its `data` replies must also decode with no violation.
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
