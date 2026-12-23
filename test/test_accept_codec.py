"""Blind acceptance of the CODEC lanes (isa §4.10) and the SE0 bus (§4.7), written from the spec
before the hardware was read.

accept_ref.py holds the programs and what the spec says they do. Each one runs on the chip and is
compared three ways: every uio pin in every clk, the trace port (architecture §5: steps, samples and
events with their cycles; RTL only), and the host's registers and RX FIFO.

The tests expect a CODEC. Without one they fail, unless the build says it left it out: test/Makefile
sets CODEC=0 for the default build, whose project.v leaves the lanes out, and CODEC=1 when asked for
them. isa gives a chip without CODEC lanes nothing to report, so test_codec_declared then only checks
that an NRZI lane doesn't encode."""

import os

import cocotb
from cocotb.triggers import ClockCycles

from emu.isa import Dst, Instr, Op, Src

import accept_ref as ref
from accept_ref import CAN, CAN_LANE, DP, HALT, MON, P0, USB_LANE, Case, Codec, cases, hold, xfer
from chip import (ACT, COL1, E_NOW, E_ROLE, E_STATUS, E_TB, E_VIOL, ENG0, GL, RUN, SOFT_RESET, Bench, Host, eng_read,
                  reset, words)
from test_capture import T_BUS, T_DATA, cap_read, cap_start, same, show
from test_fifo import rx_read, tx_write

NO_CODEC = os.environ.get("CODEC") == "0"
CASES = {c.name: c for c in cases()}
PULSES = ("tr_step", "tr_sample", "tr_evt")


def trace(dut, n):
    """The probe: each engine's trace pulses in this cycle, or None."""
    engs = [getattr(dut.user_project, f"u_eng{e}") for e in range(n)]
    pulses = [(e, *(getattr(eng, p) for p in PULSES)) for e, eng in enumerate(engs)]

    def probe():
        out = None
        for e, *sig in pulses:
            step, sample, evt = (int(s.value) for s in sig)
            if step or sample or evt:
                eng = engs[e]
                now = int(eng.tr_now.value)
                out = out or []
                if step:
                    out.append((e, "step", (now, int(eng.tr_pc.value), int(eng.tr_op.value), int(eng.tr_do.value),
                                            int(eng.tr_value.value), int(eng.tr_tb.value))))
                if sample:
                    assert not int(eng.tr_sample2.value), "a CODEC follower sampled data2"
                    out.append((e, "sample", (now, int(eng.tr_line.value))))
                out += [(e, "event", (now, k)) for k in range(11) if evt >> k & 1 and k != 9]   # 9: a bus exit
        return out
    return probe


async def load(host, case):
    await host.write(RUN, [0])
    for addr, data in case.sections():
        await host.write(addr, data)
    await host.write_words(COL1, words(case.prog))
    for e, role in enumerate(case.roles):
        await host.write(ENG0 + 0x100 * e + E_ROLE, [role])


def outside(case, tick):
    """uio_in in clk `tick`: each line's stimulus on its pin."""
    return sum(case.outside(i, tick) << ln.pin for i, ln in enumerate(case.lines))


async def play(dut, host, case):
    """Run the loaded case and compare everything it shows with the spec's account of it."""
    refs = case.refs()
    end = max(r.halt + r.eng for r in refs)
    await host.write(RUN, [0])
    dut.uio_in.value = outside(case, 0)
    bench = Bench(dut, None if GL else trace(dut, len(refs)))
    for t in {t for ws in case.wire.values() for t, _ in ws}:
        bench.at[t] = outside(case, t)
    await host.write(RUN, [(1 << len(refs)) - 1])
    ran = 0
    while ran <= end + 2 or bench.samples[-1][0] & ACT:
        await ClockCycles(dut.clk, 16)
        ran = 0 if bench.k_act is None else bench.now_of(bench.k)
        assert ran < end + 200, f"{case.name}: still running at {ran}, should halt at {end}"
    bench.task.cancel()

    bad = []
    if not GL:
        seen = {(e, kind): [] for e in range(len(refs)) for kind in ("step", "sample", "event")}
        for pulses in filter(None, bench.probed):
            for e, kind, what in pulses:
                seen[e, kind].append(what)
        for r in refs:
            for kind, want in (("step", r.steps), ("sample", r.samples), ("event", r.events)):
                got = seen[r.eng, kind]
                if got != want:
                    k = next((k for k, (g, w) in enumerate(zip(got, want)) if g != w), min(len(got), len(want)))
                    bad.append(f"engine {r.eng} {kind} {k} of {len(want)}: got {got[k:k + 2]}, want {want[k:k + 2]}")
    for i, ln in enumerate(case.lines):
        for t in range(1, end + 1):
            v = next((v for v in (r.driven(i, t) for r in refs) if v is not None), None)
            out, oe = bench.pin(t, ln.pin)
            if (out if oe else None) != v:
                bad.append(f"pin {ln.pin} (line {i}) at clk {t}: {out if oe else None}, want {v}")
                break
    for r in refs:
        regs = await host.read(ENG0 + 0x100 * r.eng + E_TB, 7)
        tb, now = (int.from_bytes(bytes(regs[k:k + 3]), "little") for k in (0, 4))
        viol = await eng_read(host, E_VIOL, 2, eng=r.eng)
        want = (r.halt, r.tb, sum(1 << k for k in {k for _, k in r.events}))
        if (now, tb, viol) != want:
            bad.append(f"engine {r.eng}: NOW, TB, VIOL {(now, tb, viol)}, want {want}")
        n = (await eng_read(host, E_STATUS + 1, 1, eng=r.eng)) >> 4
        got = await rx_read(host, n, eng=r.eng) if n else []
        if got != r.pushes:
            bad.append(f"engine {r.eng} RX {[hex(g) for g in got]}, want {[hex(p) for p in r.pushes]}")
        await host.write(ENG0 + 0x100 * r.eng + E_VIOL, [0xFF, 0xFF])
    assert not bad, f"{case.name}: " + "\n  ".join(bad)


@cocotb.test()
async def test_codec_declared(dut):
    """The build and the chip agree: with a CODEC an NRZI lane sends SYNC as K J K J K J K K; built
    without it (CODEC=0) it doesn't. Opcode 19 (CODEC) stays reserved either way (isa §3)."""
    prog = [xfer(8, 3), HALT]
    sync = Case("sync", prog, (None, None, None, USB_LANE), roles=(P0,), want={(0, 0): "10101010"})
    await reset(dut)
    host = Host(dut)
    await load(host, sync)
    try:
        await play(dut, host, sync)
        coded = True
    except AssertionError as e:
        coded, why = False, e
        dut._log.info(f"no CODEC wire: {e}")
    assert coded != NO_CODEC, "CODEC=0, but the lane encodes" if coded else why
    await host.write(RUN, [0])
    await host.write_words(COL1, [int(Op.CODEC) << 27])
    await host.write(RUN, [1])
    await ClockCycles(dut.clk, 20)
    assert await eng_read(host, E_VIOL, 2) & 1 << ref.ILLEGAL and await eng_read(host, E_NOW, 3) == 2


@cocotb.test(skip=NO_CODEC)
@cocotb.parametrize(name=[n for n in CASES if n not in ("resets", "usb_packet")])
async def test_codec_case(dut, name):
    """One program of accept_ref.cases(); its docstring there says what it is for."""
    await reset(dut)
    host = Host(dut)
    await load(host, CASES[name])
    await play(dut, host, CASES[name])


@cocotb.test(skip=NO_CODEC)
async def test_codec_resets(dut):
    """Case `resets`, whose run ends with the lane away from its reset state: a second RUN starts from
    idle again, and so does one after a SOFT_RESET in the middle of an XFER."""
    case = CASES["resets"]
    await reset(dut)
    host = Host(dut)
    await load(host, case)
    await play(dut, host, case)
    await play(dut, host, case)
    await host.write(RUN, [0])
    await host.write(RUN, [3])
    await host.write(SOFT_RESET, [3])
    await play(dut, host, case)


@cocotb.test(skip=NO_CODEC)
async def test_usb_packet(dut):
    """Case `usb_packet`, with the sniffer's records in column 2: a DATA record per packet field with
    its decoded bits, then BUS 2 (end of packet) and nothing for the XFER it cut (isa §7)."""
    case = CASES["usb_packet"]
    await reset(dut)
    host = Host(dut)
    await load(host, case)
    await cap_start(host, engine=1)
    await play(dut, host, case)
    recs, lost = await cap_read(host)
    want = [(T_DATA, None, v) for v in (0x80, 0x2D, 0xEF15)] + [(T_BUS, None, 2), (T_DATA, None, 1)]
    assert same(recs, want) and not lost, f"\n{show(recs)}\nwant\n{show(want)}"


@cocotb.test(skip=NO_CODEC)
async def test_codec_fifo_wait(dut):
    """An owner on an empty TX FIFO waits in the step and re-bases (isa §4.3), twice: the second word
    comes long after the first ended, and its stuff counts the first's last slot. Nothing is late,
    and the HOLD after it comes S slots after the word was taken."""
    P = 8
    prog = [xfer(16, 1, Src.FIFO), xfer(8, 1, Src.FIFO), hold(CAN, 1), HALT]
    case = Case("fifo_wait", prog, (None, CAN_LANE), roles=(P0,))
    await reset(dut)
    host = Host(dut)
    await load(host, case)
    bench = Bench(dut)
    await host.write(RUN, [1])
    for v in (0x0000, 0x0000):                                    # each frame takes ~500 clk
        await tx_write(host, [v])
    await ClockCycles(dut.clk, 300)
    assert not bench.samples[-1][0] & ACT, "still running"
    bench.task.cancel()
    pin = [bench.pin(t, ref.LINES[CAN].pin)[0] for t in range(1, bench.now_of(bench.k) - 1)]
    codec = Codec(CAN_LANE, 1)
    first, second = ([lv for lv, _ in codec.encode([0] * n)] for n in (16, 8))
    assert first == [int(b) for b in "0000010000010000010"] and second == [int(b) for b in "000010000"]
    t1 = pin.index(0)
    t2 = pin.index(1, t1 + 18 * P) - 4 * P                        # the second word's fifth slot is its stuff
    assert t2 > t1 + 19 * P + 50, "the second word never waited"
    want = [1] * t1 + [lv for lv in first for _ in range(P)]
    want += [0] * (t2 - len(want)) + [lv for lv in second for _ in range(P)]
    want += [1] * (len(pin) - len(want))
    assert pin == want, f"first difference at clk {next(k for k, (a, b) in enumerate(zip(pin, want)) if a != b) + 1}"
    assert await eng_read(host, E_VIOL, 2) == 0
    # slot 0 is driven in the cycle the step takes the word, which its tb re-bases to
    assert await eng_read(host, E_TB, 3) == t2 + len(second) * P + P
