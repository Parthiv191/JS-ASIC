from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_biss_c")

# encoder words, 2 per read: (MT << 8 | nE << 1 | nW, ST)
WORDS = [0x0103, 0x1234,      # first frame: enc 2 words, master 1 word, pushes 2
         0x0003, 0x0000,
         0xFF02, 0xFFFF,
         0x8001, 0xA5C3,
         0x0000, 0x8000]


def _pairs(words):
    return [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2)]


def frames(words):
    return _pairs(words)


def expect(words):            # master pushes both words of every read
    return list(words)


def expect_back(words):       # the encoder pushes nothing
    return []


def expect_mon(words):
    return list(words)


TASK = Task(
    id="real_a_biss_c_position_read",
    parties=("enc", "master"),
    sender="enc",
    lines={"ma": "ma", "slo": "slo"},
    words=WORDS,
    reply=[0x0000] * (len(WORDS) // 2),   # master host: one "do a read" word per read
    oracle=oracle,
    profiles=["nominal_500k", "fast_encoder_500k", "slow_encoder_500k", "fast_master_500k",
              "busy_encoder_500k"],
    decode_opts=dict(profile="nominal_500k"),
    frames=frames,
    expect=expect,
    expect_back=expect_back,
    expect_mon=expect_mon,
    replay_oracle=False,
    od=[],
    frame_words=(2, 1),
    allowed=[],
    tail=4_000,               # 100 us
    max_ticks=120_000,        # 5 reads at >= 250 us spacing (~1.1 ms) plus margin
)

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40e6).
# "test": the roles under test. Lines the tested role does not own come from the wire; for a tested
# master, `slo` must be played by a reactive encoder that follows the master's own MA rising edges
# with the frame's bits and the profile's delays (the oracle's waveform shows what it sends per
# rising edge). "push": what each tested role must push. "reply": the tested master's host words.
# For a tested master, oracle.decode of the resulting wire must report no
# "MA ..." / "frames start ..." violation.
PROBES = [
    dict(name="bad_crc",
         why="the master must check the inverted CRC-6 and drop the read",
         frames=[dict(w0=0x0103, w1=0x1234, bad_crc=True), (0x0203, 0x5678)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x0203, 0x5678], "mon": [0x0203, 0x5678]}),
    dict(name="busy_encoder",
         why="a slow encoder sends 8 busy 0s after ACK; the master keeps clocking until STR",
         frames=[dict(w0=0x7F01, w1=0x0F0F, busy=8), dict(w0=0x0002, w1=0xF0F0, busy=3)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x7F01, 0x0F0F, 0x0002, 0xF0F0], "mon": [0x7F01, 0x0F0F, 0x0002, 0xF0F0]}),
    dict(name="long_timeout",
         why="an encoder may hold SLO low for 40 us after STP; the master must wait for SLO high",
         frames=[dict(w0=0x0001, w1=0x1111, timeout_ns=39_000), dict(w0=0x0002, w1=0x2222, timeout_ns=39_000)],
         profile="slow_encoder_500k",
         test=("master", "mon"),
         reply=[0x0000, 0x0000],
         push={"master": [0x0001, 0x1111, 0x0002, 0x2222], "mon": [0x0001, 0x1111, 0x0002, 0x2222]}),
    dict(name="fast_master",
         why="the encoder must keep up with an MA phase of 830 ns and a 256 us cycle",
         frames=[(0x0103, 0x1234), (0xFF02, 0xFFFF), (0x8001, 0xA5C3)],
         profile="fast_master_500k",
         test=("enc",),
         words=[0x0103, 0x1234, 0xFF02, 0xFFFF, 0x8001, 0xA5C3],
         push={"enc": []},
         sends={"enc": "oracle.decode of ma (replayed) + the encoder's slo gives the 3 frames and no violation"}),
    dict(name="no_ack",
         why="with no encoder answering (SLO stays high) the master must push nothing",
         frames=[dict(w0=0x0001, w1=0x0001, no_ack=True)],
         profile="nominal_500k",
         test=("master", "mon"),
         reply=[0x0000],
         push={"master": [], "mon": []}),
]
