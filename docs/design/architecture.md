# Chip architecture

Status: v1 (updated 2026-11-10), owner: verification role (§9: devOps role). What the chip is for: `chip-spec.md`.
Instructions: `isa.md`. Why: `decisions.md`. Process: IHP CMOS5L via Tiny Tapeout, 8x4 tiles
(core ~1.2M µm², scaled from 6x4's ~902K; the first 8x4 harden gives the exact figure), 40 MHz
target. Tier tags (Core/Plus/…) as in chip-spec §4.

## 1. Blocks

```
 ui_in[2:0] host SPI ─►┌───────────┐  cfg bus  ┌────────────────────────────────────────────────┐
 uo_out[0]  MISO    ◄──│ host port │──────────►│ global regs · shared image tables · debug ·     │
                       │           │           │ capture writer                                 │
                       └───────────┘           └───┬──────────────┬──────────────────┬──────────┘
                ┌──────────────┐  ph=0        ┌────▼─────┐   ┌────▼─────┐      ┌──────▼─────┐
                │ SRAM col. 1  │─────────────►│ engine 0 │   │ engine 1 │      │ fuzz unit  │
                │ program 512w │──── ph=1 ────┼──────────┼──►│          │      │ (engine 0) │
                └──────────────┘  ph=1        └──┬───▲───┘   └──┬───▲───┘      └──────┬─────┘
                ┌──────────────┐                 │   │          │   │                 │
                │ SRAM col. 2  │◄── one client: fuzz unit | capture writer | host
                └──────────────┘    pins: per-pin drive flops → wired-AND merge → uio[7:0]
```

- **2 identical engines, any role.** Engine 0 also owns the fuzz unit.
- **One shared copy of the image tables** (both engines run the same image): 8 profiles, 4
  lanes, 8 lines, CRC config, bus config, `abort_pc`.
- **Per engine:**
  - role;
  - r0–r7, `now`, `tb`, anchors (24-bit age counters), `evt`;
  - the prefetch register and a step register;
  - TX FIFO 4 × 16, RX FIFO 8 × 16.

## 2. Clocks, reset, IO

| Rule | Why |
|---|---|
| One clock, no dividers, no gated clocks | one clock tree; simple STA |
| Reset: async assert, sync release (2 flops); every flop is reset through its own pin. IR and prefetch reset to NOP and load only while running. | no X in gate-level sim |
| Every external input has 2 synchronizer flops: host SPI, the straps, `uio_in` | metastability; gives `SYNC_LAT` |
| **Every output comes straight from a flop.** Each engine has one drive flop per pin (the line→pin map is applied before the flops). `uio_oe` = OR of the per-pin flops, `uio_out` = NOR of the "pull low" flops, ERR is registered. The TESTMODE mux is the only other gate. | glitch-free pins; no false edges on real devices |
| Each engine's synchronizer input is `low ? 0 : high ? 1 : (LOOPBACK ? 1 : uio_in)` | on-chip peers see each other with the model's `EDGE_LAT` |
| Until RUN, every `uio` is an input. The one exception is GPIO override (§4), which drives the pins in any state. `uo_out` reset levels: MISO 0, IRQ 0, ERR 0, flash SCK 0, flash CS_N 1, flash MOSI 0, REPORT 1, ACT 0; the flash pins and REPORT stay there in v1 (§6). | never fight a device; UART and flash idle correctly |
| **LOOPBACK** (PIN_CTRL): `uio_oe` is forced to 0, and undriven lines read 1 inside the chip | self-test with no board and no pull-ups |
| **TESTMODE** strap (ui_in[7] high at reset). With ui_in[6] = 1, `uio` outputs the registered `ui_in` (all outputs). With ui_in[6] = 0, `uo_out` shows the registered `uio_in`. | tests clock, reset and every pad with no SPI and no SRAM |
| Keep the logic in front of `uo_out` shallow (TT adds ~4 ns of external delay) | the SRAM trial build's worst setup path went to an output pin |

## 3. Memory

| Column | Macro | x, y (µm, 8x4) | Clients |
|---|---|---|---|
| 1 | `RM_IHPSG13_1P_512x32_c2_bm_bist` | 810.56, 483.84 | engine 0 when `ph = 0`, engine 1 when `ph = 1` (`isa.md` §4.0); the host only while both are stopped or halted |
| 2 | same | 1260.16, 483.84 | **one at a time** (`MEM2_MODE`): 0 = the fuzz unit · 1 = the capture writer · host access when idle |

- Both macros sit at the right end of the die: in the middle they blocked the logic's routing
  (§9). This layout passed precheck and the GL test on 8x4 with one engine (#51, run 43191126646).
- `A_DOUT` drives only flops (both prefetch registers and the host read register), which
  respects its ≤ 64 fF limit.
- **Column 2 in capture mode** is a linear log of 512 records: nothing drains it (REPORT, which
  would, is not built, §7). Every record after the 512th is **dropped** and counted in `CAP_LOST`.
  - `CAP_COUNT` counts the records written (0–512). `CAP_LOST` is 16 bits and saturates.
  - While column 2 is busy, a host write sets `host_err`, and a host read returns 0 and sets
    `host_err` too, as in fuzz mode (below).
- Changing `MEM2_MODE` while column 2 is busy is refused (`host_err`).
- **Column 2 in fuzz mode** (`MEM2_MODE` = 0) holds the fuzz unit's storage, 32 slots
  (bus-fuzzer §7.2). Word addresses:

  | Words | Holds |
  |---|---|
  | 0x000–0x107 | 33 buffers of 8 words: the 32 slots and staging. Slot k's bytes are in buffer `phys` of LP[k]; a save swaps the slot's buffer with staging's |
  | 0x110–0x117 | K, a byte per slot: bit 5 nonempty, bit 4 pinned, [3:0] energy |
  | 0x118–0x119 | the findings ring: finding n (from 0) is in word n & 1, read as FINDING[n & 1] |
  | 0x120–0x12F | LP, a half-word per slot: byte 0 the length [5:0], byte 1 `phys` [5:0] |
  | 0x180–0x1FF | the coverage bitmap, 4096 bits |

  - It is busy while the unit's sequencer runs, and while the unit is on and engine 0 runs (the
    `src = FZ` prefetch may take the port; `FZ_STATUS.armed` shows a live iteration). The
    capture-mode rule applies: a host write sets `host_err` and a host read returns 0.
- Column 2 powers up as random data. FZ_CTRL.clear (154 cycles) wipes the bitmap, K and the
  findings ring, puts slot k in buffer k and empties staging, so `src = FZ` reads 0 until the
  next `fz.next` (`isa.md` §4.6). It must finish before a RUN that fuzzes; a RUN during the
  clear sets `host_err` and is ignored.
- **Seeds**, after the clear: write slot k's bytes into buffer k, then its SLOT_META. A raw
  write to K or LP doesn't update the unit's choice of the slot to evict, so metadata goes
  through SLOT_META. After saves, read a slot through its LP entry.

## 4. Host interface (SPI target)

**Timing:**
- Mode 0, MSB first, SCK ≤ clk/8 with each SCK level ≥ 4 clk (an even duty cycle). CS falls
  ≥ 1 clk before the first SCK rise and rises only while SCK is low; MOSI moves only while SCK
  is low, ≥ 2 clk before the next rise. MOSI, SCK and CS are synchronized, each on its own, so
  each may arrive a clk later than another.
- MOSI is sampled on the synchronized SCK rise. MISO moves to its next bit right after that
  sample.
- The next read byte is fetched ahead, so **read-ahead never has side effects**. RXDATA pops
  only once the high byte's last bit has shifted out.
- CS high ≥ 4 clk between frames. A CS rise resets the frame; a partial program word (fewer
  than 4 bytes) is discarded.
- **Frame:** `CMD [7] read · [6] pair` (the address toggles only bit 0, for FIFO streams), then
  `ADDR[15:8]`, `ADDR[7:0]`, then data.
  - The address auto-increments, except in pair mode. A read returns 1 dummy byte first.
  - **Multi-byte registers read as one snapshot,** taken when the low byte is fetched: the engine
    registers, CAP_COUNT, CAP_LOST, LFSR_SEED, FINDINGS_COUNT and FINDING[0..1]. A higher byte
    with no lower byte of its register just before it in the frame reads 0, and a snapshot never
    outlives its frame (decisions 12-11).
- An engine **runs** while its RUN bit is 1 and it isn't halted (HALT, ILLEGAL or DBG_HALT). So
  with no engine running the host may write the tables and column 1 even with a RUN bit still 1,
  and a resume or a RUN 0 → 1 uses what it wrote (the LINE table under DBG_HALT: §5).
- Illegal accesses set the sticky `STATUS.host_err`:
  - writing the tables or column 1 while an engine runs, or reading column 1 then (the read
    returns unspecified data: the engines own the port). A read sets it when its byte is sent,
    not when it is fetched, so a read-ahead byte nobody clocks out sets nothing;
  - writing column 2 while it's busy, or reading it then (the byte reads 0), or a read that
    loses the port to the fuzz unit or the capture writer (0 too);
  - a SLOT_META write while column 2 is busy (refused);
  - a TXDATA write while that engine's TX FIFO is full (the word is dropped);
  - DBG_STEP or DBG_EXEC writes to an engine that isn't halted, a DBG_EXEC of an instruction it
    doesn't run (§5), and REG_DATA writes to a running engine.
- The read mux is a 2-cycle (multicycle) path. Large readable blocks use index windows, which
  keeps the mux small.

**Register map** (16-bit little-endian at even addresses; W = write-only, R = readable, W1 = write 1 to
trigger, W1C = write 1 to clear):

| Addr | Contents |
|---|---|
| **0x0000 global** | 00 ID (0x5E) · 01 VERSION · 02 SCRATCH (RW) · 03 STATUS (boot_done, boot_err, host_err, mem2_busy, testmode, loopback) · 04 RUN · 05 SOFT_RESET (W1) · 06 IRQ (W1C) · 07 ERR_CLR (W1) · 08 DBG_HALT · 09 DBG_STEP (W1) · 0A MEM2_MODE · 0B PIN_CTRL (gpio_override, loopback) · 0C PINS (R) · 0D PIN_OE (R) · 0E PIN_OUT (W) · 0F PIN_OE_SET (W) · 10 CAP_CTRL (enable, engine, Δt shift, report_en) · 12 CAP_COUNT · 14 CAP_LOST · 16 REPORT_DIV (default 434 = 115200) · 18 ERR_MASK · 1A sizes (program/64, profiles, lanes, engines) |
| **0x0400 shared tables (W, while stopped)** | 00–2F PROF[0..7] (min, nom, max LE; PROF0 ignored; both engines read the shared PROF7, so a resume uses what the host wrote while no engine ran; `PROF`, which would make it engine-private, is not built) · 30–37 LINE[0..7], 1 byte each: `pin[2:0] od[3] owner[5:4] idle[6] gated[7]`; an unused slot is a released OD line, `0x68 + pin`, on a pin no line uses (the free pins in ascending order: the chip merges the slots per pin, so a slot on a line's pin would make that line OD); with no lines that is `0x68 + i`, each slot's reset value · 38–47 LANE[0..3], 4 bytes each: `{b0: data[2:0] clk[5:3] has_clk cpol · b1: cpha data2[3:1] has_d2 stretch nrzi · b2: ldelay[3:0] stuff_n[6:4] d2_comp · b3: 0}` · 4A ABORT_PC · 4C CRC width, 4D flags (bit 0 lsb_first), 4E poly, 50 init, 52 xorout · 54 BUS_KIND (0 NONE, 1 I2C, 2 SELECT, 3 SE0) · 55 BUS_AB (a[2:0], b[5:3]) · 56 BUS_CONFIRM · 57 PROF_SHIFT |
| **0x1000–0x17FF** | program SRAM, 512 words × 4 bytes, little-endian (a word commits on its 4th byte) |
| **0x2000 + 0x100·e** engine e | 00 ROLE (W, while stopped, as the tables: a write while the engine runs is outside the contract) · 02 STATUS (running, halted, FIFO flags) · 03 FIFO counts · 04 PC · 06 VIOL (W1C, `isa.md` §7) · 08 EVT · 0A IRQ_ID · 0C FIRST_VIOL_PC · 0E FIRST_VIOL_KIND · 10 BREAK_PC (bit 15 = enable) · 12 REG_SEL (W) · 14 REG_DATA (r[REG_SEL]; writable while stopped or halted) · 16 TB · 1A NOW (3 bytes each) · 20 DBG_EXEC (W, 4 bytes; the 4th runs it) · 30 TXDATA (pair; pushes on the high byte) · 32 RXDATA (pair) |
| **0x3000–0x37FF** | column 2 SRAM, 512 × 4 bytes, host access when idle |
| **0x4000 fuzz unit** | 00 FZ_CTRL (W1: clear, reset) · 01 FZ_STATUS (busy, ready, token_lost, armed) · 02 FZ_LEN · 03 FZ_MODE (wire, bitmap size) · 04 LFSR_SEED (2 bytes) · 06 FINDINGS_COUNT (2 bytes) · 08 MASK (4 bytes, 1 bit per byte position) · 0C FINDING[0..1] (4 bytes each) · 14 STAGE_SEL (W) · 15 STAGE_DATA · 16 SLOT_SEL (W) · 18 SLOT_META (W: length, then key) |

**Register behaviour** where the map is silent (stopped = RUN bit 0; halted = HALT, ILLEGAL or
DBG_HALT):

| Register | Behaviour |
|---|---|
| 0x0000–0x000F | 1-byte registers |
| VERSION | 0x01 |
| STATUS | bit 0 boot_done (always 1 in v1, §6), 1 boot_err (always 0), 2 host_err, 3 mem2_busy, 4 testmode, 5 loopback |
| RUN | bit `e` = engine `e`. A 0 → 1 starts it (`isa.md` §4.0), also after a HALT. 1 → 0 stops it at a cycle boundary and releases its lines: what the last running cycle does all lands (its register write, `evt` and VIOL bits, pushes), and the stopped engine does nothing more (no step, push, capture record, VIOL bit or fuzz token). Its state stays readable. r0–r7 keep their values (`isa.md` §1). A RUN write takes effect on a ph = 0 cycle (`isa.md` §4.0), so the last running cycle is always odd. |
| SOFT_RESET | also clears that engine's RUN bit, so the engine is left stopped |
| CAP_CTRL | bit 0 enable, bit 1 engine, bits [5:2] the Δt prescale exponent; REPORT's `report_en` is not built (§7). A write with enable set restarts the log |
| IRQ | bit `e` = engine `e`, bit 2 = a fuzz unit finding; W1C. The IRQ pin is their OR |
| ERR_CLR | clears `STATUS.host_err` |
| ERR pin | the OR of the VIOL bits under ERR_MASK (all bits until ERR_MASK is built) |
| FIRST_VIOL_PC/KIND | re-arm when the host clears VIOL to 0 |
| engine STATUS | bit 0 running, 1 halted, 2 TX full, 3 TX empty, 4 RX full, 5 RX empty |
| PC, NOW (stopped) | after a RUN stop, PC is the last instruction that started, and NOW the tick after the last running cycle (the count of cycles from `s0`) |
| TB | NOW less `tb`'s age, which saturates at 2^22: with `tb` clamped (`isa.md` §4.1) it shows the clamp as of NOW, so after a RUN stop one tick past the last running cycle's (decisions 12-14) |
| FIFO counts | TX count in [2:0] (0–4), RX count in [7:4] (0–8); bit 3 reads 0 |
| RXDATA | A word is its low byte, then its high byte, in one frame. The low byte's fetch (a byte ahead) takes the head word, or the next one in a pair-mode stream whose previous word is about to pop. The high byte reads that same word, which pops once the high byte's last bit has shifted out. If RX had no word for it, both bytes read 0 and nothing pops, even if the engine pushes during the read. A high byte with no low byte just before it reads 0 and pops nothing. |
| REG_DATA | a write commits on the high byte |
| PIN_CTRL | bit 0 gpio_override, bit 1 loopback; readable |
| GPIO override | the host's drive flops replace the engines' drives (no merge), before RUN too. They take PIN_OUT and PIN_OE_SET one cycle after the write. |
| PINS | the synchronized value the engines see (§2's formula), so LOOPBACK can be checked from the host alone |
| PIN_OE | what the chip drives, before the LOOPBACK mask |
| read-only registers | writes are ignored and don't set host_err |
| FZ_CTRL | bit 0 clear (§3; only with `MEM2_MODE` = 0), bit 1 reset: clears the findings ring, FINDINGS_COUNT, the iteration count, `token_lost` and the IRQ. Reset doesn't reload the LFSR. Both bits disarm the unit, and so does `MEM2_MODE` = 1: the unit is armed only while it is enabled (decisions 12-11; until devOps's RTL change, the chip keeps `armed` through both) |
| FZ_STATUS | bit 0 busy (the sequencer runs), 1 ready (a clear finished: with `MEM2_MODE` = 0 the FZ ops act, `isa.md` §4.6), 2 token_lost, 3 armed (only while the unit is enabled, `isa.md` §4.6) |
| FZ_MODE | bit 0 wire mode; bits [2:1] the bitmap size, 1K << size. Size 3 (8K) acts as 4K, since column 2 holds 4K bits with 32 slots |
| LFSR_SEED | a byte write loads its half of `{seed, ~seed}` straight into the LFSR; a read returns the LFSR's top half, so it shows the live state |
| FINDING[k] | finding n (from 0) is FINDING[n & 1]; the newest is FINDING[(FINDINGS_COUNT − 1) & 1]. Bytes 0–1 the iteration, byte 2 the slot (0x3F: none), byte 3 [1:0] the kind (1 new, 2 hang, 3 hang not saved) |
| FINDING, STAGE_DATA reads | served from column 2. A read that collides with the unit's own access while engine 0 runs is refused: it sets `host_err`, and the host retries. A FINDING whose low byte's read lost the port reads 0 (its higher bytes too, by the snapshot rule). A refused STAGE_DATA read returns the host path's previous column 2 word (`bus-fuzzer.md` §7.2 #19); its `host_err` marks it. With `MEM2_MODE` = 1 both read 0 and set nothing: column 2 holds capture records then |
| SLOT_META | write-only, at SLOT_SEL: 0x18 the length [5:0], then 0x19 the key (bit 4 pinned, [3:0] energy), which makes the unit rescan for the slot to evict. Dropped while the unit is busy or `MEM2_MODE` = 1. Read the metadata from column 2 (§3) |

An image's table and program bytes come from the toolchain: `Image.host_writes()` in
`toolchain/emu/image.py`.

## 5. Debug and trace

**Core:**
- **DBG_HALT** stops an engine at an instruction boundary; resuming refetches the PC. While halted
  its time freezes (NOW, `tb`), its drives stay as they were, a pending OD let-go included
  (decisions 12-02, 12-10). A halted engine may hold a let-go that no register shows: from a clocked
  XFER on an OD lane until the let-go ends (`isa.md` §4.3). The host must not write the LINE table
  then. If it does, the pins' drives, and what is read from them (PINS, PIN_OE, the engines' samples
  and trace), are unspecified until each pin's next drive, a RUN stop or SOFT_RESET (decisions
  12-14). The resume's refetch takes one fetch slot, so the engine runs on exactly 2 cycles later
  than without the pause (NOW at a later HALT shows it). A host that changes a CODEC lane's fields
  (`isa.md` §4.10) while halted leaves its line state (`lv`, `r`) as it was: the program should run
  a COND, or a HOLD on that data line, before the lane's next XFER (devOps, 12-22). DBG_HALT is
  one register for both engines, so a host's write to it can release a breakpoint stop that landed
  since the host last read it. While halted, PC reads the last instruction that started, not the
  one the engine stopped before.
- Always readable: PC, VIOL, EVT, the first violation's PC and kind, registers (through the
  REG window), `tb`, `now`.
- SCRATCH, TESTMODE, LOOPBACK, GPIO override.
- **SOFT_RESET** resets only that engine's state and FIFOs, never the host port or globals.

**Plus:**
- **DBG_STEP** runs one instruction. A step that names a halted and a running engine steps the
  halted one and sets `host_err`. A blocking step may never return; SOFT_RESET recovers. A step
  costs 2 engine cycles more than a free run, so a stepped timed step may log OVERRUN, and NOW,
  `tb` and MEAS may differ from a free run. A register may differ too: an owned XFER on an
  open-drain line that starts past its sample point reads the line before its own drive lands, and
  a pending let-go can release between two XFERs.
- **BREAK_PC** halts before running the instruction at that PC. It compares against the
  registered fetched PC. A break sets the engine's DBG_HALT bit, and clearing the bit resumes; a
  resume runs at least one instruction, so it passes a breakpoint on the PC it resumes at. RUN
  stop and SOFT_RESET keep BREAK_PC and the DBG_HALT bit (host settings, like ROLE), so a host
  can halt a program before its first instruction.
- **DBG_EXEC** runs one host-written **untimed, non-branch** instruction on a halted engine
  through its prefetch register. It changes neither the PC nor the prefetch, and needs no SRAM.
  Any other instruction (a timed step, a branch or ROLE_IF, HALT, a reserved code or an op this
  chip doesn't build: `PROF`, `CRC` without the unit, an FZ op on engine 1; RAW DELAY or JPIN, a
  POP of an empty TX FIFO) does nothing and sets `host_err`, so the host can tell (decisions 12-22).
  A clock edge made with DBG_EXEC releases no held open-drain data line (`isa.md` §4.3), not even
  after the resume: run RAW REL on that line. On engine 0 an FZ op only writes rd := 0 (`fz.tok`
  does nothing) and sets no `host_err`.

**Bring-up order** (each layer checked on its own):
1. TESTMODE: clock, reset, every pad.
2. SPI ID/SCRATCH: host port.
3. GPIO override: pin drivers.
4. Program SRAM write/read.
5. One engine, a tiny program.
6. LOOPBACK, two engines.
7. External devices.

**RTL trace port** (simulation only; Core). Signals named `tr_*` inside each engine instance,
which the co-sim (`test/cosim/`) reads by hierarchy. They need no top-level pins, and synthesis
removes them because nothing loads them. All are valid in the clk cycle of their pulse.

| Signal | Bits | Meaning | Model record (isa §7) |
|---|---|---|---|
| `tr_issue` | 1 | pulse: an instruction starts (§4.0); `tr_pc` is its pc | instruction start `(pc, cycle)` |
| `tr_step` | 1 | pulse: a timed step completes | `StepRecord` |
| `tr_pc` | 9 | the pc of the instruction executing now | `pc` |
| `tr_op` | 2 | with `tr_step`: 1 COND, 2 HOLD, 3 XFER | `op` |
| `tr_do` | 1 | with `tr_step`: 1 = did the step, 0 = followed it | `mode` |
| `tr_value` | 16 | with `tr_step`: HOLD the level, XFER the wire value (duplex: packed), COND the value MEAS writes (the clamped measurement; 0xFFFF on a TIMEOUT), 0 without MEAS. With `tr_mark`: the id | `value` (none = 0) |
| `tr_now` | 24 | the engine's `now` | `cycle` |
| `tr_tb` | 24 | `tb`; with `tr_step`, its value after the step | `tb` |
| `tr_evt` | 11 | pulses, one bit per event kind code (isa §7), in the cycle the event is logged | `Event(kind, pc, cycle)` |
| `tr_mark` | 1 | pulse: MARK runs | `MARK` event |
| `tr_br`, `tr_taken` | 1 + 1 | pulse: a conditional decision (BR Z/NZ/TO/ROLE, RAW JPIN, ROLE_IF), in the instruction's start cycle; whether it left the fall-through path (ROLE_IF: skipped) | `Branch(pc, taken, cycle)` |
| `tr_sample`, `tr_line` | 1 + 3 | pulse: a follower samples a line; which line | `Sample(pc, line, cycle)` |
| `tr_sample2`, `tr_line2` | 1 + 3 | pulse: in the same cycle, a duplex engine that follows both data lines (MON) samples `data2`; which line. `tr_sample`/`tr_line` keep the first followed line | the second `Sample` of that cycle |
| `tr_halted` | 1 | level: the engine has halted (HALT, ILLEGAL or a debug stop) | `halt_cycle`, `stops` |

- **What the co-sim compares, per engine:** every pulse with `(tr_pc, tr_now)` and its fields,
  in order, against the model's records. Times are compared modulo 2^24.
- Debug stops, steps, breakpoints and DBG_EXEC too, tick by tick (`test_cosim_debug.py`): the model
  takes the host's writes in the ticks they land in.
- **Not compared:** anything after the first mismatch.

## 6. Standalone mode (Plus)

**Not built in v1** (12-26, #234: devOps's measured verdict, confirmed by verification; chip-spec §4's
cut order). The chip ignores the BOOT strap and flash MISO, STATUS reads `boot_done` 1 and `boot_err`
0, and the flash pins and REPORT hold their reset levels (§2). The design below stays for a later chip,
with nine open points listed in #234.

1. **Strap.** If `BOOT` (ui_in[4]) is high when reset releases, the boot controller drives the
   flash pins at **SCK = clk/8**.
   - Each MISO bit is sampled from the synchronizer **5 clk after the SCK fall that launched
     it**. That covers the output flop, the TT pad delay, the flash's output time and 2 sync
     flops.
   - Margin at 40 MHz (flash SCK 5 MHz), with TT's ~10 ns pad round-trip estimate: ~2 clk
     setup and ~5 clk hold, and setup still holds with pads 4x slower (challenge §5).
2. **Wake the flash.**
   - Wait 2^16 clk (~1.3 ms).
   - `0xAB` (release power-down), wait 256 clk.
   - `0x66 0x99` (reset), wait 2048 clk.
3. **Read** with `0x03 000000`.
4. **Image format:**
   - `"PE"`, version 1;
   - records `{addr_hi, addr_lo, len, len bytes}`, replayed as host writes;
   - `len = 0` ends the records;
   - a CRC-16/CCITT-FALSE trailer (big-endian) over everything from `"PE"` through the
     terminator.
5. **RUN** writes are held back until the CRC passes.
6. **Errors:**
   - `E1` bad magic, `E2` version, `E3` CRC, `E4` a record crossing the end of its register
     block or SRAM.
   - On error: print `BOOT E<n>` on REPORT, set boot_err, blink ACT and wait for a host.
   - On success: `BOOT OK`.
   - The host is locked out until boot is done.
- Any 3.3 V SPI NOR flash works (e.g. W25Q), through an adapter cable, because the signals are
  split across the `ui` and `uo` headers.

## 7. Capture and REPORT

- **The writer** builds the records of `isa.md` §7 for the engine chosen by `CAP_CTRL.engine`
  and writes them to column 2 (`MEM2_MODE` = 1). The Δt unit is a prescaler, not a barrel
  shift.
- **REPORT** (Plus; not built in v1, #234: the host reads the 512-record log) streams records as text, 8 hex digits + `\n`.
  - At 115200 that's ~1,280 records/s; REPORT_DIV goes down to 16 (~3 Mbaud).
  - The 512-record buffer absorbs bursts. 400 kHz I2C makes ~40K records/s and fills it in
    ~13 ms, so use the host for long captures.
- **In fuzz mode** capture is off, and the host reads the findings (FINDING, §4).
- Records never go into the RX FIFO.

## 8. Pins

| Pin | Use |
|---|---|
| ui_in[0..2] | host SCK, MOSI, CS_N |
| ui_in[3] | flash MISO |
| ui_in[4] | BOOT strap |
| ui_in[5] | spare |
| ui_in[6] | TESTMODE direction |
| ui_in[7] | TESTMODE strap |
| uo_out[0] | host MISO |
| uo_out[1] | IRQ |
| uo_out[2] | ERR |
| uo_out[3..5] | flash SCK, CS_N, MOSI |
| uo_out[6] | REPORT |
| uo_out[7] | ACT: either engine running, through one flop. An engine runs from `now = 1` through its HALT's start cycle, so its running shows on ACT from `now = 2` through that cycle + 1; engine 1's `now` is engine 0's less 1 (isa §4.0) |
| uio[7:0] | protocol pins IO0–IO7. OD lines need **external** pull-ups: 2.2–4.7 kΩ for I2C (the Basys 3's internal ones are too weak for 400 kHz), and 1.5 kΩ on D− for USB-LS. |

**Verify against the TT demo-board docs:**
- the MCU (the RP2350, as the brief says; challenge Q1) drives every pin; the DIP switches are
  on `ui_in`; `uo_out` drives a 7-segment display;
- whether the MCU sets the straps before releasing `rst_n` and leaves `uio` tristated;
- the QSPI Pmod sits on `uio`;
- 3.3 V pads and 40 MHz through the IHP mux. The pads have no pull-ups or pull-downs (TT,
  11-21, challenge Q3): every pull-up is on the board (`docs/info.md`).

The MCU can host (PIO SPI, which the RP2040 and RP2350 both have) and act as the protocol peer
on `uio`, which makes a self-contained bring-up rig.

## 9. Physical design plan

| Rule | Evidence |
|---|---|
| Macros: one per column, x = 91.2 + 44.96·k, never over x = 366.6–370.7 | `src/pdn_cfg.tcl` bridges run edge to edge |
| 8x4: both macros at the right end, x = 810.56 (column 1, k = 16) and 1260.16 (column 2, k = 26), y = 483.84; this supersedes §3's 6x4 positions | in the middle they walled off an 866 µm band of Metal1–4 (the only horizontal layer, Metal3, overflowed): two-engine global-route overflow 4329 → 389 at the same settings, and 0 with `GRT_ADJUSTMENT` 0.05 (local runs e2a, e2b, e2d) |
| ≥ ~20 µm between a macro and the edge its VDDARRAY! bridges run to | run 41975804926 (the power-grid check failed, error PSM-0069) |
| Macro signal pins are on the bottom edge. Logic goes below the macros; the TT pins are top-left. | LEF |
| One client per macro, with its flops next to it; `A_DOUT` drives only flops | run 41975807753 (slew/cap) |
| Buffer nets over 250 µm after placement (`DESIGN_REPAIR_MAX_WIRE_LENGTH`), and over 220 µm after global routing (`GRT_DESIGN_REPAIR_MAX_WIRE_LENGTH`) | at 120, wire buffers took ~31K µm² (local run aBC); at 250 after routing, a 265 µm net failed the antenna check, and 220 fixed it (#223) |
| No flop memories > ~32 words | the flop-memory trial: 128 words ≈ 200K µm², hitting the 2 h CI limit |
| RTL timing rules: 24-bit age counters (one compare per check); registered window thresholds; no multipliers; the abort decision registered; CRC 8 bits/cycle; a pipelined host read mux; a register at every block boundary. Estimated worst path: COND do `max(now, tb + nom)` ≈ 11–14 ns. | the Nov 5 hardware review |
| CODEC lanes and SE0 (isa §4.10, §4.7; `CODEC` in `src/project.v`, on): "a stuff is due" is one flop, set by the slot before it, so whether a slot runs and whether it is late never wait for the lane lookup | placed estimates at 40 MHz: +70 flops, +9K µm² (+2 % of cell area); worst slack 2.3–5.2 ns (mean 3.9) in 7 builds with them, 3.5–4.8 ns (mean 4.1) in 4 without. The worst paths run from an engine's `busy` flop through the start decision, and the lanes share their last gates, where an XFER completes. Keeping the lane's level and NRZI bit in the step's own flops after its start cycle was no better (1.9–3.7 ns, 3 builds). On the chip since 12-26, with the debug commands: the layout's numbers are below |

**First-harden checks** (devOps). The SRAM trial had almost no logic, so these waited for the full chip. The congestion and
IR drop numbers are from the layout with the CODEC and the debug commands on (run 51864913315):

| Check | Result |
|---|---|
| **Routing congestion** from the macro power bridges | done: 8x4 routes with 0 DRC errors, and Metal3 peaks at 59.0 % of its global-route capacity. Detailed routing took 35 of its 64 rounds (43 with both blocks off, run 51870721979) |
| Fail on global-route overflow | done: `src/config.json` sets `GRT_ALLOW_CONGESTION = 0` (the template's 1 let overflow pass silently) |
| Placement blockages | the strip above the macros: done, a soft blockage (`PL_SOFT_OBSTRUCTIONS`, 12-14). Its cells reached the chip only through the strip's ends, and the last global route, run after the last repair, sent one net 1.8 mm around a macro (#148). Still open: the ~13 µm sliver between the macros and the right-edge sliver |
| **IR drop** | done: worst 9.11 mV (VPWR) and 7.76 mV (VGND), static, at the typical corner. The other corners and switching peaks aren't covered. One VPWR/VGND pin pair at x ≈ 368 feeds more than the right two-thirds of the die |

**Area estimate, made before the RTL** (the measured layouts are at the end of this section), at the flop-memory trial's ~49 µm² per flop-bit and 15.6 µm²/cell +20%:

| Block | Area |
|---|---|
| macros | 159K |
| 2 engines (~700 state bits + ~3.5K logic cells each) | ~200K |
| shared tables | ~40K |
| fuzz unit (~800 flops + comparator tree, byte muxes, shifter) | ~95K |
| host + regs + boot + capture + REPORT + debug | ~55K |
| **total** | **~550K (~46% of 8x4; was ~61% of 6x4)** |

The estimate was low: the finished chip takes 61.7 %, over the 60 % target. Levers, in order, if a later
change doesn't route:
1. Plus debug out (`DEBUG = 0`).
2. CODEC out (`CODEC = 0`).
3. 16 fuzz slots.
4. Fewer readable registers.
5. 2 lanes instead of 4 (this limits JTAG).

**Plus debug, measured** (`DEBUG` in `project.v`, a bit per command, all on by default). Synthesis and
quick placement at the slow corner, 25 ns, not routed, with the CRC unit in. Three runs each, the same
RTL with the tool's cell numbering shifted, because that alone moves the slack by up to 1 ns:

| Build | Cells without the macros, µm² | Over `DEBUG` = 0 | Flops | Worst slack, ns |
|---|---|---|---|---|
| `DEBUG` = 0 | 454.1–454.8K | | 3475 | +4.3 to +5.2 |
| all three (7) | 458.9–459.5K | +4.0 to +5.4K (1%) | +30 | +3.5 to +3.7 |

All three cost 0.5 to 1.7 ns of slack. Each command alone, measured before the CRC unit came in and
before DBG_EXEC reported what it refuses (2 more flops): BREAK_PC +2.3 to +3.3K, DBG_STEP +0.6 to
+1.0K, DBG_EXEC +1.5 to +2.7K.

**CODEC and debug, finished layouts** (runs 51828155210, 51864915908 and 51864913315; the rest of the
RTL and the flow are the same). One layout each; in the quick placements above, cell numbering alone moved the slack by up to 1 ns:

| | Both off | CODEC on | Both on | Gate |
|---|---|---|---|---|
| Utilisation | 59.8 % | 61.2 % | 61.7 % | |
| Worst setup slack, slow corner | +4.27 ns | +3.10 ns | +1.46 ns | +1.00 ns |
| Worst hold slack, fast corner | +0.084 ns | +0.080 ns | +0.060 ns | +0.02 ns |
| SRAM pin nearest its slew or load limit, slow corner | 79 % | 49 % | 53 % | 100 % |

With both on, the worst paths run from engine 0's prefetch register (`pf_li`) to its register-write
stage (`wq_val`) and, 0.0001 ns behind, to its pin drives (`e0_high`). The design's worst slew
(`wire12904`) is at 92 % of its limit. 61.7 % is over the 60 % target above; we keep both blocks because
this layout routed with no violation. If a later one doesn't, use the levers above in order:
debug comes out first, then CODEC, as in chip-spec §4's cut order.

**The same RTL on LibreLane 3.1.0** (the `ttihp27a` tag of 12-23; run 51903531565, against 3.1.0rc1's 51864913315):

| | 3.1.0rc1 | 3.1.0 | Gate |
|---|---|---|---|
| Utilisation | 61.7 % | 61.5 % | |
| Worst setup slack, slow corner | +1.46 ns | +1.22 ns | +1.00 ns |
| Worst hold slack, fast corner | +0.060 ns | +0.085 ns | +0.02 ns |
| Worst IR drop, VPWR, typical corner | 9.11 mV | 10.01 mV | |
| Detailed routing with its antenna repair / the whole gds job | 153 / 186 min | 119 / 149 min | 350 min |

The worst path starts at `pf_li` again. Yosys also changed (0.71 to 0.72), so the netlists differ slightly. Both
versions repair antennas after detailed routing; 3.1.0 does it in a step of its own, which fixed 5 violations in
11 min and left none. The net nearest its limit is at 197.7 of 200. That run set `DRT_ANTENNA_REPAIR_MARGIN`
and `DRT_SEED`; both are gone since, as neither did anything here: OpenROAD applies the margin only to per-layer limits,
and this PDK's metal limits are cumulative; the seed needs an option LibreLane doesn't pass. Precheck has no antenna rule, so the sign-off
gate is the only check.

**Standalone boot, REPORT and PROF, prototyped and left out** (12-26; branches `devops/par-plus` and `devops/par-prof`,
each block behind a parameter that is off, against the RTL with CODEC and debug on). Synthesis and quick placement at the
slow corner, 25 ns, not routed. Four runs each with the cell numbering shifted; PROF's base has eight:

| Block | Cells, µm² over its base (mean) | Flops | Utilisation (inferred) | Worst slack against its base's, mean |
|---|---|---|---|---|
| standalone boot (§6) | +4.5K | +54 | +0.4 to +0.7 points | 4.87 against 4.58 ns: no measurable cost |
| REPORT (§7) | +8.1K | +65 | +0.8 to +1.3 points | 4.49 against 4.58 ns: no measurable cost |
| PROF (isa §4.8), as specified | +12.2K | +102 | +1.0 to +1.9 points | 3.63 against 4.35 ns, with the SRAMs at old positions: unresolved |
| PROF, only `nom` private to each engine | +2.2K | +18 | +0.2 to +0.3 points | 4.05 against 4.35 ns, likewise |

"No measurable cost" means within the spread of four placements (1.3 ns for the base). Two layouts of nearly
the same RTL ended at +1.22 and +4.07 ns (below), so any of these needs its own layout. PROF's base is four runs of the old RTL and four with PROF off.

- **REPORT: skip, on cost.** It may take over a point of utilisation, and chip-spec §4 cuts it early. What we give up: a
  log longer than 512 records, and output with no host. Today the host reads the first 512 records, once capture stops.
  The prototype holds one finding at a time and drops the rest: at 115200 baud a line takes 0.78 ms, so a fast SPI
  campaign would lose about a third of its findings, or most of them on a device that hangs often (estimate, from the
  model). At `REPORT_DIV` 16 only the hanging device loses any.
- **PROF: skip.** No library protocol needs it. SENT's tick is unknown until the run (±25 %), and its receiver already
  scales by the measured sync in software. For a UART at an unknown rate, today's chip can receive in three ways, all
  passing in RTL simulation: a software receiver from 28.3 cycles a bit up (one of six runs failed at 27.4), a branch to
  one of seven host-written profiles, or a halt while the host writes the profile. The first compiles only with the
  timing checks off, the second is raw words, and sending at a measured rate is untested. Only PROF follows an arbitrary
  rate with no host between about 16 and 28 cycles a bit (1.4 to 2.5 Mbaud).
- **Standalone boot: not in this chip, unless verification wants it.** It is the cheapest complete block and shows no
  slack cost in placement, but it has no layout. It needs a loader model, co-sim, FPGA and proof work, and answers to
  nine gaps in §6 (the prototype has a working reading for each). The demo board's MCU can do the same job, once the
  host software is ported to it. One gap is a safety one: a corrupt image can set GPIO override, and the pins stay driven
  after its CRC fails. Holding the override off until the CRC passes fixes that. The block could also merge switched off
  (plan §8).
- **To update if these stand:** chip-spec §1 to §5, `demo.md` row 14, `info.md`, and bus-fuzzer §2 and §5.
  `REPORT_DIV`'s default of 434 is 115200 baud at 50 MHz; at 40 MHz it is 347.

**Timing margin on the slowest path** (12-26). With CODEC and debug on, every routed layout's worst path starts at
engine 0's prefetch bits `pf_li` or `pf_pi`. The gate is +1.00 ns, slow corner, 25 ns:

| Routed layout | Worst setup, ns | With `pf_li` and `pf_pi` cut: the most a fix there can win |
|---|---|---|
| 12-22 trial (run 51169394083) | +2.27 | +3.39 |
| #232 | +1.46 | +2.19 |
| #233 (LibreLane 3.1.0) | +1.22 | +2.25 |
| #235 (3.1.0, the detector fix) | +4.07 | +4.22 |

- **A layout repeats.** Of 279 CI layouts since 12-02, 255 could be matched to their code and settings: 77 combinations.
  36 of them ran more than once (214 layouts), and none gave two setup results.
  So #235's +4.07 ns stays while its hardware files do.
- **A change to the logic or the flow usually redraws it.** #235's two-line fix is not on this path, and setup moved by
  2.86 ns. One layout can't prove or disprove a timing fix.
- **The fix, parked** (44ff94b on `devops/par-timing`). Synthesis merges the two "copies" `pf_li` and `pf_pi` with
  `pf` in spite of `(* keep *)`. A kept module makes them real, with 10 more flops. It also takes the lane lookup off
  the FIFO data path. Proven equivalent; RTL tests, co-sim and `formal/` pass. Not routed.
- **Its gain is an estimate:** +1.1 ns on average (four pairs, +0.2 to +1.6), or +0.7 without the fitted wire factor. It
  costs 0.4 points of utilisation. Taking it now would swap a known +4.07 ns for a new draw near +3.5 ns.
- **The chance that a later change lands under +1.00 ns with this start:** about 10 % without the fix (5 to 25 %) and 1 to 3 %
  with it. An estimate from few points. None of 48 distinct routed results since 12-04 was under the gate.
- **When to use it:** a layout meant for `main` is under +1.00 ns and starts at `pf_li` or `pf_pi`. First re-time that
  layout with those flops cut. At +1.00 ns or more, add 44ff94b and run one layout; below that it can't be enough on
  that placement. Also add it from the start to a hardware change that has time for only one layout before the
  submission.
- **Beyond it:** the routed worst paths have 33 to 41 logic cells, 56 to 74 with buffers and inverters, and isa §4.0
  and §4.1 put the pin decision in the start cycle. The lane lookup can be restructured without changing a cycle: work
  out all four lanes' lines from the tables, then let `pf_li` pick. Estimate: 0 to +1.5 ns, 2 to 3K µm², no flops. Not
  built.
- **The clock tree gets a 7th level above 448 clusters** of at most 8 flops, about 130 more buffers. The chip has 3,575
  flops, and 3,585 always exceed it. 3,575 did in 2 of 4 runs of one variant, so any new block is likely to.

**The netlist equals the RTL, proven** (`flow/netlist_equiv.py`, the `netlist_equiv` job after every gds). It held on
eight layouts, runs 52220258752 (`main` at 722dda4), 52179684070, 51870721979, 52141911686, 51169394083, 50965897971, 47279881406 and 47084970940, each
against its own `src/`. The job reports and doesn't gate until it has passed a few layouts on CI. Yosys reads both sides, ABC proves
them equal. The netlist is the final routed one, with the PDK's Liberty functions for its cells; `src/` is read without
`TECH_CELLS`, as simulation and `formal/` read it.

| | |
|---|---|
| Proven (numbers of run 52179684070) | from any pair of matched states and for every input: the same 24 output bits, the same 312 SRAM input pins, and for each of the 3,575 flops the same clock, the same reset and the same next value. `rst_n` low puts every flop of both sides in its reset value, whatever the state before, which is a matched state. So they stay equal from the first reset on. No logic gate sits in any clock or reset path |
| Flops that aren't one RTL bit | synthesis made `u_spi.phase` one-hot (2 bits to 4 flops), and holds 110 bits that reset to 1 inverted. 22 RTL bits have no flop: 10 are constant, and 12 always equal another bit (in each engine, 3 of `pf` are `pf_pi` and `pf_li`, 2 of the CRC's `sub` are `pf_pi`, and `cand_stop` is `cand_lvl`). The proof covers each of these too |
| Not trusted | which flop is which bit. Names and simulation guess it, and a wrong guess fails the proof |
| Assumed | Yosys, its slang reader, ABC and this script. Yosys's `flatten`, `memory_map` and `techmap` run in synthesis too, so a bug there could hide. The Liberty functions: checked by hand on 12-28 against the PDK's Verilog views for the 38 cell types used, 0 differences. That both SRAMs return the same data for the same inputs. `src/` means what synthesis reads, so a wrong sensitivity list is not seen. Timing is STA's; LVS ties the layout to the powered copy of this netlist |
| Can it fail | each run also damages the netlist in 12 ways (a wrong gate, an inverted net, a lost reset, a gated one, swapped SRAM address pins, a bit that goes wrong in one state of 2³²) and fails unless every copy is refused (they reuse the undamaged netlist's flop match) |

## 10. Open

| Item | Decide by |
|---|---|
| Area, congestion and IR drop with full logic: **closed.** Two engines fit at 55% with IR drop 6.6 mV (D9, decisions 12-02), and the whole chip with the fuzz unit routes at 60.8% with 0 DRC/LVS (#100) | done |
| TT demo-board facts | §8 |
| Sign-off clock: **40 MHz, decided 11-11.** One engine missed 50 MHz by 2.76 ns at the slow corner (#36); two engines with FIFOs pass 40 MHz with ~0.5 ns to spare. The clock comes from the board, so this changes no silicon and no cycle counts; protocol rates scale by 0.8 (chip-spec §5). | decided |
