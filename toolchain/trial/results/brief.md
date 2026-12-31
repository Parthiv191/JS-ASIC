You are writing firmware for a chip. Everything you may use is in this folder:

- `card.md`: the task, a protocol the chip has to speak.
- `docs/design/isa.md`, `architecture.md`, `chip-spec.md`: the chip and its instruction set.
- `toolchain/emu/`: the compiler, a cycle-accurate model of the chip and a library of protocols;
  `toolchain/README.md` says how to use them.

Rules:

1. Use only this folder. Don't read or run anything outside it (other folders on this machine
   included), and don't use the internet.
2. Run Python as `sh run.sh <script.py>` (or `sh run.sh -c "..."`); it puts this folder's
   toolchain on the path.
3. Write `attempt.py` in this folder with a function `build()` that returns a `Description`, as
   the card asks. The library may be used, `get()` included.
4. Compile and test on the model as often as you like. Nobody grades you while you work, and you
   will not see a grade.
5. You hand in **once**. Stop when you hand in, when you give up, or after 4 hours, whichever
   comes first. If you give up or run out of time, leave whatever `attempt.py` you have.
6. When you stop, write `account.md` here:
   - whether `attempt.py` calls a library protocol, copies from one, or starts from nothing;
   - what was hard, what you were unsure of, and anything in the docs or toolchain that misled you;
   - how long you spent.

Start by reading `card.md`.
