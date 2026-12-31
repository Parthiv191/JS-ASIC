from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_spi_ddr_exchange")

WORDS = [0xA55A, 0x0000, 0xFFFF, 0x8001, 0x1234, 0x0F0F]     # ctl host -> tgt
REPLY = [0x3CC3, 0xFFFF, 0x0000, 0x7FFE, 0xFEDC, 0xC001]     # tgt host -> ctl


def frames(words):
    return [(w, REPLY[i]) for i, w in enumerate(words)]


def expect(words):                      # what tgt pushes
    return list(words)


def expect_mon(words):
    out = []
    for w, r in frames(words):
        out += [w, r]
    return out


def _end_tick(profile):
    wire = oracle.waveform(frames(WORDS), profile, 40_000_000)
    return max(t for edges in wire.values() for t, _ in edges)


TAIL = 20 * 40                          # 20 us

TASK = Task(
    id="spi_ddr_exchange",
    parties=("ctl", "tgt"),
    sender="ctl",
    lines={"cs": "cs", "sck": "sck", "mosi": "mosi", "miso": "miso"},
    words=WORDS,
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "mcu_bitbang"],
    frames=frames,
    expect=expect,
    expect_mon=expect_mon,
    reply=REPLY,
    expect_back=list(REPLY),
    replay_oracle=False,
    frame_words=(1, 1),
    decode_opts=dict(),
    tail=TAIL,
    max_ticks=int(1.3 * (_end_tick("slow_limit") + TAIL)),
)

# Scenarios a clean chip-to-chip run can't show.
PROBES = [
    dict(
        name="fastest_controller",
        why="every controller limit at once: first edge 2.5 us after cs falls, 2.5 us between "
            "edges, mosi changing 1.25 us after edges, cs rising 1.0 us after edge 16, cs high "
            "only 5 us. The chip as tgt must still read W and answer R in time.",
        wire=dict(frames=[(0xA55A, 0x3CC3), (0x0001, 0x8000), (0xFFFF, 0x0000)],
                  profile="fast_limit"),
        drives=("ctl",),               # cs, sck, mosi from the wire; the chip drives miso
        reply={"tgt": [0x3CC3, 0x8000, 0x0000]},
        expect={"tgt": [0xA55A, 0x0001, 0xFFFF]},
        judge="decode the wire with the chip's miso in place: frames == wire frames, no violations",
    ),
    dict(
        name="slowest_answer",
        why="a target that answers at the last legal moment, 1.0 us after cs falls and after "
            "each edge: the chip as ctl must sample miso at the edges, not early.",
        drives=("tgt",),               # the chip drives cs, sck, mosi
        target_model="miso = oracle.respond(chip's {cs, sck} edges, reply, clock_hz, delay_ns=1000)",
        words={"ctl": [0xA55A, 0x0001, 0xFFFF]},
        reply=[0x3CC3, 0x8000, 0x0000],
        expect={"ctl": [0x3CC3, 0x8000, 0x0000]},
    ),
    dict(
        name="slow_answer_seen_by_monitor",
        why="the monitor must sample miso at the edges when the answer comes 1.0 us late and the "
            "controller is at its fastest.",
        wire=dict(frames=[(0xA55A, 0x3CC3), (0x0001, 0x8000)], profile="fast_limit"),
        drives=("ctl", "tgt"),
        expect={"mon": [0xA55A, 0x3CC3, 0x0001, 0x8000]},
    ),
]
