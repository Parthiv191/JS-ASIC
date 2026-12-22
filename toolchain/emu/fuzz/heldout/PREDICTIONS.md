# Predictions, written before any result exists

The author of these devices has not seen the tester. `python3 check.py` recomputes every
probability and checks every feedback class against the state tables.

## What counts as beating random

- The measure is the number of messages until `planted` is first entered. Both testers get the
  same message budget and at least 20 independent seeds.
- **yes** means the guided tester's median is below half of random's.
- **no** means the guided tester's median is not below half of random's. Never repeating a message
  can halve the search without any feedback, so a smaller gap proves nothing.
- If neither tester ever enters `planted` on a device, that device is no evidence for either side.

## The twelve devices

The probability is for one uniformly random message of the device's length. "Ideal" is a rough
estimate of the messages a tester needs if it uses every hint perfectly, at 256 per byte learned.

| Device | Feedback class | Exact probability | Approx. | Beat random? | Reason |
|---|---|---|---|---|---|
| `flash_undefined_opcode_hang` | none, one gate | 387104 / 256^3 | 2.31e-2 | no | One lucky byte is enough, about 43 random messages, so there is nothing to build on. |
| `jedec_unlock_autoselect` | reply | 1 / 256^3 | 5.96e-8 | yes | The status byte confirms each of three bytes. Ideal is about 770 against 17 million. |
| `sensor_register_map_debug_bank` | reply with noise | 504 / 256^3 | 3.00e-5 | yes | Seeing the bank register helps, but seven harmless registers look as good. Ideal is about 2,500 against 33,000. |
| `bootloader_mass_erase_stop` | reply | 1 / 256^4 | 2.33e-10 | yes | Sync is confirmed, but command and complement must be right together. Ideal is about 66,000 against 4.3 billion, so a small budget may see no hit at all. |
| `pin_early_exit_compare` | latency | 1 / 256^4 | 2.33e-10 | yes | Each right byte adds 150 cycles. Ideal is about 1,000. A tester that ignores latency will never open it. |
| `modem_escape_plus_plus_plus` | latency | 66912256 / 256^6 | 2.38e-7 | yes | Each '+' adds 40 cycles, the smallest hint in the set. Ideal is under 1,000 against 4.2 million. |
| `fieldbus_frame_graded_status` | end only | 1 / 256^3 | 5.96e-8 | yes | The last byte says which field is wrong. Ideal is about 770 against 17 million. |
| `battery_command_sum_check` | end only | 3 / 256^3 | 1.79e-7 | yes | The last byte confirms the command only. Argument and sum stay a joint guess. Ideal is about 22,000 against 5.6 million. |
| `silent_vendor_pair_aliased` | none | 8192 / 256^3 | 4.88e-4 | no | No hint exists before success. Both should need about 2,000 messages. |
| `silent_constant_time_service_code` | none | 65536 / 256^4 | 1.53e-5 | no | No hint exists before success. Both should need about 66,000 messages. |
| `service_menu_dead_ends` | misleading, real path visible | 195078 / 256^4 | 4.54e-5 | yes | The right entry answers, but so do two dead ends, one of them deeper. Ideal is about 1,500 against 22,000, and this is the weakest yes. |
| `retired_unlock_honeypot` | misleading, real path silent | 195586 / 256^4 | 4.55e-5 | no | Every hint leads to the retired unlock. Chasing it should make a guided tester equal to random or worse. |

## What a win could measure other than feedback

- **Preferred byte values.** AA, 55, 7F, FF, 00, 01, 02 and '+' are real protocol constants. A
  tester that favours such bytes gains on `jedec_unlock_autoselect`, `bootloader_mass_erase_stop`,
  `battery_command_sum_check` and `modem_escape_plus_plus_plus` without learning anything.
- **Reused bytes.** The modem needs one byte three times. The battery sum can equal its command
  byte. The hash that picked the sensor's bank value gave 28, which is also a register address. It
  was kept, because swapping it by hand would be tuning.
- **A leak in the experiment.** Both `none` devices have hash-picked keys and one constant answer.
  A clear win on either one points to a fault in the experiment or to preferred bytes.

The cleanest control is the same tester with its feedback disconnected. The gap between that run
and the full tester is what the feedback is worth.
