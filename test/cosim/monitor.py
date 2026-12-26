"""Samples the chip every clk from just before the RUN write, and drives uio_in (README.md §1)."""
import cocotb
from cocotb.triggers import RisingEdge

from emu.cosim import MASK24, Kind, Pulse, pulse

ACT = 1 << 7  # uo_out[7] (architecture §8)


class Monitor:
    """Edge k (counted from 1, just before the RUN write) ends the cycle with model tick
    k - run_s0. A read at a rising edge returns the values of the cycle that edge ends.

    Every edge records the pins and ACT. On RTL it also records the trace-port pulses, the first
    edge with the engine's `run` input high (it ends s0), and the first running cycle whose
    `tr_now` isn't its tick. The gate-level netlist has no trace port: `gates` skips all three.

    `both` watches engine 1 too, into `pulses1`, `run_edge1`, `bad_now1` and `halted1`: its
    `run` input rises with engine 0's, and its `now` is the tick less 1, as it starts 1 clk
    behind (isa §4.0). `now_at` (runs the debugger stops): per engine watched, its NOW after that many
    ticks; without it NOW is the tick less the engine's index. `pulses_of`, `run_edges` and `bad_nows`
    list them per engine watched."""

    def __init__(self, dut, stim: list[int], run_s0: int, gates: bool, eng: int = 0,
                 sample2: bool = False, both: bool = False, now_at=None):
        self.dut, self.stim, self.run_s0, self.gates = dut, stim, run_s0, gates
        self.index = (0, 1) if both else (eng,)
        self.engs = [] if gates else [getattr(dut.user_project, f"u_eng{i}") for i in self.index]
        self.eng = self.engs[0] if self.engs else None
        # a duplex MON's data2 sample (architecture §5): opt-in while tests in test/ still drop
        # those pulses from the expected trace (README §2)
        self.sample2 = sample2 and self.eng is not None
        if self.sample2 and not all(hasattr(e, "tr_sample2") for e in self.engs):
            raise RuntimeError("sample2: this engine has no tr_sample2 (architecture §5)")
        self.clk = 0                                  # rising edges seen
        self.pins: list[tuple[int, int]] = []         # (uio_oe, uio_out) per edge
        self.act = bytearray()                        # ACT per edge
        self.pulses: list[Pulse] = []
        self.run_edge: int | None = None
        self.last_running: int | None = None          # the tick of the last cycle the engine ran
        self.bad_now: tuple[int, int] | None = None   # (tick, tr_now)
        self.now_at = now_at
        self.halts: tuple[list, list] = ([], [])      # per engine watched, (tick, tr_halted) at each change
        # each watched engine's TB as the host would read it (architecture §4: NOW less tb's age),
        # at each change: (tick, tb), the cycle that edge ends; engine 1's in `tbs1`
        self.tbs: list[tuple[int, int]] = []
        self.tbs1: list[tuple[int, int]] = []
        # r0-r7 and the event register as a RUN stop there would leave them: with the write still in
        # flight (wq_*, which lands at the end of the cycle) and the late event bits (evt_late)
        # applied, as the stopped cycle applies them; per change, (tick, value), engine 1's in `*1`
        self.regs: list[tuple[int, tuple[int, ...]]] = []
        self.regs1: list[tuple[int, tuple[int, ...]]] = []
        self.evts: list[tuple[int, int]] = []
        self.evts1: list[tuple[int, int]] = []
        self.pulses1: list[Pulse] = []                # engine 1's, with `both`
        self.run_edge1: int | None = None
        self.bad_now1: tuple[int, int] | None = None
        # engine 0's tx_push (RTL): the ticks of the cycles the host's TXDATA writes push a word in
        self.tx_pushes: list[int] = []
        # tick -> what to start at the edge that ends that tick's cycle (the harness's late host writes)
        self.hooks: dict[int, list] = {}
        # tr_halted as last sampled: HALT is its rise. A run without a reset starts with the last
        # run's halt still showing (the engine's state stays readable when RUN falls, architecture
        # §4) until RUN starts it again, and that is no halt of this run
        self._was_halted = [int(e.tr_halted.value) for e in self.engs]
        self.stopped = False
        cocotb.start_soon(self._run())

    @property
    def pulses_of(self) -> list[list[Pulse]]:
        return [self.pulses, self.pulses1][:len(self.index)]

    @property
    def run_edges(self) -> list[int | None]:
        return [self.run_edge, self.run_edge1][:len(self.index)]

    @property
    def bad_nows(self) -> list[tuple[int, int] | None]:
        return [self.bad_now, self.bad_now1][:len(self.index)]

    def stop(self) -> None:
        """Stop sampling, once the run's window is over: the readbacks after it move the host
        port's pins, and column 2 words nothing wrote read as X in simulation."""
        self.stopped = True

    @property
    def tick(self) -> int:
        """The model tick of the last cycle seen."""
        return self.clk - self.run_s0

    async def _run(self):
        d, last, seen = self.dut, len(self.stim) - 1, {}
        while not self.stopped:
            await RisingEdge(d.clk)
            if self.stopped:
                return
            self.clk += 1
            tick = self.tick
            for f in self.hooks.pop(tick, ()):
                f()
            oe, out = int(d.uio_oe.value), int(d.uio_out.value)
            self.pins.append(seen.setdefault((oe, out), (oe, out)))
            self.act.append(int(d.uo_out.value) & ACT and 1)
            if not self.gates:
                self._trace(tick)
            if tick >= 0:  # on the wire from the next cycle
                d.uio_in.value = self.stim[min(tick + 1, last)]

    def _trace(self, tick: int):
        self._trace_engine(self.eng, tick - self.index[0], 0)
        if len(self.engs) > 1:
            self._trace_engine(self.engs[1], tick - 1, 1)

    def _trace_engine(self, e, mine: int, k: int):
        """One engine's pulses in this cycle; `mine` is its now (the tick less its index), `k`
        which of the watched engines it is."""
        tick = mine + self.index[k]
        add = (self.pulses if k == 0 else self.pulses1).append
        if k == 0 and int(e.tx_push.value):
            self.tx_pushes.append(tick)
        if tick >= 0:
            log = self.tbs if k == 0 else self.tbs1
            tb = (int(e.now_o.value) - int(e.tb_age_o.value)) & MASK24
            if not log or log[-1][1] != tb:
                log.append((tick, tb))
            regs = [int(e.r[i].value) for i in range(8)]
            if int(e.wq_v.value) and not int(e.s0.value):
                regs[int(e.wq_rd.value)] = int(e.wq_val.value)
            log = self.regs if k == 0 else self.regs1
            if not log or log[-1][1] != tuple(regs):
                log.append((tick, tuple(regs)))
            evt = int(e.evt.value) | int(e.evt_late.value)
            log = self.evts if k == 0 else self.evts1
            if not log or log[-1][1] != evt:
                log.append((tick, evt))
        now, pc, halted = int(e.tr_now.value), int(e.tr_pc.value), int(e.tr_halted.value)
        if int(e.running.value):
            self.last_running = tick
        if int(e.run.value):
            if k == 0 and self.run_edge is None:
                self.run_edge = self.clk
            elif k == 1 and self.run_edge1 is None:
                self.run_edge1 = self.clk
            # time freezes at a halt (architecture §5); engine 1 starts a cycle after its run input
            bad = self.bad_now if k == 0 else self.bad_now1
            if self.now_at is not None:   # its time freezes at a debug stop too
                want, freeze = self.now_at[k](max(tick, 0)), False
            else:
                want, freeze = mine, halted
            if not freeze and bad is None and mine >= 0 and now != want & MASK24:
                if k == 0:
                    self.bad_now = (tick, now)
                else:
                    self.bad_now1 = (tick, now)
        if int(e.tr_issue.value):
            add(pulse(now, Kind.ISSUE, pc))
        if int(e.tr_step.value):
            add(pulse(now, Kind.STEP, pc, int(e.tr_op.value), int(e.tr_do.value),
                      int(e.tr_value.value), int(e.tr_tb.value)))
        evt = int(e.tr_evt.value)
        for code in range(11):
            if evt >> code & 1:
                add(pulse(now, Kind.EVT, pc, code))
        if int(e.tr_mark.value):
            add(pulse(now, Kind.MARK, pc, int(e.tr_value.value)))
        if int(e.tr_br.value):
            add(pulse(now, Kind.BR, pc, int(e.tr_taken.value)))
        if int(e.tr_sample.value):
            add(pulse(now, Kind.SAMPLE, pc, int(e.tr_line.value)))
        if self.sample2 and int(e.tr_sample2.value):
            add(pulse(now, Kind.SAMPLE, pc, int(e.tr_line2.value)))
        was, self._was_halted[k] = self._was_halted[k], halted
        if halted and not was:
            add(pulse(now, Kind.HALT, pc))
        if tick >= 0 and (not self.halts[k] or self.halts[k][-1][1] != halted):
            self.halts[k].append((tick, halted))
