"""Random images the compiler would refuse, for co-sim (verification.md layer 4).

Every other random program passes the compiler first, so model and RTL are only ever compared on
the legal set. A raw image (`emu/usb_device.py`) or a program with a timing slip still runs on the
chip, and isa.md defines what each word does whatever the compiler would say. Two sources:

- `rejected`: a recipe the compiler refuses on a timing or level rule, built with those checks off.
- `mutated`: an accepted recipe's image with 1 to 3 words changed: a timed step's owner, profile or
  a flag (an XFER's CHK, RESYNC or ABORT; a COND's or HOLD's ABORT), an untimed word made a RAW
  SET or REL, or two timed steps swapped.

No reserved encoding is drawn (ILLEGAL has its own tests), and no step that breaks T4-profile's
static bounds (`breaks_t4`): such a step's timing is undefined (isa §6 T4-profile), and the model and the chip
differ there (a clocked XFER of half period 0, 12-29)."""
from __future__ import annotations

import random
from dataclasses import replace

from ..compiler import CompileError, compile_desc
from ..isa import EDGE_LAT, F_ABORT, F_CHK, F_RESYNC, T_OPS, Instr, Op, Owner, RawOp, decode, encode, reserved
from .check import FAMILIES, compile_recipe
from .randdesc import build

KINDS = ("owner", "prof", "flags", "raw", "swap")


def mutate(words: list[int], nlines: int, nprof: int, rng: random.Random) -> tuple[list[int] | None, list[str]]:
    """1 to 3 changes to `words`, and their kinds; None when one made a reserved encoding."""
    ins = [decode(w) for w in words]
    done = []
    for _ in range(rng.randint(1, 3)):
        kind = rng.choice(KINDS)
        timed = [k for k, i in enumerate(ins) if i.op in T_OPS]
        plain = [k for k, i in enumerate(ins) if i.op in (Op.LI, Op.ALU, Op.NOP, Op.MARK)]
        if kind in ("owner", "prof", "flags") and timed:
            k = rng.choice(timed)
            i = ins[k]
            if kind == "owner":
                i = replace(i, owner=rng.choice([o for o in (Owner.P0, Owner.P1, Owner.SHARED) if o != i.owner]))
            elif kind == "prof":
                i = replace(i, prof=rng.randrange(nprof))
            else:
                i = replace(i, flags=i.flags ^ rng.choice((F_CHK, F_RESYNC, F_ABORT) if i.op == Op.XFER else (F_ABORT,)))   # COND and HOLD read only ABORT
            ins[k] = i
        elif kind == "raw" and plain:
            op = rng.choice((RawOp.SET, RawOp.REL))
            ins[rng.choice(plain)] = Instr(Op.RAW, ra=rng.randrange(nlines), sub=op,
                                           operand=rng.randrange(2) if op == RawOp.SET else 0)
        elif kind == "swap" and len(timed) > 1:
            k = rng.randrange(len(timed) - 1)
            a, b = timed[k], timed[k + 1]
            ins[a], ins[b] = ins[b], ins[a]
        else:
            continue
        done.append(kind)
    if any(reserved(i) for i in ins):
        return None, done
    return [encode(i) for i in ins], done


def breaks_t4(img) -> bool:
    """Whether a timed step breaks T4-profile's static bounds, as analysis.py checks them: a profile
    out of order (any timed step), `nom` < 1 (HOLD, XFER), and on a clocked lane a half period < 2,
    a stretch lane's H < EDGE_LAT + 2, or an `ldelay` > H - EDGE_LAT - 2."""
    for w in img.words:
        i = decode(w)
        if i.op not in T_OPS:
            continue
        p = img.profiles[i.prof]
        if not 0 <= p.min <= p.nom <= p.max:
            return True
        if i.op == Op.COND:
            continue
        if p.nom < 1:
            return True
        lane = img.lanes[i.line] if i.op == Op.XFER else None
        if lane is not None and lane.clk is not None and (
                p.nom < 2 or lane.stretch and p.nom < EDGE_LAT + 2 or lane.ldelay and lane.ldelay > p.nom - EDGE_LAT - 2):
            return True
    return False


def unreplayable(e: ValueError) -> bool:
    """Whether `emu.cosim.replay` refused the run for what an unchecked image may do (contention, or a
    run that never settles), not for a harness limit or a model event the trace port can't show."""
    return str(e).startswith(("push-pull contention in the model run", "the model run didn't settle"))


def unchecked_image(seed: int, family: str = "lines"):
    """(recipe, image, how) for `seed`, or None: `how` is "rejected: <rules>" or "mutated: <kinds>".
    An image identical to the accepted one is None too."""
    r = FAMILIES[family](seed)
    img, rejected = compile_recipe(r)
    if rejected is not None:
        if rejected.verdict != "rejected":
            return None
        try:
            img = compile_desc(build(r), check_levels=False, check_timing=False)
        except CompileError:
            return None      # R3-lead, which the switches don't cover
        return None if breaks_t4(img) else (r, img, "rejected: " + " ".join(rejected.rules))
    words, kinds = mutate(img.words, len(img.lines), len(img.profiles), random.Random(seed))
    if words is None or words == img.words:
        return None
    img = replace(img, words=words)
    return None if breaks_t4(img) else (r, img, "mutated: " + " ".join(kinds))
