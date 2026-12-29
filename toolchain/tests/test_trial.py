"""The blind trial's harness (emu/trial.py, plan §7 A3): it grades a right attempt full on the
model, and each planted mistake costs the grade at the check meant to catch it; the pool's hash
and the draw are reproducible. `grade --rtl` (the co-sim's `test_trial`) is run by hand: the
practice task's library attempt grades full with it (verification.md)."""
import hashlib
import json
from pathlib import Path

import pytest

from emu import trial
from emu.trial import draw, grade, load_task, pool_hash

PRACTICE = Path(__file__).resolve().parents[1] / "trial" / "practice" / "uart_115200"
BIT = round(40_000_000 / 115200)


@pytest.fixture(scope="module")
def task():
    return load_task(PRACTICE)


def attempt(tmp_path, body: str) -> Path:
    p = tmp_path / "attempt.py"
    p.write_text("from emu.protocols import get\nfrom emu.desc import Description\n\n\ndef build():\n" + body + "\n",
                 encoding="utf-8")
    return p


def statuses(rep):
    return {k: c.status for k, c in rep.checks.items()}


def test_the_library_attempt_passes_every_model_check(task):
    rep = grade(task, PRACTICE / "attempt_library.py")
    assert statuses(rep) == {"compile": "pass", "roles": "pass", "to_oracle": "pass", "from_oracle": "pass",
                             "rtl": "not run"}, rep.to_json()
    assert rep.grade == "partial"       # full needs the RTL too
    rep.checks["rtl"].status = "pass"
    assert rep.grade == "full"


def test_seven_data_bits(tmp_path, task):
    """The roles agree with each other, 7 bits each way, but not with the task's words: `roles`
    checks what is pushed against the task, not only that the roles agree, and both oracle checks
    see the frame's length wrong."""
    rep = grade(task, attempt(tmp_path, f"    return get('uart').build(bit_cycles={BIT}, data_bits=7)"))
    assert statuses(rep) == {"compile": "pass", "roles": "fail", "to_oracle": "fail", "from_oracle": "fail",
                             "rtl": "not run"}, rep.to_json()
    assert "pushed [0, 127, 85, 36, 15]" in rep.checks["roles"].detail
    assert rep.grade == "failed"


def test_a_rate_off_by_4_percent(tmp_path, task):
    """bit_cycles 333 for 347: a UART 4 % fast, past the oracle's ±2.3 %. Its own roles agree,
    drift included (they all run fast together), so only the oracle checks catch it."""
    rep = grade(task, attempt(tmp_path, "    return get('uart').build(bit_cycles=333)"))
    st = statuses(rep)
    assert st["roles"] == "pass" and st["to_oracle"] == "fail" and "violations" in rep.checks["to_oracle"].detail, \
        rep.to_json()
    assert st["from_oracle"] == "fail"


def test_a_tolerance_too_tight(tmp_path, task):
    """Built for 0.5 %, its receivers' windows log EDGE once either side runs off by the card's
    2 %, and at other UARTs' senders; its own wire, at nominal, is still right."""
    rep = grade(task, attempt(tmp_path, f"    return get('uart').build(bit_cycles={BIT}, tolerance_ppm=5000)"))
    assert statuses(rep) == {"compile": "pass", "roles": "fail", "to_oracle": "pass", "from_oracle": "fail",
                             "rtl": "not run"}, rep.to_json()
    roles = rep.checks["roles"].detail
    assert "nominal" not in roles and "sender slow: P1 logged ['EDGE']" in roles and "receiver slow" in roles
    assert rep.grade == "partial"


@pytest.mark.parametrize("body, why", [
    ("    d = get('uart').build(bit_cycles=347)\n    d.parties = ('a', 'b')\n    return d", "parties"),
    ("    raise RuntimeError('not done')", "RuntimeError"),
    ("    return 3", "AttributeError"),
])
def test_what_fails_to_compile_grades_failed(tmp_path, task, body, why):
    rep = grade(task, attempt(tmp_path, body))
    assert rep.checks["compile"].status == "fail" and why in rep.checks["compile"].detail, rep.to_json()
    assert all(c.status == "not run" for k, c in rep.checks.items() if k != "compile")
    assert rep.grade == "failed"


def test_a_line_not_named_as_the_card_says(tmp_path, task):
    """The library UART with its line renamed: it compiles, but the grader can't find the line."""
    body = ("    import dataclasses\n"
            f"    d = get('uart').build(bit_cycles={BIT})\n"
            "    d.lines[0] = dataclasses.replace(d.lines[0], name='data')\n"
            "    return d")
    rep = grade(task, attempt(tmp_path, body))
    assert rep.checks["compile"].status == "fail" and "no line named ['line']" in rep.checks["compile"].detail, \
        rep.to_json()


def test_the_report_is_json_with_every_check(task):
    out = grade(task, PRACTICE / "attempt_library.py").to_json()
    assert json.loads(json.dumps(out)) == out
    assert list(out["checks"]) == list(trial.CHECKS)


def test_the_cli_grades_and_exits_by_grade(tmp_path, capsys):
    rc = trial.main(["grade", str(PRACTICE), str(PRACTICE / "attempt_library.py"), "--out", str(tmp_path / "r.json")])
    assert rc == 0 and json.loads((tmp_path / "r.json").read_text())["grade"] == "partial"
    bad = attempt(tmp_path, "    return 3")
    assert trial.main(["grade", str(PRACTICE), str(bad)]) == 1


# ---- the pool's hash and the draw ------------------------------------------------------------------
def pool(tmp_path, n=6) -> Path:
    root = tmp_path / "pool"
    for i in range(n):
        t = root / f"task{i:02}"
        t.mkdir(parents=True)
        (t / "card.md").write_bytes(f"# task {i}\nline two\n".encode())
        (t / "task.py").write_bytes(b"TASK = None\n")
    return root


def test_the_hash_is_the_listing_of_file_hashes(tmp_path):
    root = pool(tmp_path, 2)
    files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    listing = "".join(f"{hashlib.sha256((root / f).read_bytes()).hexdigest()}  {f}\n" for f in files)
    assert pool_hash(root) == hashlib.sha256(listing.encode()).hexdigest()


def test_the_hash_ignores_line_endings_and_caches_but_not_edits(tmp_path):
    root = pool(tmp_path)
    h = pool_hash(root)
    card = root / "task03" / "card.md"
    card.write_bytes(card.read_bytes().replace(b"\n", b"\r\n"))
    (root / "task03" / "__pycache__").mkdir()
    (root / "task03" / "__pycache__" / "task.cpython-312.pyc").write_bytes(b"\0")
    assert pool_hash(root) == h
    (root / "task03" / "__pycache__" / "helper.py").write_bytes(b"X = 1\n")    # importable: hashed
    assert pool_hash(root) != h
    (root / "task03" / "__pycache__" / "helper.py").unlink()
    card.write_bytes(card.read_bytes() + b" ")
    assert pool_hash(root) != h
    card.write_bytes(card.read_bytes()[:-1])
    (root / "task03" / "card.md").rename(root / "task03" / "card2.md")
    assert pool_hash(root) != h


def test_the_draw_is_reproducible_and_depends_on_the_randomness(tmp_path):
    root = pool(tmp_path, 10)
    r1, r2 = "ab" * 32, "cd" * 32
    a = draw(root, r1, 4)
    assert a == draw(root, r1, 4) and len(set(a)) == 4 and set(a) <= set(trial.tasks(root))
    assert draw(root, r1, 10)[:4] == a          # a bigger draw starts with the smaller one
    assert draw(root, r2, 10) != draw(root, r1, 10)
    for k in (11, -1):
        with pytest.raises(ValueError, match="pool has 10"):
            draw(root, r1, k)


def test_a_dataclass_attempt_loads(tmp_path, task):
    """An attempt with string annotations and a dataclass: `load` puts it in sys.modules first,
    or dataclasses can't resolve it (the review)."""
    body = ("    return get('uart').build(bit_cycles=Cfg().bit)\n\n\n"
            "import dataclasses\n\n\n@dataclasses.dataclass\nclass Cfg:\n    bit: 'int' = 347")
    p = tmp_path / "attempt.py"
    p.write_text("from __future__ import annotations\nfrom emu.protocols import get\n\n\ndef build():\n" + body + "\n",
                 encoding="utf-8")
    assert grade(task, p).checks["compile"].status == "pass"


def test_tasks_get_their_own_oracles(tmp_path):
    """Two tasks each importing their own `oracle.py` by that name, loaded in one process."""
    for name in ("A", "B"):
        d = tmp_path / name
        d.mkdir()
        (d / "oracle.py").write_text(f"WHO = {name!r}\n", encoding="utf-8")
        (d / "task.py").write_text("import oracle\nfrom emu.trial import Task\n"
                                   "TASK = Task(id=oracle.WHO, parties=('a', 'b'), sender='a', lines={}, words=[], "
                                   "oracle=oracle, profiles=[])\n", encoding="utf-8")
    assert [load_task(tmp_path / n).oracle.WHO for n in ("A", "B")] == ["A", "B"]


def test_the_monitor_runs_slow_too(tmp_path, task):
    rep = grade(task, PRACTICE / "attempt_library.py")
    assert "monitor slow" in rep.checks["roles"].detail


# ---- what the review of 12-28 found the grader got wrong ------------------------------------------
# A reviewer wrote attempts from the public docs alone and found correct ones the grader failed:
# both hosts supplying data, a receiver that clocks or answers, more pushes than the RX FIFO
# holds, and the clock tolerance taken twice.
def test_a_card_tolerance_is_the_total_between_two_parties():
    """chip-spec §5 and the compiler's `tolerance_ppm` are the total difference between two
    parties: the grader runs one side off by all of it, not twice it (it was 4 % for 2 %)."""
    assert trial.off_by(20000) == (49, 50) and trial.off_by(0) == (1, 1)


HELDOUT = Path(__file__).resolve().parent / "heldout"
SPI_LATE = "MISO changed  ns after the shifting edge > t_v  ns"     # the library's documented limit


def spi_task(**kw) -> trial.Task:
    """SPI mode 0, 2 bytes a frame: the controller's host sends a token and the bytes, the
    peripheral's host the replies, and every role pushes (MISO << 8) | MOSI for each byte."""
    hs = trial.load(HELDOUT / "spi.py", "trial_oracle_spi")

    def mosi(w):
        return [x for i, x in enumerate(w) if i % 3]

    def frames(w, r):
        m = mosi(w)
        return hs.canonical([{"mosi": bytes(m[i:i + 2]), "miso": bytes(r[i:i + 2])} for i in range(0, len(m), 2)])

    def pushes(w, r):
        return [s << 8 | m for m, s in zip(mosi(w), r)]

    args = dict(id="spi_duplex", parties=("ctl", "per"), sender="ctl",
                lines={"cs": "cs", "sclk": "sck", "mosi": "mosi", "miso": "miso"},
                words=[0, 0x12, 0x34, 0, 0xA5, 0x0F], reply=[0x81, 0x7E, 0x00, 0xFF], oracle=hs, profiles=[],
                frames=frames, expect=pushes, expect_back=pushes, decode_opts=dict(mode=0), allowed={SPI_LATE},
                replay_oracle=False, frame_words=(3, 2), max_ticks=200_000)
    args.update(kw)
    return trial.Task(**args)


SPI_ATTEMPT = "    return get('spi').build(half_cycles=10, words=2)"


def test_both_hosts_supply_data(tmp_path):
    """The peripheral's replies come from its own host: the grader pushes them, and checks what
    the sender pushes back too. from_oracle is n/a, as a recorded controller can't follow the
    peripheral's MISO, and n/a doesn't cost the grade."""
    rep = grade(spi_task(), attempt(tmp_path, SPI_ATTEMPT))
    assert statuses(rep) == {"compile": "pass", "roles": "pass", "to_oracle": "pass", "from_oracle": "n/a",
                             "rtl": "not run"}, rep.to_json()
    rep.checks["rtl"].status = "pass"
    assert rep.grade == "full"


def test_the_replies_are_checked(tmp_path):
    """The sender's pushes are checked against the replies: a task expecting other ones fails
    `roles` at the sender."""
    rep = grade(spi_task(expect_back=lambda w, r: [0] * 4), attempt(tmp_path, SPI_ATTEMPT))
    assert rep.checks["roles"].status == "fail" and "the sender pushed" in rep.checks["roles"].detail, rep.to_json()


def test_the_rtl_check_runs_whole_frames_that_fit_the_fifos(task):
    """At most TX_DEPTH host words a side, cut at a frame, and no more pushes than RX holds (the
    co-sim reads RX after the run): 3 pushes a word leaves 2 words. With 9 no frame fits, so the
    RTL is only compared with the model, on the words that fit TX."""
    assert trial.rtl_words(task) == (task.words[:4], [], True)
    assert trial.rtl_words(spi_task()) == ([0, 0x12, 0x34], [0x81, 0x7E], True)
    import dataclasses
    triple = dataclasses.replace(task, expect=lambda w: [x for x in w for _ in range(3)])
    assert trial.rtl_words(triple) == (task.words[:2], [], True)
    nine = dataclasses.replace(task, expect=lambda w: [x for x in w for _ in range(9)])
    assert trial.rtl_words(nine) == (task.words[:4], [], False)


def test_a_monitor_is_replayed_even_where_the_receiver_answers(tmp_path):
    """A recorded controller can't play against the peripheral, but the monitor drives nothing: it
    must read the oracle's own SPI, and one sampling on the other edge fails there."""
    task = spi_task(profiles=["slowest_10khz"], max_ticks=200_000)
    assert grade(task, attempt(tmp_path, SPI_ATTEMPT)).checks["from_oracle"].status == "pass"
    other = SPI_ATTEMPT.replace("words=2", "words=2, cpha=1")
    assert grade(task, attempt(tmp_path, other)).checks["from_oracle"].status == "fail"


def test_an_attempt_that_changes_the_toolchain_fails(tmp_path, monkeypatch):
    """Graded by its own rules otherwise: one raised the checker's cap, and graded full (12-28)."""
    from emu import analysis
    monkeypatch.setattr(analysis, "SET_CAP", analysis.SET_CAP)      # put back afterwards
    rep = grade(spi_task(), attempt(tmp_path, SPI_ATTEMPT + "\n\n\nimport emu.analysis\nemu.analysis.SET_CAP = 1 << 20"))
    assert rep.checks["compile"].status == "fail" and "emu.analysis.SET_CAP" in rep.checks["compile"].detail
    assert rep.grade == "failed"


def test_a_tasks_own_probe_counts(tmp_path):
    rep = grade(spi_task(probe=lambda img: ["acknowledged a bad frame"]), attempt(tmp_path, SPI_ATTEMPT))
    assert rep.checks["from_oracle"].status == "fail" and "bad frame" in rep.checks["from_oracle"].detail


# ---- the third review of 12-28 ----------------------------------------------------------------------
def test_a_mark_and_a_bus_exit_are_no_fault(tmp_path, task):
    """isa §7: neither sets a VIOL bit. The library's SPI flash ends every READ with a bus exit."""
    marked = """    return marked()


def marked():
    d = Description("uart", ("tx", "rx"))
    line, bit = d.line("line", owner="tx", idle=1), d.profile("BIT", nom=347, min=332, max=362)
    d.label("frame")
    with d.only("tx"):
        d.pop("r0")
    with d.only("rx"):
        d.mark(1)
    d.cond("fall", line, owner="tx")
    d.hold(line, 0, owner="tx", prof=bit)
    d.xfer(8, line, owner="tx", prof=bit, src="r0", dst="fifo")
    d.hold(line, 1, owner="tx", prof=bit)
    d.br("frame")
    return d
"""
    rep = grade(task, attempt(tmp_path, marked))
    assert statuses(rep) == {"compile": "pass", "roles": "pass", "to_oracle": "pass", "from_oracle": "pass",
                             "rtl": "not run"}, rep.to_json()
    import random
    from emu.protocols import get, run_roles
    flash = get("spiflash")
    t = run_roles(flash.build(), trial.ALL, flash.payload(random.Random(1), 3))
    assert any(ev.kind == "BUS" for et in t.engines for ev in et.events)
    assert [trial.violations(et) for et in t.engines] == [[], [], []]


def test_the_oracles_idle_before_the_first_frame_is_kept(tmp_path, task):
    """A receiver that must see the line idle before it listens is right: here for 10000 ticks."""
    import dataclasses
    from types import SimpleNamespace
    def late(frames, prof, hz, rng_seed=None):
        ch = task.oracle.waveform(frames, prof, hz, rng_seed=rng_seed)["tx"]
        return {"tx": [ch[0]] + [(t - ch[1][0] + 12_000, lv) for t, lv in ch[1:]]}
    quiet = dataclasses.replace(task, oracle=SimpleNamespace(waveform=late, decode=task.oracle.decode))
    listens = ("    d = Description('uart', ('tx', 'rx'))\n    line = d.line('line', owner='tx', idle=1)\n"
               "    bit = d.profile('BIT', nom=347, min=332, max=362)\n    with d.only('rx', 'mon'):\n"
               "        for _ in range(4):\n            d.raw_delay(2500)\n    d.label('frame')\n    with d.only('tx'):\n"
               "        for _ in range(4):\n            d.raw_delay(4000)\n        d.pop('r0')\n    d.cond('fall', line, owner='tx')\n    d.hold(line, 0, owner='tx', prof=bit)\n"
               "    d.xfer(8, line, owner='tx', prof=bit, src='r0', dst='fifo')\n    d.hold(line, 1, owner='tx', prof=bit)\n"
               "    d.br('frame')\n    return d")
    rep = grade(quiet, attempt(tmp_path, listens))
    assert rep.checks["from_oracle"].status == "pass" and rep.checks["roles"].status == "pass", rep.to_json()


def test_the_lines_are_the_cards_and_no_other(tmp_path, task):
    """A private line lets the attempt's two parties talk past the wires another maker's part has."""
    import dataclasses
    rep = grade(task, attempt(tmp_path, f"    d = get('uart').build(bit_cycles={BIT})\n    d.line('ready', owner='rx')\n    return d"))
    assert rep.checks["compile"].status == "fail" and "ready" in rep.checks["compile"].detail
    od = dataclasses.replace(task, od={"tx"})
    rep = grade(od, PRACTICE / "attempt_library.py")
    assert rep.checks["compile"].status == "fail" and "open-drain" in rep.checks["compile"].detail


def test_the_rtl_check_alone_is_no_partial(tmp_path, task):
    """A program that does nothing matches the model on the RTL too."""
    rep = grade(task, attempt(tmp_path, "    d = Description('x', ('tx', 'rx'))\n    d.line('line', owner='tx')\n    d.halt()\n    return d"))
    rep.checks["rtl"].status = "pass"
    assert rep.checks["compile"].status == "pass" and rep.grade == "failed", rep.to_json()


@pytest.mark.parametrize("kw, what", [
    (dict(words=[]), "at least one"), (dict(frame_words=(3, 1)), "whole frames"), (dict(reply=[1, 2]), "reply words"),
    (dict(profiles=[]), "no probe"), (dict(max_ticks=2_000), "max_ticks"), (dict(replay_oracle=False), "other half"), (dict(od={"sda"}), "od"),
    (dict(expect=tuple), "not a list"), (dict(frames=lambda w: w[:-1] + [0x77]), None), (dict(lines={"rx": "line"}), "lines")])
def test_a_task_that_would_grade_wrongly_is_refused(task, kw, what):
    import dataclasses
    trial.check_task(task)
    if what is None:        # an oracle that doesn't read its own sender
        from types import SimpleNamespace
        kw = dict(oracle=SimpleNamespace(waveform=task.oracle.waveform, decode=lambda *a, **k: ([], [])))
        what = "its own sender"
    if "reply" in kw:
        kw |= {n: (lambda w, r: w) for n in ("frames", "expect")}
    with pytest.raises(trial.TaskError, match=what):
        trial.check_task(dataclasses.replace(task, **kw))


def test_a_probe_that_returns_nothing_is_the_tasks_fault(tmp_path):
    with pytest.raises(trial.TaskError, match="probe"):
        grade(spi_task(probe=lambda img: None), attempt(tmp_path, SPI_ATTEMPT))


def test_frame_words_that_cut_a_frame_are_refused(task):
    """The rtl check would run part of a frame as a whole one, and fail a right attempt."""
    import dataclasses
    from types import SimpleNamespace
    three = lambda w: [list(w[i:i + 3]) for i in range(0, len(w), 3)]
    o = SimpleNamespace(waveform=lambda f, *a, **k: task.oracle.waveform([x for g in f for x in g], *a, **k),
                        decode=lambda *a, **k: (three(task.oracle.decode(*a, **k)[0]), []))
    t = dataclasses.replace(task, words=[1, 2, 3, 4, 5, 6], frames=three, oracle=o, frame_words=(3, 1))
    trial.check_task(t)
    with pytest.raises(trial.TaskError, match="frame_words"):
        trial.check_task(dataclasses.replace(t, frame_words=(1, 1)))
