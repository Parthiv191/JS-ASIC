"""The host driver against a fake bridge: a serial port that speaks uart_spi_bridge.v's framing and
the host SPI protocol (architecture §4) over a byte-addressed register file. Run:
    cd host && python -m pytest -q
"""
import pytest

from emu_host import ENG0, E_FIFO_COUNTS, E_REG_DATA, E_REG_SEL, E_RXDATA, E_TXDATA, ID, Bridge, Chip


class FakeBridgePort:
    """Parses bridge frames; answers each SPI byte as the chip would (MISO is the byte read).
    Reads return a dummy byte first; the address auto-increments, except in pair mode, where it
    toggles bit 0 only. TXDATA/RXDATA are FIFOs reached in pair mode."""

    def __init__(self):
        self.mem = {ID: 0x5E}
        self.frames = []
        self.reply = b""
        self.tx = []                 # words pushed into TXDATA (engine 0)
        self.rx = []                 # words waiting in RXDATA (engine 0)
        self.reg = [0] * 8
        self.pending = 0             # TX words the engine hasn't popped yet
        self.max_pending = 0

    def write(self, b):
        assert b[0] == 0xA5, "every bridge frame starts with 0xA5"
        n = b[1] | b[2] << 8
        data = b[3:]
        assert len(data) == n, "the length field counts the SPI bytes"
        self.frames.append(bytes(data))
        self.reply += bytes(self._spi(data))

    def read(self, n):
        out, self.reply = self.reply[:n], self.reply[n:]
        return out

    def _spi(self, data):
        cmd, addr = data[0], data[1] << 8 | data[2]
        rd, pair = cmd & 0x80, cmd & 0x40
        out = [0, 0, 0]
        if rd:
            out.append(0)            # the dummy byte
            body = data[4:]
        else:
            body = data[3:]
        a = addr
        word = []
        for b in body:
            base = a & ~1
            if rd:
                if base == ENG0 + E_RXDATA:
                    if not word:
                        w = self.rx.pop(0) if self.rx else 0
                        word = [w & 0xFF, w >> 8]
                    out.append(word.pop(0))
                elif a == ENG0 + E_FIFO_COUNTS:
                    out.append(min(self.pending, 7) | min(len(self.rx), 15) << 4)
                    self.pending = max(0, self.pending - 1)    # the engine pops one per poll
                elif base == ENG0 + E_REG_DATA:
                    out.append((self.reg[self.mem.get(ENG0 + E_REG_SEL, 0)] >> (8 * (a & 1))) & 0xFF)
                else:
                    out.append(self.mem.get(a, 0))
            else:
                if base == ENG0 + E_TXDATA:
                    word.append(b)
                    if len(word) == 2:
                        self.tx.append(word[0] | word[1] << 8)
                        self.pending += 1
                        self.max_pending = max(self.max_pending, self.pending)
                        word = []
                else:
                    self.mem[a] = b
                out.append(0)
            a = (a ^ 1) if pair else a + 1
        return out


@pytest.fixture
def chip():
    return Chip(Bridge(FakeBridgePort()))


def test_a_bridge_frame_is_a5_length_then_data():
    port = FakeBridgePort()
    assert Bridge(port).spi([0x80, 0, 0, 0, 0]) == bytes([0, 0, 0, 0, 0x5E])
    with pytest.raises(ValueError):
        Bridge(port).spi(b"")


def test_read_drops_the_command_address_and_dummy_bytes(chip):
    assert chip.read(ID, 1) == [0x5E]


def test_write_then_read_scratch(chip):
    chip.write(0x0002, [0x3C])
    assert chip.read(0x0002, 1) == [0x3C]


def test_a_long_write_is_split_and_the_address_advances(chip, monkeypatch):
    import emu_host
    monkeypatch.setattr(emu_host, "CHUNK", 512)     # the program SRAM is 2 KB: stay inside it
    data = bytes(range(256)) * 5                     # 1280 bytes: three frames
    chip.write(0x1000, data)
    frames = chip.bridge.port.frames
    assert [f[1] << 8 | f[2] for f in frames] == [0x1000, 0x1200, 0x1400]
    assert bytes(chip.bridge.port.mem[0x1000 + i] for i in range(len(data))) == data


def test_tx_push_and_rx_pop_use_pair_mode_words(chip):
    chip.tx_push(0, [0x1234, 0xBEEF])
    assert chip.bridge.port.tx == [0x1234, 0xBEEF]
    assert chip.bridge.port.frames[-1][0] == 0x40
    chip.bridge.port.rx = [0x00A4, 0x0055]
    assert chip.rx_pop(0, 2) == [0x00A4, 0x0055]


def test_tx_stream_sends_every_word_in_order_never_past_tx_depth(chip):
    """TXDATA has 4 words (TX_DEPTH); a push into a full FIFO is lost (architecture §4)."""
    words = list(range(0x41, 0x41 + 21))
    chip.tx_stream(0, words)
    assert chip.bridge.port.tx == words
    assert chip.bridge.port.max_pending <= 4


def test_tx_stream_times_out_if_the_engine_never_pops(chip, monkeypatch):
    port = chip.bridge.port
    monkeypatch.setattr(port, "_spi", lambda data, f=port._spi: f(data) if data[2] != E_FIFO_COUNTS
                        else [0, 0, 0, 0, 4])           # TX stays full
    with pytest.raises(TimeoutError):
        chip.tx_stream(0, list(range(8)), timeout=0.2)


def test_reg_reads_through_the_register_window(chip):
    chip.bridge.port.reg = [i * 0x101 for i in range(8)]
    assert chip.regs(0) == [i * 0x101 for i in range(8)]


def test_load_stops_the_engines_then_writes_the_image():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "toolchain"))
    from emu.protocols import get
    from emu.compiler import compile_desc
    img = compile_desc(get("uart").build())
    port = FakeBridgePort()
    Chip(Bridge(port)).load(img)
    assert port.frames[0] == bytes([0x00, 0x00, 0x04, 0x00])   # RUN := 0 first
    for addr, data in img.host_writes():
        assert bytes(port.mem.get(addr + i, 0) for i in range(len(data))) == data


def test_uart_tx_layer_runs_engine_0_as_the_transmitter_and_streams_the_text():
    import bringup
    port = FakeBridgePort()
    port.mem[ENG0 + 0x02] = 0b01                     # STATUS: running
    bringup.layer_uart_tx(Chip(Bridge(port)), b"JS-ASIC\r\n")
    assert port.tx == list(b"JS-ASIC\r\n")
    assert port.mem[ENG0] == 0                      # ROLE := P0, the UART's tx party
    assert port.mem[0x04] == 0b01                   # RUN engine 0


def test_i2c_read_layer_pushes_address_w_register_address_r_and_reads_the_bytes():
    import bringup
    port = FakeBridgePort()
    port.rx = [0xCC, 0xD3]                          # the Arduino peer's EEPROM: C3 xor 0F, C3 xor 10
    bringup.layer_i2c_read(Chip(Bridge(port)), addr=0x50, reg=0x0F, n=2)
    assert port.tx == [0x50 << 1, 0x0F, 0x50 << 1 | 1]
    assert port.mem[ENG0] == 0 and port.mem[0x04] == 0b01   # P0, the controller; RUN engine 0


def test_device_layers_check_the_peers_values_unless_any():
    """A slipped bit on I2C or SPI logs nothing on the chip (its profiles are unbounded, with no
    CHK), so the layers check the Arduino peer's values; expect=None (--any) takes a real device's."""
    import bringup
    port = FakeBridgePort()
    port.rx = [0x12, 0x34]                          # not the peer's C3 C2
    with pytest.raises(SystemExit):
        bringup.layer_i2c_read(Chip(Bridge(port)), addr=0x50, reg=0x00, n=2)
    port = FakeBridgePort()
    port.rx = [0x12, 0x34]
    assert bringup.layer_i2c_read(Chip(Bridge(port)), addr=0x50, reg=0x00, n=2, expect=None) == [0x12, 0x34]
    for rx, expect in (([0xFF9F, 0xC200, 0x2000, 0x1700], bringup.PEER),   # a Macronix flash: not the peer's
                       ([0xFF9F, 0x9F00, 0x0000, 0x0000], None)):          # the command echoed: never an ID
        port = FakeBridgePort()
        port.rx = rx
        with pytest.raises(SystemExit):
            bringup.layer_spi_jedec(Chip(Bridge(port)), expect=expect)
    port = FakeBridgePort()
    port.rx = [0xFF9F, 0xC200, 0x2000, 0x1700]
    assert bringup.layer_spi_jedec(Chip(Bridge(port)), expect=None) == [0xC2, 0x20, 0x17]


def test_i2c_read_layer_fails_on_a_nack():
    import bringup
    port = FakeBridgePort()
    port.rx = [0x100]
    with pytest.raises(SystemExit):
        bringup.layer_i2c_read(Chip(Bridge(port)), addr=0x51, n=1)


def test_spi_jedec_layer_sends_9f_and_decodes_miso():
    import bringup
    port = FakeBridgePort()
    port.rx = [0xFF9F, 0xEF00, 0x4000, 0x1800]       # a Winbond W25Q128: EF 40 18
    bringup.layer_spi_jedec(Chip(Bridge(port)))
    assert port.tx == [0, 0x9F, 0, 0, 0]
    assert port.mem[ENG0] == 0 and port.mem[0x04] == 0b01



class ModelChip:
    """A stand-in for Chip that answers the host reads both_run makes with the model's own end
    state, as a chip that matches it would; `bad` overrides one engine's reply."""

    def __init__(self, trace, img, bad=None):
        from emu.cosim import status
        self.t, self.img, self.bad, self.status_of = trace, img, bad or {}, status
        self.writes = []

    def write(self, addr, data, pair=False):
        self.writes.append((addr, list(data)))

    def load(self, img):
        self.writes.append(("load", img))

    def set_role(self, e, r):
        self.writes.append(("role", e, int(r)))

    def tx_push(self, e, words):
        self.writes.append(("tx", e, list(words)))

    def run(self, mask):
        self.writes.append(("run", mask))

    def now(self, e):
        h = self.t.engines[e].halt_cycle
        return self._get(e, "now", self.t.ticks + 1000 if h is None else h)

    def _get(self, e, k, v):
        return self.bad.get((e, k), v)

    def status(self, e):
        et = self.t.engines[e]
        return {"running": 1, "halted": self._get(e, "halted", int(et.halted)), "pc": 0,
                "viol": self._get(e, "viol", self.status_of(self.t, e, self.img).viol)}

    def fifo_counts(self, e):
        return self._get(e, "tx_left", self.t.engines[e].tx_left), len(self.rx_pop(e, 0))

    def rx_pop(self, e, n):
        return self._get(e, "rx", list(self.t.engines[e].rx))

    def regs(self, e):
        return self._get(e, "regs", list(self.t.engines[e].regs))

    def first_viol(self, e):
        return self._get(e, "first", self.status_of(self.t, e, self.img).first)


def random_cases(n):
    import bringup
    seeds = range(bringup.RANDOM_SEED, bringup.RANDOM_SEED + 200)
    got = [(s, c) for s in seeds if (c := bringup.random_case(s, bringup.FAMILIES[s % 2])) is not None]
    return got[:n]


def test_random_layer_draws_settled_two_party_programs_from_both_families_both_ways():
    """Layer 6's random programs: both of emu/gen's two-party families, P0 on either engine, every
    party's words in TXDATA before RUN, the lines on distinct pins, and a model run that settles."""
    from emu.isa import Role
    from emu_host import TX_DEPTH
    cases = random_cases(60)
    assert len(cases) == 60
    assert {s % 2 for s, _ in cases} == {0, 1}
    assert {roles[0] for _, (_, roles, _, _) in cases} == {Role.P0, Role.P1}
    for _, (img, roles, words, t) in cases:
        assert t.quiescent and sorted(roles) == [Role.P0, Role.P1]
        assert [len(w) for w in words] == [TX_DEPTH, TX_DEPTH]
        assert len({ln.pin for ln in img.lines}) == len(img.lines)


def test_random_run_loads_both_engines_under_loopback_and_finds_nothing_on_a_matching_chip():
    import bringup
    from bringup import PIN_CTRL
    from emu_host import SOFT_RESET
    _, (img, roles, words, t) = random_cases(1)[0]
    chip = ModelChip(t, img)
    assert bringup.both_run(chip, img, roles, words, t) == []
    w = chip.writes
    assert w[0] == (SOFT_RESET, [0b11]) and w[1] == ("load", img)
    assert w.index((PIN_CTRL, [0b10])) < w.index(("run", 0b11)) < w.index((PIN_CTRL, [0b00]))
    assert ("tx", 0, words[0]) in w and ("tx", 1, words[1]) in w
    assert ("role", 0, int(roles[0])) in w and ("role", 1, int(roles[1])) in w


@pytest.mark.parametrize("bad, what", [
    ({(1, "regs"): [0xDEAD] * 8}, "engine 1 r0-r7"),
    ({(0, "rx"): [0x1234]}, "engine 0 RX"),
    ({(1, "viol"): 1}, "engine 1 VIOL"),
    ({(0, "halted"): 2}, "engine 0 HALTED"),
    ({(0, "now"): 0xFFFFFF}, "engine 0 NOW at HALT"),   # the HALT a clk off would do
    ({(1, "tx_left"): 3}, "engine 1 TX left"),
])
def test_random_run_names_what_differs(bad, what):
    import bringup
    _, (img, roles, words, t) = random_cases(1)[0]
    assert t.engines[0].halt_cycle is not None
    diffs = bringup.both_run(ModelChip(t, img, bad), img, roles, words, t)
    assert len(diffs) == 1 and diffs[0].startswith(what)


def test_library_layer_runs_every_two_engine_case_both_ways_and_each_settles():
    """co-sim's 15 two-engine cases (TWO_CASES), each both ways: every party's words fit TXDATA and
    the model's run settles, so both_run's reads see the end state."""
    import bringup
    from emu.isa import Role
    from emu_host import TX_DEPTH
    assert len(bringup.library_cases()) == 15
    for case in bringup.library_cases():
        for first in (Role.P0, Role.P1):
            img, roles, words, t = bringup.library_case(case, first)
            assert roles[0] == first and sorted(roles) == [Role.P0, Role.P1]
            assert all(len(w) <= TX_DEPTH for w in words)
            assert t.quiescent, case
            assert bringup.both_run(ModelChip(t, img), img, roles, words, t) == []


def test_fuzz_layer_draws_fz_programs_with_the_fuzzing_party_on_engine_0():
    """Layer 6's fz programs: the fuzzing party on engine 0, the only one with the unit (isa §4.6),
    either role; both parties' words in TXDATA; every run settles and steps the unit (fz.next).
    About 3 seeds in 10 give a case: 17 of these 60, 60 of the first 200 (12-05, after #114)."""
    import bringup
    from emu.isa import Role
    from emu_host import TX_DEPTH
    cases = [c for s in range(bringup.FUZZ_SEED, bringup.FUZZ_SEED + 60) if (c := bringup.fuzz_case(s))]
    assert len(cases) >= 12
    assert {c[1][0] for c in cases} == {Role.P0, Role.P1}
    assert sum(c[6].findings_count for c in cases) > 0
    for img, roles, words, t, cfg, seeds, unit in cases:
        assert t.quiescent and unit.stats.iterations > 0
        assert [len(w) for w in words] == [TX_DEPTH, TX_DEPTH]


def test_fpga_sims_src_fz_pair_still_reads_src_fz_before_fz_next(monkeypatch):
    """fpga/sim's test_src_fz_before_fz_next_reads_0_after_another_program runs fz program 60082,
    then 60086. This checks that emu/gen still draws them back to back (60083-60085 give no case)
    and that 60086's fuzzing party reads src = FZ before its first fz.next, so that test checks
    what it says. Of seeds 60000-60199 only 60078 and 60086 do (12-05). #114 changed emu/gen
    after the pair was picked, and the old first program, 60085, stopped being a case."""
    import bringup
    from emu.fuzz.unit import FuzzUnit
    early = []
    read, step = FuzzUnit.read_byte, FuzzUnit.next

    def read_byte(self):
        if not getattr(self, "_stepped", False):
            early.append(self)
        return read(self)

    def next_(self):
        self._stepped = True
        return step(self)

    monkeypatch.setattr(FuzzUnit, "read_byte", read_byte)
    monkeypatch.setattr(FuzzUnit, "next", next_)
    got = {}
    for s in range(60082, 60087):
        early.clear()
        got[s] = (bringup.fuzz_case(s) is not None, bool(early))
    assert [s for s, (case, _) in got.items() if case] == [60082, 60086]
    assert got[60082] == (True, False) and got[60086] == (True, True)


def test_the_model_reads_rx_after_the_run_as_the_board_does():
    """both_run reads RX only after the run, and RX holds 8 words (isa §4.9): the model's host must
    too, so a program that pushes a 9th word expects OVERFLOW (seed 50270 pushes 9 into engine 1;
    found on the board, where the chip logged OVERFLOW and the model, reading every tick, didn't)."""
    import bringup
    img, roles, words, t = bringup.random_case(50270, "lines")
    et = t.engines[1]
    assert len(et.rx) == 8 and any(ev.kind == "OVERFLOW" for ev in et.events)
    for s in range(bringup.RANDOM_SEED, bringup.RANDOM_SEED + 300):
        c = bringup.random_case(s, bringup.FAMILIES[s % 2])
        assert c is None or all(len(e.rx) <= 8 for e in c[3].engines)


def test_fz_setup_clears_and_resets_the_unit_and_waits_for_it():
    """FZ_CTRL bits 0 and 1 (clear, reset): on the board the programs run back to back, and only the
    reset clears the last one's findings, iteration count, token_lost, armed and IRQ."""
    import bringup
    from emu.fuzz.unit import FuzzConfig
    port = FakeBridgePort()
    port.mem[bringup.FZ + bringup.FZ_STATUS] = bringup.ST_READY      # ready, not busy
    bringup.fz_setup(Chip(Bridge(port)), FuzzConfig(seed=0x1234, length=4, length_mode="fixed",
                                                    mask=1, bitmap_bits=1024), {})
    ctrl = [f for f in port.frames if f[0] == 0x00 and (f[1] << 8 | f[2]) == bringup.FZ + bringup.FZ_CTRL]
    assert [f[3:] for f in ctrl] == [bytes([0b11])]
    assert port.mem[bringup.FZ + bringup.LFSR_SEED] == 0x34 and port.mem[bringup.FZ + bringup.LFSR_SEED + 1] == 0x12


def test_debug_layers_programs_and_records_come_from_the_model():
    """F10: the capture cases have records to check (the I2C target's BUS, DATA and MEAS), within
    the first 3000 clk so no TIME_EXT is needed for the model's first record; the DBG_HALT program
    counts to `iters` and halts."""
    import bringup
    from emu.capture import T_BUS, T_DATA, records
    from emu.isa import Role
    from emu.model.system import EngineSpec, System
    for case, eng in bringup.CAPTURE_CASES:
        img, roles, words, t = bringup.library_case(case, Role.P0)
        recs, lost = records(t, eng, img, roles[eng])
        assert lost == 0 and len(recs) >= 4 and recs[0][1] is None
        assert T_DATA in {r[0] for r in recs}
        assert case != "i2c_reg" or T_BUS in {r[0] for r in recs}
    img = bringup.count_image(5, delay=10)
    et = System([EngineSpec(img, Role.P0)]).run(10_000).engines[0]
    assert et.halted and et.regs[1] == 5


def test_measure_loop_image_measures_each_width_exactly_in_both_roles():
    """F9 under LOOPBACK: the meter's MEAS words are the src party's pulse widths, then its
    response latencies, to the clk, whichever engine meters; the src pushes nothing; both halt
    with no violation."""
    import bringup
    from emu.isa import Role
    img = bringup.measure_loop_image()
    for roles in ((Role.P0, Role.P1), (Role.P1, Role.P0)):
        t = bringup.two_engine_case(img, roles, [[], []])[3]
        meter = roles.index(Role.P0)
        assert list(t.engines[meter].rx) == list(bringup.MEASURE_LOOP_CLK + bringup.MEASURE_LOOP_LAT)
        assert list(t.engines[1 - meter].rx) == []
        assert all(e.halted and not e.violations for e in t.engines)


def test_measure_layer_checks_each_width_against_the_sources_within_2_percent(monkeypatch):
    """F9: the chip's MEAS words are the pulses' high times in clk; each must be one of the
    source's widths within 2 % plus 2 clk, in any order."""
    import bringup
    class Meter:
        def write(self, *a, **k): pass
        def load(self, img): pass
        def set_role(self, e, r): pass
        def run(self, m): pass
        def status(self, e): return {"running": 1, "halted": 0, "pc": 0, "viol": 0}
    monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait: [4008, 40, 401][:n])
    monkeypatch.setattr(bringup, "settle", lambda chip: None)
    assert bringup.layer_measure(Meter(), 3, [1, 10, 100]) == [4008, 40, 401]
    monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait: [4100, 40, 400][:n])
    with pytest.raises(SystemExit):
        bringup.layer_measure(Meter(), 3, [1, 10, 100])
    ops = [i.op.name for i in bringup.measure_image().instrs()]
    assert ops[0] == "LI" and ops[-1] == "HALT"   # untimed at instruction 0 (T5-startup); a batch ends


def test_measure_layer_runs_the_meter_again_until_it_has_n(monkeypatch):
    """F9 on the board (12-13): a host read takes up to 16 ms there, and a meter that ran on
    overflowed RX on pulses 4 ms apart. The meter halts after RX_DEPTH pulses; the layer pops
    them and runs it again (RUN 0 -> 1) until it has n."""
    import bringup
    runs = []
    class Meter:
        def write(self, *a, **k): pass
        def load(self, img): pass
        def set_role(self, e, r): pass
        def run(self, m): runs.append(m)
        def status(self, e): return {"running": 0, "halted": 1, "pc": 0, "viol": 0}
    monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait: [40] * n)
    monkeypatch.setattr(bringup, "settle", lambda chip: None)
    assert bringup.layer_measure(Meter(), 20, [1]) == [40] * 20
    assert runs == [0, 1] * 3                       # 8 + 8 + 8 pulses, the last 4 dropped
    runs.clear()
    assert bringup.layer_measure(Meter(), 3, [1]) == [40] * 3 and runs == [0, 1]
    with pytest.raises(AssertionError):
        bringup.measure_image(bringup.RX_DEPTH + 1)


def test_uart_rx_layer_checks_the_bytes_not_only_their_count(monkeypatch):
    """F3: the bytes the device sent (the Arduino peer's and fpga/sim's 4A 53 00 FF), not
    only that 4 arrived."""
    import bringup
    class Rx:
        def __init__(self, words): self.words = words
        def write(self, *a, **k): pass
        def load(self, img): pass
        def set_role(self, e, r): pass
        def run(self, m): pass
        def fifo_counts(self, e): return (0, len(self.words))
        def rx_pop(self, e, n): return self.words[:n]
        def status(self, e): return {"running": 1, "halted": 0, "pc": 0, "viol": 0}
    assert bringup.layer_uart_rx(Rx([0x4A, 0x53, 0x00, 0xFF])) == [0x4A, 0x53, 0x00, 0xFF]
    with pytest.raises(SystemExit):
        bringup.layer_uart_rx(Rx([0x4A, 0x53, 0x01, 0xFF]))


class CampaignChip:
    """Records campaign_run's host writes; the fuzz unit reads ready and idle, engine 0 halted."""

    def __init__(self):
        self.ops = []
        self.images = []

    def write(self, addr, data, pair=False):
        self.ops.append((addr, list(data)))

    def read(self, addr, n):
        import bringup
        return [bringup.ST_READY] if addr == bringup.FZ + bringup.FZ_STATUS else [0] * n

    def load(self, img):
        self.ops.append("load")
        self.images.append(img)

    def set_role(self, e, r):
        self.ops.append(("role", e, int(r)))

    def run(self, mask):
        self.ops.append(("run", mask))

    def status(self, e):
        return {"running": 0, "halted": 1, "pc": 0, "viol": 0}

    def now(self, e):
        return 1500


def test_campaign_run_loops_both_engines_under_loopback_and_checks_the_unit_against_the_oracle(monkeypatch):
    """Demo step 13's host side: SOFT_RESET, the unit set up (clear and reset first), the looping
    image, engine 0 the fuzzer and engine 1 the device, LOOPBACK, RUN both; then the unit against
    the oracle's run, and LOOPBACK and RUN off again. The planted state's first iteration comes
    from the model (here the hang device, seeded one mutation from it)."""
    import bringup
    from emu.fuzz.unit import FuzzUnit
    from emu.isa import Role
    seen = {}
    monkeypatch.setattr(bringup, "fz_compare", lambda chip, unit: seen.setdefault("unit", unit) and [])
    monkeypatch.setattr(bringup, "chip_corpus", lambda chip: {k: m for k, m, _, _ in seen["unit"].corpus()})
    chip = CampaignChip()
    seeds = {0: (bytes(4), 15, False), 1: (bytes([0x5A, 0xC3, 0, 0]), 15, False)}
    r = bringup.campaign_run(chip, "hang", 3, 0xEE, seeds=seeds)
    assert isinstance(seen["unit"], FuzzUnit) and seen["unit"].stats.iterations == 3
    assert (r["diffs"], r["hangs"], r["saves"], r["found"]) == ([], 1, 3, 2), r
    assert r["planted"] and all(m[:2] == bytes([0x5A, 0xC3]) for m in r["planted"].values())
    ops = chip.ops
    assert ops[0] == (bringup.SOFT_RESET, [0b11]) and ops[1] == (bringup.FZ + bringup.FZ_CTRL, [0b11])
    i = ops.index("load")
    assert ops[i + 1:i + 5] == [("role", 0, int(Role.P0)), ("role", 1, int(Role.P1)),
                                (bringup.PIN_CTRL, [0b10]), ("run", 0b11)]
    assert ops[-2:] == [("run", 0), (bringup.PIN_CTRL, [0b00])]


def test_campaign_layer_fails_on_what_differs_from_the_model(monkeypatch):
    import bringup
    monkeypatch.setattr(bringup, "fz_compare", lambda chip, unit: ["the bitmap differs in 1 bytes"])
    monkeypatch.setattr(bringup, "chip_corpus", lambda chip: {})
    with pytest.raises(SystemExit):
        bringup.layer_campaign(CampaignChip(), "unlock", 2, 0xACE1)


def test_campaign_in_chunks_reruns_the_image_and_compares_the_unit_after_each(monkeypatch):
    import bringup
    units = []
    monkeypatch.setattr(bringup, "fz_compare", lambda chip, unit: units.append(unit.stats.iterations) or [])
    monkeypatch.setattr(bringup, "chip_corpus", lambda chip: {})
    chip = CampaignChip()
    r = bringup.campaign_run(chip, "unlock", 5, 0xACE1, every=2)
    assert units == [2, 4, 5] and [c[0] for c in r["curve"]] == [2, 4, 5]
    assert r["clk"] == 3 * 1500   # NOW at each chunk's HALT, summed
    assert chip.ops.count("load") == 3 and chip.ops.count((bringup.FZ + bringup.FZ_CTRL, [0b11])) == 1


def test_campaign_external_runs_engine_0_alone_on_the_pins_and_reads_what_it_found():
    """The device is outside the chip: engine 0 only, no LOOPBACK, the external image (SCK 1 MHz,
    a 1 ms RDY timeout); the result is read from the chip chunk by chunk, with no model."""
    import bringup
    chip = CampaignChip()
    r = bringup.campaign_external(chip, "unlock", 5, 0xACE1, every=2)
    assert r["halted"] and [c[0] for c in r["curve"]] == [2, 4, 5]
    i = chip.ops.index("load")
    assert chip.ops[i + 1:i + 4] == [("role", 0, 0), (bringup.PIN_CTRL, [0b00]), ("run", 0b01)]
    assert not any(op == ("run", 0b11) or op == (bringup.PIN_CTRL, [0b10]) for op in chip.ops)
    # each chunk's image is the external one: the board's SCK and RDY bound, not the on-chip loop's
    from emu.fuzz import onchip
    assert len(chip.images) == 3
    for img in chip.images:
        prof = {p.name: p for p in img.profiles}
        assert prof["HALF"].nom == onchip.EXT_HALF and prof["RDY"].max == onchip.EXT_RDY_MAX



def test_campaign_external_layer_fails_when_every_iteration_is_a_hang(monkeypatch, capsys):
    """No device on the pins (or a dead one): every iteration's RDY wait times out, one hang
    finding each, which fills the corpus with pinned hangs. The layer fails rather than print the
    corpus as found. A baseline's pins are its seeds, not hangs."""
    import bringup
    def result(nf, baseline=False):
        return {"device": "unlock", "seed": 1, "baseline": baseline, "iters": 5, "secs": 0.1, "halted": True,
                "curve": [(5, 3, 2, nf)], "corpus": {0: bytes(4), 1: b"\xa5\x3c\x00\x00"},
                "pinned": {0, 1} if baseline else {1}, "planted": {}}
    monkeypatch.setattr(bringup, "campaign_external", lambda chip, d, n, s, b, e: result(5, b))
    with pytest.raises(SystemExit):
        bringup.layer_campaign_external(None, iters=5)
    monkeypatch.setattr(bringup, "campaign_external", lambda chip, d, n, s, b, e: result(1, b))
    bringup.layer_campaign_external(None, iters=5)
    assert "slot  1: a5 3c 00 00   <- pinned: a hang" in capsys.readouterr().out
    bringup.layer_campaign_external(None, iters=5, baseline=True)
    assert "pinned" not in capsys.readouterr().out.split("iteration")[-1]

def test_monitor_layer_checks_a_uart_links_bytes(monkeypatch):
    """F8 on UART: the bytes the device sent (UART_RX_BYTES), not only that 4 came."""
    import bringup
    class Mon:
        def __init__(self, words): self.words = words
        def write(self, *a, **k): pass
        def load(self, img): pass
        def set_role(self, e, r): pass
        def run(self, m): pass
        def fifo_counts(self, e): return (0, len(self.words))
        def rx_pop(self, e, n): w, self.words = self.words[:n], self.words[n:]; return w
        def status(self, e): return {"running": 1, "halted": 0, "pc": 0, "viol": 0}
    monkeypatch.setattr(bringup, "settle", lambda chip: None)
    assert bringup.layer_monitor(Mon([0x4A, 0x53, 0x00, 0xFF]), "uart") == [0x4A, 0x53, 0x00, 0xFF]
    with pytest.raises(SystemExit):
        bringup.layer_monitor(Mon([0x4A, 0x53, 0x00, 0xFE]), "uart")


def test_latency_image_times_each_answer_but_the_first_on_the_model():
    """F9's response latency: on the model, a device (the image's other party) answers each request
    LAT's nom (40) clk after it; the meter skips the first, pushes the next `batch` and halts."""
    import bringup
    from emu.isa import Role
    t = bringup.two_engine_case(bringup.latency_image(3), (Role.P0, Role.P1), [[], []])[3]
    assert list(t.engines[0].rx) == [40, 40, 40] and not t.engines[1].rx


def test_measure_latency_layer_checks_each_answer_within_2_percent(monkeypatch):
    """F9: each latency must be one of the device's (LATENCY_US) within 2 % plus 2 clk, or up to
    PEER_LAG_CLK later (the Arduino peer's own lag): never earlier."""
    import bringup
    class Meter:
        def write(self, *a, **k): pass
        def load(self, img): pass
        def set_role(self, e, r): pass
        def run(self, m): pass
        def status(self, e): return {"running": 0, "halted": 1, "pc": 0, "viol": 0}
    monkeypatch.setattr(bringup, "settle", lambda chip: None)
    monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait: [2010, 8030, 40100][:n])
    assert bringup.layer_measure_latency(Meter(), 3) == [2010, 8030, 40100]
    monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait: [2051, 8063, 40040][:n])   # the board's, 12-15
    assert bringup.layer_measure_latency(Meter(), 3) == [2051, 8063, 40040]
    for bad in (2000 + 42 + bringup.PEER_LAG_CLK + 1, 2000 - 43):   # too late, or early
        monkeypatch.setattr(bringup, "wait_rx", lambda chip, n, wait, bad=bad: [bad, 8030, 40100][:n])
        with pytest.raises(SystemExit):
            bringup.layer_measure_latency(Meter(), 3)
