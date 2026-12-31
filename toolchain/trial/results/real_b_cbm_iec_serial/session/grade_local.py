"""Run emu.trial.grade on attempt.py with a stand-in task whose 'oracle' is stress.py's own
generator and window checker (not the real held-out oracle, which isn't in this folder)."""
import json
import random
import sys
import types
from pathlib import Path

from emu.trial import Task, check_task, grade
import stress

US = 40


def waveform(frames, prof, clk_hz, rng_seed=7):
    rng = random.Random(rng_seed)
    ext = {"lo": "lo", "hi": "hi"}.get(prof)
    clk, data, _ = stress.waveform(list(frames), rng, c64=(prof == "c64"), extreme=ext)
    return {"clk": [(0, 1)] + sorted(clk), "data": [(0, 1)] + sorted(data)}


def decode(waves, clk_hz, **_):
    def edges(ch):
        out, lv = [], ch[0][1]
        for t, v in ch[1:]:
            if v != lv:
                out.append(t)
                lv = v
        return out
    words, probs = stress.check_wire(edges(waves["clk"]), edges(waves["data"]), tol=0.0)
    return words, [(0, p) for p in probs]


oracle = types.SimpleNamespace(waveform=waveform, decode=decode)
words = [int(x, 0) for x in sys.argv[1:] if not x.startswith("--")] or [0x12, 0x34, 0x1A5, 0x100, 0xFF, 0x00, 0x181, 0x1C3]
task = Task(id="iec_local", parties=("talker", "listener"), sender="talker",
            lines={"clk": "clk", "data": "data"}, words=words, oracle=oracle,
            profiles=["rand", "c64", "lo", "hi"], replay_oracle="--replay" in sys.argv, od={"clk", "data"},
            probe=lambda img: [],
            max_ticks=2_000_000)
check_task(task)
rep = grade(task, Path("attempt.py"))
print(json.dumps(rep.to_json(), indent=1))
