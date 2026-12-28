# Practice task: UART at 115200 baud, 8N1

Write `build()`, returning a `Description` (toolchain/emu/desc.py) that runs in every role.

- **Parties:** `("tx", "rx")`. `tx` sends; `rx` and the monitor receive.
- **Lines:** one, named `line`: push-pull, owned by `tx`, idle high. The program declares no other line.
- **Frame:** a start bit (0), 8 data bits LSB first, no parity, one stop bit (1), at 115200
  baud on the 40 MHz clock. Frames may follow each other with any gap.
- **Data:** `tx` takes each word its host writes (TX FIFO) and sends it as one frame. `rx` and
  the monitor push each received byte (RX FIFO); `tx` pushes nothing.
- **Tolerance:** the two parties' clocks may differ by 2 % in all (`tolerance_ppm=20000`), and other UARTs' senders
  within their own tolerance must be read correctly.
- **Errors:** a frame with a bad stop bit need not be pushed; no role logs a violation (isa §7) in a clean run.

Check your work with the model (`emu.protocols.run_roles`) before you hand it in.
