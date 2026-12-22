"""S/PDIF (IEC 60958, consumer): a transmitter (tx) and a receiver (rx) on one biphase-mark line.

`spdif` is one push-pull line the transmitter drives, idle low. Biphase-mark code (BMC): every
time slot (bit cell) is two half-cells of `half` cycles; the level changes at every cell
boundary, and in mid-cell too for a 1. A subframe is 32 slots (64 half-cells), a frame two
subframes (left, then right), a block `block` frames (192 in IEC 60958):

| Slots | Field |
|---|---|
| 0-3 | preamble: B (left, a block's first frame), M (left) or W (right); not BMC (below) |
| 4-7 | aux: sent 0 |
| 8-27 | audio, LSB first: the 16-bit sample in slots 12-27, slots 8-11 sent 0 (16-bit PCM as S/PDIF carries it) |
| 28, 29, 30 | V (validity: 0, valid), U (user data: 0), C (channel status) |
| 31 | P: even parity over slots 4-31 |

A preamble's 8 half-cells, after a line at 0 (a line at 1 takes the complement): B 11101000,
M 11100010, W 11100100. A run of three equal half-cells, which BMC never has, marks it. With
even parity every subframe ends at the level it started from, so a stream keeps the polarity it
starts with: the transmitter's line rests at 0, and it sends only these forms. A stream whose
line rests at 1 (another transmitter idling high, an inverting optical receiver) is as legal and
sends only the complements, and a subframe with odd parity flips the polarity from there on.

C is bit `f` of the block's channel status in frame `f` (both subframes alike): `channel_status`
holds bits 0-31 (bit 0 in frame 0; IEC 60958-3's bytes 0-3, byte 0 in bits 0-7), and bits 32-191
are sent 0. The default 0x0200_0000 is a consumer block for PCM audio at 48 kHz (byte 3 = 0x02),
copy not permitted, no pre-emphasis, general category.

Host words, the same both ways but for status:
- The transmitter's host pushes two words a frame: the left sample, then the right (16 bits each).
  The transmitter takes both before each frame (POPs that wait, with the line at 0, and the
  receivers wait for the next preamble with no limit: isa §6 T5-stall). While the host keeps up
  the frames follow each other with no gap, as S/PDIF's do.
- The receiver and a monitor push three words a frame: left, right, then status: the right
  subframe's nibble in bits 0-3 and the left's in bits 4-7, each PERR (bit 0: parity over slots
  4-31 odd), V (bit 1), U (bit 2), C (bit 3), and BLOCK (0x100) when the left preamble was a B.
  A host rebuilds the channel status from the C bits, counting frames from BLOCK.

How the receivers decode (`h` = `half`; a HOLD checks the level once, mid-step; a sample is a
1-bit XFER's, mid-slot):
- **A cell**: its boundary edge (a rise from 0, a fall from 1; a COND, by h/2 after its nominal
  time), re-anchoring; its first half must still be at the new level at 0.5h (HOLD); its second
  half is sampled at 1.5h. The bit is 1 when the halves differ. The second half's level tells
  which edge the next boundary is. The right subframe's last cell (P) is sampled at 1.25h
  instead (a quarter into its second half, the LAST profile), so that a receiver has 0.75h to
  push the frame and turn to the next preamble.
- **Preamble**: a right one's first edge at the last cell's end, as any boundary; its first three
  half-cells at the new level (HOLDs), its fall back at 3h (a COND), then h3 checked, h4-h6
  sampled and h7 checked. h4-h6 tell B, M and W apart: a right subframe must start with W, or the
  frame is dropped (nothing pushed) and the receivers hunt for a left preamble at the polarity
  that subframe had.
- **Hunting for a left preamble** (between frames, and to lock on), at a polarity: an edge away
  from that level with no limit, h0 checked (HOLD), then h1 and h2 sampled one by one: a level
  back at the start (a data run, at most two half-cells) hunts on for the next such edge, which
  comes after that sample, so the hunt misses none. Then as above, with h7 sampled rather than
  checked: B or M goes on (B sets BLOCK), W (the right kind of run, the wrong kind) hunts on at
  that polarity, and anything else hunts at the other one: a hunt at the wrong polarity can catch
  only a complement preamble's inner run (M's h3-h5, read as a B with h7 wrong, or B's h5-h7, whose
  h4-h6 read [b4, ~b4, ~b4^b5] from aux bits 0 and 1: a W for 0, 1, which keeps the hunt at the
  wrong polarity until the next left preamble, else a B with h7 wrong or no kind). None of this logs anything. At RUN a receiver samples the line and hunts at the
  level it finds; after an abort it hunts from 0 (its registers are tainted, isa §5 R2-branch).
- **Parity**: a subframe with odd parity ends at the other level from where it started: the
  receivers flag PERR, and take the next preamble from that level (its complement form).
- An edge outside its window (TIMEOUT), or a half-cell checked at the wrong level (LEVEL), aborts:
  the frame is dropped (nothing pushed) and the receiver hunts from 0. Receivers push all three
  words of a frame after its last sample, which nothing after can abort, so a frame comes out
  whole or not at all.

Limits:
- **Speed**: the shortest half-cell the compiler takes at 2% is 29 cycles (T5-watch: after a
  frame's last sample a receiver pushes the frame and turns to the next preamble's first edge in
  0.75h; at 28 the turn to a complement-form one, an instruction longer, misses it), so
  128·29 = 3712 cycles a frame: a 10.8 kHz sample rate at 40 MHz (48 kHz needs a half-cell of
  6.5 cycles, 44.1 kHz 7.1, 32 kHz 9.8). Real S/PDIF equipment won't lock
  to it; a logic analyser decodes it (tests/test_sigrok.py).
- **Pace**: data cells re-anchor on every boundary, but a preamble's h3-h7 are timed from its
  fall at 3h, so a stream from 8% fast to 10% slow decodes (test_spdif's pace window): far more
  than S/PDIF's transmitters drift (0.1% at most), and the 2% between two chips. Duty-cycle
  distortion: highs up to 0.25 half-cells longer, and lows as much shorter, than nominal (the
  right P cell's sample at 1.25h; at polarity 1 the same for lows).
- 16-bit samples only: aux and the audio field's 4 LSBs are sent 0 and dropped on receive. V and
  U are sent 0; the receivers report what comes.
- The transmitter's line rests at 0 and it never sends odd parity, so it never sends a complement
  preamble: those are for receivers reading another transmitter.
- After an abort a receiver hunts from 0 first. In a stream at polarity 1 that hunt catches the
  next complement B's or M's inner run and turns to hunt from 1, so it loses the frame after the
  one it aborted in too (at polarity 0 it takes that next frame), and one more if that inner run
  is a complement B's with aux bits 0, 1 = 0, 1 (read as a W, above). A receiver started mid-stream
  hunts at the level it finds at RUN, and locks on at the next left preamble of that polarity, or
  the one after, or one more for a complement B read as a W. A stream of B preambles only
  (`block=1`, not IEC 60958's 192) with aux bits 0, 1 = 0, 1 in every frame never locks at the
  wrong polarity; a 192-frame block recovers at its next M.
- Receivers don't check the frame count between B preambles, the block length, the channel
  status's own CRC (byte 23, professional only) or the gap a slow host leaves between frames.
- A boundary edge has no lower limit (EARLY can't be logged: its COND's nominal is 0 after the
  sample, isa §6 T2): a receiver that turns to watch for it in time takes an early one as on time.
- A frame is 128·`half` cycles: the tests and SPEC's defaults use short half-cells.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

PERR, V, U, C = 1, 2, 4, 8          # each subframe's status nibble
LEFT = 4                            # the left nibble's shift
BLOCK = 0x100
PAT = {"B": 0b001, "M": 0b100, "W": 0b010}   # h4-h6, LSB first, after a line at 0
DEFAULT_CS = 0x0200_0000            # consumer, PCM, 48 kHz (byte 3 = 0x02)
BIG = 65534


def build(half: int = 200, block: int = 192, channel_status: int = DEFAULT_CS,
          tolerance_ppm: int = 20000) -> Description:
    """`half`: the half-cell in cycles. `block`: frames per block (B every `block` frames).
    `channel_status`: channel status bits 0-31 (the rest of the block's 192 are 0)."""
    h = half
    if not 8 <= h <= BIG:
        raise ValueError(f"half {h}: 8..{BIG} cycles (the compiler takes 29 or more at 2%)")
    if not 1 <= block <= 4095:
        raise ValueError(f"block {block}: 1..4095 frames")
    if not 0 <= channel_status < 1 << 32:
        raise ValueError("channel_status: bits 0-31")
    d = Description("spdif", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    ln = d.line("spdif", owner="tx", idle=0)
    # a left preamble's first edge, h - h//2 after the right subframe's last sample (taken h//2
    # into the half-cell, so that a receiver has time to push the frame before the edge)
    start = d.profile("START", nom=h - h // 2, min=0, max=INF)
    last = d.profile("LAST", nom=h // 2)
    half_p = d.profile("HALF", nom=h)                           # a half-cell: HOLD and sample
    edge = d.profile("EDGE", nom=0, min=0, max=h // 2)          # a boundary, after the sample

    # Registers. tx: r0, r2 the left and right samples (shifted out from bit 0, the sample loop's
    # src); r1 the aux loop's src; r4 the frame in the block; r5 the preamble's h4-h6, then the
    # U/C loop's src; r6 the cell count; r7 the next second half's level, scratch. rx and mon:
    # r0, r2 the samples (shifted in at bit 15); r1 the cell's first half's level; r4 status; r5
    # V, U, C (shifted in at bit 15); r6 the cell count; r7 scratch. r3 the last sample, in all.
    def rise_or_fall(lv: int) -> str:
        return "rise" if lv else "fall"

    def cell(tag: str, f: int, tx_src: str | None, rx_dst: str | None, n_cells: int, nxt: str,
             src: str = "r7", extra_rx=None, prof=None) -> None:
        """One cell, entered with the line at 1 - f (its first half at f): the boundary, the
        first half, the second half. Bits come in a cell late: the bit before is r3 ^ r1."""
        p = "R" if f else "F"
        d.label(f"{tag}{p}")
        with d.only("tx"):
            d.raw_set(ln, 1 - f)    # restates the last slot (the compiler doesn't track an XFER from a register)
        d.cond(rise_or_fall(f), ln, owner="tx", prof=edge, abort=True)
        d.hold(ln, f, owner="tx", prof=half_p, abort=True)
        if tx_src is not None:
            with d.only("tx"):      # r7 := the second half: f, flipped for a 1
                d.alu("and", "r7", tx_src, 1)
                d.alu("shr", tx_src, tx_src, 1)
                if f:
                    d.alu("xor", "r7", "r7", 1)
        with d.only("rx", "mon"):
            if rx_dst is not None:  # the cell before's bit, in at the top
                d.alu("xor", "r7", "r3", "r1")
                d.alu("shl", "r7", "r7", 15)
                d.alu("shr", rx_dst, rx_dst, 1)
                d.alu("or", rx_dst, rx_dst, "r7")
            if n_cells:
                d.li("r1", f)
            if extra_rx:
                extra_rx()
        if n_cells > 1:
            d.alu("sub", "r6", "r6", 1)
        d.xfer(1, ln, owner="tx", prof=prof or half_p, src=src, dst="r3")
        if n_cells > 1:
            d.br(nxt, cond="z", reg="r6")
            if f:
                d.br(f"{tag}R", cond="z", reg="r3")     # on to F, placed next
            else:
                d.br(f"{tag}F", cond="nz", reg="r3")
                d.br(f"{tag}R")

    def loop(tag: str, n: int, tx_src: str, rx_dst: str | None, nxt: str, n_next: int | None) -> None:
        """n cells (r6 = n on entry, line level in r3), then on to `nxt`'s R or F."""
        cell(tag, 1, tx_src, rx_dst, n, f"{tag}X")
        cell(tag, 0, tx_src, rx_dst, n, f"{tag}X")
        d.label(f"{tag}X")
        if n_next is not None:
            d.li("r6", n_next)
        d.br(f"{nxt}F", cond="nz", reg="r3")
        d.br(f"{nxt}R")

    def c_source(tag: str) -> None:
        """tx: r6 := the channel status half holding frame r4's C bit (0 past bit 31)."""
        with d.only("tx"):
            d.li("r6", channel_status & 0xFFFF)
            d.alu("shr", "r7", "r4", 4)
            d.br(f"cs{tag}", cond="z", reg="r7")
            d.li("r6", channel_status >> 16)
            d.alu("sub", "r7", "r7", 1)
            d.br(f"cs{tag}", cond="z", reg="r7")
            d.li("r6", 0)
            d.label(f"cs{tag}")

    def c_finish() -> None:
        with d.only("tx"):          # r5 := C << 1, the U/C loop's src (U = 0)
            d.alu("and", "r7", "r4", 15)
            d.alu("shr", "r6", "r6", "r7")
            d.alu("and", "r5", "r6", 1)
            d.alu("shl", "r5", "r5", 1)

    def aux_src(smp: str) -> None:
        with d.only("tx"):          # the aux loop's src: zeros, then the sample's bit 0 in slot 12
            d.alu("and", "r1", smp, 1)
            d.alu("shl", "r1", "r1", 8)
            d.alu("shr", smp, smp, 1)

    def preamble(side: str, pol: int) -> None:
        """A subframe's preamble from a line at `pol`, then its subframe."""
        m = 7 if pol else 0
        tag = f"{side}{pol}"
        d.label(f"pre{tag}")
        if pol:
            with d.only("tx"):
                d.raw_set(ln, 1)    # (the tx's line is always at 0 here: it never sends odd parity)
        d.label(f"pre{tag}c")
        d.cond(rise_or_fall(1 - pol), ln, owner="tx", prof=start if side == "L" else edge, abort=side == "R")
        d.hold(ln, 1 - pol, owner="tx", prof=half_p, abort=True)
        if side == "L":
            with d.only("tx"):
                d.li("r5", PAT["M"] ^ m)
                d.br(f"notb{tag}", cond="nz", reg="r4")
                d.li("r5", PAT["B"] ^ m)
                d.label(f"notb{tag}")
            with d.only("rx", "mon"):
                d.li("r4", PERR << LEFT if pol else 0)
            aux_src("r0")
            # h1, h2 sampled, not HOLDs: a hunt that catches a data edge (a run of one or two
            # half-cells) hunts on, with no abort, for the next edge of the same kind, which
            # comes after the sample that failed
            for _ in range(2):
                d.xfer(1, ln, owner="tx", prof=half_p, src="zero" if pol else "ones", dst="r3")
                d.br(f"bad{pol}", cond="nz" if pol else "z", reg="r3")
        else:
            with d.only("tx"):
                d.li("r5", PAT["W"] ^ m)
            with d.only("rx", "mon"):   # the left subframe's V, U, C
                d.alu("shr", "r7", "r5", 12)
                d.alu("and", "r7", "r7", V | U | C)
                d.alu("shl", "r7", "r7", LEFT)
                d.alu("or", "r4", "r4", "r7")
                if pol:
                    d.alu("xor", "r4", "r4", PERR)
        if side == "R":
            d.hold(ln, 1 - pol, owner="tx", prof=half_p, abort=True)
            aux_src("r2")
            with d.only("rx", "mon"):   # left PERR: its last half at the other level from its start
                d.alu("shl", "r7", "r3", LEFT)
                d.alu("xor", "r4", "r4", "r7")
            d.hold(ln, 1 - pol, owner="tx", prof=half_p, abort=True)
        d.cond(rise_or_fall(pol), ln, owner="tx", prof=edge, abort=True)
        d.hold(ln, pol, owner="tx", prof=half_p, abort=True)
        c_source(tag)
        d.xfer(3, ln, owner="tx", prof=half_p, src="r5", dst="r3")
        if side == "L":
            # B or M goes on; W, a preamble of this polarity, of the wrong kind, hunts on at this
            # polarity; anything else wasn't a preamble from `pol` (a hunt caught a complement
            # one's inner run: M's h3-h5 or B's h5-h7), so hunt at the other
            d.alu("xor", "r7", "r3", PAT["M"] ^ m)
            d.br(f"ok{tag}", cond="z", reg="r7")
            d.alu("xor", "r7", "r3", PAT["W"] ^ m)
            d.br(f"bad{pol}", cond="z", reg="r7")
            d.alu("xor", "r7", "r3", PAT["B"] ^ m)
            d.br(f"bad{1 - pol}", cond="nz", reg="r7")
            with d.only("rx", "mon"):
                d.alu("or", "r4", "r4", BLOCK)
            d.label(f"ok{tag}")
            c_finish()
        else:
            d.alu("xor", "r7", "r3", PAT["W"] ^ m)
            d.br(f"bad{pol}", cond="nz", reg="r7")
            c_finish()
            with d.only("tx"):
                d.alu("add", "r4", "r4", 1)
                d.alu("eq", "r7", "r4", block)
                d.br(f"fw{tag}", cond="z", reg="r7")
                d.li("r4", 0)
                d.label(f"fw{tag}")
        d.li("r6", 9)
        if side == "L":
            # h7 sampled too: a hunt caught in a complement M's h3-h5 reads its h7 and the first
            # data cell (aux 0) as a B's h4-h6, and finds h7 (the next cell's first half) wrong
            d.xfer(1, ln, owner="tx", prof=half_p, src="ones" if pol else "zero", dst="r3")
            d.br(f"bad{1 - pol}", cond="z" if pol else "nz", reg="r3")
        else:
            d.hold(ln, pol, owner="tx", prof=half_p, abort=True)
        d.br(f"aux{side}{'R' if pol == 0 else 'F'}")

    def subframe(side: str) -> None:
        smp = "r0" if side == "L" else "r2"
        loop(f"aux{side}", 9, "r1", None, f"smp{side}", 16)          # slots 4-12
        loop(f"smp{side}", 16, smp, smp, f"uc{side}", 2)              # 13-28: in, slots 12-27
        loop(f"uc{side}", 2, "r5", "r5", f"p{side}", None)            # 29-30: in, V and U
        for f in (1, 0):                                              # 31: in, C
            def fold(side=side):
                if side == "R":     # the right V, U, C
                    d.alu("shr", "r7", "r5", 12)
                    d.alu("and", "r7", "r7", V | U | C)
                    d.alu("or", "r4", "r4", "r7")
            cell(f"p{side}", f, None, "r5", 0, "", src="zero", extra_rx=fold,
                 prof=last if side == "R" else None)
            if side == "L":
                d.br("preR1", cond="nz", reg="r3")
                d.br("preR0")
            else:
                with d.only("rx", "mon"):   # the frame: the samples, then status with right PERR
                    d.push("r0")
                    d.push("r2")
                    d.alu("xor", "r4", "r4", "r3")
                    d.push("r4")
                d.br("frame")

    d.abort_to("resync")
    # the line's level at RUN, so that a receiver started on a line resting at 1 hunts for a
    # complement preamble's fall first (the tx holds its idle 0 meanwhile)
    d.xfer(1, ln, owner="tx", prof=half_p, src="zero", dst="r3")
    d.li("r4", 0)                   # (the tx's frame counter: registers keep their values across RUN)
    d.br("frame")
    # after an abort the registers are tainted (isa §5 R2-branch): hunt from 0 first
    d.label("resync")
    d.li("r3", 0)
    d.label("frame")
    with d.only("tx"):
        d.pop("r0")
        d.pop("r2")
    d.br("preL1", cond="nz", reg="r3")
    preamble("L", 0)
    preamble("L", 1)
    subframe("L")
    preamble("R", 0)
    preamble("R", 1)
    subframe("R")
    # hunt for a left preamble from a line at `pol`: after a hunt's data edge, a preamble of the
    # wrong kind or a run that wasn't a preamble from the other polarity
    for pol in (0, 1):
        d.label(f"bad{pol}")
        with d.only("tx"):
            d.raw_set(ln, pol)
        d.br(f"preL{pol}c")
    return d


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"tx": [rng.randrange(1 << 16) for _ in range(2 * n)], "rx": []}


SPEC = ProtocolSpec(
    name="spdif",
    build=build,
    defaults=dict(half=200, block=4, channel_status=DEFAULT_CS, tolerance_ppm=20000),
    space=dict(half=[29, 200, 1000, BIG], block=[1, 4, 192], channel_status=[0, DEFAULT_CS, 0xFFFF_FFFF],
               tolerance_ppm=[0, 20000]),
    payload=payload,
)
