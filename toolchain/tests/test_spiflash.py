"""The SPI NOR flash library protocol (emu/protocols/spiflash.py): a 25-series flash and its
controller in every role assignment, modes 0 and 3, at 2% drift, and the flash and a monitor
against controller waveforms built here from the W25Q80DV datasheet's command descriptions, not by
the library: nominal, back-to-back at the shortest half period, CS high and setup at the flash's
limits, CS rising mid-command, a CS pulse with no clock, a short opcode, and a flash started
mid-frame.

The controller's host pushes per command `n << 8 | opcode`, the address as two words for READ, PP
and SE, and a PP's data bytes; the flash's host pushes a READ's bytes and one more. Expected words
come from `Ref`, the test's own model of the flash's status register."""
import bisect
import random

import pytest

from emu import sigrok
from emu.isa import EDGE_LAT, Role
from emu.model.system import EngineSpec, Glitch, System
from emu.compiler import compile_desc
from emu.protocols import get, run_roles
from emu.protocols.spiflash import JEDEC_ID, build, command, served

from descs import BASE, diags, perm_id, PERMS, shortest, SLOW
from simutil import sweep

ALL = (Role.P0, Role.P1, Role.MON)
CS, SCK, MOSI, MISO = range(4)              # line indices
H = get("spiflash").defaults["half_cycles"]
POLLS = (2, 4)                              # the defaults' program_polls, erase_polls
BUILT_POLLS = (2, 1)                        # the waveforms built apart: a PP busy 2 polls, an SE 1
SHORTEST = {20000: 15, 0: 14}               # the shortest half periods the compiler accepts
SHORTEST_CS = {20000: 40, 0: 39}            # and the shortest cs_cycles


# ---------------------------------------------------------------- the test's own model
class Ref:
    """The flash's status register as the W25Q80DV datasheet has it: WREN sets WEL, WRDI clears
    it, a PP or SE with WEL set starts a busy time (here a number of RDSR commands) that ends with
    WIP and WEL clear; nothing but RDSR changes anything while busy."""

    def __init__(self, polls=POLLS):
        self.polls, self.wel, self.busy = polls, 0, 0

    def status(self):
        return 0x03 if self.busy else self.wel << 1

    def frame(self, op):
        """The command `op` ran (CS rose after it)."""
        if op == 0x05 and self.busy:
            self.busy -= 1
            if not self.busy:
                self.wel = 0
        elif self.busy:
            pass
        elif op in (0x06, 0x04):
            self.wel = int(op == 0x06)
        elif op in (0x02, 0x20) and self.wel:
            n = self.polls[op == 0x20]
            self.busy, self.wel = n, int(n > 0)


NAMES = {"rdid": 0x9F, "rdsr": 0x05, "wren": 0x06, "wrdi": 0x04, "read": 0x03, "pp": 0x02, "se": 0x20}


def words_of(cmds):
    """The controller's and the flash's host words for (op, addr, data, n) commands; `data` is a
    PP's bytes or a READ's served bytes."""
    ctl, flash = [], []
    for op, a, data, n in cmds:
        if op == "raw":                     # only built apart
            continue
        code = NAMES[op]
        ctl.append((n & 0xFF) << 8 | code if op in ("read", "rdsr", "pp") else code)
        if a is not None:
            ctl += [a >> 16, a & 0xFFFF]
        if op == "pp":
            ctl += list(data)
        if op == "read":
            flash += list(data) + [0xFF]
    return {"ctl": ctl, "flash": flash}


def expect(cmds, polls=POLLS, jedec=JEDEC_ID):
    """Per role the words pushed, and how many frames end in a bus exit (READ, PP and RDSR, the
    controller's polls too), from the commands alone."""
    ref = Ref(polls)
    rx = {Role.P0: [], Role.P1: [], Role.MON: []}
    exits = 0

    def rdsr(n):
        st = [ref.status()] * n
        rx[Role.P0].extend(st)
        rx[Role.P1].append(0x05)
        rx[Role.MON].extend([0x05] + st)
        ref.frame(0x05)

    for op, a, data, n in cmds:
        code = NAMES[op]
        addr = [] if a is None else [a >> 16, a & 0xFFFF]
        rx[Role.P1] += [code] + addr + (list(data) if op == "pp" else [])
        rx[Role.MON] += [code] + addr
        if op == "rdid":
            rx[Role.P0] += list(jedec)
            rx[Role.MON] += list(jedec)
        elif op == "read":
            rx[Role.P0] += list(data)
            rx[Role.MON] += list(data)
            exits += 1
        elif op == "pp":
            rx[Role.MON] += list(data)
            exits += 1
        if op == "rdsr":
            rx[Role.P1].pop()               # rdsr() pushes the flash's opcode word
            rx[Role.MON].pop()
            rdsr(n)
            exits += 1
        else:
            ref.frame(code)
        if op in ("pp", "se"):              # the controller polls until WIP reads 0
            while True:
                last = ref.status()
                rdsr(1)
                exits += 1
                if not last & 1:
                    break
    return rx, exits


def assert_clean(t, perm, cmds, polls=POLLS):
    assert t.quiescent
    assert not t.contention
    rx, exits = expect(cmds, polls)
    for i, role in enumerate(perm):
        et = t.engines[i]
        kinds = [e.kind for e in et.events]
        assert set(kinds) <= {"BUS"}, f"engine {i} ({role.name}): {et.events}"
        assert len(kinds) == (0 if role == Role.P0 else exits), f"engine {i} ({role.name})"
        assert et.rx == rx[role], f"engine {i} ({role.name})"
        assert et.tx_left == 0, f"engine {i} ({role.name})"


def run(cmds, perm=ALL, **kw):
    params = {k: kw.pop(k) for k in ("half_cycles", "mode", "cs_cycles", "program_polls", "erase_polls",
                                     "jedec_id", "tolerance_ppm") if k in kw}
    return run_roles(build(**params), perm, words_of(cmds), **kw)


def mixed(n=6, seed=1):
    """Every command; the first, last and alternating addresses and bytes; then random ones."""
    rng = random.Random(seed)
    out = [("rdid", None, (), 1), ("rdsr", None, (), 1), ("wren", None, (), 1), ("rdsr", None, (), 2),
           ("pp", 0x000000, (0x00, 0xFF), 2), ("read", 0xFFFFFF, (0x55, 0xAA, 0x00), 3),
           ("wrdi", None, (), 1), ("pp", 0x555555, (0xAA,), 1), ("wren", None, (), 1),
           ("se", 0xAAAAAA, (), 1), ("rdsr", None, (), 1), ("read", 0x000100, (0xFF,), 1)]
    for _ in range(n):
        op = rng.choice(sorted(NAMES))
        k = rng.randrange(1, 4)
        a = rng.randrange(1 << 24) if op in ("read", "pp", "se") else None
        data = tuple(rng.randrange(256) for _ in range(k)) if op in ("read", "pp") else ()
        out.append((op, a, data, k))
    return out


# ---------------------------------------------------------------- host words
def test_command_words():
    assert command("read", 0x123456, n=2) == [0x0203, 0x12, 0x3456]
    assert command("pp", 0xFFFFFF, [0xAB]) == [0x0102, 0xFF, 0xFFFF, 0xAB]
    assert command("rdsr", n=256) == [0x0005] and command("rdsr") == [0x0105]
    assert command("rdid") == [0x9F] and command("wren") == [0x06] and command("wrdi") == [0x04]
    assert command("se", 0x001000) == [0x20, 0x00, 0x1000]
    assert served([1, 2]) == [1, 2, 0xFF]
    for bad in (lambda: command("read"), lambda: command("rdid", 0), lambda: command("pp", 0),
                lambda: command("pp", 0, [0] * 257), lambda: command("read", 1 << 24), lambda: command("read", 0, n=0),
                lambda: command("wren", data=[1]), lambda: command("pp", 0, [256]), lambda: command(0x100)):
        with pytest.raises(ValueError):
            bad()
    cmds = mixed()
    assert words_of(cmds)["ctl"] == [w for op, a, d, n in cmds for w in command(op, a, d if op == "pp" else (), n)]


# ---------------------------------------------------------------- roles, modes, drift
@pytest.mark.parametrize("perm", PERMS, ids=perm_id)
def test_all_role_permutations(perm):
    cmds = mixed()
    t = run(cmds, perm)
    assert_clean(t, perm, cmds)


@pytest.mark.parametrize("mode", [0, 3])
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
@pytest.mark.parametrize("phase", sweep(range(4), 2))
def test_drift_2pct(mode, ctl_fast, phase):
    cmds = mixed(4, seed=phase)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run(cmds, mode=mode, clocks=clocks, phases={1: phase, 2: 3 - phase})
    assert_clean(t, ALL, cmds)


@pytest.mark.parametrize("mode", [0, 3])
@pytest.mark.parametrize("ctl_fast", [True, False], ids=["ctl-fast", "ctl-slow"])
def test_the_shortest_timing_runs_clean_at_2pct(mode, ctl_fast):
    """The rule cross-check (verification.md): the compiler's shortest half period and CS high
    time at 2% run clean with the full drift, out of phase."""
    for ppm, want in SHORTEST.items():
        assert shortest(lambda h: build(half_cycles=h, mode=mode, tolerance_ppm=ppm), 2, 64, "half period") == want
    for ppm, want in SHORTEST_CS.items():
        assert shortest(lambda c: build(cs_cycles=c, mode=mode, tolerance_ppm=ppm), 1, 64, "CS high") == want
    cmds = mixed(4, seed=5)
    clocks = {0: BASE, 1: SLOW, 2: SLOW} if ctl_fast else {0: SLOW, 1: BASE, 2: BASE}
    t = run(cmds, mode=mode, half_cycles=SHORTEST[20000], cs_cycles=SHORTEST_CS[20000], clocks=clocks,
            phases={1: 2, 2: 1})
    assert_clean(t, ALL, cmds)


def test_on_chip_engine_1_one_clk_behind():
    cmds = mixed(2)
    for perm in [(Role.P0, Role.P1), (Role.P1, Role.P0)]:
        t = run(cmds, perm, half_cycles=SHORTEST[20000], cs_cycles=SHORTEST_CS[20000], phases={1: 1})
        assert_clean(t, perm, cmds)


@pytest.mark.parametrize("polls", [(0, 0), (1, 3), (5, 0)])
def test_busy_polls_and_wel(polls):
    """WREN, then a PP or SE: busy (0x03) for its polls, then 0x00; without WREN, or after WRDI,
    it is ignored and the first poll reads 0x00. Every role's words follow from Ref."""
    cmds = [("pp", 1, (7,), 1), ("wren", None, (), 1), ("rdsr", None, (), 1), ("wrdi", None, (), 1),
            ("se", 0, (), 1), ("wren", None, (), 1), ("pp", 2, (8, 9), 2), ("wren", None, (), 1),
            ("se", 0x1000, (), 1), ("rdsr", None, (), 3)]
    t = run(cmds, program_polls=polls[0], erase_polls=polls[1])
    assert_clean(t, ALL, cmds, polls)
    rx, _ = expect(cmds, polls)
    assert rx[Role.P0] == [0x00, 0x02, 0x00] + [0x03] * polls[0] + [0x00] + [0x03] * polls[1] + [0x00] * 4


@pytest.mark.parametrize("n", [1, 2, 256])
def test_long_reads_and_writes(n):
    """n bytes, 256 sent as 0 in the command word; the flash's TX feeds a READ as it goes."""
    rng = random.Random(n)
    data = tuple(rng.randrange(256) for _ in range(n))
    cmds = [("read", 0x0ABCDE, data, n), ("wren", None, (), 1), ("pp", 0xFFFF00, data, n), ("rdsr", None, (), n)]
    t = run(cmds, (Role.P0, Role.P1, Role.MON), max_ticks=2_000_000)
    assert_clean(t, ALL, cmds)


# ---------------------------------------------------------------- the wire, to the cycle
def edges(t, line, to):
    lv = sigrok.levels(t)[t.lines[line].name]
    return [tk for tk, v in lv[1:] if v == to]


def wire(t):
    """Per line, a function tick -> level."""
    out = []
    for ch in sigrok.levels(t).values():
        ticks = [c[0] for c in ch]
        out.append(lambda x, ch=ch, ticks=ticks: ch[bisect.bisect_right(ticks, x) - 1][1])
    return out


def bits(v, n=8):
    return [(v >> (n - 1 - k)) & 1 for k in range(n)]


def frames(t):
    """Per CS-low window: (MOSI bits, MISO bits) at each SCK rise, as a mode 0 or 3 device samples."""
    lv = wire(t)
    rises = edges(t, SCK, 1)
    out = []
    for f, r in zip(edges(t, CS, 0), edges(t, CS, 1)):
        caps = [x for x in rises if f < x < r]
        out.append(([lv[MOSI](x) for x in caps], [lv[MISO](x) for x in caps]))
    return out


def lv_at(t, line, x):
    return wire(t)[line](x)


def to_bytes(bs):
    return [int("".join(map(str, bs[k:k + 8])), 2) for k in range(0, len(bs), 8)]


@pytest.mark.parametrize("mode", [0, 3])
def test_the_wire_at_1mhz(mode):
    """At the default 1 MHz: every SCK half period is H within a byte and at least H between
    bytes; the first SCK edge comes H after CS's fall (H + 2 in mode 0, whose first bit goes out 2
    cycles after the fall), and CS rises H after the last; CS stays high `cs_cycles` at least.
    MOSI changes with SCK's fall (in mode 0 a byte's first bit H before its first rise), MISO
    EDGE_LAT cycles after SCK's fall (in mode 0 a byte's first bit 5 or more before its first
    rise, and the next status byte's after the last, before CS rises), and MISO is released 4
    cycles after CS rises; MOSI holds its last bit while the flash sends. Each frame carries the
    datasheet's bytes."""
    cmds = [("rdid", None, (), 1), ("wren", None, (), 1), ("pp", 0x123456, (0xA5,), 1),
            ("read", 0x00FF00, (0x3C, 0xC3), 2)]
    t = run(cmds, mode=mode)
    falls, rises = edges(t, CS, 0), edges(t, CS, 1)
    sck_falls = edges(t, SCK, 0)
    sck = sorted(e for e in sck_falls + edges(t, SCK, 1) if e > 1)    # not mode 0's start-up drive
    for f, r in zip(falls, rises):
        es = [x for x in sck if f < x < r]
        assert es[0] - f == (H + 2 if mode == 0 else H) and r - es[-1] == H
        assert all(b - a >= H for a, b in zip(es, es[1:]))
        assert all(b - a == H for a, b in zip(es[:16], es[1:16]))   # the opcode's 8 bits
    assert all(f - r >= 40 for r, f in zip(rises, falls[1:]))
    sck_rises = edges(t, SCK, 1)
    for x in t.wire_edges[MOSI]:                # mode 0: a byte's first bit H before its first rise
        assert x in sck_falls or (mode == 0 and x + H in sck_rises)
    for x in t.wire_edges[MISO]:                # mode 0: a byte's first bit when the flash starts it
        nxt = min(e for e in sck_rises + rises if e > x)
        first = mode == 0 and max(e for e in sck if e < x) in sck_falls and (nxt in rises or nxt - x >= 5)
        assert x - EDGE_LAT in sck_falls or x - 4 in rises or first
    want = [(bits(0x9F) + [1] * 24, [1] * 8 + bits(0xEF) + bits(0x40) + bits(0x14)),
            (bits(0x06), [1] * 8), (bits(0x02) + bits(0x12) + bits(0x3456, 16) + bits(0xA5), [1] * 40),
            (bits(0x05) + [1] * 8, [1] * 8 + bits(0x03)), (bits(0x05) + [1] * 8, [1] * 8 + bits(0x03)),
            (bits(0x05) + [1] * 8, [1] * 8 + bits(0x00)),
            (bits(0x03) + bits(0x00) + bits(0xFF00, 16) + [0] * 16, [1] * 32 + bits(0x3C) + bits(0xC3))]
    assert frames(t) == want


# ---------------------------------------------------------------- waveforms built apart
def mosi_bytes(op, a, data, n):
    """A command's bytes on MOSI, and the bytes it then reads (MOSI held high meanwhile). A "raw"
    command is `data` on MOSI, then `n` bytes read."""
    if op == "raw":
        return list(data), n
    mo = [NAMES[op]] + ([a >> 16, a >> 8 & 0xFF, a & 0xFF] if a is not None else []) + list(data if op == "pp" else ())
    return mo, {"rdid": max(3, n), "rdsr": n, "read": n}.get(op, 0)


def wave(cmds, half, mode=0, gap=200, setup=None, hold=None, cuts=None, lose=None):
    """A controller's CS, SCK and MOSI, built from the datasheet's frames (not by the library): per
    command its MOSI bytes, then its read bytes with MOSI high, SPI mode 0 or 3, `half` ticks a
    half period with no pause between bytes, CS low `setup` ticks before the first SCK edge and
    `hold` after the last, and high `gap` ticks between frames (an int, or one per frame). `cuts`
    maps a frame to the bits after which CS rises; `lose` (frame, bit) drops that bit's SCK pulse
    (mode 0). Returns the glitches (undriven lines read 1), the end tick and per frame the ticks
    SCK rises (where both sides capture, in both modes)."""
    setup = half if setup is None else setup
    hold = half if hold is None else hold
    gaps = gap if isinstance(gap, list) else [gap] * len(cmds)
    gl, caps, sck_hi = [], [], []
    t = 200
    for i, cmd in enumerate(cmds):
        mo, nread = mosi_bytes(*cmd)
        bs = [b for byte in mo for b in bits(byte)] + [1] * 8 * nread
        if cuts and i in cuts:
            bs = bs[:cuts[i]]
        lead = [t + setup + 2 * half * k for k in range(len(bs))]      # each bit's first SCK edge
        if mode == 0:                   # bit k out from CS's fall or the fall before; the rise captures
            outs = [t] + [x + half for x in lead[:-1]]
            pulses = [x for k, x in enumerate(lead) if lose != (i, k)]
            caps.append(pulses)
            sck_hi += [(x, half) for x in pulses]
        else:                           # SCK idles high; bit k out at its fall, the rise captures
            outs = lead
            caps.append([x + half for x in lead])
            sck_hi += [(t - gaps[i], gaps[i] + setup)] + [(x + half, half) for x in lead[:-1]]
        end = (lead[-1] + half + hold) if bs else t + setup + hold
        for k, b in enumerate(bs):
            nxt = outs[k + 1] if k + 1 < len(bs) else end
            if b == 0:
                gl.append(Glitch(MOSI, outs[k], nxt - outs[k], 0))
        gl.append(Glitch(CS, t, end - t, 0))
        if mode == 3:
            sck_hi.append((lead[-1] + half, end - lead[-1] - half) if bs else (t, end - t))
        t = end + (gaps[i + 1] if i + 1 < len(cmds) else 200)
    if mode == 3:
        sck_hi.append((t - 200, 200))
    # SCK: forced low outside its high phases
    x = 0
    for hi, n in sorted(sck_hi):
        if hi > x:
            gl.append(Glitch(SCK, x, hi - x, 0))
        x = max(x, hi + n)
    if mode == 0:
        gl.append(Glitch(SCK, x, t + 1000 - x, 0))
    return gl, t, caps


def receive(cmds, roles=(Role.P1, Role.MON), half=H, mode=0, clock=(1, 1), phase=0, polls=BUILT_POLLS, start=0,
            **kw):
    """Run the flash and a monitor (or `roles`) against `wave(cmds, ...)`; the flash's host serves
    the READs. Returns the trace and per frame the bytes on MISO at the capture edges."""
    gl, end, caps = wave(cmds, half, mode, **kw)
    # the flash and a monitor follow SCK (their profiles have no bounds): build at a half period
    # the compiler accepts, whatever the waveform's
    img = compile_desc(build(half_cycles=max(half, SHORTEST[20000]), mode=mode, program_polls=polls[0],
                             erase_polls=polls[1]))
    s = System([EngineSpec(img, r, clock=clock, phase=phase + start) for r in roles], glitches=gl)
    if Role.P1 in roles:
        s.host_push(roles.index(Role.P1), words_of(cmds)["flash"])
    t = s.run(end + 2000)
    lv = wire(t)
    return t, [to_bytes([lv[MISO](x) for x in cap]) for cap in caps]


def answers(cmds, polls=BUILT_POLLS, jedec=JEDEC_ID):
    """Each frame's MISO bytes, from the datasheet and Ref: 0xFF (MISO released) under the
    controller's bytes, then the flash's."""
    ref = Ref(polls)
    out = []
    for op, a, data, n in cmds:
        mo, nread = mosi_bytes(op, a, data, n)
        tail = {"rdid": list(jedec), "rdsr": [ref.status()] * n, "read": list(data)}.get(op, [0xFF] * nread)
        out.append([0xFF] * len(mo) + tail)
        ref.frame(code_of(op, data))
    return out


def code_of(op, data):
    return data[0] if op == "raw" else NAMES[op]


def raw_words(data):
    """What the flash and a monitor push for an opcode they don't serve: the opcode; for 0x00-0x03
    and 0x20-0x23 (taken as addressed) also A23-16 and A15-0 as far as they came whole."""
    out = [data[0]]
    if data[0] & 0xDC == 0:
        out += [data[1]] if len(data) >= 2 else []
        out += [data[2] << 8 | data[3]] if len(data) >= 4 else []
    return out


def expect_built(cmds, polls=BUILT_POLLS):
    """What the flash and a monitor push for a controller that polls only where told."""
    ref = Ref(polls)
    rx = {Role.P1: [], Role.MON: []}
    for op, a, data, n in cmds:
        code = code_of(op, data)
        if op == "raw":
            rx[Role.P1] += raw_words(data)
            rx[Role.MON] += raw_words(data)
            ref.frame(code)
            continue
        addr = [] if a is None else [a >> 16, a & 0xFFFF]
        rx[Role.P1] += [code] + addr + (list(data) if op == "pp" else [])
        rx[Role.MON] += [code] + addr + {"rdid": list(JEDEC_ID), "read": list(data), "pp": list(data),
                                         "rdsr": [ref.status()] * n}.get(op, [])
        ref.frame(code)
    return rx


def received(t, miso, cmds, roles=(Role.P1, Role.MON), polls=BUILT_POLLS):
    """Every role's words and the flash's answers as the datasheet has them, nothing but bus exits
    logged."""
    rx = expect_built(cmds, polls)
    return (miso == answers(cmds, polls) and all(t.engines[i].rx == rx[r] for i, r in enumerate(roles))
            and all({e.kind for e in t.engines[i].events} <= {"BUS"} for i in range(len(roles))))


BUILT = [("rdid", None, (), 1), ("rdsr", None, (), 2), ("wren", None, (), 1), ("rdsr", None, (), 1),
         ("pp", 0xFEDCBA, (0x00, 0xFF, 0x5A), 3), ("wren", None, (), 1), ("rdsr", None, (), 1),
         ("rdsr", None, (), 1), ("rdsr", None, (), 1), ("read", 0x000001, (0x81, 0x7E), 2),
         ("wren", None, (), 1), ("se", 0x00F000, (), 1), ("rdsr", None, (), 4), ("wrdi", None, (), 1),
         ("rdsr", None, (), 1)]
CLOCKS = [((1, 1), 0), ((49, 50), 1), ((49, 50), 37)]       # nominal; 2% slow at two phases


def test_the_test_model():
    """The waveform's own bits, and Ref's status sequence for BUILT (WREN during busy ignored)."""
    assert answers(BUILT)[1] == [0xFF, 0x00, 0x00] and answers(BUILT)[3] == [0xFF, 0x02]
    assert [a[1] for a in answers(BUILT)[6:9]] == [0x03, 0x03, 0x00]       # 2 polls busy, WEL clear
    assert answers(BUILT)[12] == [0xFF] + [0x03] * 4 and answers(BUILT)[14] == [0xFF, 0x00]   # 1 poll busy
    gl, end, caps = wave([("wren", None, (), 1)], 10, gap=50)
    assert caps == [[210 + 20 * k for k in range(8)]]
    lows = sorted((g.start, g.length) for g in gl if g.wire == MOSI)
    assert lows == [(200, 20), (220, 20), (240, 20), (260, 20), (280, 20), (340, 30)]   # 0000 0110, then CS rises


@pytest.mark.parametrize("mode", [0, 3])
@pytest.mark.parametrize("ci", range(len(CLOCKS)))
def test_the_flash_answers_a_waveform_built_apart(mode, ci):
    """An MCU's frames at 1 MHz, the flash and a monitor nominal or 2% slow: the flash answers each
    from its status, its ID and its host's bytes, and both push every command."""
    clock, phase = CLOCKS[ci]
    t, miso = receive(BUILT, mode=mode, clock=clock, phase=phase)
    assert received(t, miso, BUILT)


@pytest.mark.parametrize("mode", [0, 3])
@pytest.mark.parametrize("ci", range(len(CLOCKS)))
def test_back_to_back_at_the_shortest_half_period(mode, ci):
    """At the shortest half period the compiler accepts (15 cycles), an MCU that clocks every byte
    without a pause: each answer's first bit is still out before its capture edge."""
    clock, phase = CLOCKS[ci]
    t, miso = receive(BUILT, half=SHORTEST[20000], mode=mode, clock=clock, phase=phase)
    assert received(t, miso, BUILT)


def test_back_to_back_one_cycle_shorter_fails():
    """At 14 cycles the flash is late with some answer's first bit, in one mode or the other, at
    the nominal clock or 2% slow."""
    bad = [not received(*receive(BUILT, half=SHORTEST[20000] - 1, mode=mode, clock=clock, phase=phase), BUILT)
           for mode in (0, 3) for clock, phase in CLOCKS]
    assert any(bad)


# CS high plus CS setup (CS's fall to the first SCK edge) the flash needs after each command, in
# cycles, with the setup at its least (5): the flash's untimed work after a frame (its pushes, a
# PP's or SE's start, an RDSR's poll count, WEL) must be done before the next opcode's first edge
NEED = {"read": 24, "pp": 20, "rdid": 31, "se": 25, "rdsr": 27, "wren": 35, "wrdi": 35}
SETUP = 5


@pytest.mark.parametrize("op", sorted(NEED))
def test_cs_high_and_setup_the_flash_needs(op):
    """After each command, CS high for NEED - SETUP cycles and SETUP before the first SCK edge:
    the next RDID is answered at every clock; one cycle less high and it is lost at some clock (a
    W25Q80DV needs CS high 10-50 ns and 5 ns setup)."""
    prev = {"read": ("read", 0x10, (0x12,), 1), "pp": ("pp", 0, (1,), 1), "se": ("se", 0, (), 1),
            "rdsr": ("rdsr", None, (), 1)}.get(op, (op, None, (), 1))
    cmds = [prev, ("rdid", None, (), 1), ("wren", None, (), 1), ("rdid", None, (), 1)]
    for gap, ok in ((NEED[op] - SETUP, True), (NEED[op] - SETUP - 1, False)):
        got = [received(*receive(cmds, gap=[200, gap, 200, 200], setup=SETUP, mode=mode, clock=clock, phase=phase),
                        cmds) for mode in (0, 3) for clock, phase in CLOCKS]
        assert all(got) if ok else not all(got), (gap, got)


def test_cs_hold_after_a_read_the_flash_needs():
    """CS low 5 cycles after a READ's last SCK edge: clean, in both modes and at every clock; with
    4 the flash, at some clock, never takes the extra word, and the next READ answers shifted by
    one (the host's 0xFF first), with nothing but bus exits logged (a documented limit)."""
    cmds = [("read", 0x10, (0x11, 0x22), 2), ("read", 0x20, (0x33, 0x44), 2), ("rdid", None, (), 1)]
    for hold, ok in ((5, True), (4, False)):
        runs = [receive(cmds, hold=hold, mode=mode, clock=clock, phase=phase) for mode in (0, 3) for clock, phase in CLOCKS]
        got = [received(t, miso, cmds) for t, miso in runs]
        assert all(got) if ok else not all(got), (hold, got)
    shifted = [miso for (t, miso), g in zip(runs, got) if not g]
    assert all(m[1] == [0xFF] * 4 + [0xFF, 0x33] for m in shifted)
    assert all({e.kind for e in t.engines[0].events} == {"BUS"} for t, _ in runs)


def test_cs_setup_the_flash_needs():
    """CS's fall to the first SCK edge: 5 cycles, in both modes and at every clock; 4 loses a frame."""
    for setup, ok in ((SETUP, True), (SETUP - 1, False)):
        got = [received(*receive(BUILT, setup=setup, mode=mode, clock=clock, phase=phase), BUILT)
               for mode in (0, 3) for clock, phase in CLOCKS]
        assert all(got) if ok else not all(got), (setup, got)


# ---------------------------------------------------------------- frames cut short
CUT = [("read", 0x123456, (0x11,), 1), ("rdid", None, (), 1), ("wren", None, (), 1), ("rdsr", None, (), 1),
       ("wren", None, (), 1), ("rdsr", None, (), 1), ("rdid", None, (), 1), ("wren", None, (), 1),
       ("rdsr", None, (), 1)]
CUTS = {0: 20, 2: 0, 4: 7, 6: 20}       # mid-A15-0; a CS pulse with no clock; a 7-bit opcode; mid-ID


@pytest.mark.parametrize("mode", [0, 3])
def test_frames_cut_short(mode):
    """CS rises mid-command (a bus exit): a READ after 20 bits pushes its opcode and A23-16 and
    never answers; a CS pulse with no clock and a 7-bit WREN push nothing and set no WEL; an RDID
    cut in its second byte has sent its first, and its opcode reaches the flash's host; every next
    command is answered as usual."""
    t, miso = receive(CUT, mode=mode, cuts=CUTS)
    flash = [0x03, 0x12] + [0x9F] + [0x05] + [0x05] + [0x9F] + [0x06] + [0x05]
    mon = [0x03, 0x12] + [0x9F, *JEDEC_ID] + [0x05, 0x00] + [0x05, 0x00] + [0x9F, JEDEC_ID[0]] + [0x06] + [0x05, 0x02]
    assert t.engines[0].rx == flash and t.engines[1].rx == mon
    assert miso == [[0xFF, 0xFF, 0xF], [0xFF, *JEDEC_ID], [], [0xFF, 0x00], [0x7F], [0xFF, 0x00],
                    [0xFF, JEDEC_ID[0], JEDEC_ID[1] >> 4], [0xFF], [0xFF, 0x02]]
    assert all({e.kind for e in et.events} <= {"BUS"} for et in t.engines)
    assert t.engines[0].tx_left == 2                          # the cut READ's bytes stay for the next


def test_a_lost_sck_pulse():
    """One SCK pulse lost in a PP's A15-0 (a glitch on the clock): the flash and a monitor read the
    frame one bit off, so A15-0 takes the first data bit and the last byte is cut short by CS's
    rise (a bus exit). With the first data byte in, the PP stands (a documented limit), and every
    later command is answered as usual."""
    cmds = BUILT[:4] + [("pp", 0xFEDCBA, (0x00, 0xFF, 0x5A), 3)] + BUILT[5:]
    t, miso = receive(cmds, lose=(4, 20))
    sent = bits(0x02) + bits(0xFE) + bits(0xDCBA, 16) + bits(0x00) + bits(0xFF) + bits(0x5A)
    seen = sent[:20] + sent[21:]
    words = [int("".join(map(str, seen[a:b])), 2) for a, b in ((0, 8), (8, 16), (16, 32), (32, 40), (40, 48))]
    rx = expect_built(cmds)
    k = len(expect_built(cmds[:4])[Role.P1])
    assert words[:2] == [0x02, 0xFE] and words[2] != 0xDCBA
    assert t.engines[0].rx == rx[Role.P1][:k] + words + rx[Role.P1][k + 6:]
    m = len(expect_built(cmds[:4])[Role.MON])
    assert t.engines[1].rx == rx[Role.MON][:m] + words + rx[Role.MON][m + 6:]
    assert miso[:4] + miso[5:] == answers(cmds)[:4] + answers(cmds)[5:]


def test_data_bytes_cut_short():
    """CS rises mid-byte in a data phase: a PP with its first byte in stands (busy after; a real
    part ignores it), an RDSR counts as a poll, and a READ leaves the flash's words out of step: the
    byte it started takes its word and drops it, so the next READ answers shifted by one (the
    extra word, 0xFF, then its own first byte)."""
    cmds = [("wren", None, (), 1), ("pp", 0x000100, (0x12, 0x34), 2), ("rdsr", None, (), 2), ("rdsr", None, (), 1),
            ("rdsr", None, (), 1), ("read", 0x000200, (0x56, 0x78), 2), ("read", 0x000300, (0x9A, 0xBC), 2)]
    cut = {1: 8 + 24 + 8 + 3, 2: 8 + 8 + 5, 5: 8 + 24 + 8 + 4}
    t, miso = receive(cmds, cuts=cut)
    flash = [0x06, 0x02, 0x00, 0x0100, 0x12, 0x05, 0x05, 0x05, 0x03, 0x00, 0x0200, 0x03, 0x00, 0x0300]
    mon = ([0x06, 0x02, 0x00, 0x0100, 0x12, 0x05, 0x03, 0x05, 0x03, 0x05, 0x00, 0x03, 0x00, 0x0200, 0x56]
           + [0x03, 0x00, 0x0300, 0xFF, 0x9A])
    assert t.engines[0].rx == flash and t.engines[1].rx == mon
    assert miso[2][:2] == [0xFF, 0x03] and miso[3] == [0xFF, 0x03] and miso[4] == [0xFF, 0x00]
    assert miso[6] == [0xFF] * 4 + [0xFF, 0x9A] and t.engines[0].tx_left == 1   # its own pad, still there
    assert all({e.kind for e in et.events} <= {"BUS"} for et in t.engines)


@pytest.mark.parametrize("mode", [0, 3])
def test_opcodes_the_flash_doesnt_serve(mode):
    """FAST READ (0x0B, an address, a dummy, two bytes), chip erase 0xC7, WRSR (0x01, one byte),
    0x21 with an address, RES (0xAB, 3 dummies, an ID byte): the flash answers none, pushes each
    opcode (and for 0x01 and 0x21 what came of the address), changes no status, and the next RDSR,
    READ and RDID are answered. WREN and WRDI with extra bytes are still taken (a documented limit)."""
    cmds = [("raw", None, (0x0B, 0x00, 0x00, 0x10, 0x00), 2), ("rdid", None, (), 1), ("wren", None, (), 1),
            ("raw", None, (0xC7,), 0), ("rdsr", None, (), 1), ("raw", None, (0x01, 0x00), 0), ("rdsr", None, (), 1),
            ("raw", None, (0x21, 0x12, 0x34, 0x56), 0), ("raw", None, (0xAB, 0x00, 0x00, 0x00), 1),
            ("read", 0x10, (0x11, 0x5A), 2), ("raw", None, (0x04, 0x00, 0x00), 0), ("rdsr", None, (), 1),
            ("raw", None, (0x06, 0x00), 0), ("rdsr", None, (), 1), ("rdid", None, (), 1)]
    for clock, phase in CLOCKS:
        t, miso = receive(cmds, mode=mode, clock=clock, phase=phase)
        assert received(t, miso, cmds), (clock, phase)
        assert [miso[k] for k in (0, 3, 8)] == [[0xFF] * 7, [0xFF], [0xFF] * 5]
        assert [miso[k][-1] for k in (4, 6, 11, 13)] == [0x02, 0x02, 0x00, 0x02]
        assert t.engines[0].rx[:2] == [0x0B, 0x9F] and t.engines[0].tx_left == 0


def test_wrdi_and_pp_while_busy_are_ignored():
    """While a PP is busy (2 polls), a WRDI and a second PP change nothing: the polls read busy,
    busy, then ready with WEL clear, as the first PP alone would leave them."""
    cmds = [("wren", None, (), 1), ("pp", 0x10, (0x01,), 1), ("wrdi", None, (), 1), ("pp", 0x20, (0x02,), 1),
            ("rdsr", None, (), 1), ("rdsr", None, (), 1), ("rdsr", None, (), 1)]
    t, miso = receive(cmds)
    assert received(t, miso, cmds)
    assert [m[1] for m in miso[4:]] == [0x03, 0x03, 0x00]


def test_rdid_clocked_past_its_third_byte():
    """An MCU that clocks 5 bytes after RDID: the ID, then MISO held at the ID's last bit (0x14
    ends in 0), until CS rises."""
    cmds = [("rdid", None, (), 5), ("rdsr", None, (), 1)]
    t, miso = receive(cmds)
    assert miso == [[0xFF, *JEDEC_ID, 0x00, 0x00], [0xFF, 0x00]]
    assert t.engines[0].rx == [0x9F, 0x05] and t.engines[1].rx == [0x9F, *JEDEC_ID, 0x05, 0x00]


# ---------------------------------------------------------------- hosts running dry
def test_the_controllers_host_running_dry():
    """No words: CS and SCK stay idle. A PP whose last data word comes late: the controller holds
    SCK with CS low until it comes, then finishes; every role's words are as on time."""
    img = compile_desc(build())
    t = System([EngineSpec(img, r) for r in ALL]).run(20_000)
    assert t.quiescent and [len(e) for e in t.wire_edges[:3]] == [0, 1, 0]   # SCK's start-up drive
    cmds = [("wren", None, (), 1), ("pp", 0x000100, (0x11, 0x22), 2), ("rdsr", None, (), 1)]
    w = words_of(cmds)["ctl"]
    late = w.index(0x22)
    s = System([EngineSpec(img, r) for r in ALL])
    s.host_push(0, w[:late])
    s.host_push(0, w[late:], at_tick=6000)
    t = s.run(100_000)
    assert_clean(t, ALL, cmds)
    fall = max(x for x in edges(t, CS, 0) if x < 6000)
    assert all(not (fall < x < 6000) for x in edges(t, CS, 1))              # CS low through the wait
    last = max(x for x in t.wire_edges[SCK] if x < 6000)
    assert 6000 - last > 3000 and lv_at(t, SCK, last) == 0                 # SCK idle, the first byte out


def test_the_flashs_host_running_dry():
    """A READ with nothing in the flash's TX FIFO: it sends 0xFF, as an erased flash reads, and
    logs UNDERRUN for each byte it starts, the one CS's rise drops too."""
    cmds = [("read", 0x000000, (0xFF, 0xFF), 2)]
    t = run_roles(build(), ALL, {"ctl": words_of(cmds)["ctl"]})
    assert t.engines[0].rx == [0xFF, 0xFF]
    assert [e.kind for e in t.engines[1].events] == ["UNDERRUN"] * 3 + ["BUS"]


# ---------------------------------------------------------------- limits, pinned
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="the flash keeps no memory: READ serves its host's words")
def test_limit_a_programmed_byte_reads_back():
    cmds = [("wren", None, (), 1), ("pp", 0x000000, (0x12,), 1), ("read", 0x000000, (0x99,), 1)]
    t = run(cmds)
    assert t.engines[0].rx[-1] == 0x12


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="busy counts RDSR commands: within one RDSR frame the status doesn't change")
def test_limit_busy_ends_within_one_rdsr_frame():
    """An MCU that polls by clocking status bytes with CS low: a W25Q's WIP clears mid-frame."""
    cmds = [("wren", None, (), 1), ("pp", 0x000000, (0x12,), 1), ("rdsr", None, (), 5)]
    t, miso = receive(cmds, polls=(2, 1))
    assert miso[2] == [0xFF, 0x03, 0x03, 0x00, 0x00, 0x00]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="while busy the flash answers READ (a real part ignores it: MISO floats high)")
def test_limit_a_read_while_busy_is_ignored():
    cmds = [("wren", None, (), 1), ("pp", 0x000000, (0x12,), 1), ("read", 0x000000, (0x99,), 1)]
    t, miso = receive(cmds, polls=(2, 1))
    assert miso[2] == [0xFF] * 5


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="a flash started with CS low takes the rest of the frame as a command")
def test_limit_a_flash_started_mid_frame_waits_for_cs_high():
    """The flash and a monitor start 12 bits into a READ (CS low): a W25Q ignores the frame. Here
    they see a START and take the next 8 bits they see (0xE0) as an opcode, an unknown one they
    push."""
    cmds = [("read", 0x0F0000, (0x11,), 1), ("rdid", None, (), 1)]
    t, miso = receive(cmds, start=200 + H + 2 * H * 12)
    assert t.engines[0].rx == [0x9F] and t.engines[1].rx == [0x9F, *JEDEC_ID]


# ---------------------------------------------------------------- builds
@pytest.mark.parametrize("kw", [dict(mode=1), dict(mode=2), dict(jedec_id=(1, 2)), dict(jedec_id=(1, 2, 256)),
                                dict(program_polls=2048), dict(erase_polls=-1), dict(cs_cycles=0),
                                dict(cs_cycles=0xFFFF), dict(half_cycles=1)], ids=str)
def test_bad_builds_are_refused(kw):
    with pytest.raises(ValueError):
        build(**kw)


def test_the_compiler_refuses_a_half_period_too_short():
    assert diags(build(half_cycles=SHORTEST[20000] - 1))
