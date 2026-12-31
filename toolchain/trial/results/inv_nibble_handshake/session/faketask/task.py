from emu.trial import Task

import oracle

LINES = ["d0", "d1", "d2", "d3", "fst", "stb", "ack"]
TASK = Task(id="fake_nibble", parties=("src", "snk"), sender="src", lines={n: n for n in LINES},
            words=[0xBEEF, 0x0000, 0xFFFF, 0x1234, 0x1111, 0x8421, 0xA5A5, 0x0F0F, 0x7777, 0xC3C3],
            oracle=oracle, profiles=["fast", "fast_always", "slow", "jitter"], replay_oracle=False, od=set(),
            max_ticks=300_000, probe=lambda img: [])
