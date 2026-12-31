# ADB Talk (Apple Desktop Bus: the host polls a device at address 2)
Write `build()`, returning a `Description` that runs in every role.

- **Parties:** ("host", "dev"). `host` (the computer) sends commands; `dev` (a keyboard at ADB
  address 2) receives them and answers each Talk addressed to it; the monitor receives both.
- **Lines:** one, named `adb`: open-drain, owned by `host`, idle high (pulled up). `dev` also pulls
  it low, for its reply only. The program declares no other line.

- **Bits.** Every bit starts with a falling edge. Its *low time* (fall to rise) gives its value; its
  *cell* runs from its falling edge to the next falling edge (the next bit's or the stop bit's).
  All times at 40 MHz; one cycle = 25 ns.

  | | Host sends | Device sends |
  |---|---|---|
  | cell | 97–103 µs (3880–4120 cycles), nominal 100 µs | 95–105 µs (3800–4200 cycles), nominal 100 µs |
  | `1` low time | 32–38 µs (1280–1520 cycles), nominal 35 µs | 30–40 µs (1200–1600 cycles), nominal 35 µs |
  | `0` low time | 62–68 µs (2480–2720 cycles), nominal 65 µs | 60–70 µs (2400–2800 cycles), nominal 65 µs |
  | stop bit low time | 62–68 µs, then the line is released | 60–70 µs, then the line is released |

  A receiver reads a low shorter than **50 µs** (2000 cycles) as `1` and a longer one as `0`
  (sampling the line 50 µs after a falling edge does this). Bytes go MSB first.

- **Frame (one transaction):**

  | Step | Who | What, timing |
  |---|---|---|
  | 1. attention | host | line low 776–824 µs (31,040–32,960 cycles), nominal 800 µs; starts 400 µs–2 ms (16,000–80,000 cycles) after the line was last released (the first within 2 ms of the run's start) |
  | 2. sync | host | line high 63–67 µs (2520–2680 cycles), nominal 65 µs |
  | 3. command byte | host | 8 bits, MSB first, host timing |
  | 4. stop bit | host | a `0`: low 62–68 µs, then released |
  | 5. stop-to-start | — | line high 140–260 µs (5600–10,400 cycles), nominal 200 µs, from the end of the host's stop bit to the device's first falling edge |
  | 6. reply | dev | start bit `1`, 16 data bits MSB first (the reply word, bit 15 first), stop bit `0`, all device timing; then the line is released |

  Any low of 500 µs (20,000 cycles) or more is an attention: a receiver uses it to find the
  start of a transaction. If no falling edge comes within 300 µs (12,000 cycles) of the end of the
  host's stop bit, there is no reply and the transaction is over.

- **Command byte:** bits 7–4 = device address, bits 3–2 = command (`11` = Talk), bits 1–0 =
  register (0–3). The host sends only Talk commands. `dev` has address 2: it answers every Talk to
  address 2, any register (command bytes 0x2C–0x2F), with exactly two data bytes, and stays silent
  for any other command. No service requests, Listen, Flush or SendReset occur in this task.

- **Data:**
  - `host`'s host writes one word per transaction: the command byte in bits 7–0 (bits 15–8 are 0).
    `host` pushes, for each transaction that got a reply, the 16-bit reply word; nothing when
    there was no reply.
  - `dev`'s host writes one 16-bit word per Talk addressed to it, in order: the reply (its first
    byte is bits 15–8). `dev` pushes, for each command addressed to it, the command byte as a
    word (0x00cc), and nothing for a command to another address.
  - The monitor pushes, per transaction, the command byte as a word (0x00cc), then the reply word
    if there was a reply.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. A host must read any device
  inside the device column above and the 140–260 µs stop-to-start window; a device must read any
  host inside the host column.
- **Errors:** nothing need be pushed for a cut-short transaction. No role logs a violation
  (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
