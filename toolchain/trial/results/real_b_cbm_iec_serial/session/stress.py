"""Stress tests for attempt.py: a card-window checker on our own wire, random-timing waveforms
replayed into the monitor, and parties at the edges of their windows."""
import random
import sys
import importlib.util

from emu.compiler import compile_desc
from emu.isa import Role
from emu.model.system import EngineSpec, Glitch, System
from emu.trial import off_by

spec = importlib.util.spec_from_file_location("attempt", "attempt.py")
att = importlib.util.module_from_spec(spec)
spec.loader.exec_module(att)

US = 40
CLK, DATA = 0, 1


# ------------------------------------------------------------------ checker
def check_wire(clk_edges, data_edges, start=0, end=None, tol=0.02):
    """Walk the wire's events and check the card's windows. Returns (words, problems)."""
    ev = sorted([(t, CLK) for t in clk_edges] + [(t, DATA) for t in data_edges])
    lv = {CLK: 1, DATA: 1}
    probs, words = [], []
    i = 0

    def win(name, dt, lo, hi):
        lo_c, hi_c = lo * US * (1 - tol) - 4, hi * US * (1 + tol) + 4
        if not (lo_c <= dt <= hi_c):
            probs.append(f"{name}: {dt / US:.2f} us, want {lo}-{hi} us (at tick {t})")

    def nxt():
        nonlocal i
        if i >= len(ev):
            return None
        t, ln = ev[i]
        i += 1
        lv[ln] ^= 1
        return t, ln, lv[ln]

    idle_since = start
    first = True
    while True:
        e = nxt()
        if e is None:
            break
        t, ln, v = e
        # M1
        if (ln, v) != (CLK, 0):
            probs.append(f"expected M1 (clk fall), got line {ln} -> {v} at {t}")
            break
        win("M1 idle" + (" (first)" if first else ""), t - idle_since, 200, 2000)
        first = False
        tm1 = t
        e = nxt()
        if e is None: break
        t, ln, v = e
        if (ln, v) != (DATA, 0):
            probs.append(f"expected M2 at {t}"); break
        win("M2", t - tm1, 0, 1000)
        tdf = t
        while True:   # bytes
            e = nxt()
            if e is None: return words, probs
            t, ln, v = e
            if (ln, v) != (CLK, 1):
                probs.append(f"expected B1 at {t}, got {ln}->{v}"); return words, probs
            win("B1", t - tdf, 100, 1000)
            tb1 = t
            e = nxt()
            if e is None: return words, probs
            t, ln, v = e
            if (ln, v) != (DATA, 1):
                probs.append(f"expected B2 at {t}"); return words, probs
            win("B2", t - tb1, 0, 2000)
            tb2 = t
            e = nxt()
            if e is None: return words, probs
            t, ln, v = e
            eoi = 0
            if (ln, v) == (CLK, 0):
                win("B3", t - tb2, 0, 150)
            elif (ln, v) == (DATA, 0):
                eoi = 1
                win("EOI ack", t - tb2, 200, 300)
                ta = t
                e = nxt(); t, ln, v = e
                if (ln, v) != (DATA, 1):
                    probs.append(f"expected EOI release at {t}"); return words, probs
                win("EOI hold", t - ta, 60, 100)
                tr = t
                e = nxt(); t, ln, v = e
                if (ln, v) != (CLK, 0):
                    probs.append(f"expected clk fall after EOI at {t}"); return words, probs
                win("clk after EOI", t - tr, 0, 60)
            else:
                probs.append(f"unexpected {ln}->{v} after B2 at {t}"); return words, probs
            tfall = t
            last_data_change = None
            byte = 0
            for k in range(8):
                # data changes while clk low, then the rise
                while True:
                    e = nxt()
                    if e is None: return words, probs
                    t, ln, v = e
                    if ln == DATA:
                        if t - tfall < 1 * US:
                            probs.append(f"bit {k}: data changed {t - tfall} cycles after clk fell")
                        last_data_change = t
                        continue
                    break
                if (ln, v) != (CLK, 1):
                    probs.append("bit rise expected"); return words, probs
                win(f"bit {k} clk low", t - tfall, 25, 200)
                if last_data_change is not None and t - last_data_change < 20 * US * 0.98 - 4:
                    probs.append(f"bit {k}: data set only {(t - last_data_change) / US:.2f} us before rise")
                byte |= lv[DATA] << k
                trise = t
                e = nxt()
                if e is None: return words, probs
                t, ln, v = e
                if ln == DATA:
                    probs.append(f"bit {k}: data changed while clk high at {t}"); return words, probs
                win(f"bit {k} clk high", t - trise, 20, 100)
                tfall = t
                last_data_change = None
            # B5 / B6
            e = nxt(); t, ln, v = e
            if ln == DATA and v == 1:
                win("B5", t - tfall, 1, 20)
                e = nxt(); t, ln, v = e
            if (ln, v) != (DATA, 0):
                probs.append(f"expected B6 at {t}"); return words, probs
            win("B6", t - tfall, 30, 1000)
            words.append(byte | eoi << 8)
            tdf = t
            if eoi:
                e = nxt()
                if e is None: return words, probs
                t, ln, v = e
                if (ln, v) != (CLK, 1):
                    probs.append("expected end clk release"); return words, probs
                win("end clk", t - tdf, 100, 1000)
                tc = t
                e = nxt()
                if e is None: return words, probs
                t, ln, v = e
                if (ln, v) != (DATA, 1):
                    probs.append("expected end data release"); return words, probs
                win("end data", t - tc, 0, 2000)
                idle_since = t
                break
    return words, probs


# ------------------------------------------------------------------ generator
def waveform(words, rng, c64=True, extreme=None):
    """(clk changes, data changes) as lists of (tick, level), random times in the card's windows.
    `extreme`: 'lo'/'hi' pins every time at the window's edge."""
    def u(lo, hi):
        if extreme == "lo":
            x = lo if lo > 0 else 2      # a 0 us reaction is not physical: 2 us
        elif extreme == "hi":
            x = hi
        else:
            x = rng.uniform(lo, hi)
        return int(round(x * US))
    clk, data = [], []
    t = u(200, 2000)
    msgs, cur = [], []
    for w in words:
        cur.append(w)
        if w & 0x100:
            msgs.append(cur); cur = []
    for m in msgs:
        clk.append((t, 0))                      # M1
        t += u(0, 1000); data.append((t, 0))    # M2
        tdf = t
        for w in m:
            t = tdf + u(100, 1000); clk.append((t, 1))   # B1
            t += u(0, 2000); data.append((t, 1))         # B2
            if w & 0x100:
                t += u(200, 300); data.append((t, 0))
                t += u(60, 100); data.append((t, 1))
                t += u(0, 60); clk.append((t, 0))
            else:
                t += u(0, 150); clk.append((t, 0))
            dlev = 1
            for k in range(8):
                low, high = u(25, 200), u(20, 100)
                bit = w >> k & 1
                tf = t
                if c64 and dlev == 0 and rng.random() < 0.5:
                    tr = tf + u(1, 3)
                    data.append((tr, 1)); dlev = 1
                set_at = tf + u(4, (low / US) - 20) if low >= 25 * US else tf + 40
                set_at = max(set_at, tf + 3 * US + 40)
                set_at = min(set_at, tf + low - 20 * US)
                if bit != dlev:
                    data.append((set_at, bit)); dlev = bit
                t = tf + low; clk.append((t, 1))
                t += high; clk.append((t, 0))
            tf8 = t
            if dlev == 0:
                data.append((tf8 + u(1, 20), 1)); dlev = 1
            t = tf8 + max(u(30, 1000), 21 * US); data.append((t, 0))   # B6
            tdf = t
        t = tdf + u(100, 1000); clk.append((t, 1))
        t += u(0, 2000); data.append((t, 1))
        t += u(200, 2000)
    return clk, data, t


def glitches_of(changes, wire, end):
    out, low_since = [], None
    for t, lv in sorted(changes):
        if lv == 0 and low_since is None:
            low_since = t
        elif lv == 1 and low_since is not None:
            out.append(Glitch(wire, low_since, t - low_since, 0)); low_since = None
    if low_since is not None:
        out.append(Glitch(wire, low_since, end - low_since, 0))
    return out


def replay_mon(img, words, rng, **kw):
    clk, data, end = waveform(words, rng, **kw)
    off = 400
    clk = [(t + off, v) for t, v in clk]
    data = [(t + off, v) for t, v in data]
    g = glitches_of(clk, CLK, end + 10**6) + glitches_of(data, DATA, end + 10**6)
    s = System([EngineSpec(img, Role.MON)], glitches=g)
    tr = s.run(end + off + 50_000)
    et = tr.engines[0]
    want = list(words)
    ok = et.rx == want and not et.violations
    return ok, et.rx, [v.kind for v in et.violations]


def run_pair(img_t, img_l, words, slow=None, ticks=1_500_000):
    specs = [EngineSpec(img_t, Role.P0, clock=off_by(20000) if slow == 0 else (1, 1)),
             EngineSpec(img_l, Role.P1, clock=off_by(20000) if slow == 1 else (1, 1)),
             EngineSpec(img_l, Role.MON, clock=off_by(20000) if slow == 2 else (1, 1))]
    s = System(specs)
    s.host_push(0, words)
    tr = s.run(ticks)
    return tr


if __name__ == "__main__":
    words = [0x12, 0x34, 0x1A5, 0x100, 0xFF, 0x00, 0x181, 0x155]
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    img = compile_desc(att.build())
    if mode in ("all", "wire"):
        for slow in (None, 0, 1):
            tr = run_pair(img, img, words, slow)
            got, probs = check_wire(tr.wire_edges[CLK], tr.wire_edges[DATA])
            print("wire slow", slow, "decoded ok" if got == words else f"decoded {[hex(x) for x in got]}",
                  "problems:", probs[:10], "| rx", [hex(x) for x in tr.engines[1].rx] == [hex(x) for x in words],
                  [hex(x) for x in tr.engines[2].rx] == [hex(x) for x in words],
                  [v.kind for e in tr.engines for v in e.violations])
    if mode in ("all", "mix"):
        talk_lo = dict(IDLE_BEFORE_M1=205 * US, B1_AFTER_FALL=105 * US, B3_AFTER_B2=1 * US, CLK_AFTER_ACK=1 * US,
                       DATA_SETUP=int(1.2 * US), CLK_LOW=26 * US, CLK_HIGH=21 * US, B5_AFTER_FALL=int(1.2 * US))
        talk_hi = dict(IDLE_BEFORE_M1=1900 * US, B1_AFTER_FALL=950 * US, B3_AFTER_B2=145 * US, CLK_AFTER_ACK=55 * US,
                       DATA_SETUP=150 * US, CLK_LOW=195 * US, CLK_HIGH=97 * US, B5_AFTER_FALL=19 * US)
        lis_lo = dict(M2_AFTER_M1=1 * US, B2_AFTER_B1=1 * US, EOI_ACK_AT=206 * US, EOI_ACK_HOLD=61 * US,
                      B6_AFTER_FALL=31 * US)
        lis_hi = dict(M2_AFTER_M1=980 * US, B2_AFTER_B1=1950 * US, EOI_ACK_AT=295 * US, EOI_ACK_HOLD=98 * US,
                      B6_AFTER_FALL=980 * US)
        for name, tk, lk in (("talker lo", talk_lo, {}), ("talker hi", talk_hi, {}),
                             ("listener lo", {}, lis_lo), ("listener hi", {}, lis_hi)):
            it, il = compile_desc(att.build(**tk)), compile_desc(att.build(**lk))
            for slow in (None, 0, 1):
                specs = [EngineSpec(it, Role.P0, clock=off_by(20000) if slow == 0 else (1, 1)),
                         EngineSpec(il, Role.P1, clock=off_by(20000) if slow == 1 else (1, 1)),
                         EngineSpec(img, Role.MON)]
                s = System(specs)
                s.host_push(0, words)
                tr = s.run(6_000_000 if "hi" in name else 1_500_000)
                got, probs = check_wire(tr.wire_edges[CLK], tr.wire_edges[DATA], tol=0.03)
                print(name, "slow", slow, tr.engines[1].rx == words, tr.engines[2].rx == words,
                      [v.kind for e in tr.engines for v in e.violations], "wire", got == words, probs[:4], flush=True)
    if mode in ("all", "mon"):
        rng = random.Random(int(sys.argv[2]) if len(sys.argv) > 2 else 1)
        n = int(sys.argv[3]) if len(sys.argv) > 3 else 6
        for ext in ("lo", "hi"):
            print("mon extreme", ext, replay_mon(img, words, rng, extreme=ext))
        for k in range(n):
            ok, rx, v = replay_mon(img, words, rng, c64=bool(k % 2))
            print("mon random", k, ok, "" if ok else ([hex(x) for x in rx], v))
