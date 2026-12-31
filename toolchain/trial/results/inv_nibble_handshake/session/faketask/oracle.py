"""A stand-in oracle of my own (the real one is hidden): senders and a decoder."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_attempt as T  # noqa: E402
import t2  # noqa: E402


def waveform(frames, prof, clk, rng_seed=7):
    r = random.Random(rng_seed)
    if prof == "fast":
        return T.oracle_wave(frames, setup=40, sresp=2, kresp=2)
    if prof == "fast_always":
        return t2.wave_always(frames, setup=40, sresp=2, kresp=2)
    if prof == "slow":
        return T.oracle_wave(frames, setup=400, sresp=36000, kresp=36000)
    if prof == "jitter":
        return T.oracle_wave(frames, setup=lambda: r.randint(40, 120), sresp=lambda: r.randint(2, 400),
                             kresp=lambda: r.randint(2, 400), data_at_fall=False)
    raise KeyError(prof)


def decode(waves, clk, **_):
    words, probs = T.decode(waves)
    return words, [(0, p) for p in probs]
