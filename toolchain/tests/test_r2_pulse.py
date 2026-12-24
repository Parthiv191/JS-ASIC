"""R2-pulse (isa §5): a COND edge its owner's next step undoes the cycle after is a one-cycle
pulse, which a follower whose clock is slower within tolerance can miss. The codec family's first
campaign found it (verification.md §1): a monitor 1.8% slow misread a frame with no violation."""
import pytest

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.model.system import EngineSpec, System

from descs import diags

P = 21


def pulse_desc(after: str, src: str = "r1", lane_kw=None, clocked=False, cpha=0):
    """a falls d (idle 1), then `after` ("xfer": at once; "hold": a HOLD 0 first; "li": an LI
    first) and an XFER of 4 bits from `src` (r1 = 0b1011: bit 0 is 1, the pre-edge level)."""
    d = Description("pulse", parties=("a", "b"), tolerance_ppm=20000)
    ln = d.line("d", owner="a", idle=1)
    if clocked:
        ck = d.line("ck", owner="a", idle=0)
        lane = d.lane("L", ln, clk=ck, cpha=cpha)
        bit = d.profile("H", nom=8, min=0, max=INF)
    else:
        lane = d.lane("L", ln, **(lane_kw or {}))
        bit = d.profile("BIT", nom=P, min=P - 1, max=P + 1)
    d.li("r1", 0b1011)
    d.cond("fall", ln, owner="a", prof=d.profile("W", nom=3 * P, min=0, max=INF))
    if after == "hold":
        d.hold(ln, 0, owner="a", prof=bit)
    elif after == "li":
        d.li("r2", 0)
    d.xfer(4, lane, owner="a", prof=bit, src=src, dst="r3")
    d.hold(ln, 1, owner="a", prof=bit)
    d.halt()
    return d


@pytest.mark.parametrize("after,src,lane_kw,want", [
    ("xfer", "r1", None, {"R2-pulse"}),       # bit 0 may be 1: the low lasts a cycle
    ("xfer", "ones", None, {"R2-pulse"}),
    ("xfer", "zero", None, set()),            # bit 0 keeps the low
    ("hold", "r1", None, set()),              # a HOLD at the post-edge level first
    ("li", "r1", None, {"T5-overrun"}),       # an LI first: U cycles more, but the XFER starts late
    ("xfer", "zero", {"nrzi": True}, set()),  # NRZI from J (the COND's reset, idle 1): a 0 toggles to 0
    ("xfer", "ones", {"nrzi": True}, {"R2-pulse"}),   # a 1 stays at J: back to 1
])
def test_r2_pulse_rejects_a_cond_edge_undone_the_next_cycle(after, src, lane_kw, want):
    got = {r for r, _ in diags(pulse_desc(after, src, lane_kw))}
    assert got == want, got


@pytest.mark.parametrize("cpha,ok", [(0, False), (1, True)])
def test_a_cpha_0_xfer_drives_bit_0_at_once_and_cpha_1_on_its_first_edge(cpha, ok):
    got = [r for r, _ in diags(pulse_desc("xfer", clocked=True, cpha=cpha))]
    assert ("R2-pulse" not in got) == ok, got


@pytest.mark.parametrize("nom,ok", [(1, False), (2, True)])
def test_a_cond_right_after_acts_at_tb_plus_nom(nom, ok):
    """FALL then RISE: the RISE drives at the later of its start (a cycle on) and tb + nom."""
    d = Description("pulse", parties=("a", "b"), tolerance_ppm=20000)
    ln = d.line("d", owner="a", idle=1)
    d.cond("fall", ln, owner="a", prof=d.profile("W", nom=3 * P, min=0, max=INF))
    d.cond("rise", ln, owner="a", prof=d.profile("R", nom=nom, min=0, max=INF))
    d.halt()
    got = [r for r, _ in diags(d, check_timing=False)]
    assert ("R2-pulse" not in got) == ok, got


def test_the_one_cycle_pulse_is_missed_and_two_more_cycles_are_not():
    """On the model: the owner's low lasts one cycle when the XFER follows the COND at once, and a
    monitor 2% slow misses it at some phases, so it reads the frame from the next edge, wrong and
    with no violation. With a HOLD 0 for a bit first, every phase reads it."""
    def runs(after):
        img = compile_desc(pulse_desc(after), check_levels=after == "hold")
        out = []
        for phase in range(50):
            t = System([EngineSpec(img, Role.P0), EngineSpec(img, Role.MON, clock=(980, 1000), phase=phase)]).run(5000)
            assert not t.engines[1].events, t.engines[1].events   # wrong, silently
            out.append(t.engines[1].regs[3])
        return out
    at_once = runs("xfer")
    assert any(v != 0b1011 for v in at_once) and all(v == 0b1011 for v in runs("hold")), at_once


@pytest.mark.parametrize("kind,gated,ok", [("od", False, False), ("pp", True, False), ("pp", False, True)])
def test_a_halt_right_after_a_fall_releases_an_od_or_gated_line(kind, gated, ok):
    """HALT releases OD and gated lines (isa §4.1): the fall's low would last a cycle."""
    d = Description("h", parties=("a", "b"), tolerance_ppm=20000)
    x = d.line("x", kind, owner="a", idle=1, gated=gated)
    d.nop()
    d.cond("fall", x, owner="a", prof=d.profile("W", nom=200, min=0, max=INF))
    d.halt()
    got = [r for r, _ in diags(d, check_timing=False)]
    assert ("R2-pulse" not in got) == ok, got


@pytest.mark.parametrize("hold,ok", [(0, False), (1, True)])
def test_a_d2_comp_lanes_hold_drives_data2_at_the_complement(hold, ok):
    """A RISE on D−, then a HOLD on D+ of a d2_comp lane: D− goes to the HOLD's complement."""
    d = Description("d2", parties=("a", "b"), tolerance_ppm=20000)
    dp = d.line("dp", owner="a", idle=1)
    dm = d.line("dm", owner="a", idle=0)
    d.lane("U", dp, data2=dm, nrzi=True, stuff_n=7, d2_comp=True)
    d.nop()
    d.cond("rise", dm, owner="a", prof=d.profile("W", nom=200, min=0, max=INF))
    d.hold(dp, 1 - hold, owner="a", prof=d.profile("B", nom=30, min=29, max=31))
    d.halt()
    got = [r for r, _ in diags(d, check_timing=False)]
    assert ("R2-pulse" not in got) == ok, (hold, got)


@pytest.mark.parametrize("level,ok", [(1, False), (0, True)])
def test_a_raw_set_drives_its_level_at_once(level, ok):
    """A RAW SET after a COND FALL (in a lead block, where both may sit) drives its level at once."""
    from emu.analysis import _first_level
    from emu.isa import Instr, Op, Owner, RawOp
    from emu.image import LineCfg
    lines = [LineCfg("x", "pp", Owner.P0, idle=1)]
    lv = _first_level(Instr(Op.RAW, sub=int(RawOp.SET), line=0, operand=level), Role.P0, 0, lines, [])
    assert (lv == 0) == ok
