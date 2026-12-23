"""The formal proofs that run a compiled program (formal/uart_txn) read it from a generated file:
it must be what the toolchain compiles today, or the proof checks yesterday's program."""
import importlib.util
from pathlib import Path

GEN = Path(__file__).resolve().parents[2] / "formal" / "uart_txn" / "gen.py"


def test_uart_txn_images_are_current(tmp_path):
    spec = importlib.util.spec_from_file_location("uart_txn_gen", GEN)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    for pin, name in gen.PIN_FILE.items():
        committed = GEN.with_name(name).read_text(encoding="utf-8")
        bit = int(next(l for l in committed.splitlines() if "BIT_CYCLES" in l).split("=")[1].strip(" ;"))
        gen.main(bit, tmp_path / name, pin=pin)
        assert (tmp_path / name).read_text(encoding="utf-8") == committed, \
            f"formal/uart_txn/{name} is stale: run python gen.py there"
