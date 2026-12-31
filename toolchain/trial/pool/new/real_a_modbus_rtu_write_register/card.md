# Modbus RTU: Write Single Register (function 06), 4-wire, 19200 baud 8E1

Write `build()`, returning a `Description` that runs in every role.

Modbus RTU is the serial form of Modbus, used by PLCs, drives, meters and sensors. This card fixes one
setting of it: the 4-wire (full-duplex RS-422/RS-485) connection seen at the logic side of the line
transceivers, 19200 baud, even parity, one slave at address 17, and only function 06.

- **Parties:** ("master", "slave"). `master` sends a request; `slave` receives it **and answers** with
  a reply. The monitor receives both.
- **Lines:** two. The program declares no other line.

  | Line | Drive | Owner | Idle |
  |---|---|---|---|
  | `mtx` | push-pull | `master` | high |
  | `stx` | push-pull | `slave` | high |

- **Character (both lines):** UART 8E1. Bit time 52.083 us (19200 baud; 2083.3 cycles at 40 MHz).
  Start bit (low), 8 data bits **LSB first**, an **even** parity bit (the 8 data bits plus the parity
  bit hold an even number of ones), one stop bit (high). One character is 11 bits = 572.9 us. A
  receiver samples each bit at its middle, timed from the start bit's falling edge.
- **Frame:** 8 characters, sent in this order (every frame in this task is exactly 8 characters):

  | # | Byte |
  |---|---|
  | 0 | address: 17 (0x11) in every request the master sends; 0 is a broadcast |
  | 1 | function: 0x06 |
  | 2, 3 | register address, high byte then low byte |
  | 4, 5 | register value, high byte then low byte |
  | 6, 7 | CRC-16, **low byte first**, then high byte |

  CRC-16/MODBUS over bytes 0-5: polynomial x^16+x^15+x^2+1 processed LSB first (the reflected
  constant 0xA001), start value 0xFFFF, no final XOR, parity bits not included. Bitwise:
  `crc ^= byte; repeat 8 times: crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1`.
  Example: request 11 06 00 01 00 03 has CRC 0x9B9A, sent as 9A 9B.
- **Timing:**

  | Rule | Value (40 MHz cycles) | Tolerance |
  |---|---|---|
  | Gap between characters inside a frame (stop end to next start edge) | 0 to 780 us | must stay under t1.5 = 859.4 us (34 375 cycles) |
  | Silence between any two frames on the bus (either line) | at least t3.5 = 2005.2 us (80 208 cycles) | judged with 2 % slack; use 2.5 ms |
  | Slave reply: end of the request's last stop bit to the reply's first start edge | 2005.2 us to 20 ms | judged with 2 % slack; recommended 2.5 ms (100 000 cycles) |
  | Master: start-up to its first request | at least 2.1 ms | |
  | Master: end of a reply (valid or not) to its next request | at least 2.1 ms | recommended 2.5 ms |

  "End of a frame" is the end of its last character's stop bit: that character's start edge plus 11
  bit times.
- **Data:**
  - `master` host: two TX words per exchange, register then value. The master sends a request to
    address 17 with them, then waits for the reply, which in this task always comes (2.0-20 ms after
    the request), so the master need not time out. If the reply is valid (rules below) it pushes the
    reply's register then value (2 RX words); otherwise it pushes nothing for that exchange and goes on
    to the next.
  - `slave` host: two TX words per reply, register then value (in this task the same words as the
    request, so the reply is the standard echo). On a valid request to address 17 the slave pushes the
    request's register then value (2 RX words), takes its two reply words, and sends the reply frame
    (address 17, function 06, the reply words, CRC). On a valid **broadcast** (address 0) it pushes the
    register and value but sends nothing and does not take reply words. Requests for any other address
    are ignored: no push, no reply.
  - A frame is **valid** only if all 8 characters have correct parity and a high stop bit, the CRC
    matches, and byte 1 is 0x06.
  - Monitor: for each valid request to address 17 or 0, pushes its register then value; for each valid
    reply on `stx`, pushes its register then value. So a normal exchange gives the monitor 4 RX words:
    req register, req value, reply register, reply value.
- **Tolerance:** the two parties' clocks may differ by 2 % in all. Other senders run within +-1 % of
  19200 baud, put 0-780 us between characters, and reply 2.0-20 ms after a request; they must be read.
- **Errors:** an invalid frame (bad CRC, parity error, low stop bit) is dropped without a push and,
  at the slave, without a reply. Nothing else need be pushed for it: no error words. No role logs a
  violation (isa §7) in a clean run.
- **Chip:** CRC, CODEC and debug are on.
