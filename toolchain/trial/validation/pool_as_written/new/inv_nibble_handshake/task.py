from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_nibble_handshake")

_LINES = ("d0", "d1", "d2", "d3", "fst", "stb", "ack")

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40_000_000);
# a dict profile overrides the "nominal" one. The oracle's wire times both parties; a probe
# drives the other party's lines from it and checks the role under test.
PROBES = [
    dict(
        name="slow_sink",
        frames=[0xBEEF],
        profile=dict(ack_rise_ns=900_000, ack_fall_ns=900_000, jitter_ns=0),
        roles=("src", "mon"),
        drive=("ack",),           # the sink's line comes from the wire; src is under test
        expect={"src": [], "mon": [0xBEEF]},
        note="the sink takes 0.9 ms for each ack edge: src must wait at steps 2 and 4, "
             "never raise stb with ack high nor drop it before ack; its wire decodes "
             "with no violation",
    ),
    dict(
        name="instant_sink",
        frames=[0x1234, 0x7777],
        profile=dict(ack_rise_ns=25, ack_fall_ns=25, jitter_ns=0),
        roles=("src", "mon"),
        drive=("ack",),
        expect={"src": [], "mon": [0x1234, 0x7777]},
        note="the sink answers one tick after each stb edge: src must still keep setup "
             "and wait for ack low before the next stb",
    ),
    dict(
        name="fast_source",
        frames=[0x0F0F, 0xF0F0, 0x0000],
        profile="fast_limit",
        roles=("snk", "mon"),
        drive=("d0", "d1", "d2", "d3", "fst", "stb"),   # the source's lines come from the wire
        expect={"snk": [0x0F0F, 0xF0F0, 0x0000], "mon": [0x0F0F, 0xF0F0, 0x0000]},
        note="1 us setup and 50 ns responses: snk must latch each nibble on stb and "
             "acknowledge it (its ack replaces the wire's)",
    ),
    dict(
        name="slow_source",
        frames=[0xA5A5],
        profile=dict(su_ns=200_000, stb_fall_ns=900_000, next_ns=300_000, jitter_ns=0),
        roles=("snk", "mon"),
        drive=("d0", "d1", "d2", "d3", "fst", "stb"),
        expect={"snk": [0xA5A5], "mon": [0xA5A5]},
        note="the source holds stb for 0.9 ms after ack and pauses between nibbles: "
             "snk keeps ack high until stb falls and counts each nibble once",
    ),
]

TASK = Task(
    id="inv_nibble_handshake",
    parties=("src", "snk"),
    sender="src",
    lines={n: n for n in _LINES},
    words=[0xBEEF, 0x7777, 0x0000, 0x1234, 0xFEDC],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_typical"],
    frames=lambda words: list(words),
    expect=lambda words: list(words),
    reply=[],                           # snk's host gives no words; snk answers on ack
    expect_back=lambda words: [],       # src pushes nothing
    replay_oracle=False,
    od=[],
    frame_words=(1, 0),
    allowed=[],
    decode_opts=dict(),
    tail=4_000,             # 100 us at 40 MHz
    max_ticks=1_300_000,    # 5 words at the slow limit take ~930,000 ticks (~1,140,000 with jitter)
)
