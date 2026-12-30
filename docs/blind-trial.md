# Blind trial: the rules

Owner: supervisor role (plan S10). Verification owns the pool and the harness
(`toolchain/trial/README.md`). Status: **Final (2026-12-30, before the draw)**. The pool's hash is on
`main` (§6), so every change is now listed in §7 with its reason and whether any result had been seen.

## 1. What it tests

The brief's first criterion is protocols the chip wasn't designed for. The trial asks: **given only a
protocol's description, can someone who has never seen our work make this chip speak it, with no
change to the hardware?** The hardware is fixed before anyone knows which protocols will be drawn.

## 2. The setup

| Item | Rule |
|---|---|
| Hardware | the RTL at tag `trial-rtl`, set before the pool's hash is published. The compiler, model and docs are the ones at the same tag |
| Pool | 16 tasks in two folders: `variants` (4: a library protocol changed in framing, polarity, order or timing) and `new` (12: protocols that are not in the tagged library or on the plan's list of ones to add, real or invented) |
| Who writes the pool | after the tag is set, sessions that see the card format, `chip-spec.md` §5 (speed limits) and the pin count, but not the RTL, the library or any earlier attempt |
| A variant | can't be solved by passing options to the library's `get()`; otherwise it only tests reading the docs |
| What a task must be | possible in principle: within the published speeds, at most 8 lines, and testable by its own oracle. Names are unique across both folders. Every card states what the tagged chip has switched on (CRC, CODEC, debug), because the docs describe blocks that may be off. Before the hash, sessions that didn't write a task may solve it to check that it is fair and that its grader catches planted faults; their programs stay with the pool and no trial session sees them. A task is dropped or fixed only **before** the hash, and never because an attempt at it failed |
| Drawn | 8 tasks: 2 from `variants` and 6 from `new` |
| Trial sessions | one fresh AI session a task, all on the same model, named in the results. No memory, no team role file, and no contact with the team or with another trial session |

## 3. The draw

The draw uses drand, a public randomness beacon: a value nobody can predict or change. We use its
`quicknet` chain (hash `52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971`, one round
every 3 s).

1. Verification runs `python -m emu.trial hash POOL` over the whole pool.
2. One PR adds to §6 the tag's commit, the pool's hash, and the **number** of a drand round at least 24 hours
   ahead: round = floor((time − 1692803367) / 3) + 1, with the time in Unix seconds.
3. The PR must be on `main` before that round is published. If it isn't, a new round is named the same way,
   and the change is listed in §7.
4. After the round, its randomness goes into
   `python -m emu.trial draw POOL/variants <randomness> 2` and `... draw POOL/new <randomness> 6`.
5. The pool is committed after the last attempt is graded, so anyone can check the hash and rerun the
   draw.

## 4. The attempt

| A session gets | It doesn't get |
|---|---|
| its `card.md` | the oracle, `task.py`, or any other card |
| `docs/design/isa.md`, `architecture.md` and `chip-spec.md` | `src/`, `test/`, `formal/`, `toolchain/tests/`, `toolchain/trial/`, the git history |
| `toolchain/emu/` at the tag, with the library, and `toolchain/README.md`. It holds the grader's code (`trial.py`), which says how a grade is made but nothing about a task | the internet, this repository online, or help from a person |

- **The library may be used, `get()` included**, as a real user would. The results say for each attempt
  whether it calls a library protocol, copies from one, or starts from nothing. The session
  declares this, and we check the file.
- The session may compile and run its own tests on the model as often as it likes. It never sees a
  grade.
- It hands in **once**: one file with `build()`. It stops when it hands in, gives up, or reaches 4 hours.
  Giving up or running out of time is graded on whatever file it has, or as failed if there is none.
- **A restart** is allowed only when the session dies for a reason outside the task (a crash, an outage
  or a usage limit). The restart is a new session with nothing carried over, and it is reported.

## 5. Grading and reporting

- `python -m emu.trial grade TASK ATTEMPT.py --rtl` decides: **full**, **partial** or **failed**, as the harness defines
  them (`toolchain/emu/trial.py` at the tag). Nobody changes a grade by hand, with the one exception below.
- The RTL check runs as many whole frames as fit the chip's FIFOs. Where not even one fits, it compares the RTL
  with the model on what does fit, and the end of the frame is checked on the model only. The report says which.
- **An attempt may not change the toolchain or read the task's oracle.** The grader fails a file that rebinds a name in the
  toolchain. It can't see every such trick, so a person or a separate session reads each file before its grade counts.
  A file that does either is graded **failed**, and the reason is published.
- **The headline is the number of full grades out of 8**, with the split between `variants` and `new` beside
  it. There is no pass mark: we publish the number whatever it is.
- Every attempt is published with its file, its full report, its time, and the session's own account of
  what was hard. Failures get the same space as successes.
- **If a failure shows a bug** in our compiler, model, docs or RTL, or in the task's oracle, the first grade stays in
  the headline. We may fix the bug and grade the same file again, and report that separately as "after the fix".
- **If the submitted RTL differs from `trial-rtl`**, every attempt is graded again on the submitted RTL, and
  both results are published.

What it can't show: 8 tasks are a small sample, AI sessions are not human engineers, and our own
team's sessions wrote the pool. The write-up says so.

## 6. Record

| Item | Value |
|---|---|
| `trial-rtl` commit | `2ba06089f25396f6711ad3645a4cd873b4407d0b` (#247). CRC, CODEC and the debug commands are on |
| Pool hash (SHA-256) | `611b1f762298cbd88698ff49739cae95bbe4d7412c31619a3d5c2d9ce9b6513d` (16 tasks, 48 files; on `main` with #253, merged 2026-12-29 08:34:15 UTC) |
| drand round, and when it is published | **35276212**, 2026-12-30 12:00:00 UTC |
| Randomness, and the 8 tasks drawn | *after the round* |
| Results | *after grading* |

## 7. Changes after the hash

| Date | Change | Why | Results seen |
|---|---|---|---|
| 12-30, before the round | §5: what the RTL check runs. It said "the first 4 words of each task" | the tagged grader already runs whole frames instead (#247). The rule now says what the grader does; the grader didn't change | none: nothing drawn |
| 12-30, before the round | §5: a file that changes the toolchain or reads the oracle is failed, and each file is read before its grade counts | reviewers of the grader found that an attempt could switch the compiler's checks off (#247) | none: nothing drawn |
| 12-30, before the round | §2: tasks may be solved before the hash to check them. §4: a session can see the grader's code | both describe what was done and what the tag holds; neither had been written down | none: nothing drawn |
| 12-30, before the round | §6: the first three rows, copied from `design/verification.md` §1, where #253 put them | this page is the record | none: nothing drawn |
