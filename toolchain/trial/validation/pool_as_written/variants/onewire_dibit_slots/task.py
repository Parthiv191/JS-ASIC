from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_onewire_dibit_slots")

# 0x1B1B and 0xE4E4 use every symbol in both orders; 0x0000 and 0xFFFF the shortest and longest.
WORDS = [0x1B1B, 0x0000, 0xFFFF, 0xE4E4, 0xA5C3, 0x8001]


def _end_tick(profile):
    wire = oracle.waveform(WORDS, profile, 40_000_000)
    return max(t for edges in wire.values() for t, _ in edges)


TAIL = 100 * 40                          # 100 us

TASK = Task(
    id="onewire_dibit_slots",
    parties=("master", "slave"),
    sender="master",
    lines={"dq": "dq"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "slow_rise_master"],
    od=["dq"],
    frame_words=(1, 0),
    decode_opts=dict(),
    tail=TAIL,
    max_ticks=int(1.2 * (_end_tick("slow_limit") + TAIL)),
)

# No probes: every rule the card sets on a receiver shows in the clean profiles (the limit
# profiles put every slot at the edge of its band).
PROBES = []
