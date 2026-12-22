"""Runs the blind acceptance programs (accept_ref.py) on the Python model and prints every difference.

`python accept_model.py`. The expected values were committed before the model's CRC and CODEC code
was read, so a difference is a finding: the text of docs/design decides who is right."""

import sys

import accept_ref as ref
from accept_ref import CATALOGUE, CHECK, CHUNKS, LIFE, LIFE_FED, ODD, P0, P1, PARITY, STOP

from emu.cosim import EVENT_CODES, STEP_OPS
from emu.image import BusCfg, CrcCfg, Image, LaneCfg, LineCfg, Profile
from emu.isa import INF, BusKind, Owner, Role, encode
from emu.model.system import EngineSpec, Glitch, System


def image(prog, crc=CATALOGUE[0], lines=(), lanes=(), profs=None, abort_pc=0, bus=None):
    a, b, confirm = bus or (0, 0, None)
    top = max(profs or {0: 0})
    return Image(
        name="accept", parties=("a", "b"), words=[i if isinstance(i, int) else encode(i) for i in prog],
        profiles=[Profile("IDLE", 0, 0, INF)] + [Profile(f"p{i}", *profs.get(i, (0, 1, INF))) for i in range(1, top + 1)],
        lines=[LineCfg(f"l{i}", "pp", Owner(ln.owner), ln.idle, pin=ln.pin) for i, ln in enumerate(lines)],
        lanes=[LaneCfg(0) if la is None else LaneCfg(la.data, data2=la.data2, nrzi=la.nrzi, stuff_n=la.stuff,
                                                     d2_comp=int(la.data2 is not None)) for la in lanes],
        abort_pc=abort_pc, crc=CrcCfg(crc.width, crc.poly, crc.init, crc.xorout, crc.refl),
        bus=BusCfg(BusKind.SE0, a, b, confirm) if bus else BusCfg())


def run_case(case):
    """The model's account of a case against the reference's, as a list of differences."""
    img = image(case.prog, lines=case.lines, lanes=case.lanes, profs=case.profs, abort_pc=case.abort_pc, bus=case.bus)
    refs, bad = case.refs(), []
    table = img.table_bytes()
    for addr, data in case.sections():
        have = table[addr - 0x400:addr - 0x400 + len(data)]
        if have != data:
            bad.append(f"table {addr:#06x}: Image {have.hex()}, by hand {data.hex()}")
    end = max(r.halt + r.eng for r in refs) + 4
    glitches = []
    for i, ln in enumerate(case.lines):         # undriven lines: the stimulus, over the model's pull-up
        if ln.owner not in case.roles:
            glitches += [Glitch(i, t, 1, case.outside(i, t)) for t in range(end)]
    specs = [EngineSpec(img, Role(r.role), phase=r.eng, engine=r.eng) for r in refs]
    trace = System(specs, glitches=glitches).run(end, stop_when_quiescent=False)
    for r, m in zip(refs, trace.engines):
        got = {
            "steps": [(s.cycle, s.pc, STEP_OPS[s.op], int(s.mode == "do"), s.value or 0, s.tb) for s in m.records],
            "samples": [(s.cycle, s.line) for s in m.samples],
            "events": [(e.cycle, EVENT_CODES[e.kind]) for e in m.events if e.kind != "BUS"],
            "RX": m.rx, "halt": [m.halt_cycle], "stop_e": [t for t, _ in m.bus_events],
        }
        confirm = case.bus[2] if case.bus else 0
        want = {"steps": r.steps, "samples": r.samples, "events": r.events, "RX": r.pushes, "halt": [r.halt],
                "stop_e": [e + ref.EDGE_LAT + confirm for e in r.bus]}      # the model logs the confirm's cycle
        for what, w in want.items():
            if got[what] != w:
                k = next((k for k, (x, y) in enumerate(zip(got[what], w)) if x != y), min(len(got[what]), len(w)))
                bad.append(f"engine {r.eng} {what} {k}: model {got[what][k:k + 2]}, spec {w[k:k + 2]}")
        for t in range(1, end):
            have, w = list(m.drives[t]), [r.driven(i, t) for i in range(len(case.lines))]
            if have != w:
                bad.append(f"engine {r.eng} drives at clk {t}: model {have}, spec {w}")
                break
    return bad


def run_crc(prog, cfg, roles=(P0,), ticks=None, crc=(0, 0)):
    img = image(prog, crc=cfg)
    specs = [EngineSpec(img, Role(role), phase=e, engine=e, crc=crc[e]) for e, role in enumerate(roles)]
    return System(specs).run(ticks or 2 * len(prog) + 4, stop_when_quiescent=False).engines


def crc_differences():
    bad = []

    def check(what, got, want):
        if got != want:
            bad.append(f"{what}: model {got}, spec {want}")

    for cfg in CATALOGUE + PARITY + ODD:
        prog = ref.message_program(cfg.refl)
        m, = run_crc(prog, cfg)
        check(cfg.name, m.rx, [cfg.message(CHECK) if cfg.check is None else cfg.check] * len(CHUNKS))
        check(f"{cfg.name} HALT", m.halt_cycle, 2 * len(prog))
        have = image(prog, crc=cfg).table_bytes()[0x4C:0x54]
        check(f"{cfg.name} table", have.hex(), cfg.table().hex())
    check("USB tokens", run_crc(ref.tokens_program(), CATALOGUE[2])[0].rx, ref.tokens_want())
    state = [0, 0]                                  # reset, RUN, RUN again
    for _ in range(3):
        for e, m in enumerate(run_crc(ref.lifetime_program(), LIFE, (P0, P1), crc=state)):
            after = LIFE.bits(state[e], LIFE.order(LIFE_FED[e], 13))
            check("lifetime", m.rx, [LIFE.get(state[e]), LIFE.get(after), 0])
            state[e] = after
    for ticks in range(40, 56, 2):                  # a RUN stop leaves an odd last tick (isa 4.0)
        for e, m in enumerate(run_crc(ref.stop_program(), STOP, (P0, P1), ticks=ticks)):
            check(f"stopped after {ticks} clk, engine {e}", m.crc, STOP.get(ref.stop_state(e, ticks - e)) ^ STOP.xorout)
    return bad


if __name__ == "__main__":
    total = 0
    for name, bad in [("crc", crc_differences())] + [(c.name, run_case(c)) for c in ref.cases()]:
        total += len(bad)
        print(f"{name:12} {'agrees' if not bad else f'{len(bad)} differences'}")
        for b in bad:
            print("   ", b)
    sys.exit(bool(total))
