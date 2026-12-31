from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_modbus_rtu_06")

WORDS = [0x0001, 0x0003,      # first frame: 2 words a side, pushes 2 (monitor 4)
         0xA55A, 0xFFFF,
         0x8000, 0x0000]


def _pairs(words):
    return [(words[i], words[i + 1]) for i in range(0, len(words) - 1, 2)]


def frames(words):
    return [(17, r, v) for r, v in _pairs(words)]


def expect(words):            # slave pushes each request's register, value
    return list(words)


def expect_back(words):       # master pushes each echo reply's register, value
    return list(words)


def expect_mon(words):        # request then reply, per exchange
    out = []
    for r, v in _pairs(words):
        out += [r, v, r, v]
    return out


TASK = Task(
    id="real_a_modbus_rtu_write_register",
    parties=("master", "slave"),
    sender="master",
    lines={"mtx": "mtx", "stx": "stx"},
    words=WORDS,
    reply=list(WORDS),        # slave host: the echo words, 2 per exchange
    oracle=oracle,
    profiles=["nominal_19200_8e1", "fast_limit_19200_8e1", "slow_limit_19200_8e1",
              "usb_rs485_adapter_19200_8e1"],
    decode_opts=dict(profile="nominal_19200_8e1"),
    frames=frames,
    expect=expect,
    expect_back=expect_back,
    expect_mon=expect_mon,
    replay_oracle=False,
    od=[],
    frame_words=(2, 2),
    allowed=[],
    tail=200_000,             # 5 ms
    max_ticks=5_500_000,      # slowest replay wire (slow_limit) ~5.04M; a chip run with 20 ms replies ~3.9M
)

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40e6).
# "test" names the roles under test: those roles get the other lines replayed from the wire
# (for the master: its own request comes from its host words; replay stx so the reply starts
# the stated time after the master's request ends). "push" is what each tested role must push,
# "reply" the tested slave's host words, "sends" the frames the oracle must decode from the
# tested role's own line (slave: the replies it sends; none = it stays idle).
PROBES = [
    dict(name="request_bad_crc",
         why="the slave must check the CRC: no push and no reply for a corrupt request",
         frames=[dict(addr=17, reg=0x0010, value=0x1111, bad_crc=True), (17, 0x0020, 0x2222)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0020, 0x2222],
         push={"slave": [0x0020, 0x2222], "mon": [0x0020, 0x2222, 0x0020, 0x2222]},
         sends={"slave": "exactly one reply, the echo of 0x0020/0x2222, 2.0-20 ms after the second request"}),
    dict(name="request_bad_parity",
         why="a parity error in any character makes the frame invalid even if the CRC is right",
         frames=[dict(addr=17, reg=0x0011, value=0x0001, bad_parity=4), (17, 0x0021, 0x0002)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0021, 0x0002],
         push={"slave": [0x0021, 0x0002], "mon": [0x0021, 0x0002, 0x0021, 0x0002]},
         sends={"slave": "exactly one reply, the echo of 0x0021/0x0002"}),
    dict(name="other_address",
         why="the slave answers only address 17",
         frames=[dict(addr=18, reg=0x0030, value=0x3333), (17, 0x0031, 0x3334)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0031, 0x3334],
         push={"slave": [0x0031, 0x3334], "mon": [0x0031, 0x3334, 0x0031, 0x3334]},
         sends={"slave": "exactly one reply, the echo of 0x0031/0x3334"}),
    dict(name="broadcast",
         why="address 0 is a broadcast: the slave acts on it (pushes) but must not reply",
         frames=[(0, 0x0040, 0x4444), (17, 0x0041, 0x4445)],
         profile="nominal_19200_8e1",
         test=("slave", "mon"),
         reply=[0x0041, 0x4445],
         push={"slave": [0x0040, 0x4444, 0x0041, 0x4445],
               "mon": [0x0040, 0x4444, 0x0041, 0x4445, 0x0041, 0x4445]},
         sends={"slave": "exactly one reply, the echo of 0x0041/0x4445 (none after the broadcast)"}),
    dict(name="reply_bad_crc",
         why="the master must check the reply's CRC",
         frames=[dict(addr=17, reg=0x0050, value=0x5555, reply_bad_crc=True)],
         profile="nominal_19200_8e1",
         test=("master", "mon"),
         words=[0x0050, 0x5555],
         push={"master": [], "mon": [0x0050, 0x5555]},
         sends={"master": "the request 0x0050/0x5555"}),
    dict(name="slow_reply",
         why="a slave may take up to 20 ms to answer; the master must still read it",
         frames=[dict(addr=17, reg=0x0060, value=0x6666, reply_delay_ns=19_000_000)],
         profile="nominal_19200_8e1",
         test=("master", "mon"),
         words=[0x0060, 0x6666],
         push={"master": [0x0060, 0x6666], "mon": [0x0060, 0x6666, 0x0060, 0x6666]},
         sends={"master": "the request 0x0060/0x6666"}),
]
