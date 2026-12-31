# SNES controller port (Super Nintendo game pad: latch, clock, data)
Write `build()`, returning a `Description` that runs in every role.

- **Parties:** ("pad", "console"). `pad` sends its button states; `console` drives the latch and
  the clock and receives; the monitor receives. The console (the receiver) clocks every
  transfer, and the pad answers each poll.
- **Lines:** three. The program declares no other line.

  | Line | Kind | Owner | Idle |
  |---|---|---|---|
  | `latch` | push-pull | `console` | low |
  | `clock` | push-pull | `console` | high |
  | `data` | push-pull | `pad` | high |

- **Frame (one poll).** All times at 40 MHz; one cycle = 25 ns.

  | Step | Who | Timing |
  |---|---|---|
  | 1. `latch` rises (clock is high) | console | first poll 50 µs–1 ms (2000–40,000 cycles) after the run starts; later polls 100 µs–1 ms (4000–40,000 cycles) after the previous poll's 16th clock rise |
  | 2. `data` shows bit 0 | pad | within 2 µs (80 cycles) of the latch rise; held until the first clock rise |
  | 3. `latch` falls | console | latch high 10–14 µs (400–560 cycles), nominal 12 µs |
  | 4. `clock` falls: console samples bit k (k = 0 first) | console | first fall 4–8 µs (160–320 cycles) after the latch fall, nominal 6 µs; later falls 4–8 µs after the previous clock rise (clock high time), nominal 6 µs |
  | 5. `clock` rises | console | clock low 4–8 µs (160–320 cycles), nominal 6 µs |
  | 6. if k < 15, `data` shows bit k+1 | pad | within 2 µs of that clock rise; held until the next clock rise |
  |  | | steps 4–6 repeat for k = 0 … 15: exactly 16 clock pulses (16 falls, 16 rises) |
  | 7. after the 16th clock rise `data` returns high | pad | within 2 µs of the 16th rise; stays high until the next latch rise |

  `data` changes only inside the 2 µs after a latch rise or a clock rise; at every other time it is
  steady. So at each clock fall it has been steady for at least 2 µs. `clock` stays high and
  `latch` low between polls; `clock` does not move while `latch` is high.

- **Bits.** 16 per poll, sent bit 0 first. A pressed button (a 1 bit) is `data` **low**; a
  released one (a 0 bit) is `data` high. On a real pad the order is B, Y, Select, Start, Up, Down,
  Left, Right, A, X, L, R, then 4 bits a standard pad leaves released; in this task all 16 bits
  carry the host word.

- **Data:**
  - `pad`'s host writes one 16-bit word per poll: the levels `data` shows, not the button
    states. Bit k's level is word bit 15 − k (MSB first), a 1 for high (released) and a 0 for low
    (pressed). Each poll sends the next word, starting with the first. `pad` pushes nothing.
  - `console`'s host writes one word per poll (the task's host writes 0x0000; the value is
    ignored). Each word starts one poll. `console` pushes one 16-bit word per poll: the 16 bits
    it sampled, bit 0 in word bit 15, a sampled low `data` = 1.
  - The monitor pushes the same word per poll as the console.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. A console must read any pad
  that meets the 2 µs settle time, and a pad must answer any console inside the windows above.
- **Errors:** nothing need be pushed for a poll cut short. No role logs a violation (isa §7) in a
  clean run.
- **Chip:** CRC, CODEC and debug are on.
