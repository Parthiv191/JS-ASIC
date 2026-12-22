"""The NEC IR library protocol (emu/protocols/nec.py): a remote sending address and command
frames and repeat codes on a receiver module's demodulated output, in every role assignment, at
2% drift, and the receiver and a monitor against waveforms built here from NEC's timings, not by
the library: nominal, 5% fast and slow, bursts stretched and squeezed as a receiver module's
output does, bad inversions, a garbled frame, and a receiver started mid-frame.

Words come in pairs, one pair a code: (address, command), the command word with ERR (a bad
inverse) or REPEAT (a repeat code, address 0). The receivers push what the remote's host pushed."""
import itertools
import random

import pytest

from emu.compiler import CompileError, compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.protocols import get, run_roles
from emu.protocols.nec import ERR, REPEAT, lead_margin

from descs import BASE, perm_id, PERMS, shortest, SLOW
from simutil import sweep

IR = 0
FAST = 64                                   # a short unit keeps the runs fast
GAP = 2


def tx_words(n=2, seed=1, extended=False):
    return get("nec").payload(random.Random(seed), n, extended=extended)["tx"]


def assert_clean(t, perm, data):
    for i, role in enumerate(perm):
        et = t.engines[i]
        assert not et.events, f"engine {i} ({role.name}): {et.events}"
        assert et.rx == ([] if role == Role.P0 else data), f"engine {i} ({role.name})"


MIXED = [0x00, 0xFF, 0xFF, 0x00, 0, REPEAT, 0x5A, 0xA5 | ERR, 0x01 | ERR, 0x80, 0, REPEAT]


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_nec_all_role_permutations(perm):
    """Frames with no ones and all ones, repeat codes, and frames whose address or command
    inverse the remote sends wrong on purpose (ERR), then random frames."""
    data = MIXED + tx_words()
    t = run_roles(get("nec").build(unit=FAST, gap_units=GAP), perm, {"tx": data})
    assert t.quiescent
    assert_clean(t, perm, data)


@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_nec_extended_address(perm):
    """Extended NEC: a 16-bit address, sent as it is, with no inverse and no check."""
    data = [0x1234, 0x56, 0xFFFF, 0x00, 0x0000, 0xFF, 0, REPEAT, 0x00FF, 0x77 | ERR] + tx_words(extended=True)
    t = run_roles(get("nec").build(unit=FAST, gap_units=GAP, extended=True), perm, {"tx": data})
    assert t.quiescent
    assert_clean(t, perm, data)


@pytest.mark.parametrize("phase", range(4))
@pytest.mark.parametrize("tx_fast", [True, False], ids=["tx-fast", "tx-slow"])
def test_nec_drift_within_tolerance(tx_fast, phase):
    """The remote 2% faster or slower than the receiver and the monitor, at sub-cycle phases."""
    perm = (Role.P0, Role.P1, Role.MON)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if tx_fast else {0: SLOW, 1: BASE, 2: BASE}
    data = tx_words(seed=phase) + [0, REPEAT]
    t = run_roles(get("nec").build(unit=FAST, gap_units=GAP), perm, {"tx": data}, clocks=clocks,
                  phases={1: phase, 2: phase}, max_ticks=1_000_000)
    assert_clean(t, perm, data)


def test_nec_shortest_unit_runs_clean_at_2pct():
    """Rule cross-check: the shortest unit the compiler accepts at 2% is 53 cycles (T5-watch: a
    receiver must be done with a frame's checks before the HOLD after it samples) and it runs clean
    with the full 2% drift at every sub-cycle phase, either way."""
    u = shortest(lambda n: get("nec").build(unit=n, gap_units=GAP), 8, 200, "unit")
    assert u == 53
    perm = (Role.P0, Role.P1, Role.MON)
    for (fast, slow), phase in itertools.product(((BASE, SLOW), (SLOW, BASE)), range(4)):
        data = tx_words(n=1, seed=phase) + [0, REPEAT]
        t = run_roles(get("nec").build(unit=u, gap_units=GAP), perm, {"tx": data},
                      clocks={0: fast, 1: slow, 2: slow}, phases={1: phase, 2: phase}, max_ticks=1_000_000)
        assert_clean(t, perm, data)


ON_CHIP = [(Role.P0, Role.P1), (Role.P1, Role.P0), (Role.P0, Role.MON), (Role.MON, Role.P0)]


@pytest.mark.parametrize("perm", ON_CHIP, ids=perm_id)
def test_nec_on_chip_engine_1_one_clk_behind(perm):
    """The chip's own arrangement (isa §4.0): engine 1 one clk behind engine 0."""
    data = tx_words(n=1) + [0, REPEAT]
    t = run_roles(get("nec").build(unit=53, gap_units=GAP), perm, {"tx": data}, phases={1: 1})
    assert t.quiescent
    assert_clean(t, perm, data)


def test_nec_host_running_dry_waits_with_ir_high():
    """With no pair waiting the remote waits in its POP with IR high, and the receivers wait for
    the next leading burst with no limit: nothing is logged. A lone address word sends nothing."""
    perm = (Role.P0, Role.P1, Role.MON)
    data = [0x12, 0x34, 0x56]
    t = run_roles(get("nec").build(unit=FAST, gap_units=GAP), perm, {"tx": data})
    assert t.quiescent
    assert_clean(t, perm, data[:2])
    assert len(t.wire_edges[IR]) % 2 == 0          # whole bursts: IR ends high


def test_bad_units_are_refused():
    for u in (7, 32768):
        with pytest.raises(ValueError, match="unit"):
            get("nec").build(unit=u)
    with pytest.raises(CompileError):
        compile_desc(get("nec").build(unit=52, gap_units=GAP))


# ------------------------------------------------- waveforms built here, apart from the library
TPC = 4                                     # ticks per cycle: an engine at (1, 4)
WU = 100                                    # the waveforms' unit: 562.5 µs is 100 cycles
US = WU * TPC / 562.5                       # ticks per µs


def frame_bytes(address, command, extended=False):
    """The 4 bytes sent, LSB first each: address and its inverse (or a 16-bit address), command
    and its inverse."""
    lo = [address & 0xFF, address >> 8] if extended else [address, address ^ 0xFF]
    return lo + [command, command ^ 0xFF]


def segments(codes, scale=1.0, skew=0.0, gap_us=4000.0):
    """(level, µs) for `codes`: ("frame", 4 bytes) or ("repeat",), from NEC's timings, each
    stretched by `scale`, with `skew` µs added to every burst and taken off every space (a
    receiver module's output runs long or short), and IR high `gap_us` after each code."""
    seg = [(1, gap_us)]
    lo = lambda us: (0, us * scale + skew)          # noqa: E731
    hi = lambda us: (1, us * scale - skew)          # noqa: E731
    for code in codes:
        seg.append(lo(9000))
        if code[0] == "repeat":
            seg += [hi(2250), lo(562.5)]
        else:
            bits = [b >> k & 1 for b in code[1] for k in range(8)]
            seg.append(hi(4500))
            for bit in bits:
                seg += [lo(562.5), hi(1687.5 if bit else 562.5)]
            seg.append(lo(562.5))
        seg.append((1, gap_us))
    return seg


def to_glitches(seg, unit=WU):
    """Forced lows (an undriven IR reads 1) at TPC ticks a cycle, 562.5 µs = `unit` cycles, and
    the run's end."""
    gl, t = [], 0
    for level, us in seg:
        n = round(us * unit * TPC / 562.5)
        if level == 0:
            gl.append(Glitch(IR, t, n, 0))
        t += n
    return gl, t


def receive(seg, role=Role.MON, clock=(1, TPC), phase=0, unit=WU, extended=False):
    gl, end = to_glitches(seg, unit)
    img = compile_desc(get("nec").build(unit=unit, gap_units=GAP, extended=extended))
    return System([EngineSpec(img, role, clock=clock, phase=phase)], glitches=gl).run(end + 1000).engines[0]


CODES = [("frame", frame_bytes(0x00, 0x45)), ("repeat",), ("frame", frame_bytes(0xFF, 0x00)),
         ("frame", frame_bytes(0x5A, 0xC3)), ("repeat",)]
WANT = [0x00, 0x45, 0, REPEAT, 0xFF, 0x00, 0x5A, 0xC3, 0, REPEAT]
TIMINGS = {                                 # (scale, skew µs)
    "nominal": (1.0, 0.0),
    "5pct-fast": (0.95, 0.0),               # 7% with the receiver 2% slow: a repeat code's burst
    "5pct-slow": (1.05, 0.0),               # must span 4.5 units (test_the_repeat_code_window)
    "bursts-long": (1.0, 100.0),            # a receiver module's output: bursts +100 µs, spaces -100
    "bursts-short": (1.0, -100.0),
}
CLOCKS = [((1, TPC), 0), ((49, 50 * TPC), TPC // 2), ((51, 50 * TPC), 1)]   # nominal, 2% slow, 2% fast


@pytest.mark.parametrize("name", sweep(TIMINGS, 2))
@pytest.mark.parametrize("role", [Role.P1, Role.MON])
def test_the_receivers_decode_a_waveform_built_apart(name, role):
    """Frames and repeat codes from NEC's timings, nominal, uniformly 5% off either way, and
    with every burst 100 µs long or short (spaces as much the other way): the receiver and a
    monitor push every code, nothing logged, with their clock nominal or 2% off either way."""
    seg = segments(CODES, *TIMINGS[name])
    for clock, phase in sweep(CLOCKS, 2):
        et = receive(seg, role, clock, phase)
        assert not et.events, (clock, et.events)
        assert et.rx == WANT, clock


def test_the_threshold_between_a_0_and_a_1():
    """The sample 843.75 µs (1.5 units) after a burst's end: a 0's space of 1.4 units and a 1's of
    1.6 units still decode at a unit of 400 cycles; a 0's of 1.6 units reads as a 1, and the
    inverse checks catch it (ERR on both bytes). A 1's space must also outlast the receiver's turn
    after the sample, about 10 cycles: at 100 cycles a unit, 1.55 units is too short."""
    def frame_with_spaces(zero, one, bits):
        seg = [(1, 4000), (0, 9000), (1, 4500)]
        for bit in bits:
            seg += [(0, 562.5), (1, (one if bit else zero) * 562.5)]
        return seg + [(0, 562.5), (1, 4000)]
    bytes_ = frame_bytes(0x96, 0x3C)
    bits = [b >> k & 1 for b in bytes_ for k in range(8)]
    et = receive(frame_with_spaces(1.4, 1.6, bits), unit=400)
    assert et.rx == [0x96, 0x3C] and not et.events
    et = receive(frame_with_spaces(1.6, 3.0, bits), unit=400)
    assert len(et.rx) == 2 and all(w & ERR for w in et.rx) and not et.events
    assert receive(frame_with_spaces(1.4, 1.55, bits)).rx == []
    assert receive(frame_with_spaces(1.4, 1.65, bits)).rx == [0x96, 0x3C]


def test_the_leading_burst_window():
    """The leading burst must last 9 ms ± 20% at these units (lead_margin): 7.4 and 10.6 ms
    decode, 7.0 and 11.0 ms are dropped."""
    early, late = lead_margin(WU)
    assert early == late == 16 * WU // 5
    bits = [b >> k & 1 for b in frame_bytes(0x10, 0x20) for k in range(8)]

    def frame(lead_ms):
        seg = [(1, 4000), (0, lead_ms * 1000), (1, 4500)]
        for bit in bits:
            seg += [(0, 562.5), (1, 1687.5 if bit else 562.5)]
        return seg + [(0, 562.5), (1, 4000)]
    for ms in (7.4, 10.6):
        et = receive(frame(ms))
        assert et.rx == [0x10, 0x20] and not et.events, ms
    for ms in (7.0, 11.0):
        assert receive(frame(ms)).rx == [], ms


def test_the_repeat_code_window():
    """A repeat code's burst must span the sample 4.5 units after the leading burst's end: from
    about 10% fast (its burst then ends at 4.5 units) to 12.5% slow (it starts there, and ends at
    5.625 units, the latest its rise may come). At 400 cycles a unit: 1.12 is 2 cycles inside at
    100."""
    for scale, ok in ((0.92, True), (1.1, True), (1.12, True), (0.89, False), (1.14, False)):
        seg = segments([("repeat",)], scale)
        et = receive(seg, unit=400)
        assert (et.rx == [0, REPEAT]) == ok, scale
        assert not et.events if ok else et.events, scale


def test_a_burst_after_the_final_one_drops_the_code():
    """IR must still be high 1.5 units after a frame's final burst, as a 33rd bit's burst (a 0)
    would be low there: the receivers push the pair only after that check, so such a frame logs
    LEVEL and ABORT and pushes nothing. The next frame comes whole."""
    seg = segments([("frame", frame_bytes(0x21, 0x43)), ("frame", frame_bytes(0x65, 0x87))])
    last = [i for i, (lv, _) in enumerate(seg) if lv == 0][33]     # frame 1's final burst
    seg[last + 1:last + 1] = [(1, 562.5), (0, 562.5)]
    for role in (Role.P1, Role.MON):
        et = receive(seg, role)
        assert [e.kind for e in et.events] == ["LEVEL", "ABORT"]
        assert et.rx == [0x65, 0x87]


def from_burst(gl, k, early=8):
    """The glitches as a receiver started `early` ticks before low k sees them."""
    cut = gl[k].start - early
    return [Glitch(IR, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
            for g in gl if g.start + g.length > cut], cut


@pytest.mark.parametrize("unit", [WU, 200])
def test_no_fake_code_from_a_receiver_out_of_step(unit):
    """A receiver started mid-frame takes a data burst's fall for a leading burst's. Its leading
    burst's sample at 1.5 units lies in the space after any data burst, so it drops each and
    pushes nothing until the next leading burst: here none, so nothing at all. The review's case
    (12-21) is a remote 18% slow and a monitor started before address bit 7's burst of an
    all-0 address: the leading burst's later samples all landed in bursts, and a 1's space and
    burst then passed for a repeat code's, a fake (0, REPEAT). Swept over the remote's pace and a
    receiver module's skew, started before each of address bits 5-7."""
    seg0 = [("frame", frame_bytes(0x00, 0x45))]
    cases = [(1.18, 0.0)]
    if unit == WU:
        cases += [(s, k) for s in (0.8, 1.0, 1.18, 1.25) for k in (-100.0, 100.0)]
    img = compile_desc(get("nec").build(unit=unit, gap_units=GAP))
    for (scale, skew), bit in itertools.product(cases, (5, 6, 7)):
        gl, end = to_glitches(segments(seg0, scale, skew), unit)
        gl, cut = from_burst(gl, 1 + bit)
        et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=gl).run(end - cut + 1000).engines[0]
        assert et.rx == [], (scale, skew, bit)
        assert set(e.kind for e in et.events) <= {"LEVEL", "ABORT"}, (scale, skew, bit)


def test_a_bad_inverse_sets_err():
    """A frame whose ~address or ~command isn't the inverse: the byte comes with ERR. Extended
    NEC doesn't check the address."""
    codes = [("frame", [0x12, 0x12 ^ 0xEF, 0x34, 0x34 ^ 0xFF]),
             ("frame", [0x12, 0x12 ^ 0xFF, 0x34, 0x34]),
             ("frame", [0x00, 0x00, 0x00, 0x00])]
    et = receive(segments(codes))
    assert not et.events
    assert et.rx == [0x12 | ERR, 0x34, 0x12, 0x34 | ERR, 0x00 | ERR, 0x00 | ERR]
    et = receive(segments([("frame", [0x34, 0x12, 0x56, 0x57])]), extended=True)
    assert et.rx == [0x1234, 0x56 | ERR]


def test_a_garbled_frame_recovers_at_the_next_frame():
    """Frame 2 of 3 has a burst stretched to 2 units mid-frame: the receivers log TIMEOUT and
    ABORT, take the frame's later bursts for leading bursts and drop each (LEVEL, ABORT), and
    push frames 1 and 3 whole."""
    seg = segments([("frame", frame_bytes(0x11, 0x22)), ("frame", frame_bytes(0x33, 0x44)),
                    ("frame", frame_bytes(0x55, 0x66))])
    lows = [i for i, (lv, _) in enumerate(seg) if lv == 0]
    k = lows[34 + 12]                       # frame 2's 12th bit's burst (frame 1 has 34 bursts)
    seg[k] = (0, 2 * 562.5)
    for role in (Role.P1, Role.MON):
        et = receive(seg, role)
        kinds = [e.kind for e in et.events]
        assert kinds[:2] == ["TIMEOUT", "ABORT"] and set(kinds[2:]) <= {"LEVEL", "ABORT"}, kinds
        assert et.rx == [0x11, 0x22, 0x55, 0x66]


def test_a_receiver_started_mid_frame_waits_for_the_next():
    """A monitor that starts 20 ms into a frame takes its bursts for leading bursts and drops each,
    then takes the next frame and repeat code whole."""
    seg = segments([("frame", frame_bytes(0xA0, 0x0A)), ("frame", frame_bytes(0xB1, 0x1B)), ("repeat",)])
    gl, end = to_glitches(seg)
    cut = round((4000 + 20000) * US)
    gl = [Glitch(IR, max(0, g.start - cut), g.length - max(0, cut - g.start), 0)
          for g in gl if g.start + g.length > cut]
    img = compile_desc(get("nec").build(unit=WU, gap_units=GAP))
    et = System([EngineSpec(img, Role.MON, clock=(1, TPC))], glitches=gl).run(end - cut + 1000).engines[0]
    assert set(e.kind for e in et.events) <= {"LEVEL", "ABORT"}
    assert et.rx == [0xB1, 0x1B, 0, REPEAT]


def test_the_wire_at_40mhz():
    """The library's remote at the sign-off clock: a frame and a repeat code, every burst and
    space as NEC's to the cycle (25 ns), and a monitor decoding both."""
    data = [0x04, 0x08, 0, REPEAT]
    t = run_roles(get("nec").build(gap_units=0), (Role.P0, Role.MON), {"tx": data}, max_ticks=4_000_000)
    assert_clean(t, (Role.P0, Role.MON), data)
    e = t.wire_edges[IR]
    widths = [b - a for a, b in zip(e, e[1:])]
    bits = [b >> k & 1 for b in frame_bytes(0x04, 0x08) for k in range(8)]
    u = 22500
    frame = [16 * u, 8 * u] + [w for bit in bits for w in (u, 3 * u if bit else u)] + [u]
    assert widths[:len(frame)] == frame
    assert widths[len(frame) + 1:] == [16 * u, 4 * u, u]    # after the gap: the repeat code
