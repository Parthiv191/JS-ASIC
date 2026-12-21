"""Shared descriptions, constants and helpers (`diags`, `shortest`) for tests. UART is the library one; SPI moves to emu.protocols in Task 10."""
import itertools

from emu.compiler import CompileError, compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.protocols import slack, uart  # noqa: F401  (slack is re-exported for tests)


# the library protocol tests': every role order, and the drift clocks (1/4 of the tick rate, and
# 1.96% slower, a ratio of 1.01999)
PERMS = list(itertools.permutations([Role.P0, Role.P1, Role.MON]))
BASE, SLOW = (2500, 10000), (2451, 10000)


def perm_id(perm) -> str:
    """A role order's test id: P0-P1-MON."""
    return "-".join(r.name for r in perm)


def uart_like(P, ppm=20000):
    return uart.build(bit_cycles=P, tolerance_ppm=ppm)


def spi_like(H, ppm=20000):
    d = Description("s", parties=("ctrl", "tgt"), tolerance_ppm=ppm)
    sck = d.line("sck", owner="ctrl", idle=0)
    mosi = d.line("mosi", owner="ctrl", idle=0)
    miso = d.line("miso", owner="tgt", idle=1)
    cs = d.line("cs", owner="ctrl", idle=1)
    half = d.profile("HALF", nom=H, min=max(1, H - slack(H, ppm)), max=INF)
    su = d.profile("CS_SU", nom=2 * H)  # one SCK period; a 1H hold is too short to midpoint-sample
    hd = d.profile("CS_HD", nom=H, min=1, max=INF)
    out_l = d.lane("out", data=mosi, clk=sck)
    in_l = d.lane("in", data=miso, clk=sck)
    d.abort_to("txn")
    d.label("txn")
    with d.only("ctrl"):
        d.pop("r0")
    d.cond("fall", cs, owner="ctrl")
    d.hold(cs, 0, owner="ctrl", prof=su, abort=True)
    d.xfer(8, out_l, owner="ctrl", prof=half, src="r0", dst="fifo", msb_first=True, check=True)
    d.xfer(8, in_l, owner="tgt", prof=half, src="fifo", dst="fifo", msb_first=True, check=True)
    d.cond("rise", cs, owner="ctrl", prof=hd)
    d.br("txn")
    return d


def diags(d, **checks) -> list[tuple[str, str]]:
    """(rule, message) for each diagnostic compiling `d` gives (none if it compiles); `checks` go
    to `compile_desc` (`check_timing`, `check_levels`)."""
    try:
        compile_desc(d, **checks)
    except CompileError as e:
        return [(x.rule, x.msg) for x in e.diags]
    return []


def shortest(build, lo: int, hi: int, what: str = "period") -> int:
    """The smallest n in [lo, hi) for which the description `build(n)` compiles."""
    for n in range(lo, hi):
        if not diags(build(n)):
            return n
    raise AssertionError(f"no {what} compiles")
