# Design docs: index

Read only what your task needs. Status tags used in every doc: **Decided** (owner approved),
**Proposed** (drafted, needs owner sign-off), **Open** (not decided).

| Doc | Read it when you… | Owner |
|---|---|---|
| `chip-spec.md` | need to know what the chip is for, its scope, and its limits | verification |
| `architecture.md` | work on the top level, memory, host interface, pins, standalone mode | verification (§9: devOps) |
| `isa.md` | implement or check any instruction (ISA v1, the cycle-level contract) | verification |
| `isa-v0.md` | need the history behind v1 (superseded) | verification |
| `bus-fuzzer.md` | work on the learning fuzzer (FZ ops, corpus, bitmap) | devOps |
| `verification.md` | need to know how the chip is verified: the layers, their status and where they live | verification |
| `decisions.md` | need the why behind a choice, or want to log a new one | everyone (append only) |
| `../plan.md` | need the schedule: tasks, owners, dates, risks | supervisor |
| `../challenge.md` | need to know what the challenge and Tiny Tapeout require, and where we meet it | supervisor |
| `../writeup.md` | want the story the judges read: what the chip is, why, and how it was verified | supervisor |
| `../writing-a-protocol.md` | want to write, compile and run a new protocol, with a worked example | supervisor |
| `../submission.md` | need the submission's steps, or the answers for its form | supervisor |
| `../blind-trial.md` | run or check the blind trial: its rules, the draw and the record | supervisor (pool and harness: verification) |
| `../demo.md` | run or plan the FPGA and demo-board demo, step by step | supervisor (run by verification) |
| `../info.md` | need the datasheet: how it works, how to test, external hardware | supervisor |
| `../superpowers/plans/2026-11-02-role-switching-emulator.md` | need a task design from the first plan (superseded by `../plan.md`) | supervisor |

Rules:
- `isa.md` is the contract between the compiler, the Python model
  (`toolchain/emu`) and the RTL. When code and docs disagree, fix one of them in the same change.
- New decisions go in `decisions.md`, one line each, with the date and who made them.
- Keep docs short: tables over prose, and link to a section instead of repeating it.
