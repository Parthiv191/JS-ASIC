# emu: role-switching emulator toolchain

Python toolchain for the role-switching protocol emulator. It is the single
reference for the ISA (`emu/isa.py`; the contract is `../docs/design/isa.md`),
the description language and compiler, and the cycle-level reference model. The
on-chip fuzz unit's model is in `emu/fuzz` (devOps).

To write a protocol of your own, start with [Write a protocol](../docs/writing-a-protocol.md). To run the tests, from this folder:

```sh
python3 -m venv ../.venv && ../.venv/bin/pip install -e ".[dev]"
../.venv/bin/python -m pytest                    # everything, about 20 min on GitHub's runners
../.venv/bin/python -m pytest tests/test_spi.py  # one file, seconds
```

| Module | What it holds |
|---|---|
| `emu/desc.py` | `Description`: the language a protocol is written in |
| `emu/compiler.py`, `emu/analysis.py` | `compile_desc`, and the timing rules (isa §5, §6) |
| `emu/image.py` | the compiled image, and `host_writes()`, the bytes a host loads |
| `emu/model/` | the cycle-level model |
| `emu/protocols/` | the library, and `run_roles`, which runs a description on the model |
| `emu/cosim.py` | what co-sim compares (`../test/cosim/`) |

CI runs the same tests on Python 3.11 and 3.12 (`.github/workflows/toolchain.yaml`).
A `CompileWarning` fails the run, locally too (`pyproject.toml`).

Two longer checks run by hand (`docs/design/verification.md` §1):

```sh
../.venv/bin/python -m emu.gen run --iters 500 --seed 1          # random programs, the rule cross-check
../.venv/bin/python -m emu.mutate emu/model/engine.py --workers 4 # mutation testing: which planted bugs no test catches
```

Everything is at ISA v1. The library has 30 protocols (the
[README](../README.md) lists them), each run in every role assignment. `emu.protocols.PROTOCOLS` holds each one's
build function, defaults and checked settings.
