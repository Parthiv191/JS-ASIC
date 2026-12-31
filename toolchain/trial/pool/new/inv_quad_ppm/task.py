from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_quad_ppm")

TASK = Task(
    id="inv_quad_ppm",
    parties=("tx", "rx"),
    sender="tx",
    lines={"line": "line"},
    words=[0x1B4E, 0x0000, 0xFFFF, 0xA55A, 0xE4E4],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_fast_2pct"],
    frames=lambda words: list(words),
    expect=lambda words: list(words),
    od=set(),
    frame_words=(1, 0),
    allowed=set(),
    decode_opts=dict(),
    tail=14_000,            # two frame times at 40 MHz
    max_ticks=45_000,       # 5 frames at the slow limit take ~34,000 ticks
)
