from pathlib import Path
from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parent / "oracle.py", "trial_oracle_spi_ddr_exchange")

WORDS = [0xA55A, 0x0000, 0xFFFF, 0x8001, 0x1234, 0x0F0F]     # ctl host -> tgt
REPLY = [0x3CC3, 0xFFFF, 0x0000, 0x7FFE, 0xFEDC, 0xC001]     # tgt host -> ctl


def frames(words, reply):              # with a reply, the grader passes both
    return list(zip(words, reply))


def expect(words, reply):               # what tgt pushes
    return list(words)


def expect_back(words, reply):          # what ctl pushes
    return list(reply)


def expect_mon(words, reply):
    out = []
    for w, r in frames(words, reply):
        out += [w, r]
    return out


def _end_tick(profile):
    wire = oracle.waveform(frames(WORDS, REPLY), profile, 40_000_000)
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
    expect_back=expect_back,
    replay_oracle=False,
    frame_words=(1, 1),
    decode_opts=dict(),
    tail=TAIL,
    max_ticks=int(1.3 * (_end_tick("slow_limit") + TAIL)),
    probe=lambda img: probe(img),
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


def _hex(ws):
    return [hex(x) for x in ws]


def probe(img):
    """PROBES as runs on the model. The chip as tgt meets the oracle's controller at its fastest
    and slowest legal timing; the chip as ctl meets the oracle's target (respond()) answering at
    the last legal moment (1.0 us) and the first (50 ns), in two runs: one to find the chip's cs
    and sck edges, one with the answers on miso. slow_answer_seen_by_monitor is from_oracle's
    fast_limit replay into the monitor, so it isn't repeated here."""
    from emu.isa import Role
    from emu.model.system import EngineSpec, Glitch, System
    from emu.trial import CLK, OFFSET, glitches, wire
    idx = {ln.name: i for i, ln in enumerate(img.lines)}
    bad = []

    def kinds(et):
        return sorted({getattr(e.kind, "name", str(e.kind)) for e in et.violations})

    # the chip as tgt, against the oracle's controller
    fr = [(0xA55A, 0x3CC3), (0x0001, 0x8000), (0xFFFF, 0x0000)]
    for prof in ("fast_limit", "slow_limit"):
        name = "fastest_controller" if prof == "fast_limit" else "slowest_controller"
        waves = oracle.waveform(fr, prof, CLK, rng_seed=5)
        end = max(ch[-1][0] for ch in waves.values()) + OFFSET
        names = {k: v for k, v in TASK.lines.items() if k != "miso"}
        s = System([EngineSpec(img, Role.P1)], glitches=glitches(waves, img, names, 10 * end + TASK.tail))
        s.host_push(0, [r for _, r in fr])
        t = s.run(end + TASK.tail)
        got, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
        if got != fr or viol:
            bad.append(f"{name}: with the chip's miso the wire decodes to {got}, {viol[:3]}")
        if t.engines[0].rx != [w for w, _ in fr]:
            bad.append(f"{name}: tgt pushed {_hex(t.engines[0].rx)}, want {_hex([w for w, _ in fr])}")
        if t.engines[0].violations:
            bad.append(f"{name}: tgt logged {kinds(t.engines[0])}")

    # the chip as ctl, against a target answering 1.0 us (slowest) and 50 ns (fastest) late
    words, reply = [0xA55A, 0x0001, 0xFFFF], [0x3CC3, 0x8000, 0x0000]
    for delay, name in ((1000, "slowest_answer"), (50, "fastest_answer")):
        def run(gl):
            s = System([EngineSpec(img, Role.P0)], glitches=gl)
            s.host_push(0, words)
            return s.run(TASK.max_ticks)
        first = wire(run([]), img, TASK.lines)
        miso = oracle.respond(first, reply, CLK, delay_ns=delay)
        gl, level, t0 = [], 0, -4                  # wire tick t is run tick t + 4; low from run tick 0
        for tk, lv in miso[1:] + [(10 * TASK.max_ticks, 1)]:
            if lv != level:
                if level == 0:
                    gl.append(Glitch(idx[TASK.lines["miso"]], t0 + 4, tk - t0, 0))
                level, t0 = lv, tk
        t = run(gl)
        got, viol = oracle.decode(wire(t, img, TASK.lines), CLK)
        want = list(zip(words, reply))
        if got != want or viol:
            bad.append(f"{name}: the wire decodes to {got}, {viol[:3]}")
        if t.engines[0].rx != reply:
            bad.append(f"{name}: ctl pushed {_hex(t.engines[0].rx)}, want {_hex(reply)}")
        if t.engines[0].violations:
            bad.append(f"{name}: ctl logged {kinds(t.engines[0])}")
    return bad
