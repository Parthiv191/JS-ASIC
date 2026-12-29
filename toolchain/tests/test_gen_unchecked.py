"""emu/gen/unchecked.py: images the compiler would refuse still run on the model, as on the chip."""
import pytest

from emu.cosim import replay
from emu.gen.unchecked import unchecked_image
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
        tx = {i: [seed + j & 0xFFFF for j in range(24)] for i, s in enumerate(specs) if s.role != Role.MON}
        try:
            replay(specs, 0, tx=tx, max_ticks=200_000)
        except ValueError:
            pass
    assert seen == {"rejected", "mutated"}, f"{family}: only {seen} in 30 seeds"


def test_unchecked_images_repeat():
    """The same seed gives the same image, so a co-sim failure can be rerun."""
    for seed in range(900000, 900010):
        a, b = unchecked_image(seed, "lines"), unchecked_image(seed, "lines")
        assert (a is None) == (b is None) and (a is None or (a[1].words, a[2]) == (b[1].words, b[2]))


@pytest.mark.parametrize("family", FAMILIES)
def test_breaks_t4_agrees_with_the_compiler(family):
    """`breaks_t4` flags no image the compiler accepts."""
    from emu.gen.check import FAMILIES as GEN, compile_recipe
    from emu.gen.unchecked import breaks_t4
    for seed in range(910000, 910060):
        img, rejected = compile_recipe(GEN[family](seed))
        if rejected is None:
            assert not breaks_t4(img), f"{family} {seed}: an accepted image flagged"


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
