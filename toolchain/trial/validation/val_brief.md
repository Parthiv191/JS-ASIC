# Validating blind-trial pool tasks before the hash

You are verification's validator for 4 blind-trial tasks. The pool was written by sessions that
never saw the chip's RTL, library or toolchain. Before its hash is published, every task must be
**possible on the chip, fair, and graded right**. A task is fixed or dropped only now, never later.

Read first:
- `<WT>/docs/blind-trial.md` (the rules)
- `<WT>/toolchain/trial/README.md` and `<WT>/toolchain/emu/trial.py` (the grader: `Task`, `check_task`,
  `grade`, `probe`, the helpers `glitches`, `wire`, `OFFSET`, `CLK`)
- `<scratch>/pool_checklist.md`
- the ISA, `<WT>/docs/design/isa.md`, and the library under `<WT>/toolchain/emu/protocols/`, as you need them

`<WT>` is your own worktree at tag `trial-rtl` (given below). It is frozen: **never edit, commit or
push anything in it**. The pool's task folders are under
`<scratch>/pool/`.

## For each of your tasks

1. **Reference program.** Write `build()` for the task, from its `card.md` alone, as a trial session
   would. You may use the library. Save it as
   `<scratch>/pool_refs/<task>.py`, never in the pool folder.
   Grade it, from `<WT>/toolchain`:
   ```
   export PYTHONPATH="$(pwd -W);D:\JS-ASIC\.venv\Lib\site-packages" PATH="/d/JS-ASIC/.venv/Scripts:/c/iverilog/bin:$PATH"
   python -m emu.trial check <task dir>
   python -m emu.trial grade <task dir> <ref.py>          # model checks
   python -m emu.trial grade <task dir> <ref.py> --rtl    # adds the RTL co-sim, a few minutes
   ```
   The goal is **full**, `--rtl` included.
2. **When it can't reach full**, find out whose fault it is: your program, the card (wrong,
   ambiguous, or asking more than the chip can do within chip-spec §5), the oracle, or task.py.
   - Fix your program if it's yours.
   - Otherwise make the smallest change to the task that keeps its point: the protocol's
     character and difficulty. Don't make it easier than it must be.
   - Log every change to the task in `<scratch>/pool_changes.md`:
     one line per change, giving the task, the file, what changed and why. Append only, since others write there too.
   - If no fair fix exists, recommend dropping the task, and say why.
   - The oracle stays standard library only, and its `self_test()` must still pass after any change.
3. **Probes.** Each task.py has a module-level `PROBES` list: scenarios the pool writer wanted
   checked (a bad checksum, a slow or fast other party, an answer at a limit). Turn them into one
   `probe(img) -> list[str]` function in task.py, and pass `probe=probe` to `Task`. It returns what
   is wrong, or `[]` for nothing.
   - Use the pool checklist's rules: look lines up by name, make every probe demand something,
     and use two runs where an answer depends on the attempt's own edges.
   - Where the party under test clocks or answers (`replay_oracle=False`), the probe must play the
     other party's half at the card's limits.
   - Every probe must pass on your reference, and fail on at least one planted fault that its
     scenario targets. Example faults: a receiver that ignores the checksum, a controller too
     impatient for the slowest legal answer, a target too slow for the fastest legal controller.
   - Drop a scenario you can't make meaningful, and log it.
4. **Finish with checks.** `check` passes, `max_ticks` is a little over what the run takes, a
   planted wrong program doesn't grade full, and the reference grades full with `--rtl`.

Run at most one `--rtl` at a time, in your own worktree. Don't touch other validators' tasks.

## Report
For each task:
- the reference program's grade (model, and `--rtl`);
- the probes, with which planted faults they catch;
- every change you made to the task, and why;
- anything doubtful: a task that looks unfair, too easy or impossible, or a grader limit you hit.

Keep it short.
