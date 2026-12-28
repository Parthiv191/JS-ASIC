# Is timing why the fuzzer wins on timing-only devices? (fixed 2026-12-28, before the first run)

The code is `ablation.py`, committed with this file. It is a model experiment. The chip runs `unit.FuzzUnit`,
unchanged. All these devices were seen before (bus-fuzzer §8, §9), so the result **explains** those results. It
is not new evidence that the fuzzer works on unseen devices.

## Question and arms
Some devices answer the same until the planted state, and only the time to answer changes. Learning beat blind
random on them. Is that because the fuzzer sees the time?

| Arm | What the unit gets |
|---|---|
| timing in | the chip's tokens: reply bytes, and `0x40 + floor(log2(m + 1))` for each wait of `m` cycles |
| timing out | the same without the wait tokens. Events and hangs stay. They are dropped where they arise, not by value |
| blind random | uniform random messages (`evaluate.random_unit`) |

## Devices
Picked by `ablation.kind`, from the state tables alone: "time" means one reply value and more than one delay in
every state that can be reached without passing the planted one.

| Use | Devices |
|---|---|
| Tested (6) | `pin_early_exit_compare`, `modem_escape_plus_plus_plus`, `temperature_sensor_busy_window`, `eeprom_locked_page_write`, `bootloader_password_compare`, `secure_element_retry_backoff` |
| Run, not tested | `leak` (the fuzzer was tuned on it) · `silent_constant_time_service_code` (no hint: a win here means a fault) · `retired_unlock_honeypot` (hints in both reply and time, all leading to a dead end) |
| Left out | every device without a delay, where timing in and timing out give the same run (a test checks it) · `power_chip_fuse_key` (no hint, 1 in 16.8 million: neither arm would find it) · `stepper_driver_stall_ladder` (376 539 paths, too slow for one core) |

## Design

| Item | Fixed value |
|---|---|
| Seeds | 40, the same for every arm and device: `ablation.paired_seeds()`, from SHA-256(`JS-ASIC timing seed:<i>`), skipping every seed used before |
| Budget | 30 000 messages a run, no early stop, one all-zero start message, 32 slots, 4096-bit bitmap |
| Outcome | the message that first reaches the planted state; a run without one is censored at the budget |
| Test | §8.3's exact paired Prentice-Wilcoxon test, two-sided, Holm at 5% |
| Win, loss | §8.4's: adjusted p ≤ 0.05, and for a win a speed above 1 |
| Harness check | blind random's hits against the exact expectation (§8.3). A miss voids everything |

## Part 1: is it the timing?
Timing in against timing out and against blind random on the 6 devices, 12 tests in one Holm family.
- **Hypothesis:** timing in beats timing out, and beats blind random.
- **Rule, for each baseline:** it holds if timing in wins on at least 5 of 6 and loses on none.
- **Expected.** Without the wait tokens nothing distinguishes one message from another before the planted state,
  so timing out should act like §8's feedback off. A win over it is close to certain wherever timing in finds
  anything, and says that the timing carries the hint, not that the fuzzer is good at using it. The comparison
  with blind random can fail, and `temperature_sensor_busy_window` (1 random message in 516 hits) is where I expect it to.

## Part 2: does it survive a realistic device?
The emulated devices answer within about 1 µs when they do nothing (modem: 32 cycles, then 72 and 116 with one and
two bytes right). Real firmware answers later and less evenly. The token is a log2 bucket, so a fixed hint on top of
a longer wait stops crossing a bucket. So every wait gets `base` cycles more, plus a uniform 0 to `jitter`:

| Base, cycles at 40 MHz | Jitter | Token |
|---|---|---|
| 400 to 800 (10 to 20 µs), 4000 to 8000 (100 to 200 µs) | 0, 64 (1.6 µs) | stock, or **aimed** |

Each seed draws its own base in the range, log-uniform, the same for both tokens. A bucket is one octave wide, so
no result depends on how close one base is to a bucket's edge. (Before this commit the base was a fixed 4000. A
unit test on `leak` showed that it sits just under the edge at 4095.)

**Aimed** is a firmware fix that needs no RTL change: a followed `HOLD` before the wait. It adds no token and moves
`tb`, so the wait counts from just before the device's quickest answer. The host sets it from the all-zero message.
Here it is modelled as a subtraction. A real `HOLD` was not run in this experiment.

Each of the 8 cells: that arm against blind random on the 6 devices, one Holm family of 6 tests per cell, and
part 1's rule (5 of 6, no loss).
- **Hypothesis:** stock fails at 4000 to 8000. Aimed holds at jitter 0. I have no expectation for aimed at jitter 64,
  which is wider than the modem's 40-cycle hint.

## Afterwards
- Everything `report` prints is committed, whichever way it goes. No run is excluded and no seed added.
- **Seen before this was fixed:** §8 and §9's results on these devices, the modem's waits above, and nothing from any
  arm here. The tests use `leak` and `unlock` on seed 0x4000, which is outside the plan.
- A change after this commit is listed here with its reason and with what had been seen.

Run: `cd toolchain`, `python -m emu.fuzz.ablation run DEVICE --csv emu/fuzz/ablation_runs.csv` for each device in the
order of the table, then `python -m emu.fuzz.ablation report emu/fuzz/ablation_runs.csv`.
