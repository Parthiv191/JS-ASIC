from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_nec_ir_fast_repeat")

# Words 2, 3 and 6 go out as repeat codes (two repeats in a row: the receiver must keep the
# remembered word after a repeat).
WORDS = [0x1234, 0x1234, 0x1234, 0x8001, 0x0000, 0x0000]


def _end_tick(profile):
    wire = oracle.waveform(WORDS, profile, 40_000_000)
    return max(t for edges in wire.values() for t, _ in edges)


TAIL = 3 * 40_000                        # 3 ms

TASK = Task(
    id="nec_ir_fast_repeat",
    parties=("tx", "rx"),
    sender="tx",
    lines={"ir": "ir"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "ir_module_like"],
    frame_words=(1, 0),
    decode_opts=dict(),
    tail=TAIL,
    max_ticks=int(1.1 * (_end_tick("slow_limit") + TAIL)),
)

# No probes: the clean words already need repeat codes (two in a row), and the limit profiles
# put every mark and space at the edge of its range.
PROBES = []
