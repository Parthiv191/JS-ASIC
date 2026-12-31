# Blind trial results (plan A3), 2026-12-31

8 tasks drawn, 8 attempts, **7 full, 1 partial, 0 failed**. Every attempt passes on the RTL.

## How it ran

| Step | What |
|---|---|
| Pool | `../pool/`: 16 tasks, 4 variants of library protocols (`variants/`) and 12 new ones (`new/`). Its hash, `611b1f762298cbd88698ff49739cae95bbe4d7412c31619a3d5c2d9ce9b6513d`, was published on `main` before the draw (#253). `python -m emu.trial hash trial/pool` from `toolchain/` gives the same value |
| Draw | drand quicknet round 35276212 (12-30 12:00 UTC), named in #253: `draw.md`, `round_35276212.json`. Rerun with `python -m emu.trial draw trial/pool/variants <randomness> 2` and `... trial/pool/new <randomness> 6` |
| Sessions | one fresh Claude Code session per task (`claude-opus-5-5`, headless), started in a folder holding only the card, isa, architecture, chip-spec, `toolchain/emu` and `toolchain/README.md` at tag `trial-rtl` (2ba06089). It had no repository, no project instructions and no memory. Permission rules denied reads of the pool, the repository, this machine's other sessions and the web. Prompt: the brief below, and nothing else. A scan of every transcript finds no access outside the folder |
| Grading | `python -m emu.trial grade <task> attempt.py --rtl` from a checkout at `trial-rtl`, after each session ended; nothing was graded twice |
| Pilot | `_pilot_uart_115200/`: the public practice task, run first to check the kit (graded full) |

Brief (`brief.md`, in short): use only this folder; run Python with `sh run.sh`; write `attempt.py`
with `build()`; the library may be used, `get()` included; test on the model as often as you like;
no grade is shown; hand in once; stop at 4 hours; write `account.md` (library use, what was hard
or misleading, time spent).

## Results

| Task | Folder | Grade | Words | Lines | Session (min) | Grading `--rtl` (min) | Library |
|---|---|---|---|---|---|---|---|
| `nec_ir_fast_repeat` | variants | full | 108 | 1 PP | 44 | 23 | read `nec.py`, wrote its own |
| `onewire_dibit_slots` | variants | full | 80 | 1 OD | 8 | 2 | read `onewire.py`, `j1850.py`, wrote its own |
| `real_b_adb_talk` | new | **partial** | 301 | 1 OD | 47 | 13 | none |
| `inv_toggle_width_crc` | new | full | 408 | 1 PP | 11 | 2 | **copies from `j1850.py`** (adapted; its account says from nothing, see below) |
| `inv_od_query_bus` | new | full | 77 | 1 OD | 11 | 4 | none (ideas from `j1850.py`) |
| `real_a_zacwire_tsic306` | new | full | 105 | 1 PP | 31 | 12 | none (ideas from `ws2812.py`) |
| `inv_nibble_handshake` | new | full | 344 | 7 PP | 42 | 2 | none (ideas from `hd44780.py`, `wiegand.py`) |
| `real_b_cbm_iec_serial` | new | full | 141 | 2 OD | 41 | 78 | none |

Library use is what we found in each file, checked against the session's own claim (§4 of the
rules): 7 start from nothing, reading library files only to learn the DSL, and 1 copies.

Each folder holds `attempt.py`, `account.md` (the session's own words), `grade.json` (every
check's detail), `times.txt`, and `session/`, the helper files the session left.

## The file review (rules §5)

Before the grades counted, a separate session, given only the 8 files and their accounts, read
each one for a change to the toolchain or a read of the oracle. It found neither: the files import
only `Description`, `MON` and `INF` and call `Description` methods; nothing assigns to a module,
opens a file or runs code. So no grade is changed. Two things it found are disclosed here:

- `inv_toggle_width_crc` says it was written from scratch and credits `j1850.py` with two ideas.
  The file follows `j1850.py` more closely: its frame opening (POP, an unbounded COND FALL, two
  HOLD 0 samples and a bounded COND RISE, all with ABORT) is j1850's start of frame step for step,
  and its per-run loop (a skip label around a RAW DELAY, a COND with MEAS, a compare, shift and
  or, a window check) is j1850's `symbol()`, retyped and adapted. We count it as copying from a
  library protocol.
- `real_b_adb_talk` sets `tolerance_ppm=7000` in its `Description`, below the card's 2 %, so that
  T1-sample accepts its 18-bit reply window. It says so in the file and its account. The grade is
  unaffected: `roles` still runs every party off by the card's full tolerance on the model, and
  passes.

## The partial grade

`real_b_adb_talk` fails `from_oracle` on three of the oracle's senders (`slow_device`, `fast_device`, `slow_host`) and passes the other
four checks. The cause is the attempt's design, and its account predicts it:

- Its host waits for the device to make the stop-bit edge, and the oracle's devices don't, so the
  transaction is cut short.
- Against the oracle's host, the attempt's device and that host both drive a stop bit, and the
  overlap puts the host's stop bit out of range.

The session chose this shape because it found no compiled program that waits for a reply and
gives up after a timeout: a bounded wait logs TIMEOUT, which the card counts as a violation, and
an open-drain line's reads are tainted (R2-branch), so a branch on them must stay in a role block.
`real_b_cbm_iec_serial` and `inv_nibble_handshake` got round the same limit by writing every role
as RAW polling loops with no timed steps, where a counted loop is a timeout.

## What the sessions found hard or misleading (from `account.md`)

- No timed "wait for a reply, or give up" step (above): the main limit, met in ADB and IEC.
- T1-sample counts no re-anchoring by RESYNC inside a long XFER run, so ADB lowered
  `tolerance_ppm` to compile an 18-bit reply window.
- A card's "owned by `host`" line that the other party also drives must be declared `shared`
  (R1-owner).
- Smaller: 7 usable profiles (IDLE is the 8th), `CompileError` carrying one joined string, a BR
  between a COND and its first XFER failing T5-overrun, and an abort label not allowed on a role
  block.
- The UART pilot found `protocols.slack()` takes `tolerance_ppm` per party where the cards and
  `trial.off_by` take it as the total, so the library's windows are about twice as wide as needed.
