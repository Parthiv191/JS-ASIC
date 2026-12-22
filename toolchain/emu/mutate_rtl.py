"""Mutation testing for the RTL (verification.md §1): plant one small bug at a time in a Verilog
file under src/, run co-sim and the RTL tests against it, and list the mutants nothing kills. The
Verilog counterpart of mutate.py: a survivor is a test gap or an equivalent mutant (one that
changes nothing the chip's pins, registers or trace port show); triage says which.

    cd toolchain && python -m emu.mutate_rtl src/engine.v [--sample 300 --seed 1] [--workers 4]
        [--stages directed,protocols] [--json out.json]    then --report out.json, --show --only 12,40

Run it from Git Bash with cocotb's Windows workaround in place (the machine notes in the co-sim
README): `make`, `sh` and `iverilog` on PATH, as for `cd test && make`.

| Operator | Mutant |
|---|---|
| `cmp` | `<` ↔ `<=`, `>` ↔ `>=`, `==` ↔ `!=` (a `<=` counts as a compare only inside brackets or after the statement's own assignment) |
| `bool` | `&&` ↔ `||` |
| `bin` | binary `&` ↔ `|`, `^` → `|`, `+` ↔ `-`, `<<` ↔ `>>` |
| `red` | reduction `&` ↔ `|`, `^` → `|` |
| `not` | `!x` → `x`, `~x` → `x` |
| `if` | `if (c)` → `if (1'b0)`, `if (1'b1)` (in always blocks and functions) |
| `tern` | `c ? a : b` → `1'b1 ? a : b`, `1'b0 ? a : b` (`?:` binds loosest, so `c` runs back to the expression's start) |
| `int` | a literal n → n + 1, n - 1 (in its width; a 1-bit one flips; not below 0 unsized) |
| `del` | an assignment in an always block or function → `;` |

Left alone: declarations up to their `=` (widths, ports), the module and function headers,
sensitivity lists, numbers inside `[...]` (bit and part selects), `initial` blocks and anything
under an `ifdef` naming FORMAL.

Each mutant runs the stages in order and stops at the first that fails (STAGES: the fast directed
co-sim tests, the protocol and random ones, the library protocols, the FZ programs and the two
engines together, which between them are the whole co-sim module but `test_time_clamp` and
`test_window_at_the_clamp`, which run only with COSIM_SLOW=1, then devOps's RTL tests; `formal` runs formal/'s proofs and bounded
checks that read the target, FORMAL, with sby from `--formal-tools`). A stage whose simulator
dies with no results is a crash, not a kill (most likely the machine, such as a worker out of
memory), and `--resume` runs those again; cocotb's random seed is fixed (COCOTB_RANDOM_SEED, 1
unless set), so devOps's tests that draw from `random` draw the same in every run.
`--survivors` reruns an earlier run's survivors, found again by their code, on later stages
(less the reviewed equivalents, unless `--with-equivalents`). `--resume` continues a run only on
the code and tests it ran on (`tree`, a hash of what the workers copy).
Each worker has its own copy of src/, test/, formal/ and the model, so builds and the testbench's
files never collide; at most 4 workers on a 16 GB machine (as for mutate.py). A stage's time limit is
3 x its clean run under the same load, plus a minute for the build."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

_TOK = re.compile(r"""
    (?P<ws>\s+)
  | (?P<com>//[^\n]*|/\*.*?\*/)
  | (?P<str>"(?:\\.|[^"\\\n])*")
  | (?P<dir>`[A-Za-z_]\w*)
  | (?P<num>(?:\d[\d_]*[ \t]*)?'[sS]?[bBoOdDhH][ \t]*[0-9a-fA-FxXzZ_?]+|\d[\d_]*)
  | (?P<id>[A-Za-z_][\w$]*|\$[A-Za-z_][\w$]*|\\\S+)
  | (?P<op><<<|>>>|===|!==|==|!=|<=|>=|&&|\|\||<<|>>|\+:|-:|\*\*|~&|~\||~\^|\^~|[-+*/%<>=!~&|^?:;,.(){}\[\]\#@])
""", re.X | re.S)

_SIZED = re.compile(r"(?:(\d[\d_]*)[ \t]*)?'([sS]?)([bBoOdDhH])[ \t]*([0-9a-fA-F_]+)$")

KEYWORDS = {"if", "else", "case", "casez", "casex", "endcase", "begin", "end", "always", "assign",
            "module", "endmodule", "function", "endfunction", "task", "endtask", "initial",
            "generate", "endgenerate", "for", "default", "posedge", "negedge", "or", "and", "not"}
DECL = {"input", "output", "inout", "reg", "wire", "integer", "genvar", "localparam", "parameter",
        "real", "time", "logic"}
_CMP = {"==": "!=", "!=": "==", "===": "!==", "!==": "===", "<": "<=", "<=": "<", ">": ">=", ">=": ">"}
_BIN = {"&": "|", "|": "&", "^": "|", "+": "-", "-": "+", "<<": ">>", ">>": "<<", "<<<": ">>>",
        ">>>": "<<<"}
_RED = {"&": "|", "|": "&", "^": "|"}


@dataclass(frozen=True)
class Tok:
    kind: str
    text: str
    start: int
    end: int


def lex(text: str) -> list[Tok]:
    """The significant tokens (no whitespace or comments)."""
    out, pos = [], 0
    while pos < len(text):
        m = _TOK.match(text, pos)
        if not m:
            line = text.count("\n", 0, pos) + 1
            raise ValueError(f"line {line}: can't read {text[pos:pos + 20]!r}")
        if m.lastgroup not in ("ws", "com"):
            out.append(Tok(m.lastgroup, m.group(), m.start(), m.end()))
        pos = m.end()
    return out


@dataclass(frozen=True)
class Mutant:
    index: int   # the site's number in source order: `apply` finds it the same way
    line: int
    block: str   # the enclosing function, "always@<line>", or "<module>"
    op: str      # the operator (module docstring)
    desc: str    # what changed, e.g. "< -> <="
    start: int   # the replaced span of the source, in characters
    end: int
    new: str
    code: str = ""  # the source line, stripped
    nth: int = 0    # how many earlier mutants share (desc, code): with them, the review key

    def key(self, file: str) -> tuple:
        return (file, self.desc, self.code, self.nth)


def _int_mutants(tok: str) -> list[str]:
    m = _SIZED.match(tok)
    if m:
        size = int(m.group(1).replace("_", "")) if m.group(1) else 32
        digits = m.group(4).replace("_", "")
        base = {"b": 2, "o": 8, "d": 10, "h": 16}[m.group(3).lower()]
        v, mask = int(digits, base), (1 << size) - 1
        fmt = {2: "b", 8: "o", 10: "d", 16: "x"}[base]
        up = any(c.isupper() for c in digits)
        out = []
        for nv in sorted({(v + 1) & mask, (v - 1) & mask} - {v}):
            ds = format(nv, fmt)
            out.append(f"{m.group(1) or ''}'{m.group(2)}{m.group(3)}{ds.upper() if up else ds}")
        return out
    if "'" in tok:
        return []  # x, z or ? digits
    v = int(tok.replace("_", ""))
    return [str(v + 1)] + ([str(v - 1)] if v > 0 else [])


def sites(text: str) -> list[Mutant]:
    """Every mutant of a Verilog source, in source order."""
    toks = lex(text)
    found: list[tuple[str, str, int, int, str, str]] = []  # op, desc, start, end, new, block
    stack: list[tuple[str, int | None]] = []   # open brackets; the int marks an if's condition
    ifdefs: list[list] = []                    # [directive, name, in_else]
    skip_semi = False   # in a module or function header, or a declaration before its '='
    decl = False        # in a declaration (its initializer, once past '=')
    assign = False      # in an assign statement
    proc: dict | None = None  # the always block or function being read
    assigned = False    # the current statement has passed its assignment
    boundary = 0        # the current statement's first token (procedural code)
    assign_at = -1      # the current statement's assignment operator
    i, n = 0, len(toks)

    def emit(op, desc, start, end, new):
        found.append((op, desc, start, end, new, proc["name"] if proc else "<module>"))

    def formal() -> bool:
        return any("FORMAL" in name and ((d == "`ifdef") != in_else) for d, name, in_else in ifdefs)

    def nxt(k: int) -> Tok | None:
        return toks[k] if k < n else None

    while i < n:
        t = toks[i]
        x = t.text
        if t.kind == "dir":
            if x in ("`ifdef", "`ifndef", "`elsif"):
                if x == "`elsif" and ifdefs:
                    ifdefs.pop()
                ifdefs.append([x if x != "`elsif" else "`ifdef", toks[i + 1].text, False])
                i += 2
                continue
            if x == "`else" and ifdefs:
                ifdefs[-1][2] = True
            elif x == "`endif" and ifdefs:
                ifdefs.pop()
            else:  # `define, `include, `timescale, `default_nettype ...: the rest of the line
                eol = text.find("\n", t.end)
                eol = len(text) if eol < 0 else eol
                i += 1
                while i < n and toks[i].start < eol:
                    i += 1
                continue
            i += 1
            continue
        if formal():
            i += 1
            continue
        mut = not skip_semi and not (decl and not assigned) and not (proc and proc["kind"] == "initial")
        in_br = any(b == "[" for b, _ in stack)
        prev = toks[i - 1] if i > 0 else None

        # brackets
        if x in ("(", "[", "{"):
            mark = i if (proc and prev is not None and prev.text == "if" and x == "(") else None
            stack.append((x, mark))
            i += 1
            continue
        if x in (")", "]", "}"):
            _, mark = stack.pop() if stack else ("", None)
            if mark is not None and mut and i > mark + 1 and proc["kind"] != "initial":
                a, b = toks[mark + 1].start, toks[i - 1].end
                emit("if", "if (c) -> if (1'b0)", a, b, "1'b0")
                emit("if", "if (c) -> if (1'b1)", a, b, "1'b1")
            if not stack and proc:
                boundary = i + 1
            i += 1
            continue

        if t.kind == "id" and x in ("module", "task") and not stack:
            skip_semi = True
        elif t.kind == "id" and x == "function" and not stack:
            k = i + 1
            while k < n and toks[k].text != ";":
                k += 1
            proc = {"kind": "function", "name": toks[k - 1].text, "style": "func", "depth": 0}
            skip_semi = True
        elif t.kind == "id" and x in ("endfunction", "endtask"):
            proc = None
        elif t.kind == "id" and x in ("always", "always_ff", "always_comb", "initial") and not stack:
            kind = "initial" if x == "initial" else "always"
            k = i + 1
            if k < n and toks[k].text == "@":
                k += 1
                if toks[k].text == "(":
                    depth = 0
                    while True:
                        depth += {"(": 1, ")": -1}.get(toks[k].text, 0)
                        k += 1
                        if depth == 0:
                            break
                else:
                    k += 1  # @*
            line = text.count("\n", 0, t.start) + 1
            style = {"begin": "begin", "case": "case", "casez": "case", "casex": "case"}.get(
                toks[k].text if k < n else "", "stmt")
            proc = {"kind": kind, "name": f"always@{line}", "style": style, "depth": 0}
            boundary, assigned = k, False
            i = k
            continue
        elif t.kind == "id" and x in DECL and not stack and not assign:
            decl, assigned = True, False
        elif t.kind == "id" and x == "assign" and not stack:
            assign, assigned = True, False
        elif t.kind == "id" and proc and x == "begin":
            proc["depth"] += 1
            boundary = i + 1
            if nxt(i + 1) is not None and toks[i + 1].text == ":":
                boundary = i + 3
        elif t.kind == "id" and proc and x in ("case", "casez", "casex"):
            proc["depth"] += 1
        elif t.kind == "id" and proc and x in ("end", "endcase"):
            proc["depth"] -= 1
            boundary = i + 1
            after = nxt(i + 1)
            if proc["depth"] == 0 and proc["style"] != "func" and (proc["style"] != "stmt" or after is None
                                                                    or after.text != "else"):
                proc = None
        elif t.kind == "id" and proc and x == "else":
            boundary = i + 1
        elif x == ";" and not stack:
            if skip_semi:
                skip_semi = False
            decl = assign = assigned = False
            boundary = i + 1
            after = nxt(i + 1)
            if proc and proc["style"] == "stmt" and proc["depth"] == 0 and (after is None or after.text != "else"):
                proc = None
        elif x == ":" and proc and not stack and not assigned and prev is not None and prev.text != "begin":
            boundary = i + 1   # a case label (a ternary's ':' comes after the assignment)
        elif skip_semi:
            pass
        elif x == "=" and not stack:
            if decl or assign:
                assigned, assign_at = True, i
            elif proc and not assigned:
                if proc["kind"] != "initial":
                    _delete(toks, boundary, i, emit, text)
                assigned, assign_at = True, i
        elif x == "<=" and not stack and proc and not assigned and not decl and not assign:
            if proc["kind"] != "initial":
                _delete(toks, boundary, i, emit, text)
            assigned, assign_at = True, i
        elif mut and t.kind == "num" and not in_br:
            for new in _int_mutants(x):
                emit("int", f"{x} -> {new}", t.start, t.end, new)
        elif mut and t.kind == "op":
            binary = prev is not None and (prev.kind == "num" or (prev.kind == "id" and prev.text not in KEYWORDS)
                                           or prev.text in (")", "]", "}"))
            if x in _CMP:
                emit("cmp", f"{x} -> {_CMP[x]}", t.start, t.end, _CMP[x])
            elif x in ("&&", "||"):
                new = "||" if x == "&&" else "&&"
                emit("bool", f"{x} -> {new}", t.start, t.end, new)
            elif binary and x in _BIN:
                emit("bin", f"{x} -> {_BIN[x]}", t.start, t.end, _BIN[x])
            elif not binary and x in _RED:
                emit("red", f"{x}x -> {_RED[x]}x", t.start, t.end, _RED[x])
            elif not binary and x in ("!", "~"):
                after = nxt(i + 1)
                if after is not None and (after.kind in ("id", "num") or after.text in ("(", "{", "!", "~")):
                    emit("not", f"{x}x -> x", t.start, t.end, "")
            elif x == "?":
                k, depth = i - 1, 0   # back to the start of the condition
                while k >= 0:
                    c = toks[k].text
                    if c in (")", "]", "}"):
                        depth += 1
                    elif c in ("(", "[", "{"):
                        if depth == 0:
                            break
                        depth -= 1
                    elif depth == 0 and (c in ("=", ",", "?", ":", ";") or k == assign_at
                                         or (toks[k].kind == "id" and c in KEYWORDS)):
                        break
                    k -= 1
                if k + 1 < i:
                    a, b = toks[k + 1].start, toks[i - 1].end
                    emit("tern", "c ? a : b -> 1'b1 ? a : b", a, b, "1'b1")
                    emit("tern", "c ? a : b -> 1'b0 ? a : b", a, b, "1'b0")
        i += 1

    out, seen = [], {}
    for k, (op, desc, start, end, new, block) in enumerate(found):
        line = text.count("\n", 0, start) + 1
        code = text.splitlines()[line - 1].strip()
        nth = seen.get((desc, code), 0)
        seen[(desc, code)] = nth + 1
        out.append(Mutant(k, line, block, op, desc, start, end, new, code, nth))
    return out


def _delete(toks: list[Tok], first: int, at: int, emit, text: str) -> None:
    """`lhs <= rhs;` or `lhs = rhs;` starting at token `first`, its operator at `at` -> `;`."""
    if first >= at or toks[first].kind != "id" or toks[first].text in KEYWORDS:
        return
    depth, k = 0, at
    while k < len(toks):
        c = toks[k].text
        depth += c in ("(", "[", "{")
        depth -= c in (")", "]", "}")
        if c == ";" and depth == 0:
            break
        k += 1
    if k == len(toks):
        return
    stmt = " ".join(text[toks[first].start:toks[k].end].split())
    emit("del", f"del: {stmt[:60]}", toks[first].start, toks[k].end, ";")


def apply(text: str, index: int) -> str:
    """`text` with mutant `index` applied: its span replaced, the rest kept as written."""
    ms = sites(text)
    if not 0 <= index < len(ms):
        raise IndexError(f"no mutant {index}: {len(ms)} sites")
    m = ms[index]
    return text[:m.start] + m.new + text[m.end:]


def diff(text: str, index: int, context: int = 2) -> str:
    a = text.splitlines()
    b = apply(text, index).splitlines()
    lines = list(difflib.unified_diff(a, b, lineterm="", n=context))
    return "\n".join(lines[2:])


# ---- running them ----

# test name regexes for cocotb's COCOTB_TEST_FILTER (re.search on "module.test/params"); no ' or $
_DIRECTED = (r"test_cosim\.test_(untimed|input_at_now_1|idle_0_start|hold_cond|cond_\w+|xfer_follower|"
             r"clocked_follower_checks|xfer_stretch|xfer_owner_late|fifo_src_empty|fifo_src_late|uart_late_host|uart_late_host_stop|pop_stall_rebases_once|master_runs_no_detector|shared_step|"
             r"raw_evt|raw_delay_0|od_readback|od_release|od_letgo|mark_irq|illegal|role_branches|glitch_on_the_receiver|"
             r"back_to_back_flags|both_engines_status|rxdata_polled|soft_reset|reset_state|hold_follower_at_sample|"
             r"to_cleared_by_next_step|bus_cond_bound|select_stop_mid_xfer|od_letgo_stretched|crc|trial|"
             r"no_invariant_fired)\b")
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|midi_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|spiflash_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|quadrature_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|servo_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|em4100_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|sirc_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
_PROTOCOLS = (r"test_cosim\.test_(uart_frame|spi_protocol|i2c_protocol|wiegand_protocol|nec_protocol|spdif_protocol|sbus_protocol|j1850_protocol|cec_protocol|i2s_protocol|dali_protocol|microwire_protocol|swd_protocol|rc5_protocol|random_program|random_bus_program|"
              r"random_lead_program|random_spi_program|random_spi_lead_program|random_program_captured|random_stop|random_late_host|"
              r"no_invariant_fired)\b")
_LIBRARY = (r"test_cosim\.test_(i2c_reg_protocol|their_controllers_into_our_targets|i2c_short_ldelay|"
            r"uart_protocol|uart_parity_protocol|lin_protocol|dmx512_\w+|onewire_\w+|mdio_\w+|jtag_\w+|"
            r"ps2_\w+|ws2812_protocol|hd44780_protocol|back_to_back|time_clamp|window_at_the_clamp|no_invariant_fired)\b")
_FZ = r"test_cosim\.test_(random_fz_program|fz_auto_tokens|fuzz_campaign_loops_on_the_chip|no_invariant_fired)\b"
_BOTH = r"test_cosim\.test_(both_engines|random_program_both_engines|no_invariant_fired)\b"
STAGES = {  # name: (directory under the repo, filter); each runs if the stages before it passed
    "directed": ("test/cosim", _DIRECTED),
    "protocols": ("test/cosim", _PROTOCOLS),
    "library": ("test/cosim", _LIBRARY),     # directed .. both together are every co-sim test
    "fz": ("test/cosim", _FZ),
    "both": ("test/cosim", _BOTH),
    "cosim": ("test/cosim", ""),
    "rtl": ("test", ""),
    "formal": ("formal", ""),   # the proofs and bounded checks that read the target (FORMAL)
}
# formal/'s folders: (sby file, the tasks the formal stage runs). Each task asserts, as a proof or
# a bounded check; the reach and cover tasks, which only show a case is reachable, are left out.
# FORMAL_LEFT_OUT: folders the stage doesn't run, and why (a test checks every folder is in one)
FORMAL_LEFT_OUT = {"host_fifo": "its proof doesn't converge (formal/README.md)"}
FORMAL = {
    "bus": ("bus.sby", ("prove",)),
    "fetch": ("fetch.sby", ("prove",)),
    "letgo_halt": ("letgo_halt.sby", ("prove_e0", "prove_e1")),
    "host_spi": ("host_spi.sby", ("prove",)),
    "fuzz_budget": ("fuzz_budget.sby", ("next", "end", "hang")),
}
PARTS = ("src", "test", "toolchain/emu", "toolchain/tests/heldout", "formal")
_PATTERNS = shutil.ignore_patterns("sim_build", "__pycache__", "*.pyc", "*.fst", "*.vcd", "results*.xml",
                                   "*.log", "gate_level_netlist.v", "*.egg-info")


def _IGNORE(root: str, names: list[str]) -> set[str]:
    """What a worker doesn't copy: build and result files, and in a formal/ folder sby's work
    folders (a proof's folder holds only files of its own)."""
    skip = set(_PATTERNS(root, names))
    p = Path(root)
    if p.parent.name == "formal":
        skip |= {n for n in names if (p / n).is_dir()}
    return skip


@dataclass(frozen=True)
class Outcome:
    mutant: Mutant
    status: str      # "killed" | "survived" | "timeout" | "error" (it doesn't build) | "crash" (no results)
    stage: str       # the stage that killed it, or the last one run
    seconds: float
    first_fail: str  # the first failing test, when killed


def tree(repo: Path) -> str:
    """A hash of what a worker copies (PARTS, less what _IGNORE skips): the code and tests a run's
    outcomes hold for. --resume needs the same, so a run can't mix outcomes from two trees."""
    h = hashlib.sha256()
    for part in PARTS:
        for root, dirs, files in os.walk(repo / part):
            skip = _IGNORE(root, dirs + files)
            dirs[:] = sorted(d for d in dirs if d not in skip)
            for name in sorted(f for f in files if f not in skip):
                f = Path(root) / name
                h.update(f.relative_to(repo).as_posix().encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def _copy(repo: Path, dst: Path) -> None:
    for part in PARTS:
        src = repo / part
        out = dst / part
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, out, ignore=_IGNORE)


def _kill(p: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def formal_runs(root: Path, target: str) -> list[tuple[str, str, tuple[str, ...]]]:
    """(folder, sby file, tasks) for each FORMAL folder whose sby file reads `target`."""
    out = []
    for folder, (sby, tasks) in FORMAL.items():
        f = root / "formal" / folder / sby
        if f.exists() and f"../../{target}" in f.read_text(encoding="utf-8").split("[files]")[-1]:
            out.append((folder, sby, tasks))
    return out


# an engine's report of a failed check: `[task] engine_0.basecase: ... BMC failed!`, then
# `Assert failed in <module>: <where> (...)`; a bounded task's engine has no step in its name
_FAILED = re.compile(r"\[(\S+)\] engine_\d+(?:\.(basecase|induction))?: .*?"
                     r"(?:BMC failed|Temporal induction failed|Assert failed in \S+ (\S+))")


def formal_status(rc: int, log: str) -> tuple[str, str]:
    """An sby run's (status, first failing task and where): `killed` when an engine reports a failed
    assertion, `error` when the run fails some other way (it doesn't build), else `survived`. A
    failure only in a proof's induction step counts (CI's formal job fails on it too) and is marked
    so: the mutant broke a helper invariant, which may not be reachable from reset. Each task is
    judged by its own engine's lines, from reset first: a proof that fails from reset fails its
    induction step too. sby can end an induction failure as ERROR (its engine dies after reporting
    it: a broken pipe, on Windows), and a log cut short by a timeout still shows the tasks that
    failed before it."""
    if rc == 0:
        return "survived", ""
    fails: dict[str, dict[str, str]] = {}   # task -> step -> where, in the log's order
    for m in _FAILED.finditer(log):
        steps = fails.setdefault(m.group(1), {})
        step = m.group(2) or "bmc"
        if m.group(3) or step not in steps:
            steps[step] = m.group(3) or steps.get(step, "")
    for task, steps in sorted(fails.items(), key=lambda kv: kv[1].keys() == {"induction"}):  # from reset first
        if steps.keys() == {"induction"}:
            where, step = steps["induction"], " (induction step)"
        else:
            where, step = steps.get("basecase") or steps.get("bmc", ""), ""
        if not where:   # the summary's first failed assertion: from reset's when there is one
            m = re.search(rf"\[{re.escape(task)}\] summary:\s+failed assertion \S+ at (\S+)", log)
            where = m.group(1) if m else ""
        return "killed", " ".join(x for x in (task, where) if x) + step
    m = re.search(r"\[(\S+)\] DONE \(FAIL", log)
    if m:
        return "killed", m.group(1)
    errs = [ln for ln in log.splitlines() if "ERROR" in ln or "rror:" in ln]
    return "error", (errs[0] if errs else log.strip().splitlines()[-1] if log.strip() else f"sby exit {rc}")[:200]


def _sby(exe: str, sby: str, tasks: tuple[str, ...], cwd: Path, env: dict, limit: float) -> tuple[int | None, str]:
    """Runs sby's `tasks` of `sby` in `cwd`: (its exit code, or None when it ran out of time, and its
    log, so far if so)."""
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen([exe, "-f", sby, *tasks], cwd=cwd, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", **kw)
    try:
        log, _ = p.communicate(timeout=limit)
        return p.returncode, log
    except subprocess.TimeoutExpired:
        _kill(p)
        try:
            log, _ = p.communicate(timeout=60)   # what it wrote before (communicate keeps it)
        except subprocess.TimeoutExpired:
            p.kill()
            p.stdout.close()
            log = ""
        return None, log or ""


def _formal(work: Path, target: str, timeout: float) -> tuple[str, float, str]:
    """The formal stage: each FORMAL task that reads `target`, with sby (the OSS CAD Suite: its root
    in MUTATE_RTL_FORMAL, else sby on PATH). Each sby file gets `timeout` of its own, so a slow
    proof can't keep the others from running. One that runs out of time counts as passed (a slow
    solver shows no bug), unless a task of it had already failed. No task reads the target:
    survived."""
    env = dict(os.environ)
    tools = env.get("MUTATE_RTL_FORMAL")
    if tools:
        env["PATH"] = os.pathsep.join([str(Path(tools) / "bin"), str(Path(tools) / "lib"), env.get("PATH", "")])
    exe = shutil.which("sby", path=env.get("PATH"))   # Windows looks the program up on our PATH, not env's
    t0 = time.monotonic()
    runs = formal_runs(work, target)
    if runs and exe is None:
        return "error", 0.0, "no sby (give --formal-tools)"
    for folder, sby, tasks in runs:
        rc, log = _sby(exe, sby, tasks, work / "formal" / folder, env, timeout)
        status, first = formal_status(1 if rc is None else rc, log)
        if rc is None and status != "killed":
            continue
        if status != "survived":
            return status, time.monotonic() - t0, (f"formal/{folder} {first}" if status == "killed" else first)
    return "survived", time.monotonic() - t0, ""


def _stage(work: Path, stage: str, timeout: float, target: str = "src/engine.v") -> tuple[str, float, str]:
    """Runs one stage in a worker's copy: (status, seconds, first failing test or error line)."""
    if stage == "formal":
        return _formal(work, target, timeout)
    sub, filt = STAGES[stage]
    cwd = work / sub
    results = cwd / "results.xml"
    results.unlink(missing_ok=True)
    cmd = ["make", "WAVES=0", "SIM_BUILD=sim_build/m"]  # one build per mutant, kept across stages
    if filt:
        cmd.append(f"COCOTB_TEST_FILTER='{filt}'")  # the recipe passes it unquoted, so quote it here
    env = {**os.environ, "PWD": cwd.as_posix(), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("COCOTB_TEST_FILTER", None)
    env.setdefault("COCOTB_RANDOM_SEED", "1")   # test/test_clocked.py draws from `random`
    t0 = time.monotonic()
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace", **kw)
    try:
        log, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(p)
        try:
            p.communicate(timeout=60)
        except subprocess.TimeoutExpired:   # a grandchild the kill missed holds the pipe
            p.kill()
            p.stdout.close()
        return "timeout", time.monotonic() - t0, ""
    dt = time.monotonic() - t0
    if not results.exists() and (cwd / "sim_build" / "m" / "sim.vvp").exists():
        tail = log.strip().splitlines()[-1] if log.strip() else ""
        return "crash", dt, f"the simulator stopped with no results: {tail}"[:200]
    if not results.exists():
        errs = [ln for ln in log.splitlines() if "error" in ln.lower()]
        return "error", dt, (errs[0] if errs else log.strip().splitlines()[-1] if log.strip() else "no results")[:200]
    fails, total = [], 0
    for tc in ET.parse(results).getroot().iter("testcase"):
        total += 1
        if tc.find("failure") is not None or tc.find("error") is not None:
            fails.append(tc.get("name", "?"))
    if total == 0:
        return "error", dt, "no tests ran"
    return ("killed", dt, fails[0]) if fails else ("survived", dt, "")


def run(repo: Path, target: str, mutants: list[Mutant], stages: list[str], workers: int = 4,
        work: Path | None = None, progress=None, limits: dict[str, float] | None = None,
        on_clean=None) -> tuple[dict[str, float], list[Outcome]]:
    """Runs every mutant through the stages; returns each stage's clean seconds and the outcomes
    in mutant order. The clean run goes on every worker at once, so each limit is measured under
    the load the mutants run with."""
    source = (repo / target).read_text(encoding="utf-8")
    base = Path(tempfile.mkdtemp(prefix="mutate-rtl-", dir=work))
    n = max(1, workers)
    dirs: queue.Queue[Path] = queue.Queue()
    try:
        copies = []
        for k in range(n):
            d = base / f"w{k}"
            _copy(repo, d)
            copies.append(d)
        clean: dict[str, float] = {}
        if limits is None:
            for stage in stages:
                with ThreadPoolExecutor(max_workers=n) as ex:
                    res = list(ex.map(lambda d: _stage(d, stage, 6 * 3600, target), copies))
                for status, _, first in res:
                    if status != "survived":
                        raise RuntimeError(f"stage {stage} fails with no mutant ({status}: {first})")
                clean[stage] = round(max(dt for _, dt, _ in res), 1)
            limits = {s: 3 * clean[s] + 60 for s in stages}
            if on_clean:
                on_clean(clean)
        else:
            clean = {s: (limits[s] - 60) / 3 for s in stages}
        for d in copies:
            dirs.put(d)

        def one(m: Mutant) -> Outcome:
            d = dirs.get()
            try:
                f = d / target
                f.write_text(source[:m.start] + m.new + source[m.end:], encoding="utf-8", newline="\n")
                for sb in (d / "test" / "cosim" / "sim_build", d / "test" / "sim_build"):
                    shutil.rmtree(sb, ignore_errors=True)
                total, out = 0.0, None
                for stage in stages:
                    status, dt, first = _stage(d, stage, limits[stage], target)
                    total += dt
                    out = Outcome(m, status, stage, round(total, 1), first)
                    if status != "survived":
                        break
                f.write_text(source, encoding="utf-8", newline="\n")
                if progress:
                    progress(out)
                return out
            finally:
                dirs.put(d)
        with ThreadPoolExecutor(max_workers=n) as ex:
            return clean, list(ex.map(one, mutants))
    finally:
        shutil.rmtree(base, ignore_errors=True)


EQUIVALENTS = Path(__file__).resolve().parents[1] / "tests" / "rtl_mutation_equivalents.json"


def load_equivalents(path: Path = EQUIVALENTS) -> dict[tuple, str]:
    """Reviewed equivalent mutants, keyed (file, desc, code, nth), each with why the chip's pins,
    registers and trace can't show it."""
    if not path.exists():
        return {}
    return {(e["file"], e["desc"], e["code"], e.get("nth", 0)): e["why"]
            for e in json.loads(path.read_text(encoding="utf-8"))}


def summary(outcomes: list[Outcome], file: str = "", equivalents: dict[tuple, str] | None = None) -> str:
    equivalents = equivalents or {}
    count = {k: sum(o.status == k for o in outcomes) for k in ("killed", "timeout", "error", "survived", "crash")}
    built = len(outcomes) - count["error"] - count["crash"]
    survivors = [o.mutant for o in outcomes if o.status == "survived"]
    open_ = [m for m in survivors if m.key(file) not in equivalents]
    equiv = len(survivors) - len(open_)
    dead = count["killed"] + count["timeout"]
    by_stage: dict[str, int] = {}
    for o in outcomes:
        if o.status in ("killed", "timeout"):
            by_stage[o.stage] = by_stage.get(o.stage, 0) + 1
    lines = [f"{len(outcomes)} mutants: {count['error']} don't build, {count['crash']} crashed (run them again); "
             f"of {built} built, {count['killed']} killed, "
             f"{count['timeout']} timed out, {count['survived']} survived ({equiv} reviewed as equivalent); "
             f"score {100 * dead / max(1, built):.1f}%, {100 * dead / max(1, built - equiv):.1f}% without the equivalents",
             "  killed by stage: " + ", ".join(f"{s} {k}" for s, k in by_stage.items())]
    for m in open_:
        lines.append(f"  #{m.index:<5} line {m.line:<5} {m.op:<4} {m.desc[:70]}")
    return "\n".join(lines)


def crashed(o: Outcome) -> bool:
    """No results from the simulator: a crash (before the status, a kill with this reason)."""
    return o.status == "crash" or o.first_fail == "the simulator stopped with no results"


def resume(path: Path, target: str, stages: list[str], mutants: list[Mutant], select: dict | None = None,
           tree_now: str | None = None) -> tuple[list[Outcome], list[Mutant], dict[str, float]]:
    """An interrupted run's --json file: the outcomes it has (its crashes dropped, to run again), the
    mutants still to run, and its clean times (empty if it stopped before they were measured).
    `select`: the options that chose the mutants, which must be the run's (if it saved them).
    `tree_now`: tree() of the repo now, which must be the run's (if it saved one): outcomes from
    other code or tests would hold for that code, not this (a resume in a newer worktree once kept
    63 outcomes from before the directed tests that kill some of them)."""
    data, outs = _load(path)
    if data["file"] != target or data["stages"] != stages:
        raise SystemExit(f"{path} is a run of {data['file']} on {','.join(data['stages'])}")
    if select is not None and data.get("select", select) != select:
        raise SystemExit(f"{path} chose its mutants with {data['select']}, not {select}")
    if tree_now is not None and data.get("tree", tree_now) != tree_now:
        raise SystemExit(f"{path} ran on other code or tests (tree {data['tree']}, now {tree_now}): "
                         f"start a new --json, with --survivors {path} to rerun its survivors")
    outs = [o for o in outs if not crashed(o)]
    have = {o.mutant.key(target) for o in outs}
    return outs, [m for m in mutants if m.key(target) not in have], data.get("clean") or {}


def _load(path: Path) -> tuple[dict, list[Outcome]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data, [Outcome(Mutant(**o["mutant"]), o["status"], o["stage"], o["seconds"], o["first_fail"])
                  for o in data["outcomes"]]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m emu.mutate_rtl", description=__doc__.split("\n\n")[0])
    ap.add_argument("target", nargs="?", default="src/engine.v", help="a Verilog file, relative to the repo")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--sample", type=int, help="run this many mutants, drawn at random")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--op", help="only these operators (comma-separated)")
    ap.add_argument("--only", help="comma-separated mutant indices")
    ap.add_argument("--survivors", type=Path, help="only the survivors in this --json file (found by their code), "
                    "less the reviewed equivalents")
    ap.add_argument("--with-equivalents", action="store_true",
                    help="with --survivors, the reviewed equivalents too (each survives unless its review is wrong)")
    ap.add_argument("--list", action="store_true", help="list the mutants and stop")
    ap.add_argument("--show", action="store_true", help="print each mutant as a diff and stop")
    ap.add_argument("--stages", default="directed,protocols", help=f"comma-separated, from {', '.join(STAGES)}")
    ap.add_argument("--limits", help="stage=seconds,... instead of measuring a clean run")
    ap.add_argument("--work", type=Path, help="where the workers' copies go (default: the temp dir)")
    ap.add_argument("--formal-tools", type=Path, help="the OSS CAD Suite's root, for the formal stage "
                    "(default: sby on PATH; its python and iverilog must not shadow the venv's)")
    ap.add_argument("--json", type=Path, help="write the outcomes here (rewritten after each mutant)")
    ap.add_argument("--resume", action="store_true",
                    help="keep the outcomes already in --json and run the rest, with its clean times")
    ap.add_argument("--report", type=Path, help="summarise outcomes written by --json, and stop")
    args = ap.parse_args(argv)
    args.target = Path(args.target).as_posix()   # ./src/engine.v or src\engine.v: one spelling, for keys and formal/
    if "formal" in args.stages.split(",") and not formal_runs(REPO, args.target):
        ap.error(f"the formal stage: no proof in formal/ reads {args.target}")
    equivalents = load_equivalents()

    if args.report:
        data, outs = _load(args.report)
        print(summary(outs, data["file"], equivalents))
        return 0
    source = (REPO / args.target).read_text(encoding="utf-8")
    ms = sites(source)
    if args.op:
        ops = set(args.op.split(","))
        ms = [m for m in ms if m.op in ops]
    if args.only:
        want = {int(k) for k in args.only.split(",")}
        ms = [m for m in ms if m.index in want]
    if args.survivors:
        data, outs = _load(args.survivors)
        want_keys = {o.mutant.key(data["file"]) for o in outs if o.status == "survived"}
        ms = [m for m in ms if m.key(args.target) in want_keys]
        if len(ms) != len(want_keys):
            print(f"{len(want_keys) - len(ms)} of {len(want_keys)} survivors are no longer in {args.target}")
        if not args.with_equivalents:
            n = len(ms)
            ms = [m for m in ms if m.key(args.target) not in equivalents]
            if len(ms) != n:
                print(f"{n - len(ms)} of them are reviewed equivalents, left out (--with-equivalents runs them)")
        if not ms:
            print(f"none to run: {args.survivors} is a run of {data['file']}")
            return 1
    if args.sample and args.sample < len(ms):
        ms = sorted(random.Random(args.seed).sample(ms, args.sample), key=lambda m: m.index)
    if args.list:
        for m in ms:
            print(f"#{m.index:<5} line {m.line:<5} {m.block:<14} {m.op:<4} {m.desc[:80]}")
        counts: dict[str, int] = {}
        for m in ms:
            counts[m.op] = counts.get(m.op, 0) + 1
        print(f"{len(ms)} mutants: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        return 0
    if args.show:
        for m in ms:
            print(f"#{m.index} line {m.line} ({m.op}, {m.block})\n{diff(source, m.index)}\n")
        return 0
    stages = args.stages.split(",")
    for s in stages:
        if s not in STAGES:
            ap.error(f"no stage {s}")
    limits = None
    if args.limits:
        limits = {k: float(v) for k, v in (kv.split("=") for kv in args.limits.split(","))}
    done: list[Outcome] = []
    kept: dict[str, float] = {}
    total = len(ms)
    select = {"op": args.op, "only": args.only, "sample": args.sample, "seed": args.seed,
              "survivors": args.survivors and args.survivors.resolve().as_posix()}
    if args.survivors and args.with_equivalents:
        select["with_equivalents"] = True
    if args.formal_tools:
        os.environ["MUTATE_RTL_FORMAL"] = str(args.formal_tools.resolve())   # sby runs from its work folder
    here = tree(REPO)
    if args.resume:
        if not (args.json and args.json.exists()):
            ap.error("--resume needs the --json file of the run it resumes")
        done, ms, kept = resume(args.json, args.target, stages, ms, select, here)
        if kept and limits is None:
            limits = {s: 3 * kept[s] + 60 for s in stages}
        print(f"resuming: {len(done)} done, {len(ms)} to run", flush=True)
    lock = threading.Lock()
    t0 = time.monotonic()

    def save():
        if args.json:
            data = {"file": args.target, "stages": stages, "select": select, "tree": here, "clean": kept,
                    "outcomes": [{**asdict(o)} for o in sorted(done, key=lambda o: o.mutant.index)]}
            args.json.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def progress(o: Outcome):
        with lock:
            done.append(o)
            print(f"[{len(done)}/{total}] #{o.mutant.index} {o.status} {o.stage} {o.seconds}s "
                  f"line {o.mutant.line} {o.mutant.op} {o.mutant.desc[:50]!r} {o.first_fail}", flush=True)
            save()
    print(f"{len(ms)} mutants of {args.target}, stages {', '.join(stages)}, {args.workers} workers", flush=True)
    def measured(clean):
        kept.update(clean)
        print(f"clean run: {clean}", flush=True)
        save()
    clean, _ = run(REPO, args.target, ms, stages, args.workers, args.work, progress, limits, measured)
    kept.update(clean)
    save()
    print(f"clean run: {kept}; {time.monotonic() - t0:.0f} s in all")
    print(summary(sorted(done, key=lambda o: o.mutant.index), args.target, equivalents))
    return 0


if __name__ == "__main__":
    sys.exit(main())
