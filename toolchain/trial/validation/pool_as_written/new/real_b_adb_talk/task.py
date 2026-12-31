from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_adb_talk")

WORDS = [0x2C, 0x2F, 0x2C, 0x2D, 0x2E, 0x2C]                  # host: Talk commands to address 2
REPLY = [0x1234, 0x6203, 0x0000, 0xFFFF, 0x8001, 0x7F80]      # dev: one reply per Talk to it
PROFILE_NAMES = ["nominal", "fast_limit", "slow_limit", "fast_host_slow_device"]


def frames(words, reply=REPLY):
    """Oracle frames: (command, reply or None); replies go to Talks for address 2 in order."""
    it = iter(reply)
    return [(w & 0xFF, next(it) if oracle.is_for_device(w & 0xFF) else None) for w in words]


def expect(words):                     # dev pushes the command bytes addressed to it
    return [w & 0xFF for w in words if oracle.is_for_device(w & 0xFF)]


def expect_back(*_):                   # host pushes each reply word
    return [d for _, d in frames(WORDS) if d is not None]


def expect_mon(words):
    out = []
    for c, d in frames(words):
        out.append(c)
        if d is not None:
            out.append(d)
    return out


def _span(words):
    return max(oracle.waveform(frames(words), p, 40_000_000)["adb"][-1][0] for p in PROFILE_NAMES)


TASK = Task(
    id="real_b_adb_talk",
    parties=("host", "dev"),
    sender="host",
    lines={"adb": "adb"},
    words=WORDS,
    oracle=oracle,
    profiles=PROFILE_NAMES,
    frames=frames,
    expect=expect,
    expect_mon=expect_mon,
    reply=REPLY,
    expect_back=expect_back,
    replay_oracle=False,
    od=["adb"],
    frame_words=(1, 1),
    allowed=[],
    decode_opts={},
    tail=40_000,                        # 1 ms after the last stop bit
    max_ticks=_span(WORDS) + 200_000,
)

# Scenarios a clean chip-to-chip run can't show. `wire` = oracle.waveform(frames, profile, 40e6)
# with both parties on it; `stands_in_for` names the party the wire replaces (the chip plays the
# other one and the monitor); `push` = what each chip role must push.
PROBES = [
    dict(name="other_address",
         why="a Talk to address 3 gets no answer: dev stays silent and pushes nothing; the host "
             "times out after 300 us and goes on",
         frames=[(0x2C, 0xA55A), (0x3C, None), (0x2D, 0x0F0F)], profile="nominal",
         host_words=[0x2C, 0x3C, 0x2D], dev_words=[0xA55A, 0x0F0F],
         stands_in_for=["host", "dev"],
         push={"dev": [0x2C, 0x2D], "host": [0xA55A, 0x0F0F],
               "mon": [0x2C, 0xA55A, 0x3C, 0x2D, 0x0F0F]}),
    dict(name="slow_device",
         why="a device at the slow limits (260 us stop-to-start, 105 us cells, 40/70 us lows) "
             "must be read by the host",
         frames=[(0x2C, 0x9669), (0x2F, 0x0102)], profile="fast_host_slow_device",
         host_words=[0x2C, 0x2F], dev_words=[0x9669, 0x0102],
         stands_in_for=["dev"],
         push={"host": [0x9669, 0x0102], "mon": [0x2C, 0x9669, 0x2F, 0x0102]}),
    dict(name="fast_device",
         why="a device at the fast limits (140 us stop-to-start, 95 us cells, 30/60 us lows) "
             "must be read by the host",
         frames=[(0x2C, 0x9669), (0x2F, 0x0102)], profile="fast_limit",
         host_words=[0x2C, 0x2F], dev_words=[0x9669, 0x0102],
         stands_in_for=["dev"],
         push={"host": [0x9669, 0x0102], "mon": [0x2C, 0x9669, 0x2F, 0x0102]}),
    dict(name="slow_host",
         why="the device must read a host at the slow limits (824 us attention, 103 us cells)",
         frames=[(0x2C, 0x9669), (0x2E, 0x0102)], profile="slow_limit",
         host_words=[0x2C, 0x2E], dev_words=[0x9669, 0x0102],
         stands_in_for=["host"],
         push={"dev": [0x2C, 0x2E], "mon": [0x2C, 0x9669, 0x2E, 0x0102]}),
]
