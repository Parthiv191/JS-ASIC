"""SAE J1850 VPW (variable pulse width, GM's and Chrysler's OBD-II bus): a tester's frames, each
answered by an ECU's in-frame response (IFR).

J1850 VPW is one wire, passive low (pulled down) and active high (driven), active dominant. The
chip sees it through an inverting transceiver, as an open-drain line `vpw` shared by both
parties: the chip's 1 (released, pulled up) is the bus's passive low, its 0 (pulled low) the
bus's active high. So every level below is the bus's; on the chip's pin it is inverted (the
sigrok test inverts the wire back before decoding it). Times are in µs, `unit` cycles each (40 at
the 40 MHz sign-off clock):

| Symbol | Bus |
|---|---|
| bit 1 | passive 128 µs (long), or active 64 µs (short) |
| bit 0 | passive 64 µs (short), or active 128 µs (long) |
| SOF | active 200 µs |
| EOD | passive 200 µs, after a frame's last bit; then an IFR may start |
| EOF | passive 280 µs; the tester leaves at least IFS, 300 µs, from the last edge to the next SOF |
| NB | the IFR's normalization bit: active 64 µs (an IFR without CRC, J1850's type 1) |
| frame | SOF, `nbytes` bytes MSB first (header, then data), then the CRC byte; with `ifr`, EOD, NB, the ECU's address byte (no CRC) |

Each symbol is one bit, and the level alternates every symbol: a byte starts passive (after the
SOF's or the NB's active) and ends active. A 0 is dominant either way: it holds the bus active
longer, or takes it active sooner, so the lower ID wins arbitration. The CRC is J1850's CRC-8
(poly 0x1D, init 0xFF, inverted: CRC-8/SAE-J1850, check value 0x4B), over the header and data.

Host words:
- The tester's host pushes `nbytes + 1` words a frame: the header and data bytes, then the CRC
  byte, which the host computes (`crc8` below, a frame with a wrong one is a bad frame). The
  tester takes each byte before its first symbol: the first before the SOF, each other one right
  after the last symbol of the byte before, so a POP that waits before a frame holds the bus
  passive (the receivers wait for the SOF with no limit; isa §6 T5-stall), and one that waits
  mid-frame stretches that byte's first symbol, which the receivers flag (`ERR`). The tester
  measures its own symbols from its timeline, which the stall re-bases (isa §4.1), so it reads
  that symbol short: its own words show the stall as a wrong bit and a `CRC`.
- Every role (the tester decodes its own symbols) pushes each byte as it measured it, `nbytes +
  1` words, then the IFR's: the byte, `ERR` (0x100) when one of its symbols was outside J1850's
  receive windows (below), and `CRC` (0x200) on the CRC byte when the CRC over the frame is wrong.
  The IFR's word is the ECU's address, with `ERR` also when the EOD or the NB was out of window,
  or the NB was long (an IFR with CRC, which isn't decoded). So for a clean frame every role
  pushes the tester's host words, then the ECU's address.
- The ECU answers every frame with its address `addr` (default 0x10, an engine controller),
  compiled in: it pops nothing, and answers frames to any address, good or bad. Its host gets the
  frames as a monitor's does.

How the receivers decode (every symbol ends with an edge; a COND watches for it and measures it
with MEAS from the edge before, so a symbol's length is measured to the cycle, whatever the
receiver's clock):
- **SOF:** its rise from passive with no limit, then active at 76 µs and 160 µs (HOLD samples,
  with ABORT), then its fall by 239 µs (TIMEOUT and ABORT after), watched for from the second
  sample on: so a SOF of 161-239 µs is taken (J1850: 163-239). A data bit's active symbol is over
  by 160 µs, so a receiver out of step (started mid-frame, or after a fault) aborts on every edge
  until a real SOF.
- **A bit:** the next edge, at any time (EARLY logged before 34 µs); 34-96 µs is short, over 96
  to 163 µs long, anything else sets `ERR` on its byte. The bounds are compared in cycles, so a
  symbol a cycle over 96 µs is long. So a receiver checks J1850's receive windows exactly (to its
  own clock's error), as it measures rather than samples.
- After the CRC byte every role reads the CRC unit (fed every byte, the CRC byte too: an error-free
  frame leaves the residue, 0xC4, so GET reads 0x3B) and flags `CRC` when it differs.
- **IFR:** the NB's rise after over 163 µs of EOD (EARLY logged before; `ERR` at 163 µs or less,
  or past 239 µs); the NB short (34-96 µs), else `ERR`; then 8 bits as above.

How a sender times its symbols: each symbol's edge is a COND it does, with a nominal 64 µs from
the edge before. For a long symbol it waits in its own role block first (RAW DELAY), so that it
reaches the COND 128 µs after the edge before and acts at once; the delays are counted from the
instructions on each path (`_cycles`), so every symbol is 64 or 128 µs to the cycle (an IFR's
long symbols may be a cycle short: the ECU's timeline starts from an edge it detected, of either
parity, and the instructions after an odd action start one cycle sooner).

Limits:
- **Fixed shape**: every frame has `nbytes` bytes and a CRC byte, and with `ifr` every frame gets
  the ECU's IFR. A received length can't steer the program (MEAS taints, isa §5 R2-branch), so
  EOD isn't detected, and the data symbols' CONDs have no ABORT: a receiver counts symbols. On a
  frame of another shape it pushes `nbytes + 1` words and an IFR word anyway. The words made
  only of that frame's own symbols come out as they were sent, unflagged. The first word that
  takes in the frame's end gets ERR (the EOD or the gap is measured as a symbol), or CRC (a longer
  frame's extra byte read as the CRC). After a shorter frame, or one with no IFR, the next
  frame's first symbols fill the words still owed (no IFR: the next header comes out as an IFR
  word with ERR, 0x168 for 0x68). The receiver then takes an edge for a SOF, aborts on it
  (LEVEL), and is back in step at the next real SOF: after a shorter frame or a missing IFR, the
  frame whose symbols it took is lost; after a longer one, none is (tests/test_j1850.py). With `ifr`
  the ECU must be on the bus: without it the tester waits for the NB.
- No arbitration: one sender at a time, and the tester doesn't watch the bus for a lost one (the
  edges are its own CONDs). No IFR types 2 and 3 (several responders, or a CRC in the IFR), no
  break symbol, no 4x mode, no response frames from the ECU.
- The ECU answers every frame, even a bad one or one to another address (a real one answers only
  its own, with a good CRC).
- A SOF of 161-163 µs is taken (J1850 takes 163 or more), and so would an active long symbol of
  161-163 µs at a receiver out of step, which J1850 still counts as a bit. EOF and IFS aren't
  checked: a SOF may come right after a frame's last symbol.
- A symbol is measured from the edge before, so one stretched or squeezed symbol can't throw the
  next one off, but a missing edge pairs every later symbol wrongly until the next frame's SOF:
  the receivers push ERR words (each with the wrong bits) for the bytes hit.
- **Tolerance**: 20000 ppm by default (each clock 1% off). The compiler takes up to 40000 at
  `unit` 4 and 45000 at 40 (T1-sample: the SOF's 160 µs sample, 8 µs into a 16 µs HOLD 152 µs
  after the SOF's start, holds no more drift); a party 4% off decodes at 40000
  (tests/test_j1850.py). The windows are checked on each receiver's own clock, so a receiver 2%
  slow reads a 34 µs symbol as 33.3 µs, out of window.
- `unit` 4-64. The short symbol's 64 µs must cover the sender's own work between two edges, up
  to about 60 cycles after a byte's last symbol (it would act late, silently: a COND with no
  maximum doesn't log OVERRUN, so build() checks it), and the receivers' work must fit J1850's
  shortest symbol, 34 µs (tests/test_j1850.py: at `unit` 4). The compiler alone takes `unit` 2.
  A long symbol's wait is two RAW DELAYs, at most 8190 cycles. A frame at `unit` 40 is about
  180k cycles (3 bytes and an IFR): the tests and SPEC's defaults use short units.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

ERR = 0x100             # on a pushed word: a symbol out of window (or, on the IFR, its EOD or NB)
CRC = 0x200             # on a pushed CRC byte: the frame's CRC is wrong
NOM_UNIT = 40           # 1 µs at 40 MHz
MIN_UNIT = 4            # see Limits
MAX_UNIT = 64           # a long symbol's wait, about 128 µs, in two RAW DELAYs
RESIDUE_GET = 0x3B      # CRC GET after an error-free frame and its CRC: residue 0xC4 ^ xorout 0xFF
SHORT, LONG = 64, 128   # µs
# receive windows, µs (inclusive)
MIN_SYM, MAX_SHORT, MAX_LONG, MAX_SOF = 34, 96, 163, 239
SOF_H1, SOF_H2, SOF = 152, 16, 200
EOD, IFS = 200, 300


def crc8(data) -> int:
    """CRC-8/SAE-J1850: poly 0x1D, init 0xFF, MSB first, inverted."""
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc << 1 ^ 0x1D) & 0xFF if crc & 0x80 else crc << 1 & 0xFF
    return crc ^ 0xFF


def frame(data) -> list[int]:
    """The tester's host words for one frame: the bytes, then their CRC."""
    return list(data) + [crc8(data)]


def _cycles(d: Description, i0: int, i1: int, who: str) -> int:
    """Cycles `who` spends running steps i0..i1 straight through: U (2) an instruction, a RAW
    DELAY its n rounded up to even, and a ROLE_IF (2) for each role block, run or skipped (isa
    §4.0). Adjacent steps of one block share its ROLE_IF, as the compiler lays them out."""
    n, prev = 0, None
    for s in d.steps[i0:i1]:
        if s.block is None:
            prev = None
            n += 2
            continue
        if s.block != prev:
            n += 2
        prev = s.block
        if who in s.block:
            n += s.args["n"] + (s.args["n"] & 1) if s.kind == "raw_delay" else 2
    return n


def build(unit: int = NOM_UNIT, nbytes: int = 3, ifr: bool = True, addr: int = 0x10, crc: bool = True,
          tolerance_ppm: int = 20000) -> Description:
    """`unit`: 1 µs in cycles. `nbytes`: header and data bytes a frame (1-11; J1850's frame is at
    most 12 bytes with its CRC). `ifr`: the ECU answers each frame with its address `addr`.
    `crc`: every role checks the CRC with the chip's CRC unit (a Plus item, chip-spec §4);
    without it the CRC byte is pushed unchecked."""
    u = unit
    if not MIN_UNIT <= u <= MAX_UNIT:
        raise ValueError(f"unit {u}: {MIN_UNIT}..{MAX_UNIT} cycles a µs (a long symbol's wait is two RAW DELAYs "
                         f"of at most 4095 cycles)")
    if not 1 <= nbytes <= 11:
        raise ValueError(f"nbytes {nbytes}: 1..11 (a J1850 frame is at most 12 bytes with its CRC)")
    if not 0 <= addr <= 0xFF:
        raise ValueError(f"addr {addr}: a byte")
    d = Description("j1850", parties=("tester", "ecu"), tolerance_ppm=tolerance_ppm)
    vpw = d.line("vpw", "od", owner="shared", idle=1)     # the chip's level: 1 passive, 0 active
    if crc:
        d.crc(width=8, poly=0x1D, init=0xFF, xorout=0xFF)
    # 7 profiles, the chip's most (profile 0 is IDLE)
    first = d.profile("FIRST", nom=IFS * u, min=0, max=INF)         # the SOF's start, IFS after the last edge
    h1 = d.profile("SOFH1", nom=SOF_H1 * u)                          # the SOF, sampled at 76 µs
    h2 = d.profile("SOFH2", nom=SOF_H2 * u)                          # and at 160 µs
    sofend = d.profile("SOFEND", nom=(SOF - SOF_H1 - SOF_H2) * u, min=0,
                       max=(MAX_SOF - SOF_H1 - SOF_H2) * u)          # its end, by 239 µs
    sym = d.profile("SYM", nom=SHORT * u, min=MIN_SYM * u, max=INF)  # a bit's end; the NB's
    eod = d.profile("EOD", nom=EOD * u, min=MAX_LONG * u + 1, max=INF)    # the NB's start, over 163 µs

    # Registers: r0 the sender's byte (the tester's from POP, the ECU's address); r1 the byte
    # measured, shifted in at bit 0; r2 its ERR (0/1); r3 the symbol's length (MEAS); r4 counts
    # bytes; r6, r7 scratch.
    delays: list[tuple[int, int, str]] = []         # (step index of the RAW DELAY, prev COND idx, sender)
    loop_entry: dict[str, int] = {}

    def window(lo: int, hi: int) -> None:
        """r2 |= r3 outside [lo, hi] cycles."""
        d.li("r7", lo)
        d.alu("sub", "r6", "r3", "r7")
        d.li("r7", hi - lo + 1)
        d.alu("lt", "r6", "r6", "r7")
        d.alu("xor", "r6", "r6", 1)
        d.alu("or", "r2", "r2", "r6")

    def symbol(k: int, who: str, prev: int) -> int:
        """Bit k (0 = MSB) of r0, sent by `who`, after the timed step at index `prev`; returns the
        COND's step index."""
        passive = k % 2 == 0
        skip = f"{who}_short{len(d.steps)}"
        with d.only(who):
            # long: a passive 1 or an active 0
            d.alu("shr", "r7", "r0", 7 - k)
            d.alu("and", "r7", "r7", 1)
            if not passive:
                d.alu("xor", "r7", "r7", 1)
            d.br(skip, cond="z", reg="r7")
            d.raw_delay(2)                           # set once the path is known (below)
            delays.append((len(d.steps) - 1, prev, who))
            d.raw_delay(2)
        d.label(skip)
        d.cond("fall" if passive else "rise", vpw, owner=who, prof=sym, meas="r3")
        idx = len(d.steps) - 1
        # decode: short 34-96 µs, long over 96 to 163; a passive long or an active short is a 1
        d.li("r7", MAX_SHORT * u + 1)
        d.alu("lt", "r6", "r3", "r7")
        if passive:
            d.alu("xor", "r6", "r6", 1)
        d.alu("shl", "r1", "r1", 1)
        d.alu("or", "r1", "r1", "r6")
        window(MIN_SYM * u, MAX_LONG * u)
        return idx

    def byte(who: str, prev: int) -> int:
        """8 symbols of r0 from `who`, after the timed step at index `prev`; returns the last COND's index."""
        for k in range(8):
            prev = symbol(k, who, prev)
        return prev

    d.abort_to("frame")
    d.label("frame")
    d.li("r4", nbytes + 1)
    if crc:
        d.crc_reset()
    with d.only("ecu"):
        d.li("r0", addr)
    with d.only("tester"):
        d.pop("r0")
    # the SOF: its start whenever the tester has a byte (and IFS after the last edge); active at
    # 76 and 160 µs, which no data symbol is (an active long is 128 µs); its end by 239 µs
    d.cond("fall", vpw, owner="tester", prof=first)
    d.hold(vpw, 0, owner="tester", prof=h1, abort=True)
    d.hold(vpw, 0, owner="tester", prof=h2, abort=True)
    d.cond("rise", vpw, owner="tester", prof=sofend, abort=True)
    sof_end = len(d.steps) - 1
    with d.only("tester"):
        d.raw_delay(2)                               # pads this path to the loop's (below)
    pad = len(d.steps) - 1
    d.label("byte")
    loop_entry["byte"] = len(d.steps)
    d.li("r1", 0)
    d.li("r2", 0)
    last = byte("tester", sof_end)
    # the byte as measured; on the CRC byte (r4 = 1), the CRC check
    if crc:
        d.crc_feed("r1")
        d.crc_get("r6")
        d.alu("ne", "r6", "r6", RESIDUE_GET)
        d.alu("eq", "r7", "r4", 1)
        d.alu("and", "r6", "r6", "r7")
        d.alu("shl", "r6", "r6", 9)
        d.alu("or", "r1", "r1", "r6")
    d.alu("shl", "r2", "r2", 8)
    d.alu("or", "r1", "r1", "r2")
    d.push("r1")
    d.alu("sub", "r4", "r4", 1)
    d.br("last", cond="z", reg="r4")
    with d.only("tester"):
        d.pop("r0")                                  # the next byte (the CRC's after the data)
    d.br("byte")
    loop_end = len(d.steps)
    d.label("last")
    if ifr:
        # the IFR: EOD, the NB (short: no CRC), the ECU's address
        d.cond("fall", vpw, owner="ecu", prof=eod, meas="r3")
        d.li("r2", 0)
        d.li("r1", 0)
        window(MAX_LONG * u + 1, MAX_SOF * u)
        d.cond("rise", vpw, owner="ecu", prof=sym, meas="r3")
        nb = len(d.steps) - 1
        window(MIN_SYM * u, MAX_SHORT * u)
        byte("ecu", nb)
        d.alu("shl", "r2", "r2", 8)
        d.alu("or", "r1", "r1", "r2")
        d.push("r1")
    d.br("frame")

    # The sender's delays: a long symbol's edge 128 µs after the edge before. A COND it does
    # completes at its action, and its successor starts 2 cycles later (every action is on an
    # even cycle, isa §4.0); then the path's instructions up to the RAW DELAY.
    loop_path = _cycles(d, last + 1, loop_end, "tester")         # bit 7's COND to the BR back
    sof_path = _cycles(d, sof_end + 1, pad, "tester") + 2        # the pad's ROLE_IF
    gap = loop_path - sof_path
    if gap < 2:
        raise AssertionError(f"the SOF path is {sof_path} cycles, the loop's {loop_path}: no room to pad")
    d.steps[pad].args["n"] = gap
    for i, prev, who in delays:
        if prev == sof_end:                          # bit 0 of a byte: the loop's path (the SOF's is padded to it)
            before = 2 + loop_path + _cycles(d, loop_entry["byte"], i, who)
        else:
            before = 2 + _cycles(d, prev + 1, i, who)
        if before + 2 > SHORT * u - 4:
            raise ValueError(f"unit {u}: the {who}'s work between two edges ({before} cycles) doesn't fit "
                             f"in a short symbol ({SHORT * u} cycles)")
        n = LONG * u - before                        # in two RAW DELAYs, each even and at most 4094
        d.steps[i].args["n"] = n // 4 * 2
        d.steps[i + 1].args["n"] = n - n // 4 * 2
    return d


def payload(rng, n: int, nbytes: int = 3, **_) -> dict[str, list[int]]:
    """n frames of random bytes, each with its CRC."""
    words = []
    for _ in range(n):
        words += frame([rng.randrange(256) for _ in range(nbytes)])
    return {"tester": words, "ecu": []}


SPEC = ProtocolSpec(
    name="j1850",
    build=build,
    # a short unit keeps model runs short: 40 (40 MHz) is about 180k cycles a frame
    defaults=dict(unit=4, nbytes=3, ifr=True, addr=0x10, crc=True, tolerance_ppm=20000),
    space=dict(unit=[4, 40, 60], nbytes=[1, 3, 11], ifr=[False, True], addr=[0, 0xFF], crc=[False, True],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
