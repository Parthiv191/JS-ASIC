"""The fuzz unit over the host port, for co-sim runs with it on (architecture §4's 0x4000 registers,
column 2's layout): set it up before RUN, and compare what it holds after the run with the model's
`FuzzUnit`. The same reads as test/test_fuzz.py's, for 32 slots; importing that file here would
register its tests in this run."""
from __future__ import annotations

import random

from chip import COL2
from emu.fuzz.unit import ENERGY_MAX, SLOT_BYTES, FuzzConfig, FuzzUnit

FZ = 0x4000
FZ_CTRL, FZ_STATUS, FZ_LEN, FZ_MODE, LFSR_SEED = 0x00, 0x01, 0x02, 0x03, 0x04
FINDINGS_COUNT, MASK, FINDING, STAGE_SEL, STAGE_DATA, SLOT_SEL, SLOT_META = 0x06, 0x08, 0x0C, 0x14, 0x15, 0x16, 0x18
ST_BUSY, ST_READY, ST_LOST, ST_ARMED = 1, 2, 4, 8
NSLOTS = 32
K_BASE, LP_BASE, BM_BASE = 0x110, 0x120, 0x180   # column 2 words (architecture §4)
KIND = {"new": 1, "hang": 2, "hang not saved": 3}


def draw(seed: int) -> tuple[FuzzConfig, dict]:
    """A random configuration and 1-3 seed slots: (data, energy, pinned) by slot."""
    rng = random.Random(seed)
    cfg = FuzzConfig(seed=rng.randint(1, 0xFFFF), length=rng.randint(1, SLOT_BYTES),
                     length_mode=rng.choice(("fixed", "wire")), mask=rng.getrandbits(32) | 1, bitmap_bits=4096)
    seeds = {}
    for slot in rng.sample(range(NSLOTS), rng.randint(1, 3)):
        data = bytes(rng.randrange(256) for _ in range(rng.randint(1, SLOT_BYTES)))
        seeds[slot] = (data, rng.randint(1, ENERGY_MAX), rng.random() < 0.3)
    return cfg, seeds


def model_unit(cfg: FuzzConfig, seeds: dict) -> FuzzUnit:
    unit = FuzzUnit(cfg)
    for slot, (data, energy, pinned) in seeds.items():
        unit.load(slot, data, energy, pinned)
    return unit


async def fz_read(host, off, n=1):
    return await host.read(FZ + off, n)


async def wait_idle(host):
    for _ in range(100):
        if not (await fz_read(host, FZ_STATUS))[0] & ST_BUSY:
            return
    raise AssertionError("the fuzz unit stays busy")


async def setup(host, cfg: FuzzConfig, seeds: dict) -> None:
    """FZ_CTRL.clear, the config registers, and the seed slots (raw data, then SLOT_META)."""
    await host.write(FZ + FZ_CTRL, [1])
    for _ in range(100):
        if (await fz_read(host, FZ_STATUS))[0] & ST_READY:
            break
    else:
        raise AssertionError("FZ_STATUS.ready never set")
    await host.write(FZ + FZ_LEN, [cfg.length])
    await host.write(FZ + FZ_MODE, [(cfg.length_mode == "wire") | ((cfg.bitmap_bits // 1024).bit_length() - 1) << 1])
    await host.write(FZ + LFSR_SEED, [cfg.seed & 0xFF, cfg.seed >> 8])
    await host.write(FZ + MASK, list(cfg.mask.to_bytes(4, "little")))
    for slot, (data, energy, pinned) in seeds.items():
        buf = bytes(data) + bytes(SLOT_BYTES - len(data))
        await host.write_words(COL2 + 4 * 8 * slot, [int.from_bytes(buf[4 * i:4 * i + 4], "little") for i in range(8)])
        await host.write(FZ + SLOT_SEL, [slot])
        await host.write(FZ + SLOT_META, [len(data), energy | pinned << 4])
        await wait_idle(host)


async def rtl_findings(host):
    """FINDINGS_COUNT and the log, oldest first: FINDING[k] holds the entries numbered k mod 2."""
    b = await fz_read(host, FINDINGS_COUNT, 2)
    n = b[0] | b[1] << 8
    b = await fz_read(host, FINDING, 8)
    log = []
    for i in range(2):
        w = int.from_bytes(bytes(b[4 * i:4 * i + 4]), "little")
        log.append((w >> 24 & 3, w >> 16 & 0x3F, w & 0xFFFF))
    log = log if n % 2 == 0 else log[::-1]
    return n, [e if k >= 2 - min(n, 2) else (0, 0, 0) for k, e in enumerate(log)]


def model_findings(unit: FuzzUnit):
    log = [(KIND[f.kind], 0x3F if f.slot is None else f.slot, f.iteration & 0xFFFF) for f in unit.log]
    return unit.findings_count & 0xFFFF, [(0, 0, 0)] * (2 - len(log)) + log


async def rtl_corpus(host):
    """[(length, energy, pinned, data)] per slot, from K, LP and the buffers in column 2."""
    kb = bytes(await host.read(COL2 + 4 * K_BASE, NSLOTS))
    lp = bytes(await host.read(COL2 + 4 * LP_BASE, 2 * NSLOTS))
    out = []
    for k in range(NSLOTS):
        key, ln, phys = kb[k], lp[2 * k] & 0x3F, lp[2 * k + 1] & 0x3F
        data = bytes(await host.read(COL2 + 4 * 8 * phys, ln)) if ln else b""
        out.append((ln, key & 0xF, bool(key & 0x10), data))
    return out


def model_corpus(unit: FuzzUnit):
    return [(unit.length[k], unit.energy[k], unit.pinned[k], bytes(unit.data[k][:unit.length[k]]))
            for k in range(NSLOTS)]


async def rtl_staged(host, n):
    out = []
    for i in range(n):
        await host.write(FZ + STAGE_SEL, [i])
        out += await fz_read(host, STAGE_DATA)
    return bytes(out)


async def compare(dut, host, unit: FuzzUnit, gates: bool) -> list[str]:
    """What differs between the RTL's unit and the model's after a run: the findings, FZ_STATUS's
    armed and token_lost, the staged message (once a fz.next has staged one: before that staging
    holds column 2's power-up contents), the corpus and the bitmap over the host port; and at RTL
    the LFSR and the fingerprint by hierarchy."""
    await wait_idle(host)
    bad = []
    got, want = await rtl_findings(host), model_findings(unit)
    if got != want:
        bad.append(f"findings {got}, model {want}")
    st = (await fz_read(host, FZ_STATUS))[0]
    if bool(st & ST_ARMED) != unit.armed or bool(st & ST_LOST) != getattr(unit, "token_lost", False):
        bad.append(f"FZ_STATUS {st:#x}, model armed {unit.armed}")
    if unit.stats.iterations:
        staged = await rtl_staged(host, unit.msg_len)
        if staged != unit.staged():
            bad.append(f"STAGE_DATA {staged.hex()}, model {unit.staged().hex()}")
    for k, (g, w) in enumerate(zip(await rtl_corpus(host), model_corpus(unit))):
        if g != w:
            bad.append(f"slot {k}: {g}, model {w}")
    bm = bytes(await host.read(COL2 + 4 * BM_BASE, len(unit.bitmap)))
    if bm != bytes(unit.bitmap):
        bad.append(f"the bitmap differs in {sum(a != b for a, b in zip(bm, unit.bitmap))} bytes")
    if not gates:
        u = dut.user_project.g_fz.u_fz
        if int(u.lfsr.value) != unit.lfsr:
            bad.append(f"LFSR {int(u.lfsr.value):#010x}, model {unit.lfsr:#010x}")
        if unit.stats.hangs == 0 and int(u.fp.value) != unit.fingerprint:   # (a hang saves, test_fuzz.py)
            bad.append(f"fingerprint {int(u.fp.value):#06x}, model {unit.fingerprint:#06x}")
    return bad
