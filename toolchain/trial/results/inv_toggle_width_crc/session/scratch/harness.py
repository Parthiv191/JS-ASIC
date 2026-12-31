"""My own checks for attempt.py: compile, every role on the model (clocks off), my own wire
decoder, and foreign senders (T +-3 %, edge jitter +-100 ns, bad CRCs, glitches) into rx/mon."""
import importlib.util
import random
import sys
from pathlib import Path

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("attempt", HERE / "attempt.py")
attempt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(attempt)

CLK = 40e6
ALL = (Role.P0, Role.P1, Role.MON)


def crc16(w):
    crc = 0
    for i in range(15, -1, -1):
        b = (w >> i) & 1
        fb = ((crc >> 15) & 1) ^ b
        crc = (crc << 1) & 0xFFFF
        if fb:
            crc ^= 0x1021
    return crc


assert crc16(0x1234) == 0x13C6 and crc16(0xFFFF) == 0x1D0F and crc16(1) == 0x1021 and crc16(0xA55A) == 0x1934


def off_by(ppm):
    import math
    num, den = 1_000_000 - ppm, 1_000_000
    g = math.gcd(num, den)
    return num // g, den // g


def decode(edges, start=4):
    """edges: tick list of transitions starting from idle high. Returns (frames, problems, runs)."""
    ts = [t for t in edges if t > start]
    frames, probs, allruns = [], [], []
    i = 0
    level = 1
    while i < len(ts):
        # ts[i] must be a fall
        if level != 1:
            probs.append(f"edge {i} not a fall")
        if i + 33 >= len(ts):
            probs.append(f"frame at {ts[i]} cut short")
            break
        runs = [ts[i + j + 1] - ts[i + j] for j in range(33)]
        allruns.append(runs)
        us = [r / 40 for r in runs]
        if not 10 <= us[0] < 14:
            probs.append(f"sync {us[0]}")
        bits = []
        for u in us[1:]:
            if 2 <= u < 6:
                bits.append(0)
            elif 6 <= u < 10:
                bits.append(1)
            else:
                probs.append(f"bad run {u}")
                bits.append(0)
        data = int("".join(map(str, bits[:16])), 2)
        c = int("".join(map(str, bits[16:])), 2)
        if crc16(data) != c:
            probs.append(f"crc {data:04x} {c:04x}")
        else:
            frames.append(data)
        if i + 34 < len(ts):
            g = ts[i + 34] - ts[i + 33]
            if g < 960:
                probs.append(f"gap {g}")
        i += 34
    return frames, probs, allruns


def run_roles(desc, words, slow=None, max_ticks=3_000_000):
    img = compile_desc(desc)
    specs = [EngineSpec(img, r, clock=off_by(20000) if i == slow else (1, 1)) for i, r in enumerate(ALL)]
    s = System(specs)
    s.host_push(0, words)
    return s.run(max_ticks), img


def waveform(frames, T_us=4.0, jitter_ns=0.0, seed=1, bad_crc=(), glitch=(), gap_us=24.0, lead_us=30.0,
             sync_T=3):
    """Ideal transition times (seconds) from idle high. bad_crc: frame indices with CRC ^ 1.
    glitch: frame indices with a 1 us high blip inside run 2 (low)."""
    rng = random.Random(seed)
    t = lead_us * 1e-6
    T = T_us * 1e-6
    edges = []
    for fi, w in enumerate(frames):
        c = crc16(w) ^ (1 if fi in bad_crc else 0)
        bits = [(w >> (15 - i)) & 1 for i in range(16)] + [(c >> (15 - i)) & 1 for i in range(16)]
        fe = [t]
        tt = t + sync_T * T
        fe.append(tt)
        for b in bits:
            tt += (2 if b else 1) * T
            fe.append(tt)
        if fi in glitch:
            # run 2 is low: from fe[2] to fe[3]; put a 1 us high pulse 1 us in
            a = fe[2] + 1e-6
            fe = fe[:3] + [a, a + 1e-6] + fe[3:]
        edges += fe
        t = tt + gap_us * 1e-6 + rng.random() * 10e-6
    if jitter_ns:
        edges = [e + rng.uniform(-jitter_ns, jitter_ns) * 1e-9 for e in edges]
    return edges


def replay(img, edges_s, roles=(Role.P1, Role.MON), offset=400, tail=200_000):
    ticks = [round(e * CLK) + offset for e in edges_s]
    gl = []
    for a, b in zip(ticks[0::2], ticks[1::2]):
        gl.append(Glitch(0, a, b - a, 0))
    s = System([EngineSpec(img, r) for r in roles], glitches=gl)
    return s.run(ticks[-1] + tail)


def viol(et):
    return sorted({ev.kind for ev in et.violations})


def main():
    desc = attempt.build()
    img = compile_desc(desc)
    print("compiled", len(img.words), "words")
    words = [0x1234, 0xFFFF, 0x0001, 0xA55A, 0x0000, 0x8000, 0x5555, 0xAAAA]
    ok = True
    for slow in (None, 0, 1, 2):
        t, _ = run_roles(desc, words, slow)
        for i in ALL:
            et = t.engines[i]
            want = [] if i == Role.P0 else words
            if et.rx != want or viol(et) or (i == Role.P0 and et.tx_left):
                ok = False
                print(f"slow={slow} {i.name}: rx={[hex(x) for x in et.rx]} viol={viol(et)} tx_left={et.tx_left}")
        if slow is None:
            fr, probs, runs = decode(t.wire_edges[0])
            print("wire decode:", [hex(x) for x in fr], probs)
            hist = {}
            for r in runs:
                for j, x in enumerate(r):
                    hist.setdefault(x, set()).add(j)
            print("run lengths seen:", {k: sorted(v)[:6] for k, v in sorted(hist.items())})
            ok &= fr == words and not probs
    rng = random.Random(5)
    for case in range(12):
        frames = [rng.randrange(65536) for _ in range(6)] + [0xFFFF, 0x0000]
        T_us = 4.0 * (1 + rng.choice([-0.03, 0.03, -0.015, 0.0, 0.02]))
        jit = 100.0
        bad = {1} if case % 3 == 0 else set()
        gl = {3} if case % 4 == 1 else set()
        edges = waveform(frames, T_us=T_us, jitter_ns=jit, seed=case, bad_crc=bad, glitch=gl)
        t = replay(img, edges)
        want = [w for i, w in enumerate(frames) if i not in bad and i not in gl]
        for et in t.engines:
            v = viol(et)
            clean = not gl
            if et.rx != want or (clean and v):
                ok = False
                print(f"case {case} T={T_us:.3f} bad={bad} gl={gl} {et.role.name}: rx={[hex(x) for x in et.rx]} "
                      f"want={[hex(x) for x in want]} viol={v}")
    print("ALL OK" if ok else "FAILURES")


if __name__ == "__main__":
    main()
