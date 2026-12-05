"""The LIN library protocol (emu/protocols/lin.py): a commander's header and a responder's
response on one open-drain wire, in every role assignment, at 2% drift, with a bad checksum and a
short BREAK.

The commander's host pushes each frame's ID, the responder's host each response's bytes. The
commander and a monitor push the PID, the data and the checksum (with ERR when it is wrong); the
responder pushes the PID."""
import itertools
import random
from dataclasses import replace

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.lin import ERR, checksum, expect, pid

PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)  # 1/4 of the tick rate, and 1.96% slower
P = 64
IDS = [0x3D, 0x10, 0x01]   # 0x3D (a diagnostic response) has the classic checksum
DATA = [0x11, 0xA4, 0x00, 0xFF, 0x80, 0x7F]


def frames(n=3, seed=1, data_bytes=2):
    p = get("lin").payload(random.Random(seed), n, data_bytes=data_bytes)
    return p["cmd"], p["resp"]


def assert_clean(t, perm, ids, data, data_bytes=2):
    cmd, resp = expect(ids, data, data_bytes=data_bytes)
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == (resp if role == Role.P1 else cmd), f"engine {i} ({role.name})"


def test_pid_and_checksum_match_the_spec():
    """LIN 2.x: ID 0x3C (a diagnostic request) keeps PID 0x3C, 0x00 becomes 0x80, 0x01 0xC1, 0x3F 0xBF.
    The spec's classic checksum example, for a diagnostic ID (the data alone): 0x4A, 0x55, 0x93,
    0xE5 sum with carry to 0x19, inverted 0xE6. Enhanced, by hand: PID 0x80 then 0x55, 0x93, 0xE5
    sum to 0xD5, 0x69, 0x4F, inverted 0xB0."""
    assert [pid(i) for i in (0x3C, 0x00, 0x01, 0x3F)] == [0x3C, 0x80, 0xC1, 0xBF]
    assert checksum(pid(0x3C), [0x4A, 0x55, 0x93, 0xE5]) == 0xE6
    assert checksum(pid(0x3D), [0x4A, 0x55, 0x93, 0xE5]) == 0xE6
    assert checksum(0x80, [0x55, 0x93, 0xE5]) == 0xB0


def test_slow_rising_edges_log_nothing():
    """A real LIN bus's rising edges are slow (a pull-up into the bus's capacitance), and its
    duty-cycle limits let a recessive bit come out ~20% short. Here every rise on the wire comes
    15% of a bit late: the receivers sample at each bit's middle and log nothing."""
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("lin").build(bit_cycles=P)
    clean = run_roles(desc, perm, {"cmd": IDS, "resp": DATA})
    rises = clean.wire_edges[0][1::2]          # the line idles high: its edges fall, then rise
    late = [Glitch(0, r, P * 15 // 100, 0) for r in rises]
    t = run_roles(desc, perm, {"cmd": IDS, "resp": DATA}, glitches=late)
    assert_clean(t, perm, IDS, DATA)


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_all_role_permutations(perm):
    t = run_roles(get("lin").build(bit_cycles=P), perm, {"cmd": IDS, "resp": DATA})
    assert t.quiescent
    assert_clean(t, perm, IDS, DATA)


@pytest.mark.parametrize("data_bytes", [1, 8])
def test_response_lengths(data_bytes):
    perm = (Role.P0, Role.P1, Role.MON)
    ids, data = frames(data_bytes=data_bytes)
    t = run_roles(get("lin").build(bit_cycles=P, data_bytes=data_bytes), perm, {"cmd": ids, "resp": data})
    assert_clean(t, perm, ids, data, data_bytes=data_bytes)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("fast", ["cmd", "resp"])
def test_drift_within_tolerance(fast, phase):
    """The commander or the responder 2% fast against the other two, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    f = perm.index(Role.P0 if fast == "cmd" else Role.P1)
    clocks = {i: BASE if i == f else SLOW for i in range(3)}
    ids, data = frames(seed=phase)
    t = run_roles(get("lin").build(bit_cycles=P), perm, {"cmd": ids, "resp": data}, clocks=clocks,
                  phases={i: phase for i in range(3) if i != f})
    assert_clean(t, perm, ids, data)


def shortest_bit(ppm=20000):
    for p in range(8, 200):
        try:
            compile_desc(get("lin").build(bit_cycles=p, tolerance_ppm=ppm))
            return p
        except CompileError:
            pass
    raise AssertionError("no bit compiles")


@pytest.mark.parametrize("perm", PERMS, ids=lambda p: "-".join(r.name for r in p))
def test_shortest_bit_runs_clean_at_2pct(perm):
    """Rule cross-check: the shortest bit the compiler accepts at 2% (T5-watch: the commander's
    and monitor's checksum work between a byte's stop bit and the next start edge) runs clean
    with each party 2% fast in turn, at every sub-cycle phase, in every role."""
    p = shortest_bit()
    assert p == 53
    for fast, phase in itertools.product((Role.P0, Role.P1), range(4)):
        f = perm.index(fast)
        clocks = {i: BASE if i == f else SLOW for i in range(3)}
        ids, data = frames(seed=phase)
        t = run_roles(get("lin").build(bit_cycles=p), perm, {"cmd": ids, "resp": data}, clocks=clocks,
                      phases={i: phase for i in range(3) if i != f})
        assert_clean(t, perm, ids, data)


def test_19200_baud_at_40mhz():
    perm = (Role.P0, Role.P1, Role.MON)
    t = run_roles(get("lin").build(), perm, {"cmd": IDS[:1], "resp": DATA[:2]}, clocks={1: (49, 50)},
                  phases={1: 1, 2: 1}, max_ticks=1_000_000)
    assert_clean(t, perm, IDS[:1], DATA[:2])


def test_a_flipped_data_bit_fails_the_checksum():
    """A data bit of frame 1's first response byte pulled low: the commander and the monitor push
    the byte as it arrived and the checksum with ERR; frames 0 and 2 are clean."""
    perm = (Role.P0, Role.P1, Role.MON)
    desc = get("lin").build(bit_cycles=P)
    clean = run_roles(desc, perm, {"cmd": IDS, "resp": DATA})
    # the responder's COND records: each response byte's start edge (2 + 1 per frame)
    starts = [r.cycle for r in clean.engines[1].records if r.op == "COND" and r.mode == "do"]
    bit4 = starts[3] + 1 + (1 + 4) * P                  # frame 1's first response byte (0x00), bit 4
    t = run_roles(desc, perm, {"cmd": IDS, "resp": DATA}, glitches=[Glitch(0, bit4 + 4, P - 8, 1)])
    cmd, _ = expect(IDS, DATA)
    bad = list(cmd)                                      # per frame: PID, 2 data bytes, checksum
    bad[5] = 0x10                                        # frame 1's 0x00 arrived as 0x10
    bad[7] |= ERR
    for i in (0, 2):
        assert t.engines[i].rx == bad and not t.engines[i].events


def test_a_short_break_is_early():
    """A commander whose BREAK is 9 bits (a responder must accept 11): the responder and the monitor
    log EARLY once per frame and still follow the frame."""
    lib = compile_desc(get("lin").build(bit_cycles=P))
    # the commander's own image: the same program, its BREAK profile 9 bits long
    cmd_img = replace(lib, profiles=[replace(pr, nom=9 * P, min=9 * P) if pr.name == "BREAK" else pr
                                     for pr in lib.profiles])
    s = System([EngineSpec(cmd_img, Role.P0), EngineSpec(lib, Role.P1), EngineSpec(lib, Role.MON)])
    s.host_push(0, IDS)
    s.host_push(1, DATA)
    t = s.run(500_000)
    cmd, resp = expect(IDS, DATA)
    assert t.engines[1].rx == resp and t.engines[2].rx == cmd
    for et in t.engines[1:]:
        assert [e.kind for e in et.events] == ["EARLY"] * len(IDS)


def test_every_lin_space_point_compiles():
    spec = get("lin")
    keys = sorted(spec.space)
    for v in itertools.product(*(spec.space[k] for k in keys)):
        compile_desc(spec.build(**dict(zip(keys, v))))
