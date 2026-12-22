"""I2S as Philips's spec has it (1986, revised 1996): a transmitter that is also the clock master
(party 0, "tx") sends stereo samples to a receiver (party 1, "rx"); `bits` bits a sample.

Lines, all the transmitter's, push-pull, idle 0: SCK (the bit clock), WS (word select: 0 left, 1
right) and SD (the data). SD and WS change after SCK falls and are read on its rise: SD is a
cpol 0, cpha 0 lane clocked by SCK.

The stream. Each sample goes MSB first, and WS changes one SCK period before the MSB, so a word's
last bit (its LSB) already goes out with the next word's WS. A frame is the left sample (WS 0),
then the right (WS 1):

| Step | SD | WS |
|---|---|---|
| the left sample's top `bits` - 1 bits (`bits` > 16: its high word, then the low word's top 15) | left | 0 |
| WS rises: a HOLD of `WS_CYCLES` with SCK low | | 1 |
| the left sample's LSB | left | 1 |
| the right sample's top bits, as the left's | right | 1 |
| WS falls: a HOLD | | 0 |
| the right sample's LSB | right | 0 |

The stream starts as if a frame ended there: WS rises (a COND), one bit slot of SD low, WS falls
(a COND), another slot of SD low. So WS changes one bit before the first MSB as before every
other, and a decoder that takes a word's end from WS changing at an SCK rise has the first left
sample whole.

Host words. A sample of up to 16 bits is one word; a wider one is two, its high `bits` - 16 bits
first, then its low 16 (`words`). The transmitter's host pushes a frame's words, left sample then
right; the transmitter takes them all before the frame's first bit, so a frame goes out whole and
a POP stall ends at its own first SCK edge (isa §6 T5-stall). The receiver and a monitor push the
same words.

How the receivers decode: they wait for WS to rise, skip one bit, wait for WS to fall and skip one
more (the stream's start, or any frame's end), then count SCK rises, `bits` to a sample, and take
SD at each. They read WS's level in the middle of each WS HOLD (so `WS_CYCLES` is 10: T1-sample at
2%), and a WS that didn't change there logs LEVEL and aborts the receiver back to waiting for WS
to rise and fall. They keep a frame's words in registers and push them only once its right
sample's HOLD has passed (nothing after it can abort them), so an abort loses whole frames: RX
holds whole frames, left and right paired (tests/test_i2s.py), unless RX overflows: a full FIFO
drops each pushed word on its own (OVERFLOW, isa §4.9), and the pairing is lost from then on.

Limits:
- The transmitter is always the clock master. There's no receiver-master mode (the receiver
  driving SCK and WS) and no transmitter on an outside clock.
- SCK isn't strictly periodic: each high half is `half_cycles` (H), but the transmitter's
  clocked steps start a few cycles after the last fall, and its untimed instructions in between
  add to that (isa §4.1). A low half is H inside a step, and longer between steps: by 2 cycles at
  the high/low word split (`bits` > 16), 4 after the left sample's LSB, `WS_CYCLES` at a WS
  change, and 16 at a frame's start (20 for `bits` > 16: its POPs). A frame is `frame_cycles`:
  872 cycles at the defaults, a 45.9 kHz sample rate at 40 MHz. Decoders reading SD on SCK's
  rise don't mind; a DAC that makes its master clock from SCK would.
- The host running dry stops SCK low and WS low between frames until the next frame's words
  come.
- A receiver started mid-stream syncs at the first WS rise and the fall after it: started in a
  right sample (WS high), it loses the next frame too. After that it only counts bits, so an
  outside transmitter whose word is longer than `bits` (24-bit samples in 32-bit slots, say)
  needs `bits` 32.
- Against an outside transmitter the receivers need (measured with their clock 2% off either
  way, tests/test_i2s.py):
  - an even duty cycle (Philips allows 35/65; only 50/50 is tested) with a half of 14 cycles or
    more (350 ns at 40 MHz), 18 above 16 bits, where they push three words between the right
    sample's HOLD and its LSB. They read WS's level `WS_CYCLES` / 2 cycles after SCK falls and
    put each sample together and push it between steps. A 48 kHz 16-bit stereo stream (a
    1.536 MHz SCK, 13.0 cycles a half) decodes clean on a nominal clock but not 2% slow; 32-bit
    slots at 48 kHz (3.072 MHz) don't fit at all. Too short a half makes a receiver miss an SCK
    rise, and its words come out wrong with nothing logged: the WS check reads only WS's level,
    which a receiver a bit or more out of step still finds changed, so it stays out of step;
  - WS settled within 4 cycles (100 ns at 40 MHz) of SCK's fall: they read it 5 cycles after they
    see the fall. Philips lets a transmitter's outputs lag by up to 0.8 of a bit;
  - slots of exactly `bits`: shorter slots can push a whole wrong frame (left and right still
    paired) before a WS check fails and logs LEVEL.
"""
from __future__ import annotations

from ..desc import Description
from ..isa import INF
from . import ProtocolSpec

WS_CYCLES = 10          # a WS change: SCK stays low this long before the LSB goes out
# The receivers' pushes of a frame (left high, left low, right high, right low; registers below):
# the ones after the right sample's HOLD, and after its LSB, where the ALU before them leaves room
# for one at the shortest half period
EARLY = {False: ["r4"], True: ["r6", "r4", "r7"]}
LATE = {False: ["r2"], True: ["r2"]}


def words(sample: int, bits: int = 16) -> list[int]:
    """The host words of one sample: itself, or for `bits` > 16 its high bits and its low 16."""
    if not 0 <= sample < 1 << bits:
        raise ValueError(f"sample {sample:#x} doesn't fit {bits} bits")
    return [sample] if bits <= 16 else [sample >> 16, sample & 0xFFFF]


def frame_cycles(half_cycles: int = 13, bits: int = 16) -> int:
    """Cycles a frame takes, WS fall to WS fall, with the host never running dry: 2 · `bits` SCK
    periods of 2H, and the low halves' extra cycles (module docstring): `WS_CYCLES` at each WS
    change, 4 after the left sample's LSB, 16 at a frame's start (20 for `bits` > 16), and 2 at
    each high/low word split."""
    wide = bits > 16
    return 4 * bits * half_cycles + 2 * WS_CYCLES + 4 + (20 if wide else 16) + (4 if wide else 0)


def build(bits: int = 16, half_cycles: int = 13, tolerance_ppm: int = 20000) -> Description:
    if not 2 <= bits <= 32:
        raise ValueError(f"bits: 2 to 32 a sample, not {bits}")
    if not 2 <= half_cycles <= 0xFFFE:
        raise ValueError(f"half_cycles: 2 to 65534, not {half_cycles}")
    H = half_cycles
    wide = bits > 16
    lo = 16 if wide else bits                       # the low word's width
    d = Description("i2s", parties=("tx", "rx"), tolerance_ppm=tolerance_ppm)
    sck = d.line("sck", owner="tx", idle=0)
    ws = d.line("ws", owner="tx", idle=0)
    sd = d.line("sd", owner="tx", idle=0)
    lane = d.lane("SD", sd, clk=sck, cpol=0, cpha=0)
    half = d.profile("HALF", nom=H, min=0, max=INF)
    wait = d.profile("WAIT", nom=H, min=0, max=INF)            # the stream's WS pulse
    wsh = d.profile("WS", nom=WS_CYCLES)                        # a WS change, SCK low

    # Registers. The transmitter: r0 and r1 the left and right low words, r2 and r3 the same
    # shifted right by one (their top bits), r6 and r7 the high words (bits > 16). The receivers:
    # the left sample in r6 (high word) and r4, the right in r7 and r2, r5 an LSB. Every role's
    # XFERs write those (a PP owner's dst is what it sent, so the transmitter only gets back a
    # word it has sent, or r2 once it has sent it).
    d.nop()                     # instruction 0 can't watch an idle-0 line (isa §6 T5-startup)
    d.abort_to("sync")
    d.label("sync")
    d.cond("rise", ws, owner="tx", prof=wait)
    d.xfer(1, lane, owner="tx", prof=half, src="zero")        # a left word's LSB slot
    d.cond("fall", ws, owner="tx", prof=wait)
    d.xfer(1, lane, owner="tx", prof=half, src="zero")        # a right word's LSB slot
    d.label("frame")
    with d.only("tx"):
        for hi, low in (("r6", "r0"), ("r7", "r1")):
            if wide:
                d.pop(hi)
            d.pop(low)
        d.alu("shr", "r2", "r0", 1)
        d.alu("shr", "r3", "r1", 1)

    def sample(src_hi: str, src_top: str, src_low: str, hi: str, low: str, level: int, early: list[str],
               late: list[str]) -> None:
        """One sample: its high word, the low word's top bits, WS to `level`, its LSB. The receivers
        read it into `hi` and `low`, then push `early` after the HOLD and `late` after the LSB."""
        if wide:
            d.xfer(bits - 16, lane, owner="tx", prof=half, src=src_hi, dst=hi, msb_first=True)
        d.xfer(lo - 1, lane, owner="tx", prof=half, src=src_top, dst=low, msb_first=True)
        d.hold(ws, level, owner="tx", prof=wsh, abort=True)
        with d.only("rx", "mon"):     # the LSB's first edge is H after the HOLD: time to spare
            d.alu("shl", low, low, 1)
            for r in early:
                d.push(r)
        d.xfer(1, lane, owner="tx", prof=half, src=src_low, dst="r5")
        with d.only("rx", "mon"):
            d.alu("or", low, low, "r5")
            for r in late:
                d.push(r)

    # The receivers push a frame only once the right sample's HOLD has passed its WS check, after
    # which nothing can abort them before the frame's end: an abort loses whole frames, and RX
    # never holds half of one. EARLY and LATE split the pushes between the two gaps there.
    sample("r6", "r2", "r0", "r6", "r4", 1, [], [])
    sample("r7", "r3", "r1", "r7", "r2", 0, EARLY[wide], LATE[wide])
    d.br("frame")
    return d


def payload(rng, frames: int, bits: int = 16, **_) -> dict[str, list[int]]:
    tx: list[int] = []
    for _ in range(2 * frames):
        tx += words(rng.randrange(1 << bits), bits)
    return {"tx": tx, "rx": []}


SPEC = ProtocolSpec(
    name="i2s",
    build=build,
    # 13 is a 1.54 MHz SCK at 40 MHz: 16-bit stereo at about 46 kHz
    defaults=dict(bits=16, half_cycles=13, tolerance_ppm=20000),
    space=dict(bits=[8, 16, 24, 32], half_cycles=[13, 40], tolerance_ppm=[0, 20000]),
    payload=payload,
)
