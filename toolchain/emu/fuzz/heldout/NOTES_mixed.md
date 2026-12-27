# Second set of unseen devices (`devices_mixed.json`): the author's notes

Written by an AI agent that had not seen the fuzzer, before any run (bus-fuzzer §9). Unchanged since. `gen.py` and
`check.py` below were its scratch scripts and are not in the repo. Its brief is at the end.

## 1. Mix, fixed before any device was written

Difficulty is the chance `p` that one uniformly random message reaches the planted state.
The class limits follow from the published budget of 30 000 messages (bus-fuzzer §8.2).

| Class | `p` | Blind random in 30 000 messages |
|---|---|---|
| easy | `p` >= 2^-12 | finds it almost always |
| medium | 2^-18 <= `p` < 2^-12 | finds it sometimes |
| hard | `p` < 2^-18 | rarely or never finds it |

| What the device gives away | easy | medium | hard | total |
|---|---|---|---|---|
| graded: the reply changes as the message gets closer | 1 | 2 | 2 | 5 |
| timing: only the latency changes | 1 | 1 | 2 | 4 |
| silent: no hint until the planted state | 1 | 2 | 1 | 4 |
| misleading: the visible progress leads elsewhere | 1 | 1 | 1 | 3 |
| total | 4 | 6 | 6 | 16 |

## 2. How the devices were made

- `gen.py` writes `devices.json`. The structure is invented. Magic bytes and most reply values come from
  SHA-256 of the device's name, so nobody picked them. Exceptions: latencies, the step counters (1, 2, 3, 4)
  and "0 = idle" replies were set by hand. Draws that contain 00 or FF (idle bus levels) are
  skipped, except for the register driver's mode byte and the EEPROM's page byte: they decode so few bits that
  avoiding both levels is impossible or nearly so, and they only count after exact bytes have been sent.
- Rules of the format, found by calling `TableDevice` on toy inputs: each message starts in state 0; an
  unlisted byte takes the state's default, or returns to 0 if there is none; a halt state ends the message;
  "reached" means the planted state was entered at any point. Every state here has an explicit default, and
  every planted state is final, so none of these readings matters.
- No device was changed after `check.py` first computed its chance. No fuzzer was run.

## 3. What the author knew

- Read: the first 12 devices and bus-fuzzer §8.2. §8.2 states parts of the fuzzer's setup: 32 slots, a 4096-bit
  bitmap, a ring and an all-zero start message. Nothing here uses them.
- The author's session context also held a commit title saying the learning claim did not hold on the first
  12 devices. No result, prediction or fuzzer source was opened.
- File names were seen in `emu/fuzz/` and `heldout/`, and in a search of `toolchain/` and `test/` for files that
  mention the device set. `heldout/` holds no loader, so `emu.fuzz.devices` and `emu.fuzz.evaluate` were imported
  to find `TableDevice` and `load_fixtures`; their signatures were printed and their source was not read.
- Two probe scripts were written to the session's scratch folder, outside this one, and then deleted.
  The first run of `gen.py` looped forever on an impossible draw and was stopped before it wrote anything.

## 3a. Limits of the set

- Some mechanisms also appear in the first 12, with other structures and values: ignored decoder bits (the
  pressure sensor and the touch controller), an early-exit compare (the bootloader), auto-incrementing registers
  (the clock chip) and a decoy path beside a quiet one (the stepper driver). `check.py` proves only that names
  and rule tables differ.
- The chances have a gap: no device lies between 2^-17 and 2^-22. Two "medium" devices are found by blind random
  in about 95% of runs. The set was left as written.

## 4. Why a real device might do this, and its chance

`p` is exact: hits / 256^length. Alignments = places in the message where the sequence can start.

| Device | Why a real one behaves this way | By hand | Exact `p` | Blind random in 30 000 |
|---|---|---|---|---|
| `display_page_test_pattern` | page commands carry the page in their low bits, and factory test codes sit behind them | 2 alignments x 8 x 4 / 2^16 | 9.77e-4 | 1.00 |
| `fram_bank_window` | bus memories acknowledge the select byte and the bank before taking a command | 3 placings (a data byte may come before the command) x 2 x 16 x 4 / 2^24 | 2.27e-5 | 0.49 |
| `motor_driver_shadow_registers` | drivers guard protection settings behind a key in one ordinary-looking register | 6 placings x 32 / 2^24 (upper bound) | 1.04e-5 | 0.27 |
| `battery_gauge_access_ladder` | gauges have sealed, unsealed and full access, shown in a status flag, and keep the level until reset | C(6,4) / 2^32 | 3.47e-9 | 1.0e-4 |
| `gnss_receiver_half_checked_frame` | a parser hunts for sync, and refuses class and number with one shared code | 3 x 4 / 2^32 | 2.79e-9 | 8.4e-5 |
| `temperature_sensor_busy_window` | a conversion takes time, and factory trim is accepted only while it runs | 2 x 4 x 16 / 2^16 | 1.94e-3 | 1.00 |
| `eeprom_locked_page_write` | internal write cycles are visible only as busy time | 2 x 2 x 128 / 2^24 | 3.05e-5 | 0.60 |
| `bootloader_password_compare` | an early-exit compare does one more loop for each matching byte | 3 / 2^32 | 6.96e-10 | 2.1e-5 |
| `secure_element_retry_backoff` | authentication chips slow down after a wrong key to stop guessing | 1 / 2^24 | 5.96e-8 | 1.8e-3 |
| `pressure_sensor_partial_decode` | cheap decoders leave address bits unconnected | 2 x 16 x 4 / 2^16 | 1.95e-3 | 1.00 |
| `serial_flash_wake_signature` | in deep power-down only the wake decoder runs | 1 / 2^16 | 1.53e-5 | 0.37 |
| `touch_controller_vendor_report` | vendor modes stay undocumented and the idle report never changes | 3 x 8 x 8 x 8 / 2^24 | 9.16e-5 | 0.94 |
| `power_chip_fuse_key` | fuse keys are compared in constant time and never acknowledged | 1 / 2^24 | 5.96e-8 | 1.8e-3 |
| `clock_chip_auto_increment_decoy` | time registers auto-increment, so many values appear that mean nothing | 3 x 4 x 8 / 2^16 | 1.40e-3 | 1.00 |
| `stepper_driver_stall_ladder` | load readings and settling time rise with current until the stall latch trips | 4 x 2 / 2^16 | 1.11e-4 | 0.96 |
| `radio_false_progress_calibration` | a failed test key falls through into the calibration routine, which reports its own steps | 3 / 2^24 | 1.77e-7 | 5.3e-3 |

The hand counts ignore overlaps and early dead ends, so they differ slightly from the exact ones.
`check.py` gets the exact count two ways: state by state, and by running every class of message through the
repository's own `TableDevice`. It also samples 200 000 random messages for each easy and medium device.
"Reachable" and "not at power-up" are proved there too: a shortest message is run, the planted state is not the
start state, no single byte enters it, and no message of one repeated byte (a stuck or floating line) enters it.

## 5. Predictions, written before any test of this set

Would a feedback-guided search beat blind random within 30 000 messages? The author assumes a generic search
that notices new replies and new latencies, and builds on the messages that caused them. If the search cannot
see latency, the three timing "yes" rows become "no".

| Device | Beats blind? | Why |
|---|---|---|
| `display_page_test_pattern` | no | blind needs about 1000 messages, so there is nothing left to gain |
| `fram_bank_window` | yes | two acknowledged steps split one 1-in-44 000 chance into three small ones |
| `motor_driver_shadow_registers` | yes | the register and the key each show; the other five registers cost some effort |
| `battery_gauge_access_ladder` | yes, clearly | each key shows and is kept, and blind has no realistic chance |
| `gnss_receiver_half_checked_frame` | yes, but rarely finds it | both halves need a two-byte guess, and only the middle is visible |
| `temperature_sensor_busy_window` | no | blind needs about 500 messages |
| `eeprom_locked_page_write` | yes, a little | both write steps cost time, but blind already succeeds in 60% of runs |
| `bootloader_password_compare` | yes, clearly | every step costs time, and blind has no realistic chance |
| `secure_element_retry_backoff` | yes, clearly | each right byte removes one penalty, so the total latency is graded |
| `pressure_sensor_partial_decode` | no | there is no hint, and blind needs about 500 messages |
| `serial_flash_wake_signature` | no | there is no hint; a search that stays near old messages may do worse |
| `touch_controller_vendor_report` | no | there is no hint, and blind succeeds in 94% of runs |
| `power_chip_fuse_key` | no | there is no hint; both should fail |
| `clock_chip_auto_increment_decoy` | no | blind finds it quickly, and the registers draw effort away |
| `stepper_driver_stall_ladder` | no, probably worse | all visible progress is the decoy, and blind succeeds in 96% of runs |
| `radio_false_progress_calibration` | yes, least certain | the step count misleads, but the place where calibration starts still betrays a right byte |

Total: 8 yes, 8 no.

## The brief the author was given (local paths removed)

> Goal: write a new set of simulated target devices for a pre-registered fuzzing experiment. The experiment is only honest if you know nothing about the fuzzer being tested, so your ignorance is the point of this task.
>
> Working directory: <its own folder>. Write only there. Don't push, commit or message anyone.
>
> You may read exactly these, all:
> - toolchain/emu/fuzz/heldout/devices.json, for the file format and for the 12 devices already used (yours must be different);
> - the file in toolchain/emu/fuzz/heldout/ that loads and validates devices, for the format's rules only;
> - docs/design/bus-fuzzer.md section 8.2 only (find its line range with grep, then read just those lines), for what a device must provide.
> Don't read any other file of the fuzzer, its results, other branches or worktrees, the git log, or any folder beside yours. If you see details of the fuzzer's algorithm by accident, stop reading and say so in your report.
>
> Write 16 devices:
> - Base each on a kind of real hardware behaviour, such as a memory, a sensor, a motor controller, a battery gauge, a modem, a bootloader or a display. Name the kind and explain in one line why a real device might behave this way. Invent the values; don't copy a vendor's.
> - Spread them honestly over how much a device gives away: some answer differently as a message gets closer to the hidden state, some leak only through timing, some give no hint at all, and some give misleading hints. Decide the mix before writing the devices and record it.
> - Spread the difficulty too. For each, calculate the chance that one uniformly random message reaches the planted state, and check it by enumerating or sampling, not only by hand.
> - Each planted state must be reachable, and unreachable by accident at power-up. Prove both with a script.
> - Don't tune a device after seeing how any fuzzer does on it. Don't run any fuzzer.
>
> Deliver in that folder: devices.json in the same format, passing the loader's own validation; notes.md with the mix, the reasons and the calculated chances; check.py, which proves reachability; and the SHA-256 of devices.json. Before any test of the set, write into notes.md, for each device, whether you would expect a feedback-guided search to beat blind random, with one line of reasoning.
>
> Run Python with <the venv>. If a script needs more than a minute of CPU, run it through <the job queue>.
>
> Your report must contain only the hash, the count per difficulty class, the validation result and any problem with the format. Leave the devices' contents out of it.
