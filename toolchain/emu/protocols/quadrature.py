"""Quadrature: an incremental rotary encoder's A/B outputs read by a microcontroller's decoder.

A and B are push-pull lines, owned by the encoder, idle low (phase 0), or with `idle=1` high
(phase 2). The encoder moves them through the Gray sequence one step at a time, exactly one line
changing per step, A leading B forward:

| phase | 0 | 1 | 2 | 3 |
|---|---|---|---|---|
| B A | 0 0 | 0 1 | 1 1 | 1 0 |

Forward is phase 0 → 1 → 2 → 3 → 0, backward the reverse. A decoder counting every edge of both
lines (x4 decoding) adds 1 for a forward step and takes 1 for a backward one; a look that finds
both lines changed (from phase 0 to 2, say) is an illegal transition: a step went by unseen,
because the encoder outran the decoder, and its direction is unknown (Wikipedia, "Incremental
encoder": quadrature outputs, x4 decoding and the state table). The steps come `step_cycles`
apart, a build parameter: there is no standard rate, it is the shaft's speed. The default, a
step every 100 µs (4000 cycles at 40 MHz), is a 1000-line (4000 counts a turn) encoder at 150 rpm.

Word formats (16-bit):
- The encoder's host pushes moves: a signed step count (two's complement; −1 is 0xFFFF), forward
  if positive. The encoder makes the steps `step_cycles` apart, then keeps both lines still at
  least `gap_cycles` before the next move. A 0 word makes no move (and no push).
- The counter and a monitor push the position after each move, once the lines have been still
  `idle_cycles`: bits 14–0 the position, counted from 0 at RUN, as a 15-bit two's-complement
  count that wraps (sign-extend bit 14 for a signed value), and `ERR` (0x8000) if the move had an
  illegal transition. So with the encoder's moves m1, m2, … they push m1, m1 + m2, … (mod 2^15).
  A 16-bit position would leave no room for the flag in one word, and two words a move would
  halve the moves one RX FIFO holds. So a single move of 16384 steps or more (or −32768, which
  pushes the same word as no move) can't be told from two consecutive pushes: a host working out
  the moves from the positions should keep each within ±16383.

**At RUN.** Before RUN every pin is an input, so where A and B are pulled up (a board's
pull-ups, or LOOPBACK) the idle-low lines read 1 (phase 2) until the encoder's start-up drive
(isa §2) puts both low at once: 11 → 00, an illegal transition on the wire. The receivers don't
see it (their first look comes 8 cycles into the run, and they count from the phase they find),
but an outside decoder watching from before RUN does: start it after RUN, leave A and B without
pull-ups (the Tiny Tapeout pads have none, architecture §8), or build with `idle=1`, whose lines
rest high, so the start-up drive makes no edge.

**Waiting for an edge on either of two lines.** A COND or HOLD watches one line (isa §4.2) and
`WAIT_ANY` has no v1 hardware (isa §3), so, as Wiegand's receivers do, the counter and a monitor
poll in their own role block with `RAW JPIN` (R2-branch) around loops of untimed instructions,
`U` (2) cycles each. The phase lives in the program counter: one block of code per phase, each
JPIN comparing a line with its level in that phase. Per phase:

| code | instructions | does |
|---|---|---|
| entry | JPIN A, JPIN B, LI r5 | looks at both lines at once, then starts the idle count |
| idle count | JPIN A, JPIN B, SUB r5, BR NZ | looks at each line every 8 cycles (`look`) |
| push | LI, AND, OR, PUSH, LI | the lines still `idle_cycles`: pushes the position and ERR |
| wait | JPIN A, JPIN B, BR | no count until the next edge |
| X's handler | JPIN Y, ALU ±1, LI r6 ±2, BR | an edge on X: Y changed too is illegal; else counts the step and enters the next phase |
| illegal | ALU r4 += r6, LI r7 ERR, BR | both lines changed: 2 steps the last step's way (r6; forward before any step since RUN), so a shaft turning one way keeps its count right, and enters the opposite phase |

The idle count is 16 bits, so an `idle_cycles` past 8 × 65535 (13.1 ms) adds a RAW DELAY to its
loop (`idle_delay`), and `look` grows by as much. No timed step is followed: a polling engine is
never idle, so a run never goes quiescent and runs to its tick limit (`SPEC.run_ticks` and
`SPEC.quick` give the shared tests a short run). The direction is a register, not code: 8 blocks
(phase × direction) would save the handler's LI, but the compiler's timing check walks every
simple path through untimed code (`analysis.gaps`, whose path cap counts only paths that reach a
timed step), and with 8 blocks that walk ran for minutes; with one entry per phase a path passes
each phase once, and the image compiles in under a second.

**The fastest steps.** Two edges closer than the poll can follow fall between two looks at the
lines. Counted in a receiver's cycles: a handler looks at the other line 2 cycles after the edge
was seen, and the next phase's entry looks at A 10 and B 12 cycles after it; in the idle count
each line is looked at every `look` (8) cycles. An edge seen at a look came after the look
before it on its line, so steps one way (A, B, A, … or back) are each seen alone, and none in a
handler's check, when they are at least `need() = max(look + 2, ⌈(look + 14) / 2⌉)` cycles
apart: 11 at `look` = 8. With reversals any two edges, the same line's included, must be
`need(reversals=True) = max(look, 10) + 2` apart: 12, as B's look in a handler and its look in
the entry are 10 apart. `build` takes `step_cycles ≥ min_step()`, the encoder's steps going one
way within a move: the smallest even count that is at least `need()` of a receiver's cycles on a
clock 2·d slower than the encoder's: 12 at 2% and at 0. Below it a receiver flags ERR on some
steps and, with three edges between two looks at a line, misses two steps and counts the third
the wrong way (a count 4 off, no ERR).

**The encoder** sends from its own role block: RAW SET on the line that changes, then exact
waits (RAW DELAY, a counted loop of them for long ones), a SUB of the steps left and its branch:
one unrolled 4-step cycle for each direction, entered at the phase the last move left, so the
steps are exactly `step_cycles` (rounded up to even, at least 6) apart on its clock. HOLDs (the
encoder owns both lines) would buy nothing: a timed step in a role block must be in a lead block
(R3-timed-in-role), whose exit is a followed timed step (R3-lead) that the polling receivers
never reach, and the SUB and branch would still sit between the HOLDs.

Limits:
- Steps one way at least `need()` receiver cycles apart, any two edges `need(reversals=True)`,
  and the lines still at least `gap_cycles` (`resync_gap`) between moves: a move that starts as
  a receiver's idle count runs out may be pushed with the last one, and its first two edges may
  fall in the push (the last idle-count looks and the wait's first are 18 + `idle_delay` cycles
  apart) and read as an illegal step. There's no glitch filter: a pulse a look sees counts as a
  step and its return (net 0), one it misses not at all.
- An illegal transition is counted the last step's way (forward before any step since RUN),
  right only if the shaft kept turning that way: at a reversal the count is 4 off, with ERR.
  Three or more edges between two looks at a line aren't flagged (above).
- No index (Z) line: a third line in every poll would lengthen `look` and the shortest step for
  every user. A host that needs the index can watch Z with another image.
- The receivers log no events (TIMEOUT and the like are a timed step's, isa §4.1). A receiver
  started mid-move counts from the phase it finds, from 0.
- `idle_cycles` must outlast a step at the tolerance; a move is at most 32767 steps forward or
  32768 back.
"""
from __future__ import annotations

import itertools
import math

from ..desc import Description
from ..isa import U
from . import ProtocolSpec

ERR = 0x8000
CHUNK = 4094            # the longest RAW DELAY that is a multiple of U
SPIN = 4092             # the RAW DELAY in a counted wait's loop: with its ALU and BR, 4096 a turn
LEVELS = ((0, 0), (1, 0), (1, 1), (0, 1))   # (A, B) in phases 0-3
TURN = 4 * U            # the idle count's loop: JPIN, JPIN, SUB, BR
ENTRY_B = 5 * U         # from a handler's look at B to the next phase's entry's
GUARD = 40              # a receiver's cycles from an edge to its first look at the idle count,
                        # and from the count running out to its first look after the push


def even_up(n: int) -> int:
    return n + (n & 1)


def idle_delay(idle_cycles: int) -> int:
    """The RAW DELAY in the idle count's loop, so that 65535 turns cover `idle_cycles`."""
    per = -(-idle_cycles // 0xFFFF)
    return 0 if per <= TURN else even_up(per - TURN)


def look(idle_cycles: int) -> int:
    """The most cycles between two looks at a line in the idle count's loop: its turn."""
    return TURN + idle_delay(idle_cycles)


def turns(idle_cycles: int) -> int:
    return max(1, -(-idle_cycles // look(idle_cycles)))


def need(idle_cycles: int = 40000, reversals: bool = False) -> int:
    """The fewest of a receiver's cycles between two edges for it to see each alone (above): for
    steps one way, as the encoder makes them in a move, or for any edges, reversals included."""
    lk = look(idle_cycles)
    if reversals:
        return max(lk, ENTRY_B) + 2
    return max(lk + 2, -(-(lk + 14) // 2))


def min_step(idle_cycles: int = 40000, tolerance_ppm: int = 20000) -> int:
    """The shortest `step_cycles` (even) that is at least `need()` of a receiver's cycles on a
    clock 2·d slower than the encoder's."""
    s = 6
    while s * (1_000_000 - 2 * tolerance_ppm) // 1_000_000 < need(idle_cycles):
        s += 2
    return s


def resync_gap(idle_cycles: int, tolerance_ppm: int = 20000) -> int:
    """The shortest `gap_cycles`: the lines still long enough for a receiver up to 2·d slower than
    the encoder to see the last edge, count out `idle_cycles` and push before the next move."""
    t = (turns(idle_cycles) + 1) * look(idle_cycles) + 2 * GUARD
    return even_up(math.ceil(t / (1 - 2 * tolerance_ppm / 1e6)) + 2)


def to_word(steps: int) -> int:
    """A move's host word."""
    if not -0x8000 <= steps <= 0x7FFF:
        raise ValueError(f"a move is -32768..32767 steps, not {steps}")
    return steps & 0xFFFF


def build(step_cycles: int = 4000, idle_cycles: int = 40000, gap_cycles: int | None = None,
          idle: int = 0, tolerance_ppm: int = 20000) -> Description:
    """`step_cycles`: the encoder's time between steps (rounded up to even). `idle_cycles`: a
    receiver pushes the position once the lines have been still that long (1 ms by default).
    `gap_cycles`: the encoder keeps the lines still at least that long between moves; None is
    `resync_gap()`, the least allowed. `idle`: the lines' level at rest before RUN and at the
    start, both 0 (phase 0) or both 1 (phase 2)."""
    if idle not in (0, 1):
        raise ValueError(f"idle {idle}: 0 or 1")
    S = even_up(step_cycles)
    least_step = min_step(idle_cycles, tolerance_ppm)
    if S < least_step:
        raise ValueError(f"step_cycles {step_cycles}: the receivers look at each line every {look(idle_cycles)} "
                         f"cycles, so steps must be at least {least_step} apart at the tolerance")
    D = idle_delay(idle_cycles)
    T = look(idle_cycles)
    n = turns(idle_cycles)                               # at most 65535 (idle_delay)
    if n * T < math.ceil(S / (1 - 2 * tolerance_ppm / 1e6)) + T + GUARD:
        raise ValueError(f"idle_cycles {idle_cycles}: a receiver would push between two steps; "
                         f"it must outlast step_cycles {S} at the tolerance")
    least = resync_gap(idle_cycles, tolerance_ppm)
    if gap_cycles is None:
        gap_cycles = least
    if gap_cycles < least:
        raise ValueError(f"gap_cycles {gap_cycles}: a receiver would not push before the next move; "
                         f"use at least {least}")

    desc = Description("quadrature", parties=("enc", "ctr"), tolerance_ppm=tolerance_ppm)
    a = desc.line("a", "pp", owner="enc", idle=idle)
    b = desc.line("b", "pp", owner="enc", idle=idle)
    line = {"a": a, "b": b}
    names = itertools.count()

    def wait(n: int, reg: str) -> None:
        """Exactly n cycles (n even): RAW DELAYs, or a counted loop of them on `reg`."""
        if n > 4 * CHUNK:
            k = (n - U) // (SPIN + 2 * U)
            desc.li(reg, k)
            lbl = f"wait{next(names)}"
            desc.label(lbl)
            desc.raw_delay(SPIN)
            desc.alu("sub", reg, reg, 1)
            desc.br(lbl, "nz", reg)
            n -= U + k * (SPIN + 2 * U)
        while n > 0:
            desc.raw_delay(min(CHUNK, n))
            n -= min(CHUNK, n)

    desc.label("top")
    # ---- the encoder: r0 the phase between moves, r1 the steps left, r2 scratch, r5 the waits
    with desc.only("enc"):
        desc.li("r0", 2 * idle)                         # the phase the lines start in
        desc.label("move")
        desc.pop("r1")
        desc.br("move", "z", "r1")
        desc.alu("shr", "r2", "r1", 15)
        desc.br("back", "nz", "r2")

        def dispatch(prefix: str) -> None:
            """Branch on r0 to prefix0..prefix3."""
            hi = f"{prefix}hi"
            desc.alu("and", "r2", "r0", 2)
            desc.br(hi, "nz", "r2")
            desc.alu("and", "r2", "r0", 1)
            desc.br(f"{prefix}1", "nz", "r2")
            desc.br(f"{prefix}0")
            desc.label(hi)
            desc.alu("and", "r2", "r0", 1)
            desc.br(f"{prefix}3", "nz", "r2")
            desc.br(f"{prefix}2")

        dispatch("f")
        desc.label("back")
        desc.li("r2", 0)
        desc.alu("sub", "r1", "r2", "r1")                # the step count: -r1
        dispatch("b")
        # one cycle each way: SET (the step), the wait, SUB, BR: S cycles from SET to SET
        w = S - 3 * U
        for direction, order in (("f", (0, 1, 2, 3)), ("b", (1, 0, 3, 2))):
            step = 1 if direction == "f" else -1
            for j, p in enumerate(order):
                q = (p + step) % 4
                desc.label(f"{direction}{p}")
                (la, lb), (na, nb) = LEVELS[p], LEVELS[q]
                desc.raw_set(a if la != na else b, na if la != na else nb)
                wait(w, "r5")
                desc.alu("sub", "r1", "r1", 1)
                if j < 3:
                    desc.br(f"d{q}", "z", "r1")
                else:
                    desc.br(f"{direction}{order[0]}", "nz", "r1")   # else falls through to d{q}
                    desc.label(f"d{q}")
                    desc.li("r0", q)
                    desc.br("still")
        desc.label("d2")
        desc.li("r0", 2)
        desc.br("still")
        desc.label("d3")
        desc.li("r0", 3)
        desc.label("still")
        # the lines are still from the last SET: S to here, then 2 + the wait + the next move's
        # BR, POP, BR, SHR, BR and dispatch (8 at the least)
        wait(max(0, even_up(gap_cycles - S - 10 * U)), "r5")
        desc.br("move")
    # ---- the counter and a monitor: r4 the position, r6 the last step's direction (+2 or -2),
    # r7 ERR, r5 the idle count, r3 the word pushed
    with desc.only("ctr", "mon"):
        desc.li("r4", 0)
        desc.li("r6", 2)
        desc.li("r7", 0)
        desc.raw_jpin(a, 1, "init_a1")
        desc.raw_jpin(b, 1, "i3")
        desc.br("i0")
        desc.label("init_a1")
        desc.raw_jpin(b, 1, "i2")
        desc.br("i1")
        for q in range(4):
            lv = dict(zip("ab", LEVELS[q]))

            def jpin(name: str, target: str) -> None:
                """Jump to target if line `name` has left its level in phase q."""
                desc.raw_jpin(line[name], 1 - lv[name], target)

            desc.label(f"e{q}")                          # entered after a step: the idle count
            jpin("a", f"ha{q}")
            jpin("b", f"hb{q}")
            desc.li("r5", n)
            desc.label(f"l{q}")
            jpin("a", f"ha{q}")
            jpin("b", f"hb{q}")
            wait(D, "r3")
            desc.alu("sub", "r5", "r5", 1)
            desc.br(f"l{q}", "nz", "r5")
            desc.li("r3", 0x7FFF)                        # still for idle_cycles: push
            desc.alu("and", "r3", "r3", "r4")
            desc.alu("or", "r3", "r3", "r7")
            desc.push("r3")
            desc.li("r7", 0)
            desc.label(f"i{q}")                          # no count until the next edge
            jpin("a", f"ha{q}")
            jpin("b", f"hb{q}")
            desc.br(f"i{q}")
            for X, Y in (("a", "b"), ("b", "a")):
                nq = q ^ 1 if X == "a" else 3 - q
                fwd = (q + 1) % 4 == nq
                desc.label(f"h{X}{q}")
                jpin(Y, f"x{q}")                         # Y changed too: an illegal transition
                desc.alu("add" if fwd else "sub", "r4", "r4", 1)
                desc.li("r6", 2 if fwd else 0xFFFE)
                desc.br(f"e{nq}")
            desc.label(f"x{q}")                          # both lines: 2 steps the last step's way
            desc.alu("add", "r4", "r4", "r6")
            desc.li("r7", ERR)
            desc.br(f"e{q ^ 2}")
    desc.br("top")
    return desc


def payload(rng, n: int, **_) -> dict[str, list[int]]:
    return {"enc": [to_word(rng.choice((-1, 1)) * rng.randrange(1, 12)) for _ in range(n)], "ctr": []}


SPEC = ProtocolSpec(
    name="quadrature",
    build=build,
    # a step every 100 µs (4000 counts a turn at 150 rpm), pushed after 1 ms still
    defaults=dict(step_cycles=4000, idle_cycles=40000, gap_cycles=None, idle=0, tolerance_ppm=20000),
    space=dict(step_cycles=[12, 4000], idle_cycles=[8000, 524280], idle=[0, 1],
               gap_cycles=[None], tolerance_ppm=[0, 20000]),
    payload=payload,
    # the receivers poll, so a run never goes quiescent: two short moves at a short step
    quick=dict(step_cycles=40, idle_cycles=400),
    run_ticks=40_000,
)
