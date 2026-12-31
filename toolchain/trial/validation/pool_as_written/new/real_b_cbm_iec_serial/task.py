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
    reply=[],                                  # the listener's host writes nothing
    expect_back=lambda *_: [],                 # the talker pushes nothing
    replay_oracle=False,
    od=["clk", "data"],
    frame_words=(1, 0),
    allowed=[],
    decode_opts={},
    tail=80_000,                               # 2 ms for the last handshake and push
    max_ticks=_span(WORDS) + 400_000,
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
