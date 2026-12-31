from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_zacwire_tsic306")

WORDS = [0x0496,      # first frame: 1 word, pushes 1
         0x0000, 0x07FF, 0x0155, 0x02AA]

TASK = Task(
    id="real_a_zacwire_tsic306",
    parties=("tsic", "mcu"),
    sender="tsic",
    lines={"zac": "zac"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal_8khz", "fast_limit", "slow_limit", "warm_sensor"],
    decode_opts=dict(profile="nominal_8khz"),
    od=[],
    frame_words=(1, 0),
    allowed=[],
    tail=40_000,              # 1 ms
    max_ticks=1_800_000,      # slowest replay wire (slow_limit) ~1.39M; nominal ~0.85M
)

# Scenarios a clean run can't show: replay oracle.waveform(frames, profile, 40e6) on `zac`;
# each tested role must push exactly "push".
PROBES = [
    dict(name="bad_parity_packet1",
         why="the receiver must check packet 1's even parity and drop the whole reading",
         frames=[dict(value=0x0496, bad_parity=1), 0x0123],
         profile="nominal_8khz",
         test=("mcu", "mon"),
         push={"mcu": [0x0123], "mon": [0x0123]}),
    dict(name="bad_parity_packet2",
         why="the receiver must check packet 2's even parity and drop the whole reading",
         frames=[0x0700, dict(value=0x0155, bad_parity=2), 0x0001],
         profile="nominal_8khz",
         test=("mcu", "mon"),
         push={"mcu": [0x0700, 0x0001], "mon": [0x0700, 0x0001]}),
    dict(name="slow_sensor",
         why="T = 142.5 us with a 2 T stop: fixed-rate samplers that drift fail here",
         frames=[0x0496, 0x07FF, 0x0000],
         profile="slow_limit",
         test=("mcu", "mon"),
         push={"mcu": [0x0496, 0x07FF, 0x0000], "mon": [0x0496, 0x07FF, 0x0000]}),
    dict(name="fast_sensor",
         why="T = 107.5 us with a 0.55 T stop and 1.03 ms between readings",
         frames=[0x0496, 0x07FF, 0x0000],
         profile="fast_limit",
         test=("mcu", "mon"),
         push={"mcu": [0x0496, 0x07FF, 0x0000], "mon": [0x0496, 0x07FF, 0x0000]}),
]
