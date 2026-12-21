"""The CRC unit (isa §4.4): RESET, FEED ra n, GET rd, on the model and in the compiler."""
import random

import pytest

from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import Role
from emu.model.system import EngineSpec, System

from descs import diags

# name: (width, poly, init, xorout, lsb_first, check value of "123456789"), from the CRC catalogue
CATALOGUE = {
    "CRC-16/CCITT-FALSE": (16, 0x1021, 0xFFFF, 0, False, 0x29B1),
    "CRC-16/MODBUS": (16, 0x8005, 0xFFFF, 0, True, 0x4B37),
    "CRC-5/USB": (5, 0x05, 0x1F, 0x1F, True, 0x19),
    "CRC-16/USB": (16, 0x8005, 0xFFFF, 0xFFFF, True, 0xB4C8),
    "CRC-8/MAXIM": (8, 0x31, 0, 0, True, 0xA1),
    "CRC-8/SMBUS": (8, 0x07, 0, 0, False, 0xF4),
    "CRC-16/XMODEM": (16, 0x1021, 0, 0, False, 0x31C3),
    "CRC-3/GSM": (3, 0x3, 0, 0x7, False, 0x4),
}
# reflected with an init and xorout that aren't bit palindromes, unlike every reflected entry above:
# it catches a model that forgets to reflect init, or reflects xorout
ODD_REFLECTED = (16, 0x8005, 0x1234, 0x00F0, True)


def reference(chunks, width, poly, init, xorout, lsb_first):
    """The catalogue's definition, written apart from the model: an unreflected register fed one
    bit at a time; lsb_first feeds each chunk low bit first and reflects the result (refin, refout)."""
    mask = (1 << width) - 1
    reg = init
    for v, n in chunks:
        for i in (range(n) if lsb_first else reversed(range(n))):
            fb = (reg >> (width - 1) ^ v >> i) & 1
            reg = reg << 1 & mask
            if fb:
                reg ^= poly
    if lsb_first:
        reg = int(format(reg, f"0{width}b")[::-1], 2)
    return reg ^ xorout


def crc_desc(cfg, chunks, reset=True):
    d = Description("crc")
    d.line("l", owner="p0")
    d.crc(*cfg)
    if reset:
        d.crc_reset()
    for v, n in chunks:
        d.li("r1", v)
        d.crc_feed("r1", n)
    d.crc_get("r2")
    d.halt()
    return d


def run(img, **spec):
    return System([EngineSpec(img, Role.P0, **spec)]).run(20_000).engines[0]


@pytest.mark.parametrize("name", CATALOGUE)
def test_check_values(name):
    *cfg, check = CATALOGUE[name]
    et = run(compile_desc(crc_desc(cfg, [(c, 8) for c in b"123456789"])))
    assert et.halted and not et.events and et.regs[2] == check, hex(et.regs[2])


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("name", [*CATALOGUE, "odd reflected"])
def test_any_chunk_size_matches_the_bitwise_definition(name, seed):
    """FEED takes 1 to 16 bits: a random bit string cut into random chunks gives the reference's
    value, so the bit order inside a chunk and the chunk boundaries are both right."""
    cfg = ODD_REFLECTED if name == "odd reflected" else CATALOGUE[name][:5]
    rng = random.Random(seed)
    chunks = [(rng.getrandbits(n), n) for n in [rng.randint(1, 16) for _ in range(60)]]
    et = run(compile_desc(crc_desc(cfg, chunks)))
    assert et.regs[2] == reference(chunks, *cfg)


def test_feed_reads_only_the_low_n_bits():
    cfg = CATALOGUE["CRC-16/CCITT-FALSE"][:5]
    et = run(compile_desc(crc_desc(cfg, [(0xFF31, 8)])))
    assert et.regs[2] == reference([(0x31, 8)], *cfg)


def test_crc_ops_take_U_cycles():
    et = run(compile_desc(crc_desc(CATALOGUE["CRC-16/CCITT-FALSE"][:5], [(0x31, 8)])))
    assert [c for _, c in et.starts] == [2, 4, 6, 8, 10] and et.halt_cycle == 10


def test_the_state_survives_run_and_reset_clears_it():
    """isa §4.4: the state is kept across RUN like r0-r7; after reset it is 0, so a GET with no
    RESET first reads 0 ^ xorout."""
    cfg = CATALOGUE["CRC-16/USB"][:5]
    img = compile_desc(crc_desc(cfg, [], reset=False))
    assert run(img).regs[2] == 0xFFFF
    first = run(compile_desc(crc_desc(cfg, [(0x31, 8)])))
    resumed = run(compile_desc(crc_desc(cfg, [(0x32, 8)], reset=False)), crc=first.crc)
    assert resumed.regs[2] == reference([(0x31, 8), (0x32, 8)], *cfg)


def test_each_engine_has_its_own_state():
    cfg = CATALOGUE["CRC-16/MODBUS"][:5]
    d = Description("two")
    d.line("l", owner="p0")
    d.crc(*cfg)
    d.crc_reset()
    d.crc_feed("r1", 8)
    d.crc_get("r2")
    d.halt()
    img = compile_desc(d)
    t = System([EngineSpec(img, Role.P0, regs=(0, 0x31) + (0,) * 6),
                EngineSpec(img, Role.P1, regs=(0, 0x32) + (0,) * 6)]).run(1000)
    assert [e.regs[2] for e in t.engines] == [reference([(v, 8)], *cfg) for v in (0x31, 0x32)]


def test_without_the_unit_crc_is_illegal():
    et = run(compile_desc(crc_desc(CATALOGUE["CRC-16/CCITT-FALSE"][:5], [])), crc_unit=False)
    assert [(e.kind, e.pc) for e in et.events] == [("ILLEGAL", 0)] and et.halted


# ---- compiler ------------------------------------------------------------------------
def branch_on_crc(fill, reset=True):
    d = Description("r2")
    d.line("l", owner="p0")
    if reset:
        d.crc_reset()
    fill(d)
    d.crc_get("r3")
    d.br("end", cond="z", reg="r3")
    d.label("end")
    d.halt()
    return d


def r2(d):
    return [m for rule, m in diags(d) if rule == "R2-branch"]


def test_r2_a_clean_feed_keeps_the_state_clean():
    assert r2(branch_on_crc(lambda d: (d.li("r1", 7), d.crc_feed("r1", 4)))) == []


@pytest.mark.parametrize("fill,reset", [
    (lambda d: (d.pop("r1"), d.crc_feed("r1")), True),      # a tainted register taints the state
    (lambda d: (d.li("r1", 7), d.crc_feed("r1")), False),   # the state at entry is tainted (kept across RUN)
], ids=["fed a popped value", "no RESET"])
def test_r2_a_tainted_state_taints_get(fill, reset):
    assert [m.split(": ", 1)[1] for m in r2(branch_on_crc(fill, reset))] == [
        "branch on r3, whose value can differ between roles"]


def test_r2_reset_cleans_a_tainted_state():
    def fill(d):
        d.pop("r1")
        d.crc_feed("r1")
        d.crc_reset()
    assert r2(branch_on_crc(fill)) == []


@pytest.mark.parametrize("cfg", [(0, 1, 0, 0), (17, 1, 0, 0), (5, 0x25, 0, 0), (5, 5, 0x20, 0), (8, 7, 0, 0x100)])
def test_a_bad_config_is_s_flags(cfg):
    d = crc_desc(cfg + (False,), [])
    assert any(rule == "S-flags" and "CRC config" in m for rule, m in diags(d))


@pytest.mark.parametrize("n", [0, 17])
def test_feed_takes_1_to_16_bits(n):
    d = crc_desc(CATALOGUE["CRC-16/CCITT-FALSE"][:5], [(0, n)])
    assert diags(d) == [("S-range", f"crc_feed {n} bits not in 1..16")]
