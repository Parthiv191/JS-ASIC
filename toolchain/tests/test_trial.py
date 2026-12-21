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
