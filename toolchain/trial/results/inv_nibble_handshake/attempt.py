"""inv_nibble_handshake: 4-bit parallel bus with a four-phase strobe/ack handshake.

Every role runs untimed code in its own role block (RAW SET, RAW GET, RAW JPIN), as the
library's Wiegand does: the handshake is level-driven and untimed except for the source's setup
time, which the source counts itself with RAW DELAY. Nothing is a timed step, so no role can log
a timing violation.

- src: POP a word, then for each nibble (most significant first): wait for ack low, set fst and
  d3..d0, wait SETUP cycles, raise stb, wait for ack high, drop stb.
- snk: wait for stb high, read d3..d0 and fst (stable: the source holds them until it sees our
  ack), raise ack, wait for stb low, drop ack, then take the nibble.
- mon: a fast source and sink may hold stb high for only ~100 ns (4 cycles), and the source may
  change the data as soon as stb falls. So the monitor reads the data *before* it sees stb rise.
  It polls: read one data line, check stb, read the next, check stb, and so on. stb is sampled
  every 4 cycles, and each line's latest read is never older than 18 cycles before stb rose.
  The source must hold the data for 1 µs (40 cycles) before stb rises, so those reads hold the
  nibble's data. Equal nibbles may come back to back (a strobe every 8 cycles), so while it
  feeds a nibble into the CRC it keeps checking stb, and a strobe seen meanwhile is a repeat of
  the same data (see `monitor`). Limits: it counts strobes, not ack (equal in a clean run), and
  needs stb high and low for 4 cycles at least (50 ns responses at 40 MHz). Below that, or with
  25 ns responses, it can miss a nibble.

Receivers build the word in the CRC unit used as a 16-bit shift register (poly 1, init 0): from
a reset, 16 one-bit feeds leave the state equal to the bits fed, the first one highest. Each
receiver has one poll loop per nibble position (0..3) so the position is known from where the
code is. fst = 1 starts a word anywhere (a word cut short is dropped). fst = 0 at position 0 is
ignored.
"""
from __future__ import annotations

from emu.desc import Description

SETUP = 60          # RAW DELAY between the last data change and stb rising (plus >= 2 cycles)


def build() -> Description:
    d = Description("inv_nibble_handshake", parties=("src", "snk"), tolerance_ppm=20000)
    dl = [d.line(f"d{k}", owner="src", idle=0) for k in range(4)]
    fst = d.line("fst", owner="src", idle=0)
    stb = d.line("stb", owner="src", idle=0)
    ack = d.line("ack", owner="snk", idle=0)
    d.crc(width=16, poly=1, init=0, xorout=0)

    # ---------------- src: r6 the word, r7 the nibble, r5 scratch ----------------
    with d.only("src"):
        d.nop()                                     # a label on a block's first step is its ROLE_IF
        d.label("s_top")
        d.pop("r6")
        for k in range(4):
            d.label(f"s_wa{k}")
            d.raw_jpin(ack, 1, f"s_wa{k}")          # step 1: wait for ack low
            d.raw_set(fst, 1 if k == 0 else 0)
            d.alu("shr", "r7", "r6", 12 - 4 * k)
            for bit in (3, 2, 1, 0):
                d.alu("and", "r5", "r7", 1 << bit)
                d.br(f"s_z{k}{bit}", cond="z", reg="r5")
                d.raw_set(dl[bit], 1)
                d.br(f"s_j{k}{bit}")
                d.label(f"s_z{k}{bit}")
                d.raw_set(dl[bit], 0)
                d.label(f"s_j{k}{bit}")
            d.raw_delay(SETUP)                      # step 2: setup
            d.raw_set(stb, 1)
            d.label(f"s_wh{k}")
            d.raw_jpin(ack, 0, f"s_wh{k}")          # step 4: wait for ack high
            d.raw_set(stb, 0)
        d.br("s_top")

    # ---------------- receivers: r0..r3 d0..d3, r4 fst, r5 the word ----------------
    def receiver(role: str) -> None:
        p = {"snk": "k_", "mon": "m_"}[role]
        mon = role == "mon"

        def poll(k: int) -> None:
            d.label(f"{p}P{k}")
            if mon:
                regs = [("r0", dl[0]), ("r1", dl[1]), ("r2", dl[2]), ("r3", dl[3]), ("r4", fst)]
                for i, (r, ln) in enumerate(regs):
                    d.raw_get(r, ln)
                    if i < len(regs) - 1:
                        d.raw_jpin(stb, 1, f"{p}H{k}")
                    else:
                        d.raw_jpin(stb, 0, f"{p}P{k}")   # still low: poll again; high: fall into H
                d.label(f"{p}H{k}")
            else:
                d.raw_jpin(stb, 0, f"{p}P{k}")           # wait for stb high
                for r, ln in (("r3", dl[3]), ("r2", dl[2]), ("r1", dl[1]), ("r0", dl[0]), ("r4", fst)):
                    d.raw_get(r, ln)
                d.raw_set(ack, 1)                        # step 3
                d.label(f"{p}wl{k}")
                d.raw_jpin(stb, 1, f"{p}wl{k}")          # wait for stb low
                d.raw_set(ack, 0)                        # step 5

        def wait_low(tag: str) -> None:
            if mon:
                d.label(f"{p}wl{tag}")
                d.raw_jpin(stb, 1, f"{p}wl{tag}")

        def feed() -> None:
            for r in ("r3", "r2", "r1", "r0"):
                d.crc_feed(r, 1)

        d.nop()                                          # so P0's label isn't the block's ROLE_IF
        poll(0)
        d.br(f"{p}ST", cond="nz", reg="r4")
        wait_low("i")                                    # fst = 0 outside a word: ignored
        d.br(f"{p}P0")
        d.label(f"{p}ST")                                # a word's first nibble
        d.crc_reset()
        feed()
        wait_low("s")
        for k in (1, 2, 3):
            poll(k)
            d.br(f"{p}ST", cond="nz", reg="r4")          # a new word: the old one was cut short
            feed()
            if k == 3:
                d.crc_get("r5")
                d.push("r5")
            wait_low(str(k))
        d.br(f"{p}P0")                                   # each role loops inside its own block

    with d.only("snk"):
        receiver("snk")
    with d.only("mon"):
        monitor(d, dl, fst, stb)

    return d


def monitor(d: Description, dl, fst, stb) -> None:
    """The monitor (see the module doc). r0..r3 d0..d3, r4 fst, r5 the word, r6 a repeated nibble.

    Between two strobes the source changes the data or it doesn't. If it does, the next strobe is
    at least 40 cycles after the change, and the change is at or after stb's fall. So once back
    in its poll loop the monitor reads every line again before that strobe, as long as it gets
    back within ~26 cycles of the fall. If it doesn't change the data, the next strobe may come
    only 2 cycles after ack falls (a nibble every 8 cycles, positions 1, 2, 3 of a word), but the
    registers still hold the right data. So while the monitor works on a nibble it keeps
    watching stb, a JPIN after every instruction (stb sampled every 4 cycles, as in the poll).
    A strobe seen meanwhile is a repeat of the nibble: once the current one is in the CRC, it
    feeds the same 4 bits again (r6, from the CRC state). The code position holds the state:
    nibble position k, the next instruction j, stb's phase (H: high, waiting for low; L: low,
    waiting for high), and `pend`, the strobes seen beyond nibble k. When nibble 3 has been seen
    no more strobes can come before the next word's (fst changes, so 40 cycles of setup): from
    there on nothing is watched.
    """
    P = "m_"
    # Timing rule for everything below: between two looks at stb (JPINs on stb) there is at most
    # one other instruction, so stb is seen at least every 4 cycles, and a high or low of 4
    # cycles (two 50 ns responses) is never missed. A check may jump anywhere; falling through
    # after a check into code that starts with an instruction needs that code laid out next
    # (a `br` there would make 6 cycles), so such code is emitted again where it is needed.
    # Falling through into a wait-for-low loop (`WL`, a check itself) may use a `br`.
    lab = {}                       # state -> its first emitted copy's label
    todo = []
    done = set()
    copies = [0]

    def feed_bits():
        return [lambda r=r: d.crc_feed(r, 1) for r in ("r3", "r2", "r1", "r0")]

    def tail(k):
        return [lambda: d.crc_get("r5"), lambda: d.push("r5")] if k == 3 else []

    def instrs(k, kind):
        if kind == "hit":
            return [lambda: d.br(f"{P}ST", cond="nz", reg="r4")] + feed_bits() + tail(k)
        if kind == "rep1":         # the previous nibble is the CRC state's low 4 bits
            return [lambda: d.crc_get("r6"), lambda: d.alu("and", "r6", "r6", 0xF),
                    lambda: d.crc_feed("r6", 4)] + tail(k)
        return [lambda: d.crc_feed("r6", 4)] + tail(k)        # rep2: r6 holds it already

    def resolve(s):
        """What comes at state s: ("state", s'), ("wl", k) or ("poll", k)."""
        k, j, ph, pend, kind = s
        if k + pend >= 3:
            ph = None                                         # nibble 3 seen: nothing watched
        if j >= len(instrs(k, kind)):
            if pend > 0 and k < 3:
                return resolve((k + 1, 0, ph, pend - 1, "rep2" if kind != "hit" else "rep1"))
            if k == 3:
                return ("wl", 0)
            return ("poll", k + 1) if ph == "L" else ("wl", k + 1)
        return ("state", (k, j, ph, pend, kind))

    def target(r):
        """A label to jump to."""
        what, x = r
        if what == "wl":
            return f"{P}WL{x}"
        if what == "poll":
            return f"{P}P{x}"
        if x not in lab:
            k, j, ph, pend, kind = x
            lab[x] = f"{P}s{k}_{j}_{ph}_{pend}_{kind}"
            todo.append(x)
        return lab[x]

    def emit(s):
        """Emit the chain from state s, falling through into each next state."""
        while True:
            if s in done:                                     # a second copy, for the fall-through
                copies[0] += 1
                d.label(f"{target(('state', s))}_c{copies[0]}")
            else:
                d.label(target(("state", s)))
                done.add(s)
            k, j, ph, pend, kind = s
            instrs(k, kind)[j]()
            same = resolve((k, j + 1, ph, pend, kind))
            if ph is None:
                fall = same
            else:
                other = resolve((k, j + 1, "L", pend, kind) if ph == "H" else (k, j + 1, "H", pend + 1, kind))
                lvl_to_other = 0 if ph == "H" else 1          # stb's level that means "other"
                if same[0] == "poll":                         # a poll is only ever jumped to
                    d.raw_jpin(stb, 1 - lvl_to_other, target(same))
                    fall = other
                else:
                    d.raw_jpin(stb, lvl_to_other, target(other))
                    fall = same
            if fall[0] == "wl":
                d.br(target(fall))
                return
            assert fall[0] == "state", fall
            s = fall[1]

    def wl(k):
        d.label(f"{P}WL{k}")
        d.raw_jpin(stb, 1, f"{P}WL{k}")                       # wait for stb low, then fall into P{k}

    def poll(k, hit_label):
        """Read the lines one by one, checking stb after each read; fall into the hit code."""
        d.label(f"{P}P{k}")
        regs = [("r0", dl[0]), ("r1", dl[1]), ("r2", dl[2]), ("r3", dl[3]), ("r4", fst)]
        for i, (r, ln) in enumerate(regs):
            d.raw_get(r, ln)
            if i < len(regs) - 1:
                d.raw_jpin(stb, 1, hit_label)
            else:
                d.raw_jpin(stb, 0, f"{P}P{k}")

    d.nop()                                                   # so no label is the block's ROLE_IF
    wl(0)
    poll(0, f"{P}H0")
    d.label(f"{P}H0")
    d.br(f"{P}ST", cond="nz", reg="r4")
    d.br(f"{P}WL0")                                           # fst = 0 outside a word: ignored
    d.label(f"{P}ST")                                         # a word's first nibble: the next
    d.crc_reset()                                             # strobe is 40 cycles away at least
    for f in feed_bits():
        f()
    for k in (1, 2, 3):
        wl(k)
        hit = resolve((k, 0, "H", 0, "hit"))
        poll(k, target(hit))
        emit(hit[1])
    while todo:
        s = todo.pop(0)
        if s not in done:
            emit(s)
