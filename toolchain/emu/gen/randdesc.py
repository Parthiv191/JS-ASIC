"""Random two-party descriptions, drawn as a recipe that `build` turns into a Description.

The recipe is plain data (JSON round-trips), so a failure can be saved, replayed and shrunk frame
by frame, and `expected_values` can say what each XFER must carry without the model. Registers are
split so that R2 holds by construction:
- r1-r4 take the wire values of frames (`dst`), start at 0 in every role (a prologue of LIs) and
  are the only branch registers besides the loop counter r0. A frame on an OD line never writes
  them: the owner reads back the wire, so isa §5 R2 taints its `dst`.
- r5-r7 belong to the owner's prep blocks (`only(owner)`): LI, POP, ALU and RAW DELAY (and CRC
  GET in the crc family).
Everything else is left to chance, and the compiler's timing rules and R2-edge decide what is
accepted.

Seven families. `random_recipe` draws UART-style frames, some with CHK or RESYNC on their XFER
(from a stream of their own, so every seed's other draws stay as they were), and clocked XFERs on
point-to-point lines;
`random_fz_recipe` adds the fuzzer to them (isa §4.6): FZ ops in one party's prep blocks and
`src = FZ` in some of its frames.
`random_bus_recipe` draws an I2C bus, where the controller a owns SCL: transactions (START, bytes
and ACKs, a STOP or a repeated START) built from clocked XFERs and from plain COND, HOLD and RAW
drives on SDA, SCL and a spare line, with random drives and edits mixed in and HALTs in role
blocks. There R1-bus's level walk decides too (isa §5): only COND START/STOP may change SDA while
SCL may be high. Some draw lead blocks instead of HALTs (isa §5 R3-lead): the library's pairing
(the target's block before its ACK, the controller's NACK block after it) and blocks of either
party at random, each leaving once (a flag in r7) or on a NACK (r0) by an exit whose steps are
drawn too, back to abort_pc, a START.
`random_spi_recipe` draws SPI with CS: a SELECT bus on CS (isa §4.7), a duplex lane MOSI/MISO
(isa §4.3: each party sends `src` on its own data line, and dst = (v2 << n) | v1 in every role),
MISO gated on about half the seeds (isa §2), every clock mode, the data line MOSI or MISO, and
data2's owner's prep before each START. `random_spi_lead_recipe` adds lead blocks to those: the
controller's, ending a transaction with its STOP, so the others take a SELECT bus exit, and the
peripheral's, following that STOP away.
`random_codec_recipe` puts CODEC lanes (isa §4.10) on the lines family's push-pull data lines:
NRZI, a stuffing limit, `d2_comp` with a line of its own; most UART-style frames on those lines send
on the CODEC lane, some with more XFERs after the first, so the line state carries across XFERs,
and the rest on a plain lane of the same line.
`random_crc_recipe` adds the CRC unit (isa §4.4) to the lines family: a configuration from the
catalogue or drawn at random, and RESET, FEED and GET in the owners' prep blocks, with frames
sending what a GET read."""
from __future__ import annotations

import random
from collections import deque
from dataclasses import asdict, dataclass, replace

from ..desc import Description
from ..isa import INF
from ..protocols import slack

PARTIES = ("a", "b")
WIRE_REGS = ("r1", "r2", "r3", "r4")
PREP_REGS = ("r5", "r6", "r7")
ALU_OPS = ("add", "sub", "and", "or", "xor", "shl", "shr")
MASK16 = 0xFFFF
HOST_WORDS = 24      # per party, the host words a case gives: more than any recipe pops


@dataclass(frozen=True)
class Line:
    name: str
    kind: str    # "pp" | "od"
    owner: str   # "a" | "b"
    idle: int = 1
    gated: bool = False   # driven only while the engine is selected (isa §2; the SPI family's MISO)


@dataclass(frozen=True)
class Frame:
    # "uart": start edge, HOLD, XFER, HOLD back on `line`; "clocked": an XFER on the lane. The bus
    # family's steps: "start" | "stop" (a bus COND), "cond" (`edge` on `line`), "hold" (`level` on
    # `line`), "raw" (in only(owner): RAW SET `level`, or REL if None), "halt" (in only(owner)),
    # "li" (every role: LI `dst`, `imm`, a wire register for `skip_on`; in a lead block, the
    # leader's) and "lead" (lead(owner): on `on` != 0 the exit, `body`, then abort_pc; the next
    # frame is its successor S, with ABORT)
    kind: str
    owner: str                     # the step owner (the data line's owner)
    line: int                      # the data line (index into Recipe.lines)
    n: int
    src: str                       # "zero" | "ones" | "fifo" (clocked only) | "fz" (the fuzzing party's) | a register
    dst: str                       # "discard" | "fifo" | a register
    msb: bool = False
    prep: tuple[tuple, ...] = ()   # ("li", rd, imm) | ("pop", rd) | ("alu", op, rd, imm) | ("delay", n), in only(owner);
    #                                ("fz_next", rd) | ("fz_tok", ra) | ("fz_end", rd), the fuzzing party's only;
    #                                ("crc_reset",) | ("crc_feed", ra, n) | ("crc_get", rd) (Recipe.crc)
    skip_on: str | None = None     # a wire register: BR NZ over this frame
    wait: tuple[int, int] | None = None  # a COND's (nom, min), max INF (None: the default profile); a HOLD's nom
    edge: str | None = None        # "cond": "fall" | "rise"
    level: int | None = None       # "hold": 0 | 1; "raw": SET 0 | 1, None: REL
    imm: int = 0                   # "li"
    abort: bool = False            # the step has ABORT (a lead block's successor, or a step in its exit)
    on: str | None = None          # "lead": the register its exit is taken on (r7: once; r0: an ACK)
    body: tuple = ()               # "lead": the exit's frames, a bus COND last
    fzprep: tuple[tuple, ...] = () # FZ ops in only(the fuzzing party), after `prep`: before a frame it may only follow
    check: bool = False            # "uart": the XFER has CHK (each data edge checked against its window, isa §4.2)
    resync: bool = False           # "uart": the XFER has RESYNC (an in-window edge re-anchors the samples)
    prep2: tuple[tuple, ...] = ()  # with a duplex lane: data2's owner's prep, in only(it), after `prep`
    codec: int | None = None       # "uart": the XFER is on this CODEC lane (Recipe.codec), not a plain lane
    more: tuple[tuple, ...] = ()   # "uart": (n, src, dst) XFERs on the same lane after the first, same flags
    bare: bool = False             # "uart": no HOLD before the XFER, which starts at the COND's edge
    open: bool = False             # "uart": no HOLD back to idle after the XFERs
    cont: bool = False             # "uart": no COND or HOLD before the XFERs: they go on from the last step


@dataclass(frozen=True)
class Lane:
    data: int
    clk: int
    cpol: int
    cpha: int
    ldelay: int = 0
    data2: int | None = None       # duplex: the second data line, its owner sending the same `src`


@dataclass(frozen=True)
class CodecLane:
    data: int                      # the data line, push-pull
    nrzi: bool
    stuff_n: int                   # 0, or 2-7
    d2: int | None = None          # d2_comp's data2 line (its own, the data line's owner's), or none


@dataclass(frozen=True)
class Recipe:
    seed: int
    lines: tuple[Line, ...]
    frames: tuple[Frame, ...]
    P: int = 20                    # UART bit cycles
    H: int = 10                    # clocked half period
    lane: Lane | None = None
    ppm: int = 20000
    loops: int = 1                 # the frames run this many times (a backward BR NZ on r0)
    bus: str | None = None         # "i2c": lane.data is SDA and lane.clk SCL (the bus family);
    #                                "select": the line named cs is CS (the SPI family)
    abort: int | None = None       # abort_pc's frame (len(frames): the final HALT), with lead blocks
    order: tuple[int, ...] | None = None  # the order the lines are declared in, so line k of the image
    #                                       is lines[order[k]] (None: as listed); frames name lines by index
    fz: str | None = None          # the fuzzing party (its FZ ops need engine 0, isa §4.6), or none
    win: tuple[int, int] | None = None  # the bit profile's window below and above P (None: `slack` each)
    codec: tuple[CodecLane, ...] = ()   # CODEC lanes, which "uart" frames name by index
    crc: tuple | None = None       # the CRC unit's (width, poly, init, xorout, lsb_first), isa §4.4

    def to_json(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> "Recipe":
        def frame(f: dict) -> Frame:
            return Frame(**{**f, "prep": tuple(tuple(p) for p in f["prep"]),
                            "prep2": tuple(tuple(p) for p in f.get("prep2", ())),
                            "fzprep": tuple(tuple(p) for p in f.get("fzprep", ())),
                            "more": tuple(tuple(m) for m in f.get("more", ())),
                            "wait": tuple(f["wait"]) if f.get("wait") else None,
                            "body": tuple(frame(g) for g in f.get("body", ()))})
        return Recipe(d["seed"], tuple(Line(**ln) for ln in d["lines"]), tuple(frame(f) for f in d["frames"]),
                      d["P"], d["H"], Lane(**d["lane"]) if d["lane"] else None, d["ppm"], d.get("loops", 1),
                      d.get("bus"), d.get("abort"), tuple(d["order"]) if d.get("order") else None,
                      d.get("fz"), tuple(d["win"]) if d.get("win") else None,
                      tuple(CodecLane(**c) for c in d.get("codec", ())),
                      tuple(d["crc"]) if d.get("crc") else None)


def random_recipe(seed: int) -> Recipe:
    rng = random.Random(seed)
    n_data = rng.randint(2, 3)
    lines = []
    for i in range(n_data):
        od = i == 2 and rng.random() < 0.5
        lines.append(Line(f"d{i}", "od" if od else "pp", PARTIES[i % 2] if i < 2 else rng.choice(PARTIES),
                          idle=0 if not od and rng.random() < 0.25 else 1))
    lane = None
    if rng.random() < 0.5:
        lines.append(Line("clk", "pp", rng.choice(PARTIES)))
        data = 2 if n_data == 3 and rng.random() < 0.5 else rng.randrange(n_data)
        lane = Lane(data, len(lines) - 1, rng.randint(0, 1), rng.randint(0, 1))
    P = rng.randint(19, 40)
    frames: list[Frame] = []
    written: list[str] = []        # wire registers some frame writes
    for _ in range(rng.randint(1, 5)):
        clocked = lane is not None and rng.random() < 0.4
        li = lane.data if clocked else rng.randrange(n_data)
        owner = lines[li].owner
        od = lines[li].kind == "od"
        n = rng.randint(1, 8) if clocked else rng.randint(1, 10)
        prep: list[tuple] = []
        for _ in range(rng.choice((0, 0, 1, 2, 3))):
            rd = rng.choice(PREP_REGS)
            prep.append(rng.choice((("li", rd, rng.randrange(1 << 16)), ("pop", rd),
                                    ("alu", rng.choice(ALU_OPS), rd, rng.randrange(16)),
                                    ("delay", rng.randint(1, 2 * P)))))
        srcs = ["zero", "ones"] + (["fifo"] if clocked else []) + \
               [p[2] if p[0] == "alu" else p[1] for p in prep if p[0] != "delay"] + written
        dsts = ["discard", "fifo"] + ([] if od else list(WIRE_REGS))
        dst = rng.choice(dsts)
        skip = rng.choice(written) if written and rng.random() < 0.25 else None
        wait = None
        if not clocked and rng.random() < 0.3:
            nom = rng.randint(1, 3 * P)
            wait = (nom, rng.randint(0, nom))
        frames.append(Frame("clocked" if clocked else "uart", owner, li, n, rng.choice(srcs), dst,
                            rng.random() < 0.5, tuple(prep), skip, wait))
        if dst in WIRE_REGS and dst not in written:
            written.append(dst)
    r = Recipe(seed, tuple(lines), tuple(frames), P=P, H=rng.randint(6, 25), lane=lane,
               ppm=rng.choice((20000, 20000, 20000, 5000, 0)), loops=rng.choice((1, 1, 1, 2, 3)))
    return uart_checks(r)


def uart_checks(r: Recipe) -> Recipe:
    """CHK and RESYNC on UART-style frames, about one in three each, and on half the recipes a bit
    window drawn from 0 to `slack` below and above P, all from a stream of their own, so every
    seed's other draws stay as they were. The compiler's T2-window checks CHK's accumulated
    windows, which the drawn ones straddle: a program it accepts must still run clean near a
    tolerance corner and carry its values. RESYNC moves the sampling anchor to each edge in them,
    but the compiler gives it no credit outside CODEC lanes, so every accepted program samples
    right without it and the model's oracles can't tell whether it works: co-sim, which compares
    the samples cycle by cycle, checks it on the RTL."""
    rng = random.Random(f"uart-flags-{r.seed}")
    frames = []
    for f in r.frames:
        chk, res = rng.random() < 0.35, rng.random() < 0.35
        frames.append(replace(f, check=chk, resync=res) if f.kind == "uart" else f)
    s = slack(r.P, r.ppm)
    win = (rng.randint(0, s), rng.randint(0, s)) if rng.random() < 0.5 else None
    return replace(r, frames=tuple(frames), win=win)


FZ_P = 0.5     # a fuzzing party's frame sends src = FZ


def random_codec_recipe(seed: int) -> Recipe:
    """A `random_recipe` with CODEC lanes (isa §4.10), drawn from a second stream so the lines
    family's recipes stay as they were. Each push-pull data line gets one about two times in three
    (at least one in all): NRZI half the time, `stuff_n` 0 or 2-7 (USB's 7 and CAN's 5 most often),
    and `d2_comp` on about a third, with a line of its own for data2 at the other idle level. Three
    in four UART-style frames on such a line send on the CODEC lane (one frame at least: one more
    is added if none does), a third of those with 8-16
    bits, so stuffs come, and a third with one or two more XFERs after the first (1s often), so
    the line state and a stuff due carry across XFERs; the others use a plain lane of the line,
    which leaves the CODEC lane's state as it was. A frame's HOLDs set the lane's level; about a
    third of the CODEC frames have no HOLD before the XFER (as CAN's start of frame is its first
    bit), so it starts from the COND's reset; R2-pulse rejects one whose slot 0 may undo the
    COND's edge at once (the first codec campaign found that gap). About a third leave the line where their
    last slot left it (no HOLD back to idle); the next frame on that line is XFERs alone, going on
    from the last step whatever the line's level (R2-edge, which knows no level after a CODEC
    XFER, would reject a COND edge there), and more often than not a frame on another line comes
    between, so its COND resets the lane (isa §4.10) while the line isn't at idle."""
    base = random_recipe(seed)
    rng = random.Random(f"codec-{seed}")
    lines = list(base.lines)
    codec: list[CodecLane] = []
    cands = [i for i, ln in enumerate(base.lines)
             if ln.kind == "pp" and ln.name.startswith("d")]
    for i in cands:
        if rng.random() < 0.67 or (not codec and i == cands[-1]):
            nrzi = rng.random() < 0.5
            stuff_n = rng.choice((0, 2, 3, 4, 5, 5, 6, 7, 7))
            d2 = None
            if rng.random() < 0.35:
                lines.append(Line(f"e{i}", "pp", base.lines[i].owner, idle=1 - base.lines[i].idle))
                d2 = len(lines) - 1
            codec.append(CodecLane(i, nrzi or not (stuff_n or d2 is not None), stuff_n, d2))
    on = {c.data: k for k, c in enumerate(codec)}
    frames = []
    left_open: set[int] = set()    # lines whose last frame left them where its last slot did
    for f in base.frames:
        if f.kind == "uart" and f.line in on and (f.line in left_open or rng.random() < 0.75):
            n = rng.randint(8, 16) if rng.random() < 0.33 else f.n
            src = "ones" if rng.random() < 0.3 else f.src
            more = tuple((rng.randint(1, 16), rng.choice(("ones", "ones", "zero", src)),
                          rng.choice(("discard", "fifo"))) for _ in range(rng.choice((1, 2))))
            cont = f.line in left_open
            bare = not cont and rng.random() < 0.35
            if bare and rng.random() < 0.7:   # most keep the post-edge level in slot 0 (R2-pulse rejects the rest)
                src = "zero" if codec[on[f.line]].nrzi or lines[f.line].idle else "ones"
            f = replace(f, codec=on[f.line], n=n, src=src, more=more if rng.random() < 0.33 else (), bare=bare,
                        cont=cont, open=rng.random() < 0.35, wait=None if cont else f.wait)
            (left_open.add if f.open else left_open.discard)(f.line)
        elif f.kind == "uart":
            left_open.discard(f.line)
        frames.append(f)
        others = [g for g in base.frames if g.kind == "uart" and g.line != f.line]
        if f.open and others and rng.random() < 0.6:
            # a COND on another line, then the lane's XFERs again: from J and no run (isa §4.10)
            g = replace(rng.choice(others), skip_on=None, wait=None)
            frames += [g, replace(f, cont=True, bare=False, open=False, prep=(), skip_on=None, more=(), wait=None,
                                  src=rng.choice(("ones", "zero", f.src)), dst="discard")]
            left_open.discard(f.line)
            left_open.discard(g.line)
    if not any(f.codec is not None for f in frames):   # one frame on a CODEC lane at least
        c = rng.randrange(len(codec))
        frames.append(Frame("uart", lines[codec[c].data].owner, codec[c].data, rng.randint(1, 16),
                            rng.choice(("ones", "zero")), "discard", codec=c))
    # the chip has 4 lanes: a plain one per line some frame sends on, the clocked one, the CODEC
    # ones. Over that, a line with both kinds of frame sends all of them on its CODEC lane
    while True:
        plain = {f.line for f in frames if f.kind == "uart" and f.codec is None}
        both = sorted(plain & set(on))
        if len(plain) + (base.lane is not None) + len(codec) <= 4 or not both:
            break
        frames = [replace(f, codec=on[f.line]) if f.kind == "uart" and f.line == both[0] else f for f in frames]
    return replace(base, lines=tuple(lines), frames=tuple(frames), codec=tuple(codec))


def random_fz_recipe(seed: int) -> Recipe:
    """A `random_recipe` with the fuzzer added, drawn from a second stream so the lines family's
    recipes stay as they were. The fuzzing party is one that owns a frame. Its first frame starts
    with fz.next (usually) and its last ends its prep with fz.end (usually); between them FZ ops
    come at random, so fz.next while armed, fz.end while disarmed and fz.tok either way all occur.
    Some go before the other party's frames too (`fzprep`), which the fuzzing party only follows:
    there the compiler must count an op's cycles (isa §4.6) for it to watch the edge in time.
    fz.tok queues a register some frame or prep wrote, when there is one, and recipes loop more
    often than the lines family's, so a run has several fz.next / fz.end pairs. Results go to prep
    registers."""
    base = random_recipe(seed)
    rng = random.Random(seed * 2654435761 + 7)
    base = replace(base, loops=rng.choice((base.loops, 2, 3, 4)))
    owners = sorted({f.owner for f in base.frames})
    fz = rng.choice(owners)
    mine = [i for i, f in enumerate(base.frames) if f.owner == fz]
    frames = list(base.frames)
    written: list[str] = []        # registers the fuzzing party holds values in: wire dsts, its prep's
    for f in base.frames:
        written += [f.dst] if f.dst in WIRE_REGS else []
        if f.owner == fz:
            written += [p[2] if p[0] == "alu" else p[1] for p in f.prep if p[0] in ("li", "pop", "alu")]

    def tok_reg() -> str:
        return rng.choice(written) if written and rng.random() < 0.8 else rng.choice(PREP_REGS + WIRE_REGS)

    for k, i in enumerate(mine):
        f = frames[i]
        prep = list(f.prep)
        for _ in range(rng.choice((0, 0, 1, 2))):
            op = rng.choice(("fz_next", "fz_tok", "fz_tok", "fz_end"))
            reg = tok_reg() if op == "fz_tok" else rng.choice(PREP_REGS)
            prep.insert(rng.randint(0, len(prep)), (op, reg))
        if k == 0 and rng.random() < 0.85:
            prep.insert(0, ("fz_next", rng.choice(PREP_REGS)))
        if k == len(mine) - 1 and rng.random() < 0.7:
            prep.append(("fz_end", rng.choice(PREP_REGS)))
        src = "fz" if rng.random() < FZ_P else f.src
        frames[i] = replace(f, prep=tuple(prep), src=src)
    for i, f in enumerate(frames):
        if f.owner != fz and rng.random() < 0.4:
            op = rng.choice(("fz_next", "fz_tok", "fz_end"))
            # a wait whose min is near its nom, so the run's edge comes about where the compiler's
            # worst case puts it, and an op's cycles decide whether the fuzzing party is in time
            nom = rng.randint(1, 3 * base.P) + (48 if op == "fz_next" else 40 if op == "fz_end" else 0)
            wait = (nom, max(0, nom - rng.randint(0, 6))) if f.kind == "uart" and rng.random() < 0.7 else f.wait
            frames[i] = replace(f, fzprep=((op, tok_reg() if op == "fz_tok" else rng.choice(PREP_REGS)),), wait=wait)
    if not any(p[0].startswith("fz") for f in frames for p in f.prep + f.fzprep):
        # R3-fz names the fuzzing party by its FZ ops: src = FZ alone has none
        f = frames[mine[0]]
        frames[mine[0]] = replace(f, prep=(("fz_tok", rng.choice(PREP_REGS)),) + f.prep)
    return replace(base, frames=tuple(frames), fz=fz)


# isa §4.4's three check values, and two more catalogue entries
CRC_CATALOGUE = ((16, 0x1021, 0xFFFF, 0, False),   # CRC-16/CCITT-FALSE
                 (16, 0x8005, 0xFFFF, 0, True),     # CRC-16/MODBUS
                 (5, 0x05, 0x1F, 0x1F, True),       # CRC-5/USB
                 (8, 0x07, 0, 0, False),            # CRC-8/SMBUS
                 (16, 0x8005, 0, 0, True))          # CRC-16/ARC
CRC_P = 0.5    # a frame's owner draws CRC ops in its prep


def _reflect(v: int, w: int) -> int:
    return int(f"{v:0{w}b}"[::-1], 2)


def crc_reset_state(cfg: tuple) -> int:
    """isa §4.4 RESET: init, held reflected when lsb_first."""
    w, _, init, _, lsb = cfg
    return _reflect(init, w) if lsb else init


def crc_fed(cfg: tuple, state: int, v: int, n: int) -> int:
    """isa §4.4 FEED: the low `n` bits of `v` into `state`, bit by bit (the oracle's own reading, not
    the model's code), MSB first, or LSB first into the reflected register with lsb_first."""
    w, poly, _, _, lsb = cfg
    mask = (1 << w) - 1
    for k in range(n):
        if lsb:
            fb = (state ^ v >> k) & 1
            state = state >> 1 ^ (_reflect(poly, w) if fb else 0)
        else:
            fb = (state >> (w - 1) ^ v >> (n - 1 - k)) & 1
            state = (state << 1 & mask) ^ (poly if fb else 0)
    return state


def random_crc_recipe(seed: int) -> Recipe:
    """A `random_recipe` with the CRC unit (isa §4.4), drawn from a second stream so the lines
    family's recipes stay as they were: a configuration from the catalogue about half the time, or
    else a width of 1 to 16 with poly, init, xorout and the bit order at random. About half the
    frames get 1 to 3 CRC ops in their owner's prep: RESET, FEED of 1 to 16 bits of any register the
    owner holds a value in, and GET into a prep register, which the frame then often sends, so the
    CRC's values reach the wire; when the width is more than the frame's bits (10 at most), half of
    those shift it right first, so the frame sends its top bits. Some FEED and GET come before any RESET, from the state reset left (0). One frame
    at least sends a GET's value."""
    base = random_recipe(seed)
    rng = random.Random(f"crc-{seed}")
    if rng.random() < 0.5:
        cfg = rng.choice(CRC_CATALOGUE)
    else:
        w = rng.randint(1, 16)
        cfg = (w, rng.randrange(1 << w), rng.randrange(1 << w), rng.randrange(1 << w), rng.random() < 0.5)
    written: list[str] = []        # wire registers some earlier frame writes
    frames = list(base.frames)
    sent = False
    for i, f in enumerate(frames):
        if rng.random() < CRC_P:
            prep = list(f.prep)
            got = None
            for _ in range(rng.randint(1, 3)):
                k = rng.randint(0, len(prep))
                op = rng.choice(("reset", "feed", "feed", "get", "get"))
                if op == "reset":
                    prep.insert(k, ("crc_reset",))
                elif op == "feed":
                    prep.insert(k, ("crc_feed", rng.choice(PREP_REGS + tuple(written)), rng.randint(1, 16)))
                else:
                    got = rng.choice(PREP_REGS)
                    prep.append(("crc_get", got))   # last, so the frame can send it
            src = got if got is not None and rng.random() < 0.6 else f.src
            sent |= src == got and got is not None
            if src == got and got is not None and cfg[0] > f.n and rng.random() < 0.5:
                prep.append(("alu", "shr", got, cfg[0] - f.n))   # the frame sends the GET's top bits
            frames[i] = replace(f, prep=tuple(prep), src=src)
        if f.dst in WIRE_REGS and f.dst not in written:
            written.append(f.dst)
    if not sent:
        f = frames[0]
        frames[0] = replace(f, prep=f.prep + (("crc_feed", "r5", 16), ("crc_get", "r6")), src="r6")
    return replace(base, frames=tuple(frames), crc=cfg)


SDA, SCL, X = 0, 1, 2   # the bus family's lines: SDA (OD, shared), SCL (OD, a's) and x (push-pull)


def _prep(rng, P: int) -> tuple:
    """0 to 3 prep ops in one party's block, as the lines family draws them."""
    out = []
    for _ in range(rng.choice((0, 0, 1, 2, 3))):
        rd = rng.choice(PREP_REGS)
        out.append(rng.choice((("li", rd, rng.randrange(1 << 16)), ("pop", rd),
                               ("alu", rng.choice(ALU_OPS), rd, rng.randrange(16)),
                               ("delay", rng.randint(1, 2 * P)))))
    return tuple(out)


def random_spi_recipe(seed: int) -> Recipe:
    """SPI with CS: a SELECT bus on CS (isa §4.7) and a duplex lane (isa §4.3). a, the controller,
    owns CS, SCK and MOSI; b owns MISO, gated on about half the seeds (isa §2). The lane's data line
    is MOSI, or on about a third of the seeds MISO (so b owns the XFERs and a, the clock owner,
    sends on data2), with an `ldelay` now and then. Transactions as a controller drives them: COND
    START, 1 to 3 duplex XFERs (each party sends its own `src` on its line: a register, the FIFO,
    ones or zero), COND STOP; 1 to 3 of them, in a loop now and then. The clock owner's prep comes
    before each XFER; data2's owner sets up before the START (LI and ALU only: a follower's POP
    could stall it, or its prep run on, past a clock edge, which T5-stall and T5-watch reject)."""
    rng = random.Random(seed)
    lay = random.Random(seed ^ 0x5A5A)   # the lane's layout, a stream of its own
    swap, ldelay = lay.random() < 0.35, lay.choice((0, 0, 0, 1, 2, 4))
    cpol, cpha = rng.randint(0, 1), rng.randint(0, 1)
    lines = (Line("cs", "pp", "a"), Line("sck", "pp", "a"), Line("mosi", "pp", "a", idle=rng.choice((0, 1, 1))),
             Line("miso", "pp", "b", idle=1, gated=rng.random() < 0.5))
    H = rng.randint(6, 25)
    lane = Lane(3, 1, cpol, cpha, ldelay=ldelay, data2=2) if swap else Lane(2, 1, cpol, cpha, ldelay=ldelay, data2=3)
    owner = "b" if swap else "a"   # the XFERs' owner: the data line's (isa §5 R1-owner)
    waits = [(nom, rng.randint(0, nom)) for nom in rng.sample(range(1, 3 * H + 1), 2)]
    frames: list[Frame] = []
    written: list[str] = []
    d2_regs: set[str] = set()
    for _ in range(rng.randint(1, 3)):
        prep2 = tuple(p for p in _prep(rng, H) if p[0] in ("li", "alu"))[:2]
        d2_regs |= {p[2] if p[0] == "alu" else p[1] for p in prep2}
        frames.append(Frame("start", "a", 0, 0, "zero", "discard", wait=rng.choice(waits), prep2=prep2))
        for _ in range(rng.randint(1, 3)):
            prep = _prep(rng, H) if owner == "a" else ()   # b, swapped, only follows the clock
            regs = sorted({p[2] if p[0] == "alu" else p[1] for p in prep if p[0] != "delay"} | d2_regs)
            dst = rng.choice(["discard", "fifo"] + list(WIRE_REGS))
            skip = rng.choice(written) if written and rng.random() < 0.2 else None
            frames.append(Frame("clocked", owner, lane.data, rng.randint(1, 8),
                                rng.choice(["zero", "ones", "fifo"] + regs + written), dst, rng.random() < 0.5, prep, skip))
            if dst in WIRE_REGS and dst not in written:
                written.append(dst)
        frames.append(Frame("stop", "a", 0, 0, "zero", "discard", wait=rng.choice(waits)))
    return Recipe(seed, lines, tuple(frames), H=H, lane=lane, ppm=rng.choice((20000, 20000, 5000, 0)),
                  loops=rng.choice((1, 1, 1, 2)), bus="select")


def random_spi_lead_recipe(seed: int) -> Recipe:
    """`random_spi_recipe(seed)` with lead blocks (isa §5 R3-lead), drawn from a stream of their own,
    so the spi family's recipes stay as they were. The controller a's block before a clocked XFER S:
    a clocks S, so b and MON wait in it (S has ABORT); on its once flag (r7) a's exit clocks fewer
    bits than S's now and then (as many or more on a few, which R3-lead rejects), makes its STOP and
    branches to abort_pc, and b and MON take a bus exit on that STOP, MISO's gate shut by it (isa
    §2, §4.7). Now and then b's block instead: on its flag b leaves the transaction, following the
    STOP (min 0, max INF), while a runs S and the rest alone. abort_pc is the block's transaction's
    START again (a retry, the block falling through the second time) or the next one's (or the final
    HALT); with b's block the frame after the STOP that ends its exit, where a goes on at once. One
    loop; each party's POPs and FIFO sources are cut to half the host's words, as a retry may run
    them twice. The prep registers lose r7."""
    r = random_spi_recipe(seed)
    rng = random.Random(seed ^ 0x1EAD)
    r7 = lambda x: "r6" if x == "r7" else x  # noqa: E731
    fr = [replace(f, src=r7(f.src),
                  prep=tuple((p[0], r7(p[1]), *p[2:]) if p[0] in ("li", "pop") else
                             (p[0], p[1], r7(p[2]), p[3]) if p[0] == "alu" else p for p in f.prep),
                  prep2=tuple((p[0], r7(p[1]), *p[2:]) if p[0] == "li" else
                              (p[0], p[1], r7(p[2]), p[3]) for p in f.prep2)) for f in r.frames]
    waits = sorted({f.wait for f in fr if f.kind in ("start", "stop") and f.wait})
    owner = fr[[f.kind for f in fr].index("clocked")].owner   # the lane's data line's

    def controller_block(s: Frame) -> Frame:
        body = []
        if rng.random() < 0.35:   # a's own bits on S's clock: fewer than S's, or b and MON finish S
            m = rng.randint(1, s.n - 1) if s.n > 1 and rng.random() < 0.85 else rng.randint(s.n, min(8, s.n + 2))
            body.append(Frame("clocked", owner, r.lane.data, m, rng.choice(("ones", "zero")), "discard",
                              rng.random() < 0.5))
        body.append(Frame("stop", "a", 0, 0, "zero", "discard", wait=rng.choice(waits)))
        if rng.random() < 0.1:    # untimed after its own STOP: allowed
            body.append(Frame("li", "a", 0, 0, "zero", "r6", imm=1))
        return Frame("lead", "a", r.lane.data, 0, "zero", "discard", on="r7", body=tuple(body))

    def target_block() -> Frame:
        nom, lo = rng.choice(waits)
        body = [Frame("stop", "a", 0, 0, "zero", "discard", wait=(nom, 0) if rng.random() < 0.85 else (nom, lo),
                      abort=rng.random() < 0.15)]
        if rng.random() < 0.1:    # anything after a followed exit COND: R3-lead rejects it
            body.append(Frame("li", "b", 0, 0, "zero", "r6", imm=1))
        return Frame("lead", "b", r.lane.data, 0, "zero", "discard", on="r7", body=tuple(body))

    spots = [k for k, f in enumerate(fr) if f.kind == "clocked"]
    picks = sorted(rng.sample(spots, 2 if len(spots) > 1 and rng.random() < 0.2 else 1), reverse=True)
    b_drawn = False   # one block of b's at most: abort_pc follows the STOP that ends its exit
    for k in picks:
        fr[k] = replace(fr[k], skip_on=None, prep=())
        b = not b_drawn and rng.random() < 0.3
        b_drawn |= b
        fr.insert(k, target_block() if b else controller_block(fr[k]))
    firsts = [k for k, f in enumerate(fr) if f.kind == "lead"]
    starts = [k for k, f in enumerate(fr) if f.kind == "start"]
    stops = [k for k, f in enumerate(fr) if f.kind == "stop"]
    tb = [k for k in firsts if fr[k].owner == "b"]
    if tb:   # a goes on at abort_pc right after the STOP that ends b's exit (R3-lead)
        abort = next(k for k in stops if k > tb[0]) + 1
    else:
        before = [k for k in starts if k < firsts[0]]
        after = [k for k in starts if k > firsts[0]] + [len(fr)]
        abort = before[-1] if rng.random() < 0.5 else after[0]
    # every register is tainted at abort_pc (R2): no branch on a wire register from there on; and
    # a bus exit re-anchors at abort_pc's START, whose min must then be 0 (T5-abort): mostly so
    fr = [replace(f, skip_on=None) if k >= abort else f for k, f in enumerate(fr)]
    if abort < len(fr) and fr[abort].kind == "start" and rng.random() < 0.85:
        fr[abort] = replace(fr[abort], wait=(fr[abort].wait[0], 0))
    left = {p: HOST_WORDS // 2 for p in PARTIES}
    d2 = r.lines[r.lane.data2].owner
    for k, f in enumerate(fr):
        prep = []
        for p in f.prep:
            left[f.owner] -= p[0] == "pop"
            prep.append(("li", p[1], 0) if p[0] == "pop" and left[f.owner] < 0 else p)
        f = fr[k] = replace(f, prep=tuple(prep))
        if f.kind == "clocked" and f.src == "fifo":   # duplex: data2's owner sends `src` too
            for p in {f.owner, d2}:
                left[p] -= 1
            if min(left.values()) < 0:
                fr[k] = replace(f, src="ones")
    return replace(r, frames=tuple(fr), abort=abort, loops=1)


def needs(f: Frame, p: str) -> bool:
    """Whether frame `f` needs party `p` running: its owner's, and a's for a bus COND or a clocked
    XFER (a owns SCL). Once p halts, no frame may need it: the others would wait for it forever,
    which no rule checks (a party's HALT in a role block ends its part)."""
    if f.kind == "li":
        return False
    return f.owner in (p, "shared") or (p == "a" and f.kind in ("start", "stop", "clocked"))


def random_bus_recipe(seed: int) -> Recipe:
    """An I2C bus (see the module doc). The transactions are drawn as a controller would drive
    them, so a fair share compiles; the random drives and edits put SDA and SCL changes, levels and
    owners where the rules must say no."""
    rng = random.Random(seed)
    x_owner = rng.choice(PARTIES)
    lines = (Line("sda", "od", "shared"), Line("scl", "od", "a"), Line("x", "pp", x_owner))
    H = rng.randint(20, 40) if rng.random() < 0.75 else rng.randint(10, 19)  # the first bit after a START
    # comes about 20 cycles after it at the followers, who confirm it (isa §4.7, §6 T5-watch)
    # SDA moves ldelay after SCL falls; most fit in the half period (isa §6 T3-latency, T4-profile)
    ldelay = rng.choice([v for v in (0, 1, 2, 4, 12, 15) if v <= H - 12] or [0]) if rng.random() < 0.8 else         rng.choice((0, 1, 2, 4, 12, 15))
    waits = [(nom, rng.randint(0, nom)) for nom in rng.sample(range(1, 3 * H + 1), 2)]
    holds = rng.sample(range(2, 3 * H + 1), 2)
    other = {"a": "b", "b": "a"}
    fr: list[Frame] = []
    out = [fr]                     # where the helpers below append: fr, or a lead block's exit
    x_level = [1]

    def step(kind: str, owner: str, line: int = SDA, **kw) -> None:
        out[0].append(Frame(kind, owner, line, 0, "zero", "discard", **kw))

    def cond(line: int, edge: str, owner: str) -> None:
        step("cond", owner, line, edge=edge, wait=rng.choice(waits))

    def hold(line: int, level: int, owner: str) -> None:
        step("hold", owner, line, level=level, wait=(rng.choice(holds), 0))

    def drive(line: int, level: int, owner: str) -> None:
        """`line` to `level` by a HOLD or a RAW (SET, or REL up to 1 on an OD line)."""
        if rng.random() < 0.5:
            hold(line, level, "shared" if line == SDA and rng.random() < 0.1 else owner)
        elif level == 1 and line != X and rng.random() < 0.6:
            step("raw", owner, line, level=None)
        else:
            step("raw", owner, line, level=level)

    def spare() -> None:
        """An edge on x: a timed step its owner does, so the next step's owner starts on time."""
        cond(X, "fall" if x_level[0] else "rise", x_owner)
        x_level[0] ^= 1

    def xfer(owner: str, n: int, src: str | None = None) -> None:
        prep: list[tuple] = []
        if rng.random() < 0.2:
            rd = rng.choice(PREP_REGS)
            prep.append(rng.choice((("li", rd, rng.randrange(1 << 16)), ("pop", rd),
                                    ("alu", rng.choice(ALU_OPS), rd, rng.randrange(16)), ("delay", rng.randint(1, 2 * H)))))
        regs = [p[2] if p[0] == "alu" else p[1] for p in prep if p[0] != "delay"]
        out[0].append(Frame("clocked", owner, SDA, n, src or rng.choice(["zero", "ones", "fifo"] + regs),
                            rng.choice(("discard", "fifo")), rng.random() < 0.5, tuple(prep)))

    def random_drive() -> None:
        line = rng.choice((SDA, SDA, SCL, X))
        owner = x_owner if line == X else "a" if line == SCL else rng.choice(PARTIES)
        if rng.random() < 0.4:
            cond(line, rng.choice(("fall", "rise")), owner)
        else:
            drive(line, rng.randint(0, 1), owner)

    def scl_pulse() -> None:
        """SCL low and up again right after a bus COND, now and then a spare edge first: in the
        followers' confirm window, unless enough time passes (isa §4.7)."""
        if rng.random() < 0.5:
            spare()
        drive(SCL, 0, "a")
        drive(SCL, 1, "a")

    for _ in range(rng.randint(1, 2)):
        step("start", "a", wait=rng.choice(waits))
        if rng.random() < 0.1:
            scl_pulse()
        for k in range(rng.randint(1, 3)):
            sender = "a" if k == 0 else rng.choice(PARTIES)
            xfer(sender, 8 if rng.random() < 0.7 else rng.randint(1, 8))
            if rng.random() < 0.85:
                xfer(other[sender], 1, src=rng.choice(("zero", "zero", "ones")))  # the ACK or NACK
            if rng.random() < 0.2:
                spare()
            if rng.random() < 0.15:  # a repeated START: SCL low, SDA up, SCL high
                cond(SCL, "fall", "a")
                drive(SDA, 1, "a")
                cond(SCL, "rise", "a")
                step("start", "a", wait=rng.choice(waits))
        end = rng.random()
        if end < 0.45:  # the library's STOP: a ZERO bit, then SDA up
            xfer("a", 1, src="zero")
        elif end < 0.9:  # by hand: SCL low, SDA low, SCL high
            cond(SCL, "fall", "a")
            if rng.random() < 0.3:
                spare()
            drive(SDA, 0, "a")
            cond(SCL, "rise", "a")
        step("stop", "a", wait=rng.choice(waits))
        if rng.random() < 0.1:
            scl_pulse()
        if rng.random() < 0.3:
            spare()
    for _ in range(rng.choice((0, 0, 0, 1, 1, 2, 3))):
        edit = rng.choice(("insert", "insert", "delete", "level", "owner", "swap"))
        k = rng.randrange(len(fr))
        f = fr[k]
        if edit == "insert":
            at = len(fr)
            random_drive()
            fr.insert(k, fr.pop(at))
        elif edit == "delete" and len(fr) > 1:
            del fr[k]
        elif edit == "level" and f.kind == "hold":
            fr[k] = replace(f, level=1 - f.level)
        elif edit == "level" and f.kind == "raw":  # SET 0 goes up (by SET 1, or REL on an OD line)
            fr[k] = replace(f, level=0 if f.level != 0 else None if f.line != X and rng.random() < 0.5 else 1)
        elif edit == "owner" and f.line == SDA and f.kind in ("cond", "hold", "raw"):
            fr[k] = replace(f, owner=other.get(f.owner, "a"))
        elif edit == "owner" and f.kind == "clocked":
            fr[k] = replace(f, owner=other[f.owner], prep=(), src="zero" if f.src in PREP_REGS else f.src)
        elif edit == "swap" and k + 1 < len(fr):
            fr[k], fr[k + 1] = fr[k + 1], f
    written: list[str] = []
    for _ in range(rng.choice((0, 0, 1, 2))):  # wire registers to branch on, equal in every role
        reg = rng.choice(WIRE_REGS)
        fr.insert(rng.randrange(len(fr) + 1), Frame("li", "a", SDA, 0, "zero", reg, imm=rng.choice((0, 1, 0xBEEF))))
    for k, f in enumerate(fr):
        if f.kind == "li":
            written.append(f.dst)
        elif written and rng.random() < 0.2:
            fr[k] = replace(f, skip_on=rng.choice(written))
    loops = 1
    abort = None
    if random.Random(seed ^ 0x1EAD).random() < LEAD_P:  # its own draw: the other recipes stay as they were
        fr, abort = add_leads(rng, fr, out, x_owner, step, cond, drive, spare, random_drive, waits)
    elif rng.random() < 0.35:  # a party halts in its own block, and no later frame needs it
        p = rng.choice(PARTIES)
        stops = [i + 1 for i, f in enumerate(fr) if f.kind == "stop"]
        k = rng.choice(stops) if stops and rng.random() < 0.5 else rng.randrange(len(fr) + 1)
        fr = fr[:k] + [Frame("halt", p, SDA, 0, "zero", "discard",
                             skip_on=rng.choice(written) if written and rng.random() < 0.3 else None)] + \
            [f for f in fr[k:] if not needs(f, p)]
    else:
        loops = rng.choice((1, 1, 1, 2))
    left = {p: HOST_WORDS // loops for p in PARTIES}  # a POP past the host's words would never end
    for k, f in enumerate(fr):
        prep = []
        for p in f.prep:
            left[f.owner] -= p[0] == "pop"
            prep.append(("li", p[1], 0) if p[0] == "pop" and left[f.owner] < 0 else p)
        f = fr[k] = replace(f, prep=tuple(prep))
        if f.kind == "clocked" and f.src == "fifo":
            left[f.owner] -= 1
            if left[f.owner] < 0:
                fr[k] = replace(f, src="ones")
    return Recipe(seed, lines, tuple(fr), H=H, lane=Lane(SDA, SCL, 1, 1, ldelay=ldelay),
                  ppm=rng.choice((20000, 20000, 5000, 0)), loops=loops, bus="i2c", abort=abort)


LEAD_P = 0.4


def add_leads(rng, fr, out, x_owner, step, cond, drive, spare, random_drive, waits):
    """`fr` with lead blocks, and abort_pc's frame. The library's pairing at a target's 1-bit ACK
    after a byte of the controller's: the target's block before it (once: it waits for the STOP
    and starts over) and the controller's after it (on the NACK the ACK reads into r0, its STOP);
    and a block of either party anywhere. Each exit is drawn: the leader's own steps now and then,
    a bus COND (the controller's), now and then a step after it. The prep registers lose r7, the
    once flag."""
    fr = [replace(f, prep=tuple((p[0], "r6", *p[2:]) if p[0] in ("li", "pop") and p[1] == "r7" else
                                (p[0], p[1], "r6", p[3]) if p[0] == "alu" and p[2] == "r7" else p for p in f.prep),
                  src="r6" if f.src == "r7" else f.src) for f in fr]

    def exit_of(make) -> tuple:
        """The exit's frames. A RAW on the push-pull x goes in only(owner) (R3-raw-drive), which a
        lead block can't hold: none."""
        out[0] = body = []
        make()
        out[0] = fr
        return tuple(g for g in body if not (g.kind == "raw" and g.line == X))

    def bit(owner: str, n: int, src: str) -> None:
        out[0].append(Frame("clocked", owner, SDA, n, src, "discard", rng.random() < 0.5))

    def own_steps(p: str) -> None:
        for _ in range(rng.choice((0, 0, 0, 1, 2))):
            r = rng.random()
            if r < 0.3 and x_owner == p:
                spare()
            elif r < 0.65:
                bit(p, 1 if rng.random() < 0.85 else 8, "ones" if rng.random() < 0.8 else "zero")
            elif r < 0.9:
                out[0].append(Frame("li", p, SDA, 0, "zero", "r6", imm=1))
            else:
                random_drive()

    def tail(p: str) -> None:
        if rng.random() < 0.1:  # after the bus COND: rejected, but some are drawn
            own_steps(p) if rng.random() < 0.5 else out[0].append(Frame("li", p, SDA, 0, "zero", "r6"))

    def followed_wait():
        """A followed exit COND's owner makes it on its own timeline: min 0 (R3-lead), mostly."""
        nom, lo = rng.choice(waits)
        return (nom, 0) if rng.random() < 0.85 else (nom, lo)

    def target_block() -> Frame:
        def make():
            own_steps("b")
            step("stop", "a", wait=followed_wait(), abort=rng.random() < 0.15)
            tail("b")
        return Frame("lead", "b", SDA, 0, "zero", "discard", on="r7", body=exit_of(make))

    def controller_block(on: str) -> Frame:
        def make():
            own_steps("a")
            end = rng.random()
            if end < 0.45:   # the library's STOP: a ZERO bit, then SDA up
                bit("a", 1, "zero")
            elif end < 0.9:  # by hand: SCL low, SDA low, SCL high
                cond(SCL, "fall", "a")
                drive(SDA, 0, "a")
                cond(SCL, "rise", "a")
            step("stop", "a", wait=rng.choice(waits))
            tail("a")
        return Frame("lead", "a", SDA, 0, "zero", "discard", on=on, body=exit_of(make))

    def any_block() -> Frame:
        p = rng.choice(PARTIES)

        def make():
            for _ in range(rng.randint(0, 2)):
                own_steps(p) if rng.random() < 0.8 else random_drive()
            # STOP: a START exit's abort_pc, a START, would come with SDA low, and none compiles
            step("stop", "a", wait=followed_wait() if p == "b" else rng.choice(waits), abort=rng.random() < 0.1)
            tail(p)
        return Frame("lead", p, SDA, 0, "zero", "discard", on="r7", body=exit_of(make))

    def timed(f: Frame) -> bool:
        return f.kind in ("clocked", "cond", "start", "stop", "hold")

    new: list[Frame] = []
    for k, f in enumerate(fr):
        ack = (f.kind == "clocked" and f.n == 1 and f.owner == "b" and k > 0
               and fr[k - 1].kind == "clocked" and fr[k - 1].owner == "a")
        paired = False
        if ack and rng.random() < 0.5:
            new.append(target_block())
            f, paired = replace(f, skip_on=None, prep=()), True
        nxt = fr[k + 1] if k + 1 < len(fr) else None
        byte = nxt is not None and nxt.kind == "clocked" and nxt.n >= 4   # the library's: before the next byte
        if ack and byte and rng.random() < (0.8 if paired else 0.4):
            new += [replace(f, dst="r0", src="zero"), controller_block("r0")]
            fr[k + 1] = replace(nxt, skip_on=None, prep=())
            continue
        new.append(f)
    if not any(f.kind == "lead" for f in new) or rng.random() < 0.3:
        spots = [i for i, f in enumerate(new) if timed(f) and f.kind != "lead"]
        if spots:
            i = rng.choice(spots)
            new[i] = replace(new[i], skip_on=None, prep=())
            new.insert(i, any_block())
    if not any(f.kind == "lead" for f in new):
        return new, None
    first = min(i for i, f in enumerate(new) if f.kind == "lead")
    starts = [i for i, f in enumerate(new) if f.kind == "start"]
    before, after = [i for i in starts if i < first], [i for i in starts if i > first]
    # back to the transaction's START (a retry), or on to the next one, where a STOP falls into
    # it: with a target's block, whose followed STOP's owner must go on at abort_pc, mostly that
    t_led = any(f.kind == "lead" and f.owner == "b" for f in new)
    if before and (not after or rng.random() < (0.2 if t_led else 0.5)):
        abort = before[-1] if rng.random() < 0.8 else rng.choice(before)
    else:
        abort = after[0] if after else 0
    # every register is tainted at abort_pc (R2): no branch on a wire register from there on
    new = [replace(f, skip_on=None) if i >= abort else f for i, f in enumerate(new)]
    # a bus exit re-anchors at abort_pc's START, whose min must then be 0 (T5-abort): mostly so
    if abort < len(new) and new[abort].kind == "start" and new[abort].wait and rng.random() < 0.85:
        new[abort] = replace(new[abort], wait=(new[abort].wait[0], 0))
    return new, abort


def build(r: Recipe) -> Description:
    d = Description(f"rand{r.seed}", parties=PARTIES, tolerance_ppm=r.ppm)
    declared = {i: d.line(r.lines[i].name, r.lines[i].kind, owner=r.lines[i].owner,
                          idle=(r.lane.cpol if r.lane and i == r.lane.clk else r.lines[i].idle),
                          gated=r.lines[i].gated)
                for i in (r.order or range(len(r.lines)))}
    refs = [declared[i] for i in range(len(r.lines))]
    if r.crc is not None:
        d.crc(*r.crc)
    if r.bus is None:
        s = slack(r.P, r.ppm)
        lo, hi = r.win or (s, s)
        bit = d.profile("BIT", nom=r.P, min=r.P - lo, max=r.P + hi)
    elif r.bus == "select":
        d.bus("select", refs[next(i for i, ln in enumerate(r.lines) if ln.name == "cs")])
    else:
        d.bus(r.bus, refs[r.lane.data], refs[r.lane.clk])
    codecs = [d.lane(f"C{k}", refs[c.data], nrzi=c.nrzi, stuff_n=c.stuff_n, d2_comp=c.d2 is not None,
                     data2=None if c.d2 is None else refs[c.d2]) for k, c in enumerate(r.codec)]
    lane = half = None
    if r.lane is not None:
        lane = d.lane("L", refs[r.lane.data], clk=refs[r.lane.clk], cpol=r.lane.cpol, cpha=r.lane.cpha,
                      ldelay=r.lane.ldelay, data2=None if r.lane.data2 is None else refs[r.lane.data2])
        half = d.profile("HALF", nom=r.H, min=0, max=INF)
    profs: dict[tuple[int, int, int], object] = {}

    def prof(nom: int, lo: int, hi: int):
        """One profile per value: the chip has NUM_PROFILES."""
        if (nom, lo, hi) not in profs:
            profs[(nom, lo, hi)] = d.profile(f"P{len(profs)}", nom=nom, min=lo, max=hi)
        return profs[(nom, lo, hi)]

    def wait_kw(f: Frame) -> dict:
        return {"prof": prof(f.wait[0], f.wait[1], INF)} if f.wait else {}

    def emit(f: Frame, i, in_block: bool = False, abort: bool = False) -> None:
        """One frame. In a lead block (the leader's exit) RAW and prep go in directly."""
        if f.skip_on is not None:
            d.br(f"after{i}", cond="nz", reg=f.skip_on)
        ab = {"abort": True} if abort or f.abort else {}
        if (f.prep or f.kind in ("raw", "halt")) and not in_block:
            with d.only(f.owner):
                steps_of(f)
        elif in_block:
            steps_of(f)
        if f.prep2:
            with d.only(r.lines[r.lane.data2].owner):
                steps_of(replace(f, kind="clocked", prep=f.prep2))
        if f.fzprep:
            with d.only(r.fz):
                for op, reg in f.fzprep:
                    getattr(d, op)(reg)
        if f.kind == "uart":
            ln = refs[f.line]
            idle = r.lines[f.line].idle
            wait = d.profile(f"W{i}", nom=f.wait[0], min=f.wait[1], max=INF) if f.wait else None
            if not f.cont:
                d.cond("fall" if idle else "rise", ln, owner=f.owner, **({"prof": wait} if wait else {}), **ab)
            if not (f.bare or f.cont):
                d.hold(ln, 1 - idle, owner=f.owner, prof=bit)
            on = ln if f.codec is None else codecs[f.codec]
            for n, src, dst in ((f.n, f.src, f.dst),) + f.more:
                d.xfer(n, on, owner=f.owner, prof=bit, src=src, dst=dst, msb_first=f.msb, check=f.check,
                       resync=f.resync)
            if not f.open:
                d.hold(ln, idle, owner=f.owner, prof=bit)
        elif f.kind == "clocked":
            d.xfer(f.n, lane, owner=f.owner, prof=half, src=f.src, dst=f.dst, msb_first=f.msb, **ab)
        elif f.kind in ("start", "stop"):
            d.cond(f.kind, owner=f.owner, **wait_kw(f), **ab)
        elif f.kind == "cond":
            d.cond(f.edge, refs[f.line], owner=f.owner, **wait_kw(f), **ab)
        elif f.kind == "hold":
            nom = f.wait[0] if f.wait else r.H   # (the shrinker drops `wait`)
            d.hold(refs[f.line], f.level, owner=f.owner, prof=prof(nom, nom, nom), **ab)
        elif f.kind == "li":
            d.li(f.dst, f.imm)
        elif f.kind == "lead":
            with d.lead(f.owner):
                d.br(f"s{i}", cond="z", reg=f.on)
                if f.on == "r7":
                    d.li("r7", 0)
                for k, g in enumerate(f.body):
                    emit(g, f"{i}_{k}", in_block=True)
                d.br("abort")
            d.label(f"s{i}")
        if f.skip_on is not None:
            d.label(f"after{i}")
            if f.kind in ("raw", "halt"):
                d.nop()  # or a next block of the same party's merges with this one, and the label is in it

    def steps_of(f: Frame) -> None:
        for p in f.prep:
            if p[0] == "li":
                d.li(p[1], p[2])
            elif p[0] == "pop":
                d.pop(p[1])
            elif p[0] == "alu":
                d.alu(p[1], p[2], p[2], p[3])
            elif p[0] in ("fz_next", "fz_tok", "fz_end"):
                getattr(d, p[0])(p[1])
            elif p[0] == "crc_reset":
                d.crc_reset()
            elif p[0] == "crc_feed":
                d.crc_feed(p[1], p[2])
            elif p[0] == "crc_get":
                d.crc_get(p[1])
            else:
                d.raw_delay(p[1])
        if f.kind == "raw" and f.level is None:
            d.raw_rel(refs[f.line])
        elif f.kind == "raw":
            d.raw_set(refs[f.line], f.level)
        elif f.kind == "halt":
            d.halt()

    for reg in WIRE_REGS:
        d.li(reg, 0)
    if r.abort is not None:
        d.abort_to("abort")
        d.li("r7", 1)   # the once flag of every lead block
    if r.loops > 1:
        d.li("r0", r.loops)
        d.label("top")
    for i, f in enumerate(r.frames):
        if i == r.abort:
            d.label("abort")
        emit(f, i, abort=i > 0 and r.frames[i - 1].kind == "lead")
    if r.abort == len(r.frames):
        d.label("abort")
    if r.loops > 1:
        d.alu("sub", "r0", "r0", 1)
        d.br("top", cond="nz", reg="r0")
    d.halt()
    return d


def expected_halts(r: Recipe) -> set[str]:
    """The parties that halt in their own block, from the recipe alone (a halt frame that its
    `skip_on` doesn't skip; halt frames come only with loops = 1)."""
    wire = {reg: 0 for reg in WIRE_REGS}
    out: set[str] = set()
    for f in r.frames:
        if f.skip_on is not None and wire[f.skip_on]:
            continue
        if f.kind == "li":
            wire[f.dst] = f.imm & MASK16
        elif f.kind == "halt":
            out.add(f.owner)
    return out


def _alu(op: str, a: int, b: int) -> int:
    """isa §4: the ALU ops on 16-bit registers."""
    return {"add": a + b, "sub": a - b, "and": a & b, "or": a | b, "xor": a ^ b,
            "shl": a << (b & 15), "shr": a >> (b & 15)}[op] & MASK16


def expected_values(r: Recipe, words: dict[str, list[int]]) -> list[int]:
    """Each XFER's value, in program order, from the recipe alone: the reference the model's
    records must match (the `value` oracle). `words` are each party's host words. With FZ, for a
    run with no fuzz unit (isa §4.6): fz.next and fz.end write 0, and src = FZ reads 0. With CRC,
    each party's unit starts from the 0 reset leaves (isa §4.4; a fresh run)."""
    wire = {reg: 0 for reg in WIRE_REGS}
    prep = {p: {reg: 0 for reg in PREP_REGS} for p in PARTIES}
    crc = {p: 0 for p in PARTIES}
    queue = {p: deque(words[p]) for p in PARTIES}
    out: list[int] = []
    for _ in range(r.loops):
        for f in r.frames:
            if f.skip_on is not None and wire[f.skip_on]:
                continue
            for op, reg in f.fzprep:
                if op != "fz_tok":
                    prep[r.fz][reg] = 0
            other = r.lines[r.lane.data2].owner if r.lane is not None and r.lane.data2 is not None else None
            two = other is not None and f.kind == "clocked"
            for who, ops in ((f.owner, f.prep), (other, f.prep2)):
                regs = prep.get(who)   # (a SHARED HOLD has no prep)
                for p in ops:
                    if p[0] == "li":
                        regs[p[1]] = p[2] & MASK16
                    elif p[0] == "pop":
                        regs[p[1]] = queue[who].popleft() & MASK16
                    elif p[0] == "alu":
                        regs[p[2]] = _alu(p[1], regs[p[2]], p[3])
                    elif p[0] in ("fz_next", "fz_end"):
                        regs[p[1]] = 0
                    elif p[0] == "crc_reset":
                        crc[who] = crc_reset_state(r.crc)
                    elif p[0] == "crc_feed":
                        crc[who] = crc_fed(r.crc, crc[who], (wire if p[1] in wire else regs)[p[1]], p[2])
                    elif p[0] == "crc_get":
                        regs[p[1]] = crc[who] ^ r.crc[3]
            if f.kind == "li":
                wire[f.dst] = f.imm & MASK16
            if f.kind not in ("uart", "clocked"):
                continue
            for n, src, dst in ((f.n, f.src, f.dst),) + f.more:
                mask = (1 << n) - 1

                def sent(who: str) -> int:
                    if src in ("zero", "fz"):
                        return 0
                    if src == "ones":
                        return mask
                    if src == "fifo":
                        return queue[who].popleft() & mask
                    return (wire if src in wire else prep[who])[src] & mask
                v = sent(f.owner)
                if two:   # dst = (v2 << n) | v1 (isa §4.3)
                    v |= sent(other) << n
                out.append(v)
                if dst in wire:
                    wire[dst] = v
    return out
