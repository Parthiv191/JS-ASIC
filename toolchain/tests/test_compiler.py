import pytest

from emu.compiler import CompileError, compile_desc
from emu.desc import Description
from emu.isa import PROG_DEPTH, Op, Owner, unpack_role_if


def rules(desc, **kw):
    with pytest.raises(CompileError) as e:
        compile_desc(desc, check_timing=False, **kw)
    return {d.rule for d in e.value.diags}


def base():
    d = Description("t", parties=("a", "b"))
    pp = d.line("pp", owner="a")
    od = d.line("od", kind="od", owner="shared")
    p = d.profile("P", nom=16, min=14, max=18)
    return d, pp, od, p


def test_lowering_role_if_count_and_labels():
    d, pp, od, p = base()
    d.label("top")
    with d.only("a", "mon"):
        d.li("r0", 5)
        d.alu("add", "r0", "r0", 1)
    d.cond("fall", pp, owner="a")
    d.br("top")
    img = compile_desc(d, check_timing=False, check_levels=False)  # lowering only: it falls twice
    ins = img.instrs()
    assert [i.op for i in ins] == [Op.ROLE_IF, Op.LI, Op.ALU, Op.COND, Op.BR]
    assert unpack_role_if(ins[0].operand) == (0b101, 2)
    assert ins[4].operand == 0  # "top" labels the role block, i.e. the ROLE_IF
    assert ins[3].owner == Owner.P0 and ins[3].line == pp.index


def test_r1_rejects_wrong_owner_on_pp_line():
    d, pp, od, p = base()
    d.hold(pp, 0, owner="b", prof=p)
    assert rules(d) == {"R1-owner"}


def test_r1_rejects_shared_on_pp():
    d, pp, od, p = base()
    d.hold(pp, 0, owner="shared", prof=p)
    assert rules(d) == {"R1-shared"}


def test_r1_accepts_shared_on_od():
    d, pp, od, p = base()
    d.hold(od, 0, owner="shared", prof=p)
    d.halt()
    compile_desc(d, check_timing=False, check_levels=False)   # (R2-edge: the HALT releases it in the HOLD's slot)


@pytest.mark.parametrize("owner", ["b", "shared"])
def test_r1_rejects_another_owner_on_a_party_owned_od_line(owner):
    """isa §5 R1-owner: a timed step's owner is its data line's owner, and only a SHARED OD line
    takes either party. The check used to run on push-pull lines only (review #133)."""
    d, pp, od, p = base()
    q = d.line("q", kind="od", owner="a")
    d.hold(q, 0, owner=owner, prof=p)
    assert rules(d) == {"R1-owner"}


@pytest.mark.parametrize("owner", ["a", "b"])
def test_r1_rejects_any_party_on_a_push_pull_line_declared_shared(owner):
    """isa §5 R1-owner: SHARED is for OD lines. A push-pull line declared shared takes no party's
    step, or two parties would drive it against each other (the first R1-owner rewrite for review
    #133 let it through, and a COND on it crashed the analysis)."""
    d, pp, od, p = base()
    q = d.line("q", "pp", owner="shared", idle=1)
    d.hold(q, 0, owner=owner, prof=p)
    d.cond("fall", q, owner="b", prof=d.profile("W", nom=10, min=5, max=20))
    assert "R1-owner" in rules(d)


@pytest.mark.parametrize("owner", ["a", "b"])
def test_r1_accepts_either_party_on_a_shared_od_line(owner):
    d, pp, od, p = base()
    d.hold(od, 0, owner=owner, prof=p)
    d.hold(od, 1, owner=owner, prof=p)
    d.halt()
    compile_desc(d, check_timing=False, check_levels=False)


def test_r1_rejects_clock_line_without_party_owner():
    d, pp, od, p = base()
    lane = d.lane("ln", data=pp, clk=od, cpol=1)  # od idles at 1: only R1-owner fires
    d.xfer(8, lane, owner="a", prof=p)
    assert rules(d) == {"R1-owner"}


def test_r3_rejects_timed_step_in_role_block():
    d, pp, od, p = base()
    with d.only("a"):
        d.hold(pp, 1, owner="a", prof=p)
    assert rules(d) == {"R3-timed-in-role"}


def test_r3_rejects_raw_drive_pp_outside_owner_block():
    d, pp, od, p = base()
    d.raw_set(pp, 0)
    with d.only("b"):
        d.raw_rel(pp)
    with d.only("a"):
        d.raw_set(pp, 1)  # fine: owner's own block
    with d.only("b"):
        d.raw_set(od, 0)  # fine: an OD line in any party's own block
    with pytest.raises(CompileError) as e:
        compile_desc(d, check_timing=False)
    assert [(x.rule, x.index) for x in e.value.diags] == [("R3-raw-drive", 0), ("R3-raw-drive", 1)]


@pytest.mark.parametrize("where", ["outside a block", "in MON's block", "in a block with MON"])
def test_r3_rejects_raw_drive_of_any_line_outside_a_party_s_own_block(where):
    """isa §5 R3-raw-drive: MON runs a RAW outside a block too, and drives the line (the model's
    drive() has no MON case), but the level walks follow P0 and P1 only (found by the review of
    R1-bus on I2C: MON's RAW SET 0 on SDA made a START no COND START made)."""
    d, pp, od, p = base()
    if where == "outside a block":
        d.raw_set(od, 0)
    else:
        with d.only(*(("mon",) if where == "in MON's block" else ("a", "mon"))):
            d.raw_set(od, 0)
    with pytest.raises(CompileError, match="R3-raw-drive"):
        compile_desc(d, check_timing=False)


def test_r3_rejects_branch_out_of_block():
    d, pp, od, p = base()
    d.label("out")
    d.nop()
    with d.only("a"):
        d.br("out")
    assert rules(d) == {"R3-escape"}


def test_r3_allows_loop_back_to_own_block_head():
    d, pp, od, p = base()
    with d.only("b"):
        d.label("wait")
        d.raw_jpin(pp, 1, "wait")  # "wait" names the block's ROLE_IF
    d.halt()
    compile_desc(d, check_timing=False)


def test_r3_rejects_branch_into_block():
    d, pp, od, p = base()
    d.br("inside")
    with d.only("a"):
        d.nop()
        d.label("inside")
        d.nop()
    assert rules(d) == {"R3-escape"}


def test_s_rejects_unresolved_label():
    d, pp, od, p = base()
    d.br("nowhere")
    assert rules(d) == {"S-label"}


def test_s_rejects_9_profiles():
    """isa §1: 8 profiles are built, IDLE included."""
    def with_extra(k):
        d, pp, od, p = base()
        for i in range(k):
            d.profile(f"x{i}", nom=4)
        d.halt()
        return d
    compile_desc(with_extra(6), check_timing=False)  # IDLE + base's 1 + 6 = 8
    assert rules(with_extra(7)) == {"S-table"}


def test_s_rejects_profile_time_over_16_bits():
    """Profile times are 16-bit cycles (isa §1); the compiler rejects images that don't fit."""
    d, pp, od, p = base()
    d.profile("long", nom=0x10000)
    d.nop()
    assert rules(d) == {"S-table"}


@pytest.mark.parametrize("op", ["shl", "shr"])
def test_s_rejects_an_immediate_shift_of_16(op):
    """isa §5: an immediate shift is < 16. The engines use b & 15, so 16 would shift by 0
    (review #133). A register shift is the program's business."""
    d, pp, od, p = base()
    d.alu(op, "r2", "r1", 16)
    d.halt()
    assert rules(d) == {"S-range"}
    d, pp, od, p = base()
    d.alu(op, "r2", "r1", 15)
    d.alu(op, "r2", "r1", "r3")
    d.halt()
    compile_desc(d, check_timing=False, check_levels=False)


def test_s_rejects_out_of_range_fields():
    d, pp, od, p = base()
    d.li("r0", 4096)
    d.xfer(17, pp, owner="a", prof=p)
    assert rules(d) == {"S-range"}


def test_implicit_lanes_are_deduplicated():
    d, pp, od, p = base()
    d.xfer(8, pp, owner="a", prof=p)
    d.xfer(4, pp, owner="a", prof=p)
    d.halt()
    img = compile_desc(d, check_timing=False)
    assert len(img.lanes) == 1 and img.lanes[0].data == pp.index and img.lanes[0].clk is None


def test_debug_map_has_every_pc():
    d, pp, od, p = base()
    d.abort_to("top")
    d.label("top")
    with d.only("b"):
        d.pop("r1")
    d.hold(pp, 0, owner="a", prof=p)
    d.halt()
    img = compile_desc(d, check_timing=False)
    assert sorted(img.debug) == list(range(len(img.words)))
    assert "test_compiler.py:" in img.debug[2] and "hold" in img.debug[2]
    assert img.abort_pc == 0


def test_s_rejects_program_over_depth():
    def nops(k):
        d = Description("t", parties=("a", "b"))
        for _ in range(k - 1):
            d.nop()
        d.halt()
        return d
    assert PROG_DEPTH == 512  # isa §1
    assert rules(nops(PROG_DEPTH + 1)) == {"S-range"}
    compile_desc(nops(PROG_DEPTH), check_timing=False)
    compile_desc(nops(65), check_timing=False, prog_depth=128)
    with pytest.raises(CompileError):
        compile_desc(nops(65), check_timing=False, prog_depth=64)


def test_encode_failure_without_diagnostic_is_an_internal_error(monkeypatch):
    """compiler.lower must never turn an undiagnosed encode failure into a NOP word."""
    import emu.compiler as compiler

    def boom(ins):
        raise ValueError("field does not fit")
    monkeypatch.setattr(compiler, "encode", boom)
    d, pp, od, p = base()
    d.nop()
    with pytest.raises(AssertionError, match="without a diagnostic"):
        compiler.lower(d)


def test_r3_allows_early_exit_to_block_end():
    """The pc after a block is where every other role resumes, so jumping there is an early exit."""
    d, pp, od, p = base()
    with d.only("a"):
        d.li("r0", 1)
        d.br("exit", cond="z", reg="r0")
        d.nop()
    d.label("exit")
    d.halt()
    compile_desc(d, check_timing=False)


def test_r3_allows_exit_onto_adjacent_block_guard():
    """With adjacent blocks, a's exit pc is b's ROLE_IF, so b's role check still runs."""
    d, pp, od, p = base()
    with d.only("a"):
        d.li("r0", 1)
        d.br("blk_b", cond="z", reg="r0")
    d.label("blk_b")
    with d.only("b"):
        d.nop()
    d.halt()
    compile_desc(d, check_timing=False)


def test_r3_rejects_branch_into_another_blocks_body():
    d, pp, od, p = base()
    with d.only("a"):
        d.li("r0", 1)
        d.br("in_b", cond="z", reg="r0")
    with d.only("b"):
        d.nop()
        d.label("in_b")
        d.nop()
    d.halt()
    assert rules(d) == {"R3-escape"}


# ---------------------------------------------------------------- audit follow-ups
def test_r3_rejects_abort_target_inside_a_role_block():
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.abort_to("inside")
    with d.only("a"):
        d.nop()
        d.label("inside")
        d.nop()
    d.halt()
    with pytest.raises(CompileError) as e:
        compile_desc(d, check_timing=False)
    assert {x.rule for x in e.value.diags} == {"R3-escape"}


def test_s_rejects_abort_on_unclocked_xfer_without_check():
    """An out-of-window edge (CHK) is the only fatal failure of an unclocked XFER."""
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    p = d.profile("P", nom=16, min=14, max=18)
    d.abort_to("end")
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=p)
    d.xfer(8, ln, owner="a", prof=p, abort=True)
    d.label("end")
    d.halt()
    with pytest.raises(CompileError) as e:
        compile_desc(d)
    assert {x.rule for x in e.value.diags} == {"S-flags"}


def test_abort_without_abort_to_warns():
    from emu.compiler import CompileWarning
    d = Description("t", parties=("a", "b"))
    ln = d.line("l", owner="a", idle=1)
    p = d.profile("P", nom=16, min=14, max=18)
    d.cond("fall", ln, owner="a")
    d.hold(ln, 0, owner="a", prof=p, abort=True)
    d.halt()
    with pytest.warns(CompileWarning, match="abort_to"):
        compile_desc(d)


def test_raw_evt_lowers_to_rd_and_a_6_bit_clear_mask():
    """isa §3: RAW EVT, rd, operand [5:0] the clear mask."""
    from emu.isa import Op, RawOp, decode
    d = Description("t", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.raw_evt("r3", 0b100101)
    d.halt()
    ins = decode(compile_desc(d).words[0])
    assert (ins.op, ins.sub, ins.rd, ins.operand) == (Op.RAW, RawOp.EVT, 3, 0b100101)
    d2 = Description("t", parties=("a", "b"))
    d2.line("l", owner="a", idle=1)
    d2.raw_evt("r0", 64)
    with pytest.raises(CompileError, match="S-range.*mask"):
        compile_desc(d2)


def od_lanes(kind_b="od", clk_b=True):
    """Lane A: an I2C-like clocked lane with OD data; lane B: a second lane, OD or PP data,
    clocked or not."""
    d = Description("t", parties=("a", "b"))
    scl = d.line("scl", owner="a", idle=1)
    scl2 = d.line("scl2", owner="a", idle=1)
    sda = d.line("sda", kind="od", owner="shared", idle=1)
    d2 = d.line("d2", kind=kind_b, owner="shared" if kind_b == "od" else "b", idle=1)
    a = d.lane("A", sda, clk=scl, cpol=1, cpha=1, ldelay=2)
    b = d.lane("B", d2, clk=scl2 if clk_b else None, cpol=1, cpha=0, ldelay=0)
    p = d.profile("H", nom=16, min=15, max=18)
    d.xfer(1, a, owner="b", prof=p, src="zero")
    d.xfer(1, b, owner="b", prof=p, src="zero")
    d.halt()
    return d


def test_r1_od_lane_allows_one_clocked_lane_with_od_data():
    """isa §5 R1-od-lane: the engine has one OD let-go tracker (isa §4.3), so a description has
    at most one clocked lane with an OD data line. Two such lanes would let a let-go taken on
    one release the other's line at once: SDA rising while SCL is high, a STOP."""
    assert rules(od_lanes()) == {"R1-od-lane"}
    compile_desc(od_lanes(kind_b="pp"), check_timing=False)        # B's data is push-pull
    compile_desc(od_lanes(clk_b=False), check_timing=False)        # B is unclocked: no let-go


def test_a_mark_asks_for_irq_and_logs_as_a_mark_either_way():
    """isa §4.5: `mark(id, irq=True)` sets MARK's IRQ flag (a plain mark doesn't), the word
    round-trips, and the model logs both as MARK(id). The model keeps no IRQ state: IRQ_ID and the
    pin are the RTL's, derived from the flag by emu.cosim.status and compared in co-sim
    (test_mark_irq, a later IRQ's id replacing an earlier one)."""
    from emu.isa import F_IRQ, Op, Role, decode, encode
    from emu.model.system import EngineSpec, System
    d = Description("m", parties=("a", "b"))
    d.line("l", owner="a", idle=1)
    d.mark(5)
    d.mark(0x123, irq=True)
    d.halt()
    img = compile_desc(d)
    marks = [i for i in img.instrs() if i.op == Op.MARK]
    assert [(m.operand, bool(m.flags & F_IRQ)) for m in marks] == [(5, False), (0x123, True)]
    assert all(decode(encode(m)) == m for m in marks)
    t = System([EngineSpec(img, Role.P0)]).run(1000)
    assert [(e.kind, e.measured) for e in t.engines[0].events] == [("MARK", 5), ("MARK", 0x123)]


def test_debug_keeps_a_0_argument():
    """Image.debug's step summary shows `level=0`: it dropped every 0, as `0 in (False, None)` is
    true in Python (review #133)."""
    d, pp, od, p = base()
    d.hold(pp, 0, owner="a", prof=p)
    d.hold(pp, 1, owner="a", prof=p)
    d.halt()
    img = compile_desc(d, check_timing=False, check_levels=False)
    assert "level=0" in img.debug[0] and "level=1" in img.debug[1], img.debug
