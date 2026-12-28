#!/usr/bin/env python3
"""Prove that a routed gate-level netlist computes what src/*.v computes.

    python3 flow/netlist_equiv.py <netlist.v> --liberty <sg13cmos5l_stdcell_*.lib> [--work DIR] [--sabotage]

Needs yosys with the slang plugin and yosys-abc on PATH (the OSS CAD Suite). Exits 0 only on a proof.

The argument is an induction over clock edges and resets. Every flop of the netlist gets a register bit
of the RTL that it stands for, a register bit the netlist doesn't have gets a constant or another bit it
always equals, and what is left is free. Starting from any pair of states so related, ABC then proves for
every input value that all outputs and SRAM pins agree, and that every flop's clock, reset and next value
lead to states related the same way. Reset puts both sides in such a pair. The match comes from names and
random simulation, and nothing trusts it: a wrong one makes the proof fail, never pass.
"""
import argparse
import collections
import itertools
import json
import operator
import pathlib
import random
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOP = "tt_um_prot_emu_SAP"
SRAM = "RM_IHPSG13_1P_512x32_c2_bm_bist"
SRAM_BOX = ROOT / "flow" / f"blackbox-{SRAM}.v"
FALSE, TRUE = 0, 1  # AIG literals: 2 * node + inverted
WORDS = 2048        # random patterns per simulation round
ABC_SECONDS = 1800  # the proof takes 2.5 minutes


class Refused(Exception):
    """No proof: the reason goes to the log and the exit code is 1."""


# ---- Yosys: both designs down to AND, NOT, flops and the SRAMs ----

def yosys(work, name, script):
    ys, log = work / f"{name}.ys", work / f"{name}.log"
    ys.write_text(script)
    if subprocess.run(["yosys", "-q", "-l", log, ys], stdout=subprocess.DEVNULL).returncode:
        why = [line for line in log.read_text().splitlines() if re.search("ERROR|no driver|multiple", line)]
        raise Refused(f"yosys refused the {name}:\n" + "\n".join(why[-6:]) + f"\n(all of it: {log})")
    out = work / f"{name}.json"
    module = json.loads(out.read_text())["modules"][TOP]
    out.unlink()  # over 500 MB
    return module


def lower(work, name):
    return f"""hierarchy -check -top {TOP}
proc
flatten -noscopeinfo
memory_map
opt_clean
check -assert
dffunmap
simplemap
techmap
simplemap
aigmap
opt_clean
setattr -unset src
setattr -unset src c:* w:*
write_json {work}/{name}.json
"""


def read_rtl(work):
    """src/ as simulation and formal read it (no TECH_CELLS), through slang: synthesis reads it with
    Yosys's own Verilog reader, so a misreading by either shows up here."""
    info = (ROOT / "info.yaml").read_text()
    files = re.findall(r'^ *- *"(\w+\.v)"', info.split("source_files:")[1].split("pinout:")[0], re.M)
    if not files:
        raise Refused("info.yaml lists no source_files")
    paths = " ".join(str(ROOT / "src" / f) for f in files)
    return Side(yosys(work, "rtl", f"plugin -i slang\nread_slang --allow-use-before-declare --top {TOP} {paths} {SRAM_BOX}\n" + lower(work, "rtl")))


def read_netlist(work, netlist, liberty):
    side = Side(yosys(work, "netlist", f"read_liberty -ignore_miss_func {liberty}\nread_verilog {SRAM_BOX}\n"
                      f"read_verilog {netlist}\n" + lower(work, "netlist")))
    # counted in the text, so cells the reader lost can't shrink the comparison unseen
    text = netlist.read_text()
    flops = len(re.findall(r"^ *sg13cmos5l_s?df\w+ ", text, re.M))
    srams = len(re.findall(rf"^ *{SRAM} ", text, re.M))
    if (flops, srams) != (len(side.flops), len(side.srams)) or not flops or not srams:
        raise Refused(f"the netlist's text has {flops} flops and {srams} SRAMs; Yosys kept {len(side.flops)} and {len(side.srams)}")
    return side


Flop = collections.namedtuple("Flop", "q d clk clk_neg rst rst_pos reset_value names")


def own_first(names):
    """Names from the RTL, then the flow's own (`_123_`, `net123`), then the cell pins on the net (`_123_.A`)."""
    return sorted(names, key=lambda n: (bool(re.search(r"\.[A-Z]\w*$", n)), bool(re.fullmatch(r"_\d+_|net\d+", n)), n))


class Side:
    """One design: its flops and SRAMs, and what drives each net bit."""

    def __init__(self, module):
        self.driver, self.flops, self.srams, self.outputs = {}, [], {}, {}
        names = collections.defaultdict(list)
        for name, net in module["netnames"].items():
            if not net.get("hide_name"):
                for i, bit in enumerate(net["bits"]):
                    names[bit].append(name if len(net["bits"]) == 1 else f"{name}[{i + net.get('offset', 0)}]")
        for name, port in module["ports"].items():
            for i, bit in enumerate(port["bits"]):
                if port["direction"] == "input":
                    self.drive(bit, ("input", f"{name}[{i}]"))
                else:
                    self.outputs[f"{name}[{i}]"] = self.known(bit)
        for name, cell in module["cells"].items():
            kind, pins = cell["type"], {p: [self.known(b) for b in bits] for p, bits in cell["connections"].items()}
            if kind == "$_AND_":
                self.drive(pins["Y"][0], ("and", pins["A"][0], pins["B"][0]))
            elif kind == "$_NOT_":
                self.drive(pins["Y"][0], ("not", pins["A"][0]))
            elif m := re.fullmatch(r"\$_DFF_([PN])([PN])([01])_", kind):
                q = pins["Q"][0]
                self.drive(q, ("flop", len(self.flops)))
                self.flops.append(Flop(q, pins["D"][0], pins["C"][0], m[1] == "N", pins["R"][0], m[2] == "P",
                                       int(m[3]), own_first(names[q])))
            elif (m := re.fullmatch(r"\$_ALDFF_([PN])([PN])_", kind)) and pins["AD"][0] in ("0", "1"):
                # how slang writes the same flop: while L is active, load a constant
                q = pins["Q"][0]
                self.drive(q, ("flop", len(self.flops)))
                self.flops.append(Flop(q, pins["D"][0], pins["C"][0], m[1] == "N", pins["L"][0], m[2] == "P",
                                       int(pins["AD"][0]), own_first(names[q])))
            elif kind == SRAM:
                self.srams[name] = {f"{p}[{i}]": b for p, bits in pins.items() for i, b in enumerate(bits)
                                    if cell["port_directions"][p] == "input"}
                for i, bit in enumerate(pins["A_DOUT"]):
                    self.drive(bit, ("sram", f"{name}.A_DOUT[{i}]"))
            else:
                raise Refused(f"cell {name} is a {kind}: only AND, NOT, flops with an async reset and the SRAM are understood")

    def known(self, bit):
        """An x (a read past an array's end) becomes a free input of its own wherever it is used, so the
        proof covers every value it can take."""
        if bit != "x":
            return bit
        bit = f"x{len(self.driver)}"
        self.drive(bit, ("x", bit))
        return bit

    def drive(self, bit, source):
        if bit in self.driver:
            raise Refused(f"net {bit} has two drivers: {self.driver[bit]} and {source}")
        self.driver[bit] = source


# ---- And-inverter graph shared by both sides ----

class Aig:
    def __init__(self):
        self.ands, self.pis, self.hash = [], [], {}

    def pi(self, name):
        if self.ands:
            raise AssertionError("inputs come before gates in an AIGER file")
        self.pis.append(name)
        return 2 * len(self.pis)

    def and_(self, a, b):
        if a > b:
            a, b = b, a
        if a == FALSE or a == b ^ 1:
            return FALSE
        if a == TRUE or a == b:
            return b
        if (a, b) not in self.hash:
            self.ands.append((a, b))
            self.hash[a, b] = 2 * (len(self.pis) + len(self.ands))
        return self.hash[a, b]

    def support(self, lit, signal):
        """The signals (by input node) that a literal's cone reads."""
        todo, seen = [lit >> 1], set()
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                if node > len(self.pis):
                    todo += [f >> 1 for f in self.ands[node - len(self.pis) - 1]]
        return {signal[n] for n in seen if n in signal}

    def simulate(self, pi_words, mask):
        words = [0, *pi_words]
        for a, b in self.ands:
            words.append((words[a >> 1] ^ (mask if a & 1 else 0)) & (words[b >> 1] ^ (mask if b & 1 else 0)))
        return lambda lit: words[lit >> 1] ^ (mask if lit & 1 else 0)

    def write(self, path, outputs):
        def number(n):
            out = bytearray()
            while n > 127:
                out.append(n & 127 | 128)
                n >>= 7
            return bytes(out + bytes([n]))
        i, a = len(self.pis), len(self.ands)
        with open(path, "wb") as f:
            f.write(f"aig {i + a} {i} 0 {len(outputs)} {a}\n".encode())
            f.write("".join(f"{lit}\n" for lit in outputs).encode())
            for n, (x, y) in enumerate(self.ands, i + 1):
                f.write(number(2 * n - y) + number(y - x))


class Cones:
    """A side's logic in the AIG, given a literal for each flop, input and SRAM output."""

    def __init__(self, aig, side, flops, sources):
        self.aig, self.side = aig, side
        self.lits = {"0": FALSE, "1": TRUE}
        for bit, d in side.driver.items():
            if d[0] == "flop":
                self.lits[bit] = flops[d[1]]
            elif d[0] in ("input", "sram", "x"):
                self.lits[bit] = sources[d[1]]

    def lit(self, root):
        stack, open_ = [root], set()
        while stack:
            bit = stack[-1]
            if bit in self.lits:
                stack.pop()
                continue
            if bit not in self.side.driver:
                raise Refused(f"net {bit} has no driver")
            kind, *fanin = self.side.driver[bit]
            todo = [f for f in fanin if f not in self.lits]
            if todo:
                if bit in open_:
                    raise Refused(f"combinational loop through net {bit}")
                open_.add(bit)
                stack += todo
                continue
            a = [self.lits[f] for f in fanin]
            self.lits[bit] = a[0] ^ 1 if kind == "not" else self.aig.and_(*a)
            stack.pop()
        return self.lits[root]

    def next(self, flop):
        return self.lit(flop.d)

    def clock(self, flop):
        return self.lit(flop.clk) ^ flop.clk_neg

    def running(self, flop):
        return self.lit(flop.rst) ^ flop.rst_pos


def sources(aig, rtl, gate):
    """The free inputs: the pins and what the SRAMs return, which both sides share, and the RTL's x bits."""
    names = [{d[1] for d in s.driver.values() if d[0] in ("input", "sram")} for s in (rtl, gate)]
    if names[0] != names[1]:
        raise Refused(f"inputs or SRAM outputs differ: {sorted(names[0] ^ names[1])[:10]}")
    undefined = [d[1] for d in rtl.driver.values() if d[0] == "x"]
    if any(d[0] == "x" for d in gate.driver.values()):
        raise Refused("a net of the netlist has no value")
    return {n: aig.pi(n) for n in sorted(names[0]) + undefined}


# ---- Which netlist flop stands for which RTL bit: a guess the proof checks ----

Code = collections.namedtuple("Code", "bits value")  # a one-hot flop: high while the RTL bits `bits` hold `value`


def decode(code, state, one, and_):
    out = one
    for i, b in enumerate(code.bits):
        out = and_(out, state[b] if code.value >> i & 1 else state[b] ^ one)
    return out


def meaning(rtl, gate, g, h, state, one, and_=operator.and_):
    """What netlist flop g, which stands for h, holds when the RTL bits hold `state`: inverted if the two
    reset to opposite values. `state` is words of patterns (one = all ones) or AIG literals (one = 1)."""
    if isinstance(h, Code):
        reset = all(rtl.flops[b].reset_value == h.value >> i & 1 for i, b in enumerate(h.bits))
        held = decode(h, state, one, and_)
    else:
        reset, held = rtl.flops[h].reset_value, state[h]
    return held ^ one * (reset ^ gate.flops[g].reset_value)


def match_recoded(rtl, gate, name, bits, named, loose):
    """Synthesis turned register `name` one-hot: find which value each flop marks by trying them all on
    the register's own logic. `named` are its flops that kept a name. The reset value's flop is held
    inverted and lost its name, so it is one of `loose`."""
    reset = sum(rtl.flops[b].reset_value << i for i, b in enumerate(bits))
    others = [v for v in range(2 ** len(bits)) if v != reset]
    if len(others) > 7 or len(named) > len(others):
        raise Refused(f"{name}: {len(bits)} RTL bits became {len(named)} named flops; no rule here matches that")
    aig, mask, rng = Aig(), 2 ** WORDS - 1, random.Random(3)
    src = sources(aig, rtl, gate)
    r_now = [aig.pi(f"r{i}") for i in range(len(rtl.flops))]
    g_now = [aig.pi(f"g{i}") for i in range(len(gate.flops))]
    r_cone, g_cone = Cones(aig, rtl, r_now, src), Cones(aig, gate, g_now, src)
    r_next = {b: r_cone.next(rtl.flops[b]) for b in bits}
    g_next = {g: g_cone.next(gate.flops[g]) for g in named}
    by_name = {n: i for i, f in enumerate(rtl.flops) for n in f.names}
    r_word = [rng.getrandbits(WORDS) for _ in rtl.flops]
    g_word = [next((r_word[by_name[n]] for n in f.names if n in by_name), 0) for f in gate.flops]
    src_word = [rng.getrandbits(WORDS) for _ in src]
    for values in itertools.permutations(others, len(named)):
        for last in loose:
            guess = {**{g: Code(bits, v) for g, v in zip(named, values)}, last: Code(bits, reset)}
            word = list(g_word)
            for g, c in guess.items():
                word[g] = meaning(rtl, gate, g, c, r_word, mask)
            value = aig.simulate(src_word + r_word + word, mask)
            after = {b: value(n) for b, n in r_next.items()}
            if all(value(g_next[g]) == meaning(rtl, gate, g, guess[g], after, mask) for g in named):
                return guess
    raise Refused(f"{name}: recoded by synthesis, and no one-hot reading of its flops fits")


def match(rtl, gate):
    """Returns (stands_for, equals). stands_for[g]: the RTL bit (an index) or Code of netlist flop g.
    equals[r]: the constant "reset" or the RTL bit that bit r always equals, where the netlist has no r."""
    by_name = {n: i for i, f in enumerate(rtl.flops) for n in f.names}
    # `reg [3:0] txq [0:15]`: Yosys names its bits txq[row][bit], slang txq[flat], with row 0 at the top
    array = collections.defaultdict(dict)
    for n in (n for f in gate.flops for n in f.names):
        if (m := re.fullmatch(r"(.*)\[(\d+)\]\[(\d+)\]", n)) and n not in by_name:
            array[m[1]][n] = int(m[2]), int(m[3])
    for a, bits in array.items():
        width = 1 + max(b for _, b in bits.values())
        size = sum(f"{a}[{i}]" in by_name for i in range(4096))
        for n, (row, b) in bits.items():
            if (flat := f"{a}[{size - (row + 1) * width + b}]") in by_name:
                by_name[n] = by_name[flat]
    stands_for, recoded = {}, {}
    for g, f in enumerate(gate.flops):
        for n in f.names:  # an index the RTL doesn't have: synthesis recoded the register
            base = re.sub(r"\[\d+\]$", "", n)
            if n not in by_name and f"{base}[0]" in by_name:
                recoded[base] = []
    for g, f in enumerate(gate.flops):
        base = {re.sub(r"\[\d+\]$", "", n) for n in f.names} & set(recoded)
        hits = {by_name[n] for n in f.names if n in by_name}
        if base:
            recoded[base.pop()].append(g)
        elif len(hits) == 1:
            stands_for[g] = hits.pop()
    for name, named in recoded.items():
        bits = tuple(itertools.takewhile(lambda b: b is not None, (by_name.get(f"{name}[{i}]") for i in itertools.count())))
        loose = [g for g in range(len(gate.flops)) if g not in stands_for and g not in named]
        stands_for |= match_recoded(rtl, gate, name, bits, named, loose)

    # the rest by behaviour: start with all in one class, and split a class whose members' next values
    # differ in a random simulation where members of a class are equal (relative to reset)
    aig = Aig()
    src = sources(aig, rtl, gate)
    r_now = [aig.pi(f"r{i}") for i in range(len(rtl.flops))]
    g_now = [aig.pi(f"g{i}") for i in range(len(gate.flops))]
    r_cone, g_cone = Cones(aig, rtl, r_now, src), Cones(aig, gate, g_now, src)
    loose = [g for g in range(len(gate.flops)) if g not in stands_for]
    items = [("r", i) for i in range(len(rtl.flops))] + [("g", g) for g in loose]
    flop = {("r", i): f for i, f in enumerate(rtl.flops)} | {("g", g): gate.flops[g] for g in loose}
    after = {i: (r_cone if i[0] == "r" else g_cone).next(flop[i]) for i in items}
    kind = dict.fromkeys(items, 0)  # class 0 holds what never leaves its reset value
    rng, mask, quiet = random.Random(1), 2 ** WORDS - 1, 0

    def biased():
        a, b = rng.getrandbits(WORDS), rng.getrandbits(WORDS)
        return rng.choice([a, a, a & b, a | b])

    while quiet < 12:
        word = collections.defaultdict(biased, {0: 0})
        now = {i: word[kind[i]] ^ mask * flop[i].reset_value for i in items}
        r_word = [now["r", i] for i in range(len(rtl.flops))]
        g_word = [now[("g", g)] if ("g", g) in now else
                  meaning(rtl, gate, g, stands_for[g], r_word, mask) for g in range(len(gate.flops))]
        value = aig.simulate([biased() for _ in src] + r_word + g_word, mask)
        ids = {(0, 0): 0}
        new = {i: ids.setdefault((kind[i], value(after[i]) ^ mask * flop[i].reset_value), len(ids)) for i in items}
        quiet = quiet + 1 if len(ids) == len(set(kind.values()) | {0}) else 0
        kind = new

    classes = collections.defaultdict(list)
    for (side, i), k in kind.items():
        if side == "r":
            classes[k].append(i)
    # members random patterns couldn't tell apart (two bits of a register that is rarely written): each
    # flop takes the bit, not yet taken, whose next value reads the most similar set of signals
    signal = {lit >> 1: ("pin", n) for n, lit in src.items() if not n.startswith("x")}
    signal |= {lit >> 1: kind["r", i] for i, lit in enumerate(r_now)}
    signal |= {g_now[g] >> 1: kind.get(("g", g), kind["r", h] if isinstance(h, int) else h)
               for g, h in [(g, stands_for.get(g)) for g in range(len(gate.flops))]}
    taken = set()
    for g in loose:
        mates = classes[kind["g", g]]
        if not mates:
            raise Refused(f"no RTL register behaves like netlist flop {gate.flops[g].names[0]}")
        if len(mates) > 1:
            reads = aig.support(after["g", g], signal)
            mates = sorted(mates, key=lambda i: (i in taken, len(reads ^ aig.support(after["r", i], signal))))
        stands_for[g] = mates[0]
        taken.add(mates[0])
    held = {b for h in stands_for.values() for b in (h.bits if isinstance(h, Code) else (h,))}
    equals = {}
    for i in set(range(len(rtl.flops))) - held:
        twin = [m for m in classes[kind["r", i]] if m in held]
        if kind["r", i] == 0:
            equals[i] = "reset"
        elif twin:
            equals[i] = twin[0]
    return stands_for, equals


# ---- The proof ----

def obligations(rtl, gate, stands_for, equals):
    """The AIG and the list of (what, RTL literal, netlist literal) that must agree for every input."""
    aig = Aig()
    src = sources(aig, rtl, gate)
    free = [aig.pi(f"state{i}") if i not in equals else None for i in range(len(rtl.flops))]
    now = [free[i] if i not in equals else
           rtl.flops[i].reset_value if equals[i] == "reset" else
           free[equals[i]] ^ rtl.flops[i].reset_value ^ rtl.flops[equals[i]].reset_value for i in range(len(rtl.flops))]

    r_cone = Cones(aig, rtl, now, src)
    g_cone = Cones(aig, gate, [meaning(rtl, gate, g, stands_for[g], now, 1, aig.and_) for g in range(len(gate.flops))], src)
    after = [r_cone.next(f) for f in rtl.flops]
    todo = [(f"output {n}", r_cone.lit(b), g_cone.lit(gate.outputs[n])) for n, b in rtl.outputs.items()]
    for name, pins in rtl.srams.items():
        todo += [(f"SRAM {name}.{p}", r_cone.lit(b), g_cone.lit(gate.srams[name][p])) for p, b in pins.items()]
    for g, f in enumerate(gate.flops):
        r = stands_for[g]
        name = rtl.flops[r.bits[0] if isinstance(r, Code) else r].names[0]
        todo.append((f"next value of {name}", meaning(rtl, gate, g, r, after, 1, aig.and_), g_cone.next(f)))
        for b in r.bits if isinstance(r, Code) else (r,):
            todo.append((f"reset of {name}", r_cone.running(rtl.flops[b]), g_cone.running(f)))
            todo.append((f"clock of {name}", r_cone.clock(rtl.flops[b]), g_cone.clock(f)))
    for i, e in equals.items():
        f = rtl.flops[i]
        if e == "reset":
            todo.append((f"{f.names[0]} stays {f.reset_value}", after[i], f.reset_value))
        else:
            twin = rtl.flops[e]
            todo += [(f"{f.names[0]} follows {twin.names[0]}", after[i], after[e] ^ f.reset_value ^ twin.reset_value),
                     (f"reset of {f.names[0]}", r_cone.running(f), r_cone.running(twin)),
                     (f"clock of {f.names[0]}", r_cone.clock(f), r_cone.clock(twin))]
    return aig, todo


def prove(work, aig, todo):
    """ABC proves every pair equal, or this raises with the pairs that differ."""
    rng, mask = random.Random(2), 2 ** WORDS - 1
    for _ in range(4):  # random patterns first: they name what differs, ABC's verdict names one output
        value = aig.simulate([rng.getrandbits(WORDS) for _ in aig.pis], mask)
        bad = [what for what, a, b in todo if value(a) != value(b)]
        if bad:
            raise Refused(f"{len(bad)} of {len(todo)} points differ in simulation: " + "; ".join(bad[:8]))
    aig.write(work / "rtl.aig", [a for _, a, _ in todo])
    aig.write(work / "gate.aig", [b for _, _, b in todo])
    # ABC's own limits (20 s, 10,000 conflicts) end undecided, which is a refusal too
    out = subprocess.run(["yosys-abc", "-c", f"cec -n -T {ABC_SECONDS} -C 1000000 {work}/rtl.aig {work}/gate.aig"],
                         text=True, capture_output=True).stdout
    (work / "abc.log").write_text(out)
    if m := re.search(r"^Verification failed for at least \d+ outputs: *((?:po\d+ ?)+)", out, re.M):
        raise Refused("ABC found an input that tells the sides apart at " + "; ".join(todo[int(n)][0] for n in re.findall(r"\d+", m[1])))
    if not re.search(r"^Networks are equivalent", out, re.M):
        raise Refused("ABC proved nothing:\n" + out[-500:])


def check(work, rtl, gate, matched=None):
    if set(rtl.outputs) != set(gate.outputs) or not rtl.outputs:
        raise Refused(f"outputs differ: {sorted(set(rtl.outputs) ^ set(gate.outputs))}")
    if {n: set(p) for n, p in rtl.srams.items()} != {n: set(p) for n, p in gate.srams.items()}:
        raise Refused(f"SRAMs or their pins differ: {sorted(rtl.srams)} and {sorted(gate.srams)}")
    if matched:  # by flop name, from the netlist before it was damaged: no refusal is down to a poor match
        stands_for, equals = {g: matched[0][f.names[0]] for g, f in enumerate(gate.flops)}, matched[1]
    else:
        stands_for, equals = match(rtl, gate)
    aig, todo = obligations(rtl, gate, stands_for, equals)
    least = len(gate.outputs) + sum(len(p) for p in gate.srams.values()) + 3 * len(gate.flops)
    if not gate.flops or len(todo) < least:
        raise Refused(f"only {len(todo)} points to compare, and the netlist has {least}")
    prove(work, aig, todo)
    return stands_for, equals, aig, todo


# ---- Damaged netlists, each of which must be refused ----

Cell = collections.namedtuple("Cell", "kind name pins start end")


def cells(text):
    found = []
    for m in re.finditer(r"^ *(\w+) (\\\S+ |\w+) \((\..*?)\);", text, re.M | re.S):
        pins = {p: re.sub(r"\s+", " ", v).strip() for p, v in re.findall(r"\.(\w+)\((.*?)\)(?=,|$)", m[3], re.S)}
        found.append(Cell(m[1], m[2], pins, m.start(), m.end()))
    return found


def sabotages(text):
    """(what, the point that must be refused, the damaged netlist), each with one fault."""
    all_ = cells(text)
    flops = {c.pins["Q"].lstrip("\\"): c for c in all_ if re.match(r"sg13cmos5l_s?df", c.kind)}
    d_of = {c.pins["D"]: c for c in flops.values()}

    def edit(cell, kind=None, extra="", **pins):
        body = ", ".join(f".{p}({v} )" for p, v in {**cell.pins, **pins}.items())
        return f"{text[:cell.start]} {kind or cell.kind} {cell.name} ({body});\n{extra}{text[cell.end:]}"

    scratch, poly = flops["scratch[3]"], flops["crc_poly[0]"]
    nand = next(c for c in all_ if c.kind == "sg13cmos5l_nand2_1" and c.pins["Y"] in d_of)
    buf = next(c for c in all_ if c.kind == "sg13cmos5l_buf_1" and c.pins["X"] in d_of)
    sram = next(c for c in all_ if c.kind == SRAM)
    addr = sram.pins["A_ADDR"].strip("{} ").split(", ")
    addr[0], addr[5] = addr[5], addr[0]
    yield "a gate swapped (nand2 to nor2)", "next value of", edit(nand, "sg13cmos5l_nor2_1")
    yield "a net inverted (buffer to inverter)", "next value of", edit(buf._replace(pins={"A": buf.pins["A"], "Y": buf.pins["X"]}), "sg13cmos5l_inv_1")
    yield "a flop's reset dropped", "reset of", edit(flops["scratch[0]"], RESET_B="1'b1")
    yield "a flop reset by the pin, not the synchronizer", "reset of", edit(flops["u_eng1.fpc[0]"], RESET_B="rst_n")
    yield "a register stuck", "next value of scratch[3]", edit(scratch, D=scratch.pins["Q"])
    yield "a flop on the wrong clock", "clock of", edit(scratch, CLK="ui_in[0]")
    yield "two flops' inputs swapped", "next value of crc_poly", edit(poly, D=flops["crc_poly[1]"].pins["D"])
    yield "two SRAM address pins swapped", "SRAM u_col", edit(sram, A_ADDR="{" + ", ".join(addr) + " }")
    # a trigger 2**-32 of the states pull: random simulation won't see it, only the proof can
    nets = [flops[f"u_eng0.now_r[{i}]"].pins["Q"] for i in range(24)] + [flops[f"scratch[{i}]"].pins["Q"] for i in range(8)]
    trap, level = "", 0
    while len(nets) > 1:
        out = [f"trap_{level}_{i}" for i in range(len(nets) // 4 or 1)]
        kind, pins = ("and4", "ABCD") if len(nets) >= 4 else ("and2", "AB")
        for i, o in enumerate(out):
            fan = ", ".join(f".{p}({n} )" for p, n in zip(pins, nets[i * 4:]))
            trap += f" wire {o};\n sg13cmos5l_{kind}_1 {o}_g (.X({o}), {fan});\n"
        nets, level = out, level + 1
    trap += f" wire trap_d;\n sg13cmos5l_xor2_1 trap_g (.X(trap_d), .A({nets[0]}), .B({scratch.pins['D']} ));\n"
    yield "one state in 2**32 stores a wrong bit", "ABC found an input that tells the sides apart at next value of scratch[3]", edit(scratch, extra=trap, D="trap_d")
    yield "a flop missing", "no driver", text[:scratch.start] + text[scratch.end:]
    yield "every cell missing", "no driver", text[:all_[0].start] + "\nendmodule\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("netlist", type=pathlib.Path)
    ap.add_argument("--liberty", type=pathlib.Path, required=True, help="the PDK's standard-cell functions")
    ap.add_argument("--work", type=pathlib.Path, default=pathlib.Path("equiv-work"))
    ap.add_argument("--sabotage", action="store_true", help="then damage the netlist in 11 ways and fail unless each copy is refused")
    a = ap.parse_args()
    a.work.mkdir(parents=True, exist_ok=True)
    rtl, gate = read_rtl(a.work), read_netlist(a.work, a.netlist, a.liberty)
    stands_for, equals, aig, todo = check(a.work, rtl, gate)
    report(rtl, gate, stands_for, equals, aig, todo)
    if a.sabotage:
        matched = {gate.flops[g].names[0]: h for g, h in stands_for.items()}, equals
        missed = [what for what, where, text in sabotages(a.netlist.read_text())
                  if not refused(a, rtl, matched, what, where, text)]
        if missed:
            raise Refused(f"damaged netlists not refused where they were damaged: {missed}")


def refused(a, rtl, matched, what, where, text):
    damaged = a.work / "damaged.v"
    damaged.write_text(text)
    try:
        check(a.work, rtl, read_netlist(a.work, damaged, a.liberty), matched)
        reason = "proven equal"
    except Refused as e:
        reason = str(e)
    ok = reason != "proven equal" and where in reason
    print(f"{'refused' if ok else 'MISSED'}: {what}: {' '.join(reason.split())[:300]}", flush=True)
    return ok


def report(rtl, gate, stands_for, equals, aig, todo):
    kinds = collections.Counter("one-hot" if isinstance(h, Code) else
                                "inverted" if rtl.flops[h].reset_value != gate.flops[g].reset_value else "same"
                                for g, h in stands_for.items())
    held = {b for h in stands_for.values() for b in (h.bits if isinstance(h, Code) else (h,))}
    name = lambda i: rtl.flops[i].names[0]
    unused = [i for i in range(len(rtl.flops)) if i not in held and i not in equals]
    print(f"PROVEN: the netlist and src/ agree at all {len(todo)} points, for every input and every related state")
    points = collections.Counter(re.match(r"output|SRAM|next value|reset|clock|", what)[0] for what, _, _ in todo)
    print("  " + ", ".join(f"{n} {what or 'constant or duplicate RTL bit'}" for what, n in points.items()))
    print(f"  {sum(a == b for _, a, b in todo)} of them equal by structure, the rest by ABC over {len(aig.ands)} AND gates")
    print(f"  {len(gate.flops)} netlist flops, all matched to {len(held)} of {len(rtl.flops)} RTL bits: {dict(kinds)}")
    for g, h in stands_for.items():
        if isinstance(h, Code):
            print(f"    one-hot: {gate.flops[g].names[0]} is {[name(b) for b in h.bits]} == {h.value} (first bit lowest)")
    for i, e in sorted(equals.items()):
        print(f"    no flop: {name(i)} always equals {rtl.flops[i].reset_value if e == 'reset' else name(e)}")
    for i in unused:
        print(f"    no flop: {name(i)} is free: no value of it changes any point")


if __name__ == "__main__":
    try:
        main()
    except Refused as e:
        sys.exit(f"REFUSED: {e}")
