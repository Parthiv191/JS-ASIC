from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_od_query_bus")

# The dev host's reply words, one per transaction, in order.
REPLY = [0x5A3C, 0xFFFF, 0x0000, 0xBEEF, 0x7FFE]

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40_000_000);
# a frame is (request, reply), reply None for a silent device; a dict profile overrides
# "nominal". On the shared open-drain bus, a probe plays the other party's pulls from the wire
# and checks the role under test.
PROBES = [
    dict(
        name="silent_dev",
        frames=[(0x1111, 0x2222), (0x3333, None), (0x4444, 0x5555)],
        profile="nominal",
        roles=("host", "mon"),
        drive="dev",              # the wire's reply pulls play the device; host is under test
        expect={"host": [0x2222, 0x5555],
                "mon": [0x1111, 0x2222, 0x3333, 0x4444, 0x5555]},
        allowed=["no reply"],     # the oracle flags the silent device
        note="the device ignores the second request: host times out after 100 us, pushes "
             "nothing for it, and starts the next break no earlier than 200 us after the "
             "request ended",
    ),
    dict(
        name="late_dev",
        frames=[(0x0F0F, 0xF0F0), (0x8001, 0x1234)],
        profile=dict(ta_ns=60_000, jitter_ns=0),
        roles=("host", "mon"),
        drive="dev",
        expect={"host": [0xF0F0, 0x1234], "mon": [0x0F0F, 0xF0F0, 0x8001, 0x1234]},
        note="the device turns around at the legal maximum of 60 us: host must still read it",
    ),
    dict(
        name="early_dev",
        frames=[(0xAAAA, 0x5555)],
        profile=dict(ta_ns=20_000, jitter_ns=0),
        roles=("host", "mon"),
        drive="dev",
        expect={"host": [0x5555], "mon": [0xAAAA, 0x5555]},
        note="the device turns around at the legal minimum of 20 us: host must have released "
             "the bus and be listening",
    ),
    dict(
        name="dev_answers_in_window",
        frames=[(0xC3A5, 0x5A3C), (0x0000, 0xFFFF)],
        profile="slow_limit",
        roles=("dev", "mon"),
        drive="host",             # the wire's break and request play the host; dev is under test
        reply=[0x5A3C, 0xFFFF],
        expect={"dev": [0xC3A5, 0x0000], "mon": [0xC3A5, 0x5A3C, 0x0000, 0xFFFF]},
        note="a 4 % slow host: dev reads each request and starts its reply 20-60 us after "
             "the request ends (the oracle flags 'reply turnaround out of range')",
    ),
]

TASK = Task(
    id="inv_od_query_bus",
    parties=("host", "dev"),
    sender="host",
    lines={"bus": "bus"},
    words=[0xC3A5, 0x0000, 0xFFFF, 0x1234, 0x8001],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_slow_2pct"],
    frames=lambda words: list(zip(words, REPLY)),
    expect=lambda words: list(words),                    # dev pushes the requests
    expect_mon=lambda words: [x for pair in zip(words, REPLY) for x in pair],
    reply=REPLY,                                         # dev's host words
    expect_back=lambda words: REPLY[:len(words)],        # host pushes the replies
    replay_oracle=False,
    od=["bus"],
    frame_words=(1, 1),
    allowed=[],
    decode_opts=dict(),
    tail=12_000,            # 300 us at 40 MHz: past the 100 us reply timeout
    max_ticks=330_000,      # 5 transactions at the slow limit take ~266,000 ticks
)
