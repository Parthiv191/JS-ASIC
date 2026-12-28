# Blind trial: the harness

Plan §7 A3: fresh sessions, given only a task's card, the public docs and the toolchain, write a
protocol for the frozen RTL; every attempt is graded and reported, full, partial or failed. The
rules and the draw's procedure are the supervisor's (plan S10). This folder and `emu/trial.py` are
verification's part: the task format, the grader, the pool's hash and the draw.

## A task

A directory in the pool:

| File | Who reads it | What |
|---|---|---|
| `card.md` | the trial session, and the grader | the protocol in plain words: the parties (in order), each line's name, kind, owner and idle level, the frame, what each party's host gives and gets, the clock tolerance |
| `task.py` | the grader only | `TASK = Task(...)` (`emu/trial.py`): the words the sender's host gives, the oracle, its senders to replay, and how words map to the oracle's frames and to what the receivers push |
| the oracle | the grader only | senders and a decoder with the held-out interface (`tests/heldout/README.md`), written by a session that never saw the repository |

An attempt is one Python file defining `build()`, which returns a `Description`.

## Grading

`python -m emu.trial grade TASK_DIR ATTEMPT.py --rtl --out report.json` (from `toolchain/`, with
Icarus and the cocotb venv on the PATH, as for co-sim). The checks are in `emu/trial.py`'s
docstring: `compile`, `roles` (every role together on the model, at nominal clocks and with the
sender, the receiver or the monitor off by the card's tolerance: the total between two parties,
as in chip-spec §5), `to_oracle` (its wire into the oracle's decoder), `from_oracle` (the
oracle's senders into its receivers, or into its monitor alone where the receiver clocks or
answers, and the task's own `probe`), `rtl`
(test/cosim's `test_trial`, with as many whole frames as fit the FIFOs). Full is every check
passed or n/a; partial is a compile and at least one more passed; failed is less.

A task where both hosts supply data gives the receiving party's words as `reply`, what each
role pushes then depends on both (`expect`, `expect_mon`, `expect_back`), and `frame_words`
says how many host words a frame takes on each side, so the rtl check cuts at a frame. For the
rtl check to see a whole frame, put first one that takes at most 4 host words a side and at most 8
pushes a role; a longer one is only compared up to there. A card that asks what clean frames can't
show (refuse a bad checksum, wait for a slow device) needs a `probe`: a function of the attempt's
image that runs its own scenario and returns what is wrong. Without it a program that ignores the
checksum grades full. An attempt that changes the toolchain (`emu.analysis.SET_CAP = ...`) fails `compile`.
`tests/test_trial.py`'s `spi_task` is one: SPI with the peripheral's replies. Without `--rtl` the `rtl` check
stays "not run", so the grade is partial at best.

`practice/uart_115200` is a worked example on a public task, with the held-out UART oracle and
the library UART as its attempt: it grades full, `rtl` included, in about 25 s.

## The pool's hash and the draw

| Step | Command |
|---|---|
| before the draw, publish the pool's hash | `python -m emu.trial hash POOL_DIR` |
| draw `K` tasks from a drand round named in advance | `python -m emu.trial draw POOL_DIR <the round's randomness, hex> K` |
| give a session its task | `python -m emu.trial card POOL_DIR/<task>` |
| after the trial, commit the pool | anyone can rerun `hash` and `draw` to check both |

The hash is SHA-256 over one `<sha256>  <path>` line per file, sorted by path, with line endings
taken as LF and `.pyc` files left out, so it is the same on any checkout. The draw sorts the
tasks by SHA-256 of the randomness's bytes followed by the task's name, and takes the first `K`.
The pool stays outside this repository until the trial ends, as a session with the toolchain
could otherwise read it.
