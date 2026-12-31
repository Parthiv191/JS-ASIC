from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_uart_inverted_msb12_sum")

# Three data words per packet. The first packet's sum wraps past 4096 (C = 0x000).
WORDS = [0xFFF, 0x001, 0x000,
         0x0A5, 0x800, 0x555,
         0x000, 0x000, 0x000,
         0xFFF, 0xFFF, 0xFFF,
         0x123, 0x456, 0x789]


def frames(words):
    return [tuple(words[i:i + 3]) for i in range(0, len(words), 3)]


def expect(words):
    out = []
    for packet in frames(words):
        out += list(packet) + [0x0000]
    return out


def _end_tick(profile):
    wire = oracle.waveform(frames(WORDS), profile, 40_000_000)
    return max(t for edges in wire.values() for t, _ in edges)


TAIL = 20 * 160

TASK = Task(
    id="uart_inverted_msb12_sum",
    parties=("tx", "rx"),
    sender="tx",
    lines={"line": "line"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal_250k", "fast_limit_250k", "slow_limit_250k", "mcu_two_stop_250k"],
    frames=frames,
    expect=expect,
    frame_words=(3, 0),
    decode_opts=dict(bit_ns=4000),
    tail=TAIL,
    max_ticks=int(1.2 * (_end_tick("slow_limit_250k") + TAIL)),
)

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile) driven onto
# `line` in place of `tx`; the chip plays `rx` (and, separately, the monitor).
PROBES = [
    dict(
        name="bad_checksum_then_good",
        why="the card makes rx check the sum: a bad packet must give status 0xFFFF, and the "
            "next good packet 0x0000 again",
        wire=dict(frames=[(0x123, 0x456, 0x789, 0x000), (0x001, 0x002, 0x003)],
                  profile="nominal_250k"),
        drives=("tx",),
        expect={"rx": [0x123, 0x456, 0x789, 0xFFFF, 0x001, 0x002, 0x003, 0x0000],
                "mon": [0x123, 0x456, 0x789, 0xFFFF, 0x001, 0x002, 0x003, 0x0000]},
        allowed=["bad checksum"],
    ),
    dict(
        name="check_bit11_wrong",
        why="the check character has bit 11 flipped: catches a receiver that checks only the low 8 bits",
        wire=dict(frames=[(0x800, 0x400, 0x200, (-(0x800 + 0x400 + 0x200) + 0x800) & 0xFFF)],
                  profile="slow_limit_250k"),
        drives=("tx",),
        expect={"rx": [0x800, 0x400, 0x200, 0xFFFF],
                "mon": [0x800, 0x400, 0x200, 0xFFFF]},
        allowed=["bad checksum"],
    ),
]
