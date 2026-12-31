"""inv_toggle_width_crc: toggle-width line code with a CRC-16/XMODEM, in every role.

Wire (card.md): idle high; a frame is 33 runs, each ended by a transition. Run 0 (sync) is low
3T; runs 1..32 alternate high/low, 1T for a 0 and 2T for a 1: the data word MSB first, then its
CRC-16/XMODEM MSB first. T = 160 cycles at 40 MHz.

How it works (written from scratch; the J1850 VPW library protocol showed the measuring idea):
- Every edge is a COND that `tx` does and `rx`/monitor follow. A followed COND with MEAS gives
  the run's length to the cycle (from the edge before), whatever the sender's clock, so a run is
  classified by measuring, not by sampling.
- `tx` times its runs against a COND of nominal 1T. For a 1 it first waits in its own role block
  (RAW DELAY) so that it reaches the COND 2T after the edge before and acts at once. Those
  CONDs have max = INF: a bounded profile would log OVERRUN on every late (long) run.
- The sync is checked with two HOLD samples (low at 4.75 us and at 10.25 us, both with ABORT), and a
  bounded COND for its rise (by 14 us, TIMEOUT with ABORT). No data run is low at both samples,
  so a receiver out of step (after a glitch, a lost edge or a cut frame) aborts on each fall it
  wrongly takes for a sync and is back in step at the next real one. abort_pc is the frame start.
- Each data run is classified: under 6 us is a 0, else a 1; under 2 us or 10 us and over makes
  the frame bad. Bits are shifted in inverted (r1) and complemented after 16 runs.
- After run 32 the receivers recompute the CRC of the data word with the CRC unit and push the
  word only if the frame had no bad run and the CRC matches (in a rx/mon role block, where a
  branch on measured values is allowed).

Registers: r0 tx's shift register (data, then CRC); r1 bits as received (inverted); r2 frame ok;
r3 the run measured; r4 the data word received; r5 tx: its CRC, rx/mon: the CRC received;
r6, r7 scratch.
"""
from __future__ import annotations

from emu.desc import Description
from emu.isa import INF

T = 160                         # 4.0 us at 40 MHz
GAP = 6 * T                     # at least 6T high between frames
H1, H2 = 380, 60                # sync samples at 190 (4.75 us) and 410 (10.25 us) cycles after its fall
SYNC_REST = 3 * T - H1 - H2     # 40: the sync's rise, nominally 480 cycles after its fall
SYNC_MAX = 560 - H1 - H2        # the rise by 14 us after the fall
BIT_SPLIT = 240                 # 6 us: under it a run is 1T (a 0), else 2T (a 1)
RUN_MIN, RUN_MAX = 80, 400      # 2 us .. 10 us: a data run outside [80, 400) makes the frame bad

# tx's long-run delays (RAW DELAY cycles) before the COND that ends run k, by k: 2T minus the
# cycles tx spends from the edge before to that COND (calibrated on the model, see account.md).
# Run 1 follows the sync's rise (no decode); run 17 has the switch to the CRC word in its path.
DELAY_FIRST = 310
DELAY_NORMAL = 298
DELAY_CRC = 292


def _delay(k: int) -> int:
    if k == 1:
        return DELAY_FIRST
    if k == 17:
        return DELAY_CRC
    return DELAY_NORMAL


def build(delays: dict[int, int] | None = None) -> Description:
    delays = delays or {}
    d = Description("inv_toggle_width_crc", parties=("tx", "rx"), tolerance_ppm=50000)   # 3 % sender + 2 % clocks
    line = d.line("line", "pp", owner="tx", idle=1)
    d.crc(width=16, poly=0x1021, init=0x0000, xorout=0x0000)    # CRC-16/XMODEM

    gap = d.profile("GAP", nom=GAP, min=0, max=INF)                    # the frame's fall, >= 6T after the last rise
    h1 = d.profile("SYNC1", nom=H1)                                     # sync low at 4.75 us
    h2 = d.profile("SYNC2", nom=H2)                                     # and at 10 us
    rest = d.profile("SYNCEND", nom=SYNC_REST, min=0, max=SYNC_MAX)    # its rise by 14 us
    bit = d.profile("BIT", nom=T, min=0, max=INF)                      # a data run's end

    d.abort_to("frame")
    d.label("frame")
    with d.only("tx"):
        d.pop("r0")
        d.crc_reset()
        d.crc_feed("r0", 16)
        d.crc_get("r5")
    d.li("r2", 1)
    d.cond("fall", line, owner="tx", prof=gap)
    d.hold(line, 0, owner="tx", prof=h1, abort=True)
    d.hold(line, 0, owner="tx", prof=h2, abort=True)
    d.cond("rise", line, owner="tx", prof=rest, abort=True)

    for k in range(1, 33):
        # tx: the bit for run k, and the wait that makes a 1's run 2T
        skip = f"short{k}"
        with d.only("tx"):
            if k == 17:
                d.alu("add", "r0", "r5", 0)          # the CRC word follows the data word
            d.alu("shr", "r7", "r0", 15)
            d.alu("shl", "r0", "r0", 1)
            d.br(skip, cond="z", reg="r7")
            d.raw_delay(delays.get(k, _delay(k)))
        d.label(skip)
        d.cond("fall" if k % 2 else "rise", line, owner="tx", prof=bit, meas="r3")
        # every role: classify run k (bit inverted into r1) and check its length
        d.alu("lt", "r6", "r3", BIT_SPLIT)
        d.alu("shl", "r1", "r1", 1)
        d.alu("or", "r1", "r1", "r6")
        d.alu("sub", "r6", "r3", RUN_MIN)
        d.alu("lt", "r6", "r6", RUN_MAX - RUN_MIN)
        d.alu("and", "r2", "r2", "r6")
        if k == 16:
            d.li("r7", 0xFFFF)
            d.alu("xor", "r4", "r1", "r7")           # the data word
    d.li("r7", 0xFFFF)
    d.alu("xor", "r5", "r1", "r7")                   # the CRC received (tx's r5 is done with)
    with d.only("rx", "mon"):
        d.crc_reset()
        d.crc_feed("r4", 16)
        d.crc_get("r6")
        d.alu("eq", "r6", "r6", "r5")
        d.alu("and", "r6", "r6", "r2")
        d.br("next", cond="z", reg="r6")
        d.push("r4")
    d.label("next")
    d.br("frame")
    return d
