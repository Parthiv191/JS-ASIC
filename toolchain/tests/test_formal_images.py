"""The formal proofs that run a compiled program (formal/uart_txn) read it from a generated file:
it must be what the toolchain compiles today, or the proof checks yesterday's program."""
import importlib.util
from pathlib import Path

GEN = Path(__file__).resolve().parents[2] / "formal" / "uart_txn" / "gen.py"


def test_uart_txn_image_is_current(tmp_path):
    spec = importlib.util.spec_from_file_location("uart_txn_gen", GEN)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    committed = GEN.with_name("image.vh").read_text(encoding="utf-8")
    bit = int(next(l for l in committed.splitlines() if "BIT_CYCLES" in l).split("=")[1].strip(" ;"))
    gen.main(bit, tmp_path / "image.vh")
    assert (tmp_path / "image.vh").read_text(encoding="utf-8") == committed, \
        "formal/uart_txn/image.vh is stale: run python gen.py there"
