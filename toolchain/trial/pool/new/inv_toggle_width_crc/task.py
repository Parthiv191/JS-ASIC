from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_inv_toggle_width_crc")

# Scenarios a clean run can't show. Each wire is oracle.waveform(frames, profile, 40_000_000);
# a frame given as (data, crc) is sent with that CRC instead of the right one.
PROBES = [
    dict(
        name="bad_crc_dropped",
        frames=[0x1234, (0xA55A, 0x1935), 0xC0DE],     # middle CRC off by one bit (right: 0x1934)
        profile="nominal",
        roles=("rx", "mon"),
        expect={"rx": [0x1234, 0xC0DE], "mon": [0x1234, 0xC0DE]},
        allowed=["CRC mismatch"],   # the oracle flags the planted frame
        note="the frame with the bad CRC is not pushed; the frames around it are",
    ),
    dict(
        name="flipped_data_bit_dropped",
        frames=[(0x0001, 0x0000), 0xFFFF],             # data bit 0 flipped after the CRC of 0x0000
        profile="slow_limit",
        roles=("rx", "mon"),
        expect={"rx": [0xFFFF], "mon": [0xFFFF]},
        allowed=["CRC mismatch"],
        note="a corrupted data word is not pushed, even when its CRC is that of a nearby word",
    ),
]


def probe(img):
    """Each of PROBES: the oracle's wire, with the planted frame, into rx and the monitor; they
    push the frames whose CRC matches, and log no violation."""
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    from emu.trial import CLK, OFFSET, glitches
    bad = []
    for pr in PROBES:
        waves = oracle.waveform(pr["frames"], pr["profile"], CLK, rng_seed=7)
        end = max(ch[-1][0] for ch in waves.values()) + OFFSET
        s = System([EngineSpec(img, Role.P1), EngineSpec(img, Role.MON)],
                   glitches=glitches(waves, img, TASK.lines, 10 * end + TASK.tail))
        t = s.run(end + TASK.tail)
        for et, who in zip(t.engines, ("rx", "mon")):
            if et.rx != pr["expect"][who]:
                bad.append(f"{pr['name']}: {who} pushed {[hex(x) for x in et.rx]}, want {[hex(x) for x in pr['expect'][who]]}")
            v = sorted({e.kind for e in et.violations})
            if v:
                bad.append(f"{pr['name']}: {who} logged {v}")
    return bad


TASK = Task(
    id="inv_toggle_width_crc",
    parties=("tx", "rx"),
    sender="tx",
    lines={"line": "line"},
    words=[0x1234, 0x0000, 0xFFFF, 0xA55A, 0xC0DE],
    oracle=oracle,
    profiles=["nominal", "fast_limit", "slow_limit", "chip_slow_2pct"],
    frames=lambda words: list(words),
    expect=lambda words: list(words),
    od=set(),
    probe=probe,
    frame_words=(1, 0),
    allowed=set(),
    decode_opts=dict(),
    tail=12_000,            # about one frame time at 40 MHz
    max_ticks=60_000,       # 5 frames at the slow limit take ~45,000 ticks
)
