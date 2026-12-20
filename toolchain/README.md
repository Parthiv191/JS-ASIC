# emu: role-switching emulator toolchain

Python toolchain for the role-switching protocol emulator. It is the single
reference for the ISA (`emu/isa.py`; the contract is `../docs/design/isa.md`),
the description language and compiler, and the cycle-level reference model. The
on-chip fuzz unit's model is in `emu/fuzz` (devOps).

```sh
python3 -m venv ../.venv && ../.venv/bin/pip install -e ".[dev]"
../.venv/bin/python -m pytest          # unit, cross-role and regression tests
```

CI runs the same tests on Python 3.11 and 3.12 (`.github/workflows/toolchain.yaml`).
A `CompileWarning` fails the run, locally too (`pyproject.toml`).

Two longer checks run by hand (`docs/design/verification.md` §1):

```sh
../.venv/bin/python -m emu.gen run --iters 500 --seed 1          # random programs, the rule cross-check
../.venv/bin/python -m emu.mutate emu/model/engine.py --workers 4 # mutation testing: which planted bugs no test catches
```

Everything is at ISA v1. The protocol library (`emu/protocols`: UART, SPI, I2C and
an I2C register read, LIN, DMX512, PS/2, 1-Wire, JTAG, MDIO, WS2812, HD44780) runs
each protocol in every role assignment.
