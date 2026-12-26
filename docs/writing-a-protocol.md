# Write a protocol

Owner: supervisor role. A walk through one protocol that isn't in the library: SSI, the serial link of
absolute position encoders. You write it once, compile it, and run it as master, encoder and monitor.
You need only the setup line in the [README](../README.md). The reference is [isa.md](design/isa.md).

## 1. What the wire does

- The master owns `clk`, which idles high. The encoder owns `data`, which also idles high.
- The encoder puts out a bit on each rise of `clk`, most significant bit first. The master reads it on the next fall.
- The first fall only tells the encoder to latch its position, so the master reads the idle 1 there.
- After the last bit the encoder pulls `data` low for a pause, then lets it go high. It is then ready again.

## 2. The program

Save this as `test/cosim/ssi.py`:

```python
from emu.compiler import compile_desc
from emu.desc import Description
from emu.isa import INF, Role
from emu.protocols import run_roles


def build(half=20, bits=13, tm=800):          # in 25 ns clocks: 1 MHz, a 20 us pause
    d = Description("ssi", parties=("master", "encoder"))
    clk = d.line("clk", owner="master", idle=1)
    data = d.line("data", owner="encoder", idle=1)
    word = d.lane("word", data, clk, cpol=1, cpha=0)      # sample on a fall, change on a rise
    h = d.profile("H", nom=half, min=half, max=INF)       # no timeout: the encoder waits for a clock
    setup = d.profile("SETUP", nom=half)
    pause = d.profile("PAUSE", nom=tm, min=tm - 40, max=tm + 40)

    d.label("frame")
    with d.only("master"):
        d.pop("r0")                                       # any word from the host asks for a reading
    d.xfer(bits + 1, word, owner="encoder", prof=h, src="fifo", dst="fifo", msb_first=True)
    d.hold(clk, 1, owner="master", prof=setup)            # time for the encoder to finish the last bit
    d.hold(data, 0, owner="encoder", prof=pause)          # low: not ready for the next reading
    d.cond("rise", data, owner="encoder")
    d.br("frame")
    return d


if __name__ == "__main__":
    IDLE = 1 << 13                                        # the first fall samples the idle 1
    words = [IDLE | 0x1234, IDLE | 0x0ABC]
    roles = (Role.P0, Role.P1, Role.MON)                  # master, encoder, monitor
    image = compile_desc(build())                         # CompileError names the line and the rule
    print(len(image.host_writes()), "host writes load it into the chip")
    for clocks in ({}, {1: (49, 50)}):                    # then with the encoder's clock 2 % slow
        t = run_roles(build(), roles, {"master": [0, 0], "encoder": words}, clocks=clocks)
        master, encoder, monitor = t.engines
        assert master.rx == monitor.rx == words and not t.contention
        print([hex(w & 0x1FFF) for w in master.rx], master.events, monitor.events)
```

Run it from the repo root:

```sh
.venv/bin/python test/cosim/ssi.py
```

It prints the two positions the master read, with no events, first with equal clocks and then with the encoder 2 % slow:

```
2 host writes load it into the chip
['0x1234', '0xabc'] [] []
['0x1234', '0xabc'] [] []
```

## 3. What the parts mean

| In the program | Meaning |
|---|---|
| `Description(name, parties=(A, B))` | party A is role P0, party B is P1. The monitor is always there |
| `line(name, kind, owner=, idle=)` | a wire. `kind` is `"pp"` (push-pull, the default) or `"od"` (open-drain). Only the owner drives it. The first line you declare is pin `uio[0]`, the next `uio[1]` |
| `profile(name, nom, min, max)` | a time in clocks of 25 ns, with the limits a follower accepts. `max=INF` waits for ever |
| `lane(name, data, clk, cpol, cpha)` | a clocked transfer's wires. `cpol` is the clock's idle level. `cpha=0` reads on the first edge, `cpha=1` on the second, as in SPI |
| `cond`, `hold`, `xfer` | the timed steps: make or wait for an edge, keep a level, move bits. The `owner` does the step, and every other role follows it |
| `src="fifo"`, `dst="fifo"` | take the word from the host, or give it to the host. `"r0"` to `"r7"` use a register |
| `only(party)` | steps for one role, with no timed step inside |
| `pop`, `li`, `alu`, `br`, `crc_feed`, ... | the steps with no timing. [desc.py](../toolchain/emu/desc.py) lists every step and its arguments |
| `compile_desc(d)` | the image for the chip, or a `CompileError` |
| `run_roles(d, roles, words, clocks=)` | runs the model. `words` maps a party to the words its host sends. The result's `engines` are in the order of `roles`, with `rx` (words received) and `events` (errors) |

## 4. When the compiler refuses

A `CompileError` names your line, the rule and the numbers. [isa.md](design/isa.md) §5 and §6 define every rule. These came up
while writing this example:

| Rule | What was wrong | What fixed it |
|---|---|---|
| `S-lane` | the lane had `cpol=0`, but `clk` idles at 1 | `cpol=1`, so the latch edge became the first of 14 bits |
| `T5-stall` | the master waits for its host at the `pop`, and the encoder's transfer had a time limit | `max=INF` in that transfer's profile |
| `T5-overrun` | the encoder sees the last clock edge 3 clocks late, so it can't act at that same moment | the master's `hold` on `clk` before the encoder's `hold` |
| `T1-sample` | `half=8` leaves too few clocks to sample in the middle of a bit at 2 % drift | `half` of 10 or more, so 2 MHz at 40 MHz |

`UNDERRUN` from the encoder after its last word is expected: it reaches its next `xfer` with no word from its host. It logs this before
any clock arrives, so give the encoder its words before it gets there.

## 5. Run it on the RTL

Save this as `test/cosim/test_ssi.py`:

```python
import cocotb
from emu.compiler import compile_desc
from emu.isa import Role
from harness import cosim
from ssi import build
from test_cosim import model

WORDS = [1 << 13 | 0x1234, 1 << 13 | 0x0ABC]


@cocotb.test()
@cocotb.parametrize(role=[Role.P0, Role.P1, Role.MON])
async def test_ssi(dut, role):
    """The RTL plays `role`, against the other two on the model, 2 % slow."""
    host = {Role.P0: [0, 0], Role.P1: WORDS}
    await cosim(dut, model(compile_desc(build()), role, (49, 50), host=host), role)
```

```sh
cd test/cosim && PATH=$PWD/../../.venv/bin:$PATH make WAVES=0 COCOTB_TEST_MODULES=test_ssi
```

Each test compares the RTL with the model on every pin, every cycle.

## 6. Run it on the chip

`host/emu_host.py` loads an image through the FPGA's bridge ([fpga/README.md](../fpga/README.md)). This needs an encoder
on `uio[0]` (clk) and `uio[1]` (data), and `.venv/bin/pip install pyserial`. Save it as `test/cosim/ssi_chip.py`:

```python
import sys
sys.path.insert(0, "host")             # run it from the repo root
from emu.compiler import compile_desc
from emu.isa import Role
from emu_host import Chip
from ssi import build

chip = Chip.open(sys.argv[1])          # the serial port: COM5, /dev/ttyUSB1, ...
chip.load(compile_desc(build()))
chip.set_role(0, Role.P0)              # engine 0 is the master
chip.run(0b01)
chip.tx_push(0, [0])                   # ask for a reading
while chip.fifo_counts(0)[1] == 0:     # until a word is in the RX FIFO
    pass
print(hex(chip.rx_pop(0, 1)[0] & 0x1FFF))
```

On another host, write the bytes of `Image.host_writes()` over SPI yourself: [info.md](info.md) has the frame, and
[architecture.md](design/architecture.md) §4 the registers.
