import random
import sys

import test_attempt as T

rng = random.Random(1)
words = [0xBEEF, 0x0000, 0xFFFF, 0x1234, 0x1111, 0x8421] + [rng.randrange(65536) for _ in range(14)]


def wave_always(words, setup=40, sresp=2, kresp=2, data_at_fall=True, start=100, rng=None):
    """Setup counted from the set step of every nibble, data changed or not."""
    f = lambda x: x() if callable(x) else x  # noqa: E731
    ch = {n: [(0, 0)] for n in T.LINES}
    lv = {n: 0 for n in T.LINES}

    def set_(n, v, tt):
        if lv[n] != v:
            ch[n].append((tt, v))
            lv[n] = v
    t = start
    pending = None
    for w in words:
        for k in range(4):
            nib = (w >> (12 - 4 * k)) & 0xF
            vals = {"d0": nib & 1, "d1": nib >> 1 & 1, "d2": nib >> 2 & 1, "d3": nib >> 3 & 1, "fst": int(k == 0)}
            for n, v in vals.items():
                set_(n, v, t)
            tr = max(t + f(setup), (pending if pending is not None else t) + f(sresp))
            set_("stb", 1, tr)
            ta = tr + f(kresp)
            set_("ack", 1, ta)
            tf = ta + f(sresp)
            set_("stb", 0, tf)
            pending = tf + f(kresp)
            set_("ack", 0, pending)
            t = tf if data_at_fall else pending + f(sresp)
    return ch


if __name__ == "__main__" and "always" in sys.argv:
    T.oracle_wave = wave_always
for kw in ([] if __name__ != "__main__" else [dict(setup=40, sresp=2, kresp=2), dict(setup=40, sresp=2, kresp=2, data_at_fall=False),
           dict(setup=40, sresp=1, kresp=1), dict(setup=40, sresp=3, kresp=20), dict(setup=40, sresp=20, kresp=3),
           dict(setup=40, sresp=2, kresp=40000)]):
    T.check_monitor(words, **kw)
