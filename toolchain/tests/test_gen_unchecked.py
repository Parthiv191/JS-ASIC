"""emu/gen/unchecked.py: images the compiler would refuse still run on the model, as on the chip."""
import pytest

from emu.cosim import replay
from emu.gen.unchecked import unchecked_image, unreplayable
from emu.isa import Role, decode, reserved
from emu.model.system import EngineSpec

FAMILIES = ("lines", "codec", "spi", "crc", "i2c")


@pytest.mark.parametrize("family", FAMILIES)
def test_no_unchecked_image_crashes_the_model(family):
    """Every word isa.md defines runs on the model whatever the compiler would say: a run may fail
    to replay (contention, or it never settles: ValueError), and nothing else may go wrong."""
    seen = set()
    for seed in range(900000, 900030):
        u = unchecked_image(seed, family)
        if u is None:
            continue
        r, img, how = u
        seen.add(how.split(":")[0])
        assert not any(reserved(decode(w)) for w in img.words), how
        role = (Role.P0, Role.P1, Role.MON)[seed % 3]
        specs = [EngineSpec(img, role)] + [EngineSpec(img, x) for x in Role if x != role]
        tx = {i: [seed + j & 0xFFFF for j in range(4 if i == 0 else 24)] for i, s in enumerate(specs) if s.role != Role.MON}
        try:
            replay(specs, 0, tx=tx, max_ticks=200_000)
        except ValueError as e:
            assert unreplayable(e), f"{family} {seed} ({how}): {e}"
    assert seen == {"rejected", "mutated"}, f"{family}: only {seen} in 30 seeds"


def test_unchecked_images_repeat():
    """The same seed gives the same image, so a co-sim failure can be rerun."""
    for seed in range(900000, 900010):
        a, b = unchecked_image(seed, "lines"), unchecked_image(seed, "lines")
        assert (a is None) == (b is None) and (a is None or (a[1].words, a[2]) == (b[1].words, b[2]))


def _t4(img) -> bool:
    """T4-profile's static checks as analysis.py makes them, on the compiler's own view of each step
    (`_steps`: the lane, whether it is clocked, its stretch and ldelay)."""
    from types import SimpleNamespace
    from emu.analysis import _steps
    from emu.isa import EDGE_LAT as E, INF, Op
    for s in _steps(SimpleNamespace(image=img, instrs=[decode(w) for w in img.words])).values():
        p = s.prof
        if not 0 <= p.min <= p.nom <= p.max <= INF or s.op in (Op.HOLD, Op.XFER) and p.nom < 1:
            return True
        if s.clocked and (p.nom < 2 or s.ldelay and s.ldelay > p.nom - E - 2) or s.stretch and p.nom < E + 2:
            return True
    return False


@pytest.mark.parametrize("family", FAMILIES)
def test_breaks_t4_agrees_with_the_compiler(family):
    """`breaks_t4` against the compiler's T4-profile checks, both ways: on accepted images, and on
    each of them with one timed step moved to each profile in turn."""
    from dataclasses import replace
    from emu.gen.check import FAMILIES as GEN, compile_recipe
    from emu.gen.unchecked import breaks_t4
    from emu.isa import T_OPS, encode
    flagged = 0
    for seed in range(910000, 910020):
        img, rejected = compile_recipe(GEN[family](seed))
        if rejected is not None:
            continue
        assert not breaks_t4(img) and not _t4(img), f"{family} {seed}"
        for k, w in enumerate(img.words):
            i = decode(w)
            if i.op not in T_OPS:
                continue
            for j in range(len(img.profiles)):
                m = replace(img, words=img.words[:k] + [encode(replace(i, prof=j))] + img.words[k + 1:])
                assert breaks_t4(m) == _t4(m), f"{family} {seed}: pc {k} on profile {j}"
                flagged += breaks_t4(m)
    assert flagged, f"{family}: no case broke T4-profile"


def test_a_clocked_half_period_of_0_is_left_out():
    """The case co-sim found (12-29): the lines recipe 653503 with its clocked XFER moved to the
    IDLE profile (nom 0) gave TB 0 on the RTL and 12 on the model. isa §6 leaves such a step's
    timing undefined, so it is no longer drawn."""
    from dataclasses import replace
    from emu.gen.check import FAMILIES as GEN, compile_recipe
    from emu.gen.unchecked import breaks_t4
    from emu.isa import encode
    img, _ = compile_recipe(GEN["lines"](653503))
    words = list(img.words)
    words[5] = encode(replace(decode(words[5]), prof=0))
    assert decode(words[5]).op.name == "XFER" and img.profiles[0].nom == 0
    assert breaks_t4(replace(img, words=words)) and unchecked_image(653503, "lines") is None
