# Learning bus fuzzer ("AFL for wires")

Status: built and on the chip (`src/fuzz.v`, §7). The design is from 2026-11-05. Owner: devOps role. The FZ ops' semantics and cycle costs (§3) are
program-visible, so changes to them need the verification role's OK.
- Storage is on SRAM column 2, and the fingerprint has its own CRC unit.
- Hang inputs are saved and pinned at the abort; costs are totals; determinism rules are added.
- 2026-11-11: the stage 1 model exists (`toolchain/emu/fuzz/`, §6). Its `FuzzUnit` is the golden
  model for the RTL. The model changed the LFSR to 32 bits, with 16 steps per draw (§3.2), and
  fixed the readings in §3.2.
- 2026-12-11: round 4 of the seed pick keeps one of the last 4 new saves (the ring, §3.2), not its
  drawn slot: about 2× faster to every planted finding (§7.3).
- 2026-12-22: §8 tests the learning claim on 12 devices written by someone who had not seen the
  fuzzer. "Learning beats both baselines" does not hold. It beats feedback off, but not blind random (§8.6).
- 2026-12-26: §9 fixes the test of a variant that mixes in random messages, before any run. Model only.
- 2026-12-26: §9.7 has the result. The variant is not built: on two of 16 unseen devices it was more than 2
  times slower than blind random. In the model, it beat feedback off and blind random on 10 of the 16. §8's
  result stands for the chip.
- 2026-12-28: §10 shows, in the model, that the fuzzer wins on timing-only devices because it sees response time, and that a
  slower device hides the hint.

## 1. Idea

Send slightly changed messages to a device and fingerprint how it responds. Keep only the
messages that produced a fingerprint never seen before, and mutate those next. This is
**corpus distillation**: the corpus only ever holds inputs that reached new behaviour. Over
many iterations the saved messages climb into behaviour random guessing almost never reaches,
such as multi-step unlock sequences, hidden registers, or commands that hang the device.

- **Driver.** Engine 0, in the controller role, sends the mutated payload. The protocol
  description supplies legal framing, so mutations reach the device's logic instead of being
  rejected as noise.
- **Observer.** Engine 0's own followed steps (the device's replies) feed the fingerprint:
  reply data, ACK/NACK bits, response latency, timeouts and timing-window violations. Timing
  goes in too, as a power-of-two bucket (§3). Engine 1 may monitor and log at the same time, but its events don't
  enter the fingerprint in v1.
- **Either side.** In the target role, engine 0 impersonates a device and mutates its own
  replies, to fuzz a host's driver code.

## 2. Blocks (one fuzz unit, attached to engine 0)

Requirements: `MEM2_MODE = 0` (column 2 belongs to the fuzz unit), and a completed bitmap clear
(FZ_STATUS.ready). Every `FZ` sits in a role block for one party (`R3-fz`).

| Block | Size | Behaviour |
|---|---|---|
| Corpus | 32 slots × 32 B in SRAM, plus per-slot metadata in flops (6-bit length, 4-bit energy, pinned bit) | the saved interesting messages. A pinned slot (a hang input) is never evicted. |
| Seed picker | – | Energy-weighted rejection sampling: draw a slot, keep it with probability `energy/16`, at most 4 rounds. The 4th round keeps one of the last 4 new saves (the ring, §3.2), or its drawn slot if that ring entry is empty. Bounded cost. |
| LFSR | 32-bit Galois, poly `0x80200003`, 16 steps per draw | the only randomness, seeded by the host (16-bit LFSR_SEED, loaded as `{seed, ~seed}`), so a run is reproducible |
| Mutator | – | Applied while the seed is copied into staging: at most one structural op (DELETE, DUP, or SPLICE = a tail from another slot), then 1–4 point ops (FLIP one bit, INTERESTING 0x00 0x01 0x7F 0x80 0xFF, ADD ±1..4, random byte). Positions only where the host's per-byte mask (32 bits) allows. |
| Staging | 32 B, flops | an exact copy of what was sent; `XFER src=FZ` reads it byte by byte |
| Fingerprint | its **own** CRC-16 (CCITT poly, init 0xFFFF), 8 bits per cycle. It's fed by a 4-entry data-token queue and an 11-bit per-iteration **event mask** | it doesn't use the engine's CRC unit, so program `CRC FEED`s never collide with tokens |
| Coverage bitmap | 4096 bits in SRAM (host-set 1K–4K; the first design had 8192, §7.2 #1) | indexed by `fingerprint mod size`, test-and-set |
| Findings log | 2 entries × 32 bits, plus FINDINGS_COUNT | kind (new / hang / hang not saved), slot, iteration. Each finding raises the IRQ, and the host reads it out, so 2 entries are enough (REPORT, which would print it, isn't built in v1). |

### 2.1 Storage

**Column 2** is one `RM_IHPSG13_1P_512x32_c2_bm_bist` (2 KB, one access per cycle, read data
one cycle later). Its layout passed precheck and the GL test on 6x4 (run 41994812789).

| Region | Size | Notes |
|---|---|---|
| Corpus | 32 × 32 B = 1 KB | 8 words per slot |
| Bitmap | 4096 bits = 512 B | lost fingerprints ≈ n/2m (n = distinct behaviours, m = bitmap bits): ~1.2% at n = 100 |

Why 32 slots: the metadata and the lowest-energy comparator tree are flops and grow with the
slot count. 32 matches the model, where the learning experiments run.

Flops outside the macro: staging 256, metadata 352, mask 32, findings 64, the token queue 32,
the event mask 11, the ring 24 (§3.2), plus the LFSR, fingerprint and pointers. That is
**≈ 825 flops**, ~95K µm² with logic (architecture §9). The RTL keeps staging and the metadata in
column 2 instead (§7.2 #2, #3; its area is in §7.1).

**Setup by the host:**
- FZ_CTRL.clear wipes the bitmap. It takes 256 cycles and is required after power-up, since
  SRAM wakes up random.
- Write seed slots into column 2 and set their SLOT_META.
- Set FZ_LEN, FZ_MODE, MASK and LFSR_SEED.
- A slot with length 0 is empty. Copying a seed (or a SPLICE tail) reads 0x00 past the source
  slot's length, so garbage SRAM never reaches the wire.

## 3. Instructions (opcode `FZ = 14`, sub-op in `sub`)

Costs are **totals** in engine cycles (they include the instruction's own `U`). They are fixed,
whatever the outcome, so the compiler counts them as untimed cycles; the hardware pads every op
to its cost.

| Sub-op | Behaviour | Cycles |
|---|---|---|
| `fz.next rd` | Pick a slot, mutate it into staging, rewind the staging read pointer, reset the fingerprint, arm token capture. `rd := length`. | `FZ_NEXT_CYCLES = 48` |
| `fz.tok ra` | Queue `ra[7:0]` as a token | 2 |
| `fz.end rd` | Drain the token queue, finish the fingerprint, test-and-set its bitmap bit. **New:** copy staging into an empty slot (lowest index) or the lowest-energy unpinned slot (lowest index on ties) at energy 15, log a finding, raise the IRQ. **Not new:** decrement the parent's energy (floor 1). `rd := new`. Disarms capture. | `FZ_END_CYCLES = 40` |
| (fatal abort while armed) | Save staging into a slot (same pick rule) and pin it, log a hang finding ("not saved" if every slot is pinned), disarm. A **bus exit is not a hang**: capture stays armed, and the program runs `fz.end` (a one-party FZ block may come before the COND at `abort_pc`). | adds `FZ_HANG_CYCLES = 12` to a fatal abort |

### 3.1 Cycle budgets (worst case, stages in sequence)

| `fz.next` stage | Cycles |
|---|---|
| Seed pick, up to 4 rounds (energy in flops) | 4 |
| Copy the seed into staging (8 words + latency) | 9 |
| SPLICE: second slot tail | 10 |
| DELETE/DUP shift | 1 |
| 1–4 point ops | 4 |
| Rewind, reset fingerprint, arm, `rd` | 1 |
| **Total (budget 48)** | **29** |

| `fz.end` stage | Cycles |
|---|---|
| Drain ≤ 4 tokens, fold the 2 event-mask bytes, finish | 7 |
| Bitmap test-and-set | 3 |
| Pick a slot | 2 |
| Write staging (8 words) | 8 |
| Metadata, findings, IRQ | 1 |
| Disarm, `rd` | 1 |
| **Total (budget 40)** | **22** |

RTL requirements:
- the lowest-energy pick uses a comparator tree (a sequential scan of 32 slots blows the budget);
- a masked point-op position makes that op a no-op (bounded time).

**Length modes** (set by the host):
- `fixed` (default): every message is FZ_LEN bytes. The structural ops keep the length:
  DELETE shifts left and appends 0x00, DUP repeats a byte and drops the last, SPLICE keeps the
  position.
- `wire`: `src=FZ` returns the length first, then the bytes. The description sends it as a
  count field with `XFER dst=rN`, so every role learns the count from the wire and may loop on
  it. Lengths stay within 1–32.
- Messages that end with a STOP or CS rise use the bus-event exits (`isa.md` §4.7). `CHOICE`
  stays reserved.

**Auto-tokens.** While armed, engine 0's completed steps queue data tokens, at most 2 per step:
XFER bytes first, then COND latency.
- If the queue overflows, the token is dropped and `FZ_STATUS.token_lost` is set. The model has
  no queue and never loses a token (§3.2).
- Every event kind raised during the iteration (`isa.md` §7, bus exits included) sets its bit
  in the event mask. `fz.end` folds the mask in as 2 bytes, so *which* things went wrong counts,
  and *when* doesn't.
- `bucket(m) = min(15, floor(log2(m + 1)))`: a wait looks new only when it crosses a power of two.
  On a long wait that hides jitter and small hints alike. Jitter on a short wait, or across an edge,
  still looks new (§10).

| Step | Tokens |
|---|---|
| Followed XFER | per followed data line (isa §4.6): `value[7:0]`, then `value[15:8]` if `n > 8`; on a duplex lane, the `n` bits of the line it follows (data's, data2's, or both for MON) |
| Followed COND (response latency) | `0x40 + bucket(m)` |

**Draw sequence (normative; the model and RTL match it draw for draw).** A *draw* steps the LFSR
16 times (in RTL, one fixed XOR network per cycle) and uses the new state's low 16 bits `d`. `pos(d) = ((d & 0xFF) · len) >> 8`, where `len` is the
message length.

| Step | Draws |
|---|---|
| 1. Seed pick, up to 4 rounds | draw → `slot = d & 31`; draw → keep if `(d & 15) < energy[slot]` (an empty slot has energy 0). Round 4 takes only its slot draw (no keep draw) and keeps ring entry `(d >> 5) & 3` (0 is the newest save) if it holds a slot, else `slot`. An empty slot gives an all-zero message of FZ_LEN. |
| 2. Structural op | draw → `d & 3`: 0 none, 1 DELETE, 2 DUP, 3 SPLICE. DELETE/DUP: draw → `pos(d)`. SPLICE: draw → donor `slot = d & 31`, draw → cut `pos(d)` |
| 3. Point-op count | draw → `(d & 3) + 1` |
| 4. Each point op | draw → type `d & 3` (0 FLIP, 1 INTERESTING, 2 ADD, 3 random byte); draw → `pos(d)`; draw → operand (FLIP: bit `d & 7`; INTERESTING: `{00,01,7F,80,FF,00,FF,01}[d & 7]`; ADD: `±((d & 3) + 1)`, minus if bit 2; random: `d & 0xFF`). A masked position makes the op a no-op, with its draws still consumed. |

### 3.2 Readings fixed by the model (2026-11-11)

| Topic | Reading |
|---|---|
| LFSR width | **32 bits, not 16.** At 16 bits, each iteration's mutation is fixed by the LFSR state at `fz.next`, and the draw stream repeats every 65 535 draws. After ~5K iterations the unit replays the same ~5 200 mutations (5 236 distinct start states in 100K iterations), so a 3-byte unlock was found in 1 of 5 seeds in 100K. At 32 bits, 5 of 5 in 30K. Cost: +16 flops. The polynomial is maximal-length: a state repeats only after 2³² − 1 steps (`toolchain/tests/test_fuzz_unit.py`), and after as many draws, since 16 shares no factor with that. |
| Steps per draw | **16, not 1.** One Galois step only shifts the state, so with one step `d & 3`, `pos` and the operand of a point op are almost the same bits: a random byte could reach only 256 of the 1 024 (position, value) pairs at length 4, and the keep draw was a function of the slot draw. |
| Seed | LFSR_SEED stays 16 bits; the unit loads `{seed, ~seed}`. A seed of 0 is invalid. |
| Energy decay | Only a slot with energy > 1 loses energy. An empty slot stays at 0. |
| Mask, structural ops | DELETE, DUP and SPLICE are no-ops unless the mask allows every byte from their position to the end of the message, so a masked byte never changes. Their draws are still consumed. |
| Wire mode | DELETE on a 1-byte message is a no-op. DUP on a 32-byte message drops the last byte. SPLICE sets the length to `max(1, cut, donor length)`. A picked empty slot gives FZ_LEN zero bytes. |
| Fingerprint | It covers the tokens after `fz.next` (not the reset prefix), then the event mask, low byte (kinds 0–7) first. The bitmap index is its low bits. |
| COND latency `m` | `tb` after the step minus `tb` before it; on a timeout without ABORT, `0xFFFF` (bucket 15). |
| Hang | The slot is saved pinned at **energy 1**: a mutated hang input mostly hangs again, and at energy 15 hang inputs would crowd out the rest of the corpus. `fz.end` while disarmed does nothing (`rd := 0`). |
| New, but every slot pinned | The finding is logged as new with no slot. |
| Findings log | It keeps the 2 newest entries; FINDINGS_COUNT counts every finding. |
| Token queue | The model feeds tokens in order and has no queue, so it never sets `token_lost`. No program sets it in the RTL either: its 4-entry queue drains one a cycle, so at most 3 tokens wait at once (isa §4.6; `test/test_fuzz.py` asserts it). |

**The ring (2026-12-11).** Once energies reach their floor of 1, which takes about 1K iterations,
round 4 decides most picks, and a drawn slot is often empty or stale. Round 4 keeps a recent new
save instead. The ring holds the slots of the last 4 new saves, newest first, each entry a slot or
empty. Its invariant: an entry names a slot whose content `fz.end` saved as new.

| Event | The ring |
|---|---|
| `fz.end`, new, saved into slot `s` | `s` becomes entry 0; the others move down one and entry 3 drops out. An entry that already names `s` stays, so `s` can appear twice: it still holds a new save |
| A hang saved into slot `s` | every entry naming `s` empties: a hang input is pinned at energy 1 and never in the ring |
| FZ_CTRL.clear, or a SLOT_META key write that takes effect | every entry empties: the ring holds only saves the unit made since the host last set the corpus |
| Anything else | no change: FZ_CTRL bit 1, energy decay, a new finding or hang with no slot, a SLOT_META write that is dropped (busy, MEM2_MODE 1), raw column 2 writes (§7.2 #14) |

The model keeps the ring as a list and the RTL as a 4-entry shift register (24 flops at 32 slots).

## 4. Iteration

```
loop:  reset prefix                      ; device to a known state (steps, or RAW on a reset pin in only(ctrl))
       only(ctrl): fz.next r0            ; mutate a seed into staging
       ... transaction, xfer src=fz ...  ; owned steps send the staged bytes; followed steps tokenize the reply
       only(ctrl): fz.end r1
       br loop
```

## 5. Known limits

- **Stateful devices.** A device that remembers earlier messages makes fingerprints
  nondeterministic unless every iteration starts with a reset prefix.
- **Saturation.** The bitmap fills and slots get evicted (pinned ones never). The host or a
  standalone run reads out, clears and reseeds.
- **Slow devices hide timing hints.** The latency token is a power-of-two bucket. With 10 to 20 µs, or
  100 to 200 µs, added to every answer, the fuzzer beat blind random on none of six timing-only devices
  (§10). A followed `HOLD` before the wait brings the hint back if the device answers steadily and never
  in under half the `HOLD`.
- **Single messages.** Each input is one message. Sequences need larger slots (stretch).
- **Where on-chip pays off.** On slow buses (UART, I2C) a host-driven loop is almost as fast.
  On-chip wins on fast buses and **standalone** runs, which we decided to support.

## 6. Build stages

1. **Model:** `toolchain/emu/fuzz/` plus the `FZ` ops, against emulated devices with planted
   hidden behaviour. Measure learning against a no-feedback baseline. Done for the unit and the
   devices (results below), and for the `FZ` ops in the engine and the compiler (#57).
2. **Host-driven:** the same algorithm with the host doing the scheduling, on the Basys 3. This
   is the fallback if stage 3 is cut (`chip-spec.md` §4). Not needed: stage 3 is on the chip.
3. **RTL:** the fuzz unit in Verilog, diffed draw-for-draw against the model. Done (§7).

### 6.1 Stage 1 results (2026-11-11)

These ran the pick of the time, whose round 4 kept its drawn slot; §7.3 has the current one.

**Setup** (`toolchain/emu/fuzz/`):
- **Devices** (`devices.py`): each is one description, run on the engine model. Engine 0 is the
  fuzzer (`ctrl`) and engine 1 is the device (`dev`). The bus is SPI with a ready line: per
  message byte, the controller clocks the byte out, the device toggles RDY (a bounded COND with
  ABORT on the controller), and the controller clocks the reply in.
- **Iteration:** every iteration runs on a fresh `System`, which is the reset prefix. The TX FIFO
  stands in for `src=FZ`; `onchip.py` runs the same devices with the FZ ops. The tokens are derived
  from engine 0's trace by the §3 auto-token rules (the host-driven loop of stage 2). The
  observation is cached per device state path and matched rule bytes, and a test checks the cache
  against fresh runs. The tokens are identical with a 2% clock difference and phase offsets.
- **Run:** messages are 4 bytes, and the corpus starts as one all-zero seed. A run is 30K
  iterations, ~0.8 s of chip time at ~1 300 cycles each. The bitmap was 8K bits then; the chip's
  configuration (4K) is in §7.3.
- **Seeds:** `0xACE1, 0x5EED, 0x1D2C, 0xBEEF, 0x7A3B`.
- **Baseline:** the same unit with feedback off. The bitmap still records, so coverage can be
  measured, but nothing is saved and no energy changes: only the seed is mutated.
- **Rerun:** `cd toolchain && python -m emu.fuzz` (~80 s). The asserting test runs with
  `FUZZ_LONG=1 pytest tests/test_fuzz_campaign.py`.

| Device | Planted behaviour | Partial feedback |
|---|---|---|
| unlock | key `A5 3C 7E` unlocks a hidden reply | in the reply (the state) |
| leak | the same key; the reply is 0 until unlocked | in the RDY latency only (the device is slower per matched byte) |
| hang | `5A` then `C3`: the device stops raising RDY, so the controller times out and aborts | the reply after `5A` |
| magic | `4B 1D` gives a hidden reply | none: the control |

Each cell is the iteration at which the planted behaviour was first reached (– means not
within 30K), then the distinct fingerprints at the end.

| Device | 0x1d2c | 0x5eed | 0x7a3b | 0xace1 | 0xbeef | Found |
|---|---|---|---|---|---|---|
| unlock, learning | 16005 / 29 | 17016 / 28 | 7063 / 28 | 9246 / 30 | 26858 / 31 | 5/5 |
| unlock, baseline | – / 5 | – / 5 | – / 5 | – / 5 | – / 5 | 0/5 |
| leak, learning | 16005 / 29 | 17016 / 28 | 7063 / 28 | 9246 / 30 | 26858 / 31 | 5/5 |
| leak, baseline | – / 5 | – / 5 | – / 5 | – / 5 | – / 5 | 0/5 |
| hang, learning | 631 / 16 | 2014 / 15 | 5947 / 15 | 3174 / 15 | 5187 / 14 | 5/5 |
| hang, baseline | – / 5 | – / 5 | – / 6 | – / 5 | – / 5 | 0/5 |
| magic, learning | – / 1 | – / 1 | – / 1 | – / 1 | – / 1 | 0/5 |
| magic, baseline | – / 1 | – / 1 | – / 1 | – / 1 | – / 1 | 0/5 |

- **Learning beats the baseline:** on every device with partial feedback, in every seed. Coverage
  is ~3–6× the baseline's, and the baseline never reaches a planted behaviour.
- **leak equals unlock, run for run.** The RDY latency splits the inputs exactly as the reply
  does, so timing feedback is enough on this device, which answers a byte that matches
  nothing in 0.9 µs. With 10 to 20 µs added to every answer, the fuzzer found leak in 0 of 40 runs (§10).
- **magic:** neither finds it. Learning needs partial feedback; a 16-bit magic value with none
  is ~1 in 10⁷ per iteration either way.
- **The 16-bit LFSR** of the earlier draft, same setup: unlock 1/5 and hang 4/5 in 100K
  iterations, with coverage frozen after ~20K. This is why the LFSR is now 32 bits (§3.2).

## 7. Stage 3: the RTL, as built (2026-12-03)

`src/fuzz.v`, attached to engine 0, behind the parameter `FUZZ` in `project.v` (0: FZ ops only take
their cycles, isa §4.6). Storage is in column 2 (`SRAM_STORE = 1`, the only value that builds: the
flop-storage path, `SRAM_STORE = 0`, was removed on 12-16), with 32 slots.

### 7.1 Fit and checks
| Item | Result |
|---|---|
| gds, full chip with the unit (two engines, capture) | passes: slow corner +2.75 ns, fast hold +0.082 ns, 60.2% utilisation, 0 DRC/LVS (GitHub run 47084970940) |
| What made room | the engines slimmed by 22.1K µm² with no observable change (8 steps proven equivalent); the unit shrunk by ~2K; `take_late` taken from the latched step fields (a false path off the start cycle) |
| Unit area | ~53K µm² at synthesis (406 flops), of which the ring (§3.2) is ~2.7K and 24 flops; storage in flops instead (`SRAM_STORE = 0`, since removed) was ~112K (Yosys, 12-11) |
| Against the model | `test_fuzz.py`: draw for draw against `emu/fuzz/unit.py` (campaign with every mutation op and hangs, pinned, burst, wire, send; duplex tokens both ways and bus exits; a forced `token_lost`; fz.next right after a hang, on the tightest legal path and two illegal ones; FZ_CTRL bit 1's cycles; the ring's rules, each shown on the model to change the run if broken); `make FZ_SLOTS=16` runs it at 16 slots |
| Gate level | `test_fuzz_gl.py`: clear, status and a 16-iteration campaign, FZ_CTRL bit 1 and the findings it clears, SLOT_META in MEM2_MODE 1, STAGE_DATA and FINDING reads refused while the unit holds column 2; host port and pins only, against the model |
| Learning at fewer slots (model, 5 seeds, 30K iterations) | unlock found 5/5 at 32, 16 and 8 slots with the ring (4/5 at 16 and 8 before it); the baseline 0/5 at every size |

### 7.2 Departures from §2–§3 (for verification to confirm or change)
| # | Spec | This RTL |
|---|---|---|
| 1 | Bitmap 8192 bits, host-set 1K–8K (bus-fuzzer §2) | at most 4096 with 32 slots: FZ_MODE size 3 reads back 3 and acts as 4K. 16 slots keep 8K. The model does the same (`bitmap_max()`), and its `FuzzConfig` defaults to 4K |
| 2 | Corpus 32 × 32 B; staging in flops, copied into a slot on a save | 33 column 2 buffers. A slot's data is in buffer `phys[k]` (LP map), and a save swaps the slot's buffer with staging's: no copy. After FZ_CTRL.clear, slot k is buffer k; after saves the host must follow the map |
| 3 | Slot metadata in flops; lowest-energy pick by a comparator tree (§3.1) | metadata in column 2: K, one byte per slot `{nonempty, pinned, energy}`, and LP, a half-word `{phys, length}`. The victim is a scan of the 8 K words, rerun after every metadata change and held in flops |
| 4 | `src = FZ` reads staging | staging is in column 2; a 2-byte prefetch (F, B) refilled from column 2 serves one byte every 2 cycles (`test_fuzz_burst`) |
| 5 | Findings log: the 2 newest entries | a 2-entry ring in column 2: FINDING[k] holds the entries numbered k mod 2, and FINDINGS_COUNT says which is newer. Entry: kind [25:24] (1 new, 2 hang, 3 not saved), slot [21:16] (0x3F none), iteration [15:0] (16 bits) |
| 6 | FZ_CTRL.clear wipes the bitmap, 256 cycles | it also sets K and FL to 0 and LP to the identity map: 154 cycles. SLOT_META writes come after it. Until the next fz.next, `src = FZ` reads 0, as from the model's fresh unit (`test_fuzz_read_before_next`). It disarms the unit (#15) |
| 7 | SLOT_META RW while stopped | write-only (reads 0); metadata reads go to column 2 raw. A write while the unit is busy, or in MEM2_MODE 1, is dropped (`test_fuzz_gl_slot_meta_mode1`) |
| 8 | LFSR_SEED is a 16-bit register | each byte write loads its half of `{seed, ~seed}` straight into the LFSR; a read returns the LFSR's top half |
| 9 | Copying reads 0x00 past a slot's length | yes; the bytes past it in column 2 are not zeroed |
| 10 | A hang save fits FZ_HANG_CYCLES | the unit is idle 18 cycles after the abort, while abort_pc's first instruction starts at 15–16. Nothing can observe the 2–3 cycles: `T5-abort` puts a timed step before any FZ op, and a refill takes the port first |
| 11 | No multipliers (architecture §9) | met: `pos(d)` is six conditional shifted adds, equal to the 8 × 6 multiply on all 256 × 64 inputs |
| 12 | "raises the IRQ" | bit 2 of the global IRQ register (W1C), ORed onto the IRQ pin |
| 13 | Column 2 host access when idle | also refused while the unit is on and engine 0 runs (the prefetch may take the port); FZ_STATUS bit 3 shows `armed` |
| 14 | Setup through SLOT_META | raw column 2 writes to K or LP don't rescan the victim: metadata goes through SLOT_META |
| 15 | FZ_CTRL bit 1 resets the unit | once no op is in flight, it clears FINDINGS_COUNT, the iteration count, `token_lost`, `armed` and the IRQ, then writes the findings ring's 2 words 0 (decided by verification on #100). Busy 3 cycles from the write: a `src = FZ` refill goes first, and an FZ op that arrives waits up to 2 cycles (`test_fuzz_reset_cost`, `test_fuzz_gl_reset_finding`), so write it with engine 0 stopped and FZ_STATUS.busy 0. It doesn't reload the LFSR (write LFSR_SEED). The unit is armed only while it is on (decisions 12-11): bit 0 and MEM2_MODE 1 disarm it too, from the write, and turning it back on doesn't re-arm it; only `fz.next` does. FZ_STATUS.armed and engine 0's `FZ_HANG_CYCLES` follow (`test_fuzz_armed_only_while_on`) |
| 16 | §3.1 stage budgets (fz.next 29, fz.end 22) | the stages run serially on one port: fz.next takes up to 47 of its 48 cycles, fz.end up to 24 of 40, proven from every idle state (`formal/fuzz_budget`, 12-10) |
| 17 | FZ ops take fixed cycles | still true for the program. An fz.next or fz.end that arrives while the unit is busy waits inside the unit; that happens only right after a hang, or in an FZ_CTRL bit 1 reset's writes (#15). The tightest legal path (`test_fuzz_next_after_hang_legal`, compiled with every rule: at abort_pc a COND START the fuzzer does, 2 cycles, then fz.next's ROLE_IF, then the slowest fz.next, then `src = FZ` XFERs): the hang's save is done 2 or 3 cycles (by abort parity) before fz.next's command, and fz.next keeps its 48 cycles, rd and bytes, as the model. With the save slowed on a scratch copy, the test still passes at +2 (0 to spare), fails at +3 (fz.next waits, one parity) and at +4 (both; the unit is idle only at s + 49). Illegal paths (`test_fuzz_next_after_hang`): with fz.next's ROLE_IF first, 0–1 to spare; an fz.next at abort_pc itself (a hand-written image) waits up to 2 cycles and ends at s + 49, its rd and src = FZ elements still in time |
| 18 | Bit-masked column 2 writes | byte enables (4 wires, not a 32-bit mask). A bitmap set and an energy decay rewrite their byte from the word just read; a K or LP byte write sets its spare bits [7:6] to 0, which the unit never reads |
| 19 | FINDING and STAGE_DATA are registers | they read column 2 through the host path. A read in a cycle the unit holds the port is refused (decided by verification on #100): it sets `host_err` once that byte has shifted out. FINDING returns 0 (architecture §4, 12-11); STAGE_DATA returns the host path's previous column 2 word. A read-ahead that loses sets nothing. The host clears host_err and retries (`test_fuzz_gl_read_busy`). A STAGE_DATA read during fz.next may see the message mid-mutation |

Measured cycles, from an op's start cycle (the budget is when its successor starts):
- **fz.next:** rd lands at s+32 and the unit is idle at s+47 on the slowest path (4 pick rounds, a SPLICE that splits a word, 4 active point ops; `test_fuzz_burst`). Budget 48.
- **fz.end:** the unit is idle by s+23 in the campaigns; s+24 at worst (`formal/fuzz_budget`: a save with two tokens still queued). Budget 40.
- **Proven** (`formal/fuzz_budget`, 12-10; rerun with the ring 12-11, the ring's state free too): from any idle state, any corpus and any LFSR, fz.next's rd by s+32 and idle by s+47, fz.end's rd by s+9 and idle by s+24. A hang's save is idle by abort+18 in every state.
- **Hang:** idle at abort+18.

### 7.3 Learning at the chip's configuration (2026-12-04, ring 2026-12-11)

The Dec 15 gate's model condition, rerun at what the chip builds: **32 slots and a 4096-bit
bitmap** (§7.2 #1; `FuzzConfig`'s default now), with the ring (§3.2). Otherwise as §6.1: 5 seeds,
30K iterations, `cd toolchain && python -m emu.fuzz` (80 s).

| Device | 0x1d2c | 0x5eed | 0x7a3b | 0xace1 | 0xbeef | Found |
|---|---|---|---|---|---|---|
| unlock, learning | 3309 / 28 | 13750 / 31 | 732 / 29 | 11713 / 31 | 4442 / 30 | 5/5 |
| unlock, baseline | – / 5 | – / 5 | – / 5 | – / 5 | – / 5 | 0/5 |
| leak, learning | 3309 / 28 | 13750 / 31 | 732 / 29 | 11713 / 31 | 4442 / 30 | 5/5 |
| leak, baseline | – / 5 | – / 5 | – / 5 | – / 5 | – / 5 | 0/5 |
| hang, learning | 1274 / 15 | 1681 / 16 | 3393 / 16 | 3181 / 15 | 1810 / 16 | 5/5 |
| hang, baseline | – / 5 | – / 5 | – / 6 | – / 5 | – / 5 | 0/5 |
| magic, learning | – / 1 | – / 1 | – / 1 | – / 1 | – / 1 | 0/5 |
| magic, baseline | – / 1 | – / 1 | – / 1 | – / 1 | – / 1 | 0/5 |

- **Learning beats the baseline** on every device with partial feedback, in every seed: 5/5
  against 0/5, and ~3–6× the coverage.
- **The ring against the old pick** (§6.1's table, which this one matched cell for cell before
  the ring): median iterations to a find fall from 16005 to 4442 on unlock and leak, and from 3174
  to 1810 on hang. Single seeds can get slower: 0xace1's unlock moves from 9246 to 11713. Five
  seeds are too few for a ratio; the held-out table below has one.
- **4K marks what 8K does.** A rerun with an 8K bitmap gives this table cell for cell, coverage
  included, so no run loses a fingerprint to the smaller bitmap.

**The ring on held-out seeds (measured 2026-12-11, devOps review, model).** LFSR seeds never used
to tune the ring (one of the 400, 0xb7ec, prompted keeping 4 saves rather than 1); the corpus
starts as §6.1's all-zero seed. Cells: the median iterations (or chip
cycles) to the first find, and the ring's median over the old pick's with a 2000-resample
bootstrap 95% interval.

| Device | Iterations, 400 seeds | Ratio | Chip cycles, 200 seeds: ratio |
|---|---|---|---|
| unlock | 14020 → 6405 | 0.457 [0.393, 0.505] | 0.469 [0.397, 0.582] |
| leak | as unlock | as unlock | 0.486 [0.411, 0.614] |
| hang | 4188 → 1726 | 0.412 [0.350, 0.462] | 0.399 [0.322, 0.480] |

- Every seed finds unlock and hang within 100K iterations with either pick. The slowest unlock
  falls from 93537 iterations to 50822.
- Chip cycles are engine 0's, summed to the find, on `emu/fuzz/onchip.py`'s looping image.
  Leak gains less than in iterations: its newer messages wait longer for RDY.

## 8. Does learning help on devices we did not design? (pre-registered 2026-12-22)

§8.1 to §8.5 were committed before any run on the new devices (#208). The results are in §8.6. The code is
`toolchain/emu/fuzz/evaluate.py`, committed with it. The commit that puts this section on `main` is
the timestamp: the plan merges first, and the results in a later PR.

§6.1 and §7.3 compare learning with one baseline, on four devices that the fuzzer's author wrote and
on five seeds. A reader can fairly say that the devices suit the fuzzer. This test answers that.

### 8.1 Hypothesis
On most devices of the kind below, learning reaches the planted state in fewer iterations than
**both** baselines. The null hypothesis, per device and baseline, is that the iterations to the first
find have the same distribution in both arms.

We expect wins where a random message rarely hits and the device shows partial progress. We expect no
win where one byte is enough or nothing shows progress. All fixtures count, whichever kind they are.

### 8.2 Design

| Item | Fixed value |
|---|---|
| Fixtures | 12 `TableDevice`s of 2 to 6 bytes, written by an author who had not seen the fuzzer. The harness's author had not seen the devices when 27fe027 (#208) was committed. The file is used as delivered: `toolchain/emu/fuzz/heldout/devices.json`, SHA-256 `bc4cd9449a8d86ea0535a7c24e106e6af44066460d0433a5f8a7c6eeeb34805b` |
| Arm 1, learning | the chip's configuration: 32 slots, a 4096-bit bitmap, the ring (§3.2), one all-zero start message |
| Arm 2, feedback off | §6.1's baseline: the same mutator on the start message; nothing is saved |
| Arm 3, blind random | every message is independent and uniform over all messages of the device's length. No corpus and no mutator. The bytes come from SHAKE-256, keyed by device and seed. The LFSR is not used: it is linear, so a flaw in it would affect both sides of the comparison |
| Seeds | 20 per arm, the same 20 for every device: `60ea 606c f9af ff4a 9c46 fb29 9a63 fc25 e97b b455 67d1 0e20 1280 e8e4 f746 2de9 0235 51ae 1a28 bd22` (hex). Candidate `i` = 0, 1, 2, ... is the first 2 bytes of SHA-256(`JS-ASIC B3 seed:<i>`), big-endian. The first 20 are kept, skipping 0, repeats and the seeds in the code's `USED`: §7.3's, the fuzz tests' and #139's 200 held-out ones. They were fixed by an author who had not seen the devices, and nothing about the devices can change them |
| Pairs | run `i` of each arm has seed `i`. Learning and feedback off share the LFSR's draws. The random arm shares only the index |
| Budget | 30 000 iterations per run. No early stop, and no added seeds |

### 8.3 Outcome and statistics

| Item | Choice |
|---|---|
| Primary outcome | the iteration at which a message first drives the device into its planted state, by the device's own state table, in every arm alike. A run with no find is right-censored at the budget |
| Test | the exact paired Prentice-Wilcoxon test, two-sided: midranks over both arms' 40 times, a censored time above every find, and all 2²⁰ sign patterns of the 20 paired differences counted. No large-sample approximation |
| Multiple tests | Holm at 5% over one family: every device that runs, against both baselines (24 tests for 12 devices). It needs no independence between devices, which share seeds |
| Effect size | the speed-up: the baseline's mean iterations over learning's, each run counted up to its find or the budget. Its 95% interval is Student's t on the paired log ratio, not adjusted for multiple tests. The decision doesn't use the interval |
| Also reported, not tested | runs that found it (of 20), median iterations, distinct fingerprints, and which arm was first in each pair |
| Harness check | the chance `p` that one random message hits is computed exactly from the state table. The random arm's hits over its 600 000 messages must fit Binomial(600 000, `p`) (two-sided, 0.1% over all devices). If they don't, the run is void. The expected finds, `20·(1 − (1 − p)^30000)`, are printed beside the observed ones |

Checked on synthetic geometric times only: with no effect, the test rejects in 4–5% of samples at the
5% level. At Holm's strictest step it sees a true 4× speed-up about half of the time and a 10× one 97%
of the time, so expect "no difference" on real but modest effects. The interval covers the truth in
93–96% of samples, and in 91% when most runs in both arms are censored.

### 8.4 Decision rule

| Level | Learning wins | Learning loses | No difference |
|---|---|---|---|
| Device against one baseline | adjusted p ≤ 0.05, the ranks favour learning, and the speed-up is above 1 | adjusted p ≤ 0.05 and the ranks favour the baseline | anything else |
| Device | wins against both baselines | loses to either | anything else |

**The claim "learning beats both baselines" holds only if** learning wins on more than half of all
fixtures in the file, and its wins outnumber its losses by an exact two-sided sign test at 5%. For 12
fixtures: 7 wins with no loss, 8 or 9 with at most 1, or 10 with at most 2. Otherwise we write that
it does not hold. The same rule against each baseline alone is reported as a secondary result, and
cannot rescue the claim. "No difference" means that we did not show one, not that the arms are equal.

### 8.5 Exclusions, and what happens afterwards
- **A fixture is excluded only if** its length is outside 2 to 6, a rule's byte is outside 0 to 255, it
  doesn't compile or settle on the model, no message reaches its planted state, or the all-zero start
  message already does. None of these depends on an arm's result. An excluded fixture is named with
  its reason, and counts as not won.
- **No run is excluded.** The runs are deterministic, so anyone can repeat them. If the model fails
  during the runs, the command stops with no verdicts, and the fix is listed below.
- **Reporting:** the whole printed table comes into this section, losses and nulls included, and the
  CSV of every run is committed.
- **Changes after the first commit** (27fe027, in #208) to the rule, the arms or the fuzzer are listed
  here with the reason, and whether results had been seen. All so far are from 12-22, before any arm ran
  on the new devices. The first came before the devices were seen, and the other two after:
  - After a try on the old four: the seeds came from the fixture file's hash, so any edit to that file
    would have drawn new ones. They are now the fixed list in §8.2. In the same change, a model failure
    during the runs stops the command instead of excluding the device.
  - An independent review found that `sensor_register_map_debug_bank` would be excluded for our own
    limit: the generated device program tested every reply in turn, so the compiler ran out of paths.
    A device without delays now stops at the reply it found. What the other devices answer is unchanged.
  - The rule for scoring the author's predictions, below, was added. It has no part in the claim.
- **The author's predictions** (`heldout/PREDICTIONS.md`) don't enter the claim, which §8.4 alone
  decides. We score them by their own rule, learning against blind random: "yes" is right if learning's
  median is below half of random's, and "no" is right otherwise. Each censored run counts as the budget
  before the median is taken, from the CSV and not the printed table. This can only hide a win, so it can
  also make a "no" look right. A device that neither arm ever finds is no evidence, and an excluded one
  isn't scored.
- **Already seen:** the four devices of §6.1, on which the fuzzer was tuned. They may be used to try
  the command, and are not part of the test. We couldn't find the list of §7.3's 400 held-out seeds,
  so `USED` lacks them; the chance that any of our 20 is among them is about 11%.

Run it with `cd toolchain && python -m emu.fuzz.evaluate <fixtures> --csv <runs.csv>`.

### 8.6 Results (2026-12-22, main at c0df5b1)

**Learning does not beat both baselines on most of these devices, so the claim does not hold.** It won 6
of the 12, showed no difference on 5 and lost 1. The rule needed 7 wins with no loss, or 8 with one.

- **Against feedback off** (secondary), learning wins 7 and loses none. That comparison holds: what the
  fuzzer learns from replies and their timing is worth something on devices it was not tuned on. It holds
  by the smallest margin: 7 wins were needed, and one has p = 0.047.
- **Against blind random** (secondary), it wins 6 and loses 1, so that comparison does not hold.
- **The loss** is `silent_vendor_pair_aliased`, which gives no hint before the planted state. Blind random
  found it in all 20 runs, at a median of 1852.5 iterations. Learning found it in 11, at 27645.
- **The author's predictions:** 6 of 11 were right by §8.5's rule, and `bootloader_mass_erase_stop` is no
  evidence. Four of the five misses expected a win where random's median was censored at the budget, so
  the rule could show one only below 15,000 iterations. The fifth is `retired_unlock_honeypot`, where learning won against the prediction.

The runs are in `toolchain/emu/fuzz/heldout/runs.csv` (SHA-256 `222ded94e0728c82a3804cc7fd2ca9cca7dd06d3bd4f663fcd15cdf8c04f8af8`).
This is everything the command printed:

> Fixtures: devices.json, SHA-256 bc4cd9449a8d86ea0535a7c24e106e6af44066460d0433a5f8a7c6eeeb34805b. Budget: 30000 iterations a run.
> Seeds: 0x60ea 0x606c 0xf9af 0xff4a 0x9c46 0xfb29 0x9a63 0xfc25 0xe97b 0xb455 0x67d1 0x0e20 0x1280 0xe8e4 0xf746 0x2de9 0x0235 0x51ae 0x1a28 0xbd22
> 
> Speed-up: the baseline's mean iterations to the find over learning's, each run counted up to the budget; above 1, learning is faster. Its 95% interval is not adjusted for multiple tests; the outcome rests on p, which is (Holm). Pairs: learning first/baseline first/tied.

| Device | Verdict | vs feedback off | speed-up | pairs | p | vs blind random | speed-up | pairs | p |
|---|---|---|---|---|---|---|---|---|---|
| flash_undefined_opcode_hang | **no difference** | no difference | 1.68 [0.75, 3.77] | 7/7/6 | 1 | no difference | 0.47 [0.33, 0.69] | 7/13/0 | 0.33 |
| jedec_unlock_autoselect | **learning wins** | learning wins | 1.38 [1.15, 1.67] | 12/0/8 | 0.0078 | learning wins | 1.38 [1.15, 1.67] | 12/0/8 | 0.0078 |
| sensor_register_map_debug_bank | **learning wins** | learning wins | 13.05 [8.04, 21.20] | 19/1/0 | 8e-05 | learning wins | 18.90 [12.49, 28.61] | 20/0/0 | 4.6e-05 |
| bootloader_mass_erase_stop | **no difference** | no difference | – | 0/0/20 | 1 | no difference | – | 0/0/20 | 1 |
| pin_early_exit_compare | **no difference** | no difference | 1.18 [1.02, 1.38] | 6/0/14 | 0.28 | no difference | 1.18 [1.02, 1.38] | 6/0/14 | 0.28 |
| modem_escape_plus_plus_plus | **learning wins** | learning wins | 44.02 [34.56, 56.07] | 20/0/0 | 4.6e-05 | learning wins | 44.02 [34.56, 56.07] | 20/0/0 | 4.6e-05 |
| fieldbus_frame_graded_status | **learning wins** | learning wins | 1.30 [1.08, 1.55] | 9/0/11 | 0.047 | learning wins | 1.30 [1.08, 1.55] | 9/0/11 | 0.047 |
| battery_command_sum_check | **learning wins** | learning wins | 1.42 [1.13, 1.78] | 11/0/9 | 0.014 | learning wins | 1.47 [1.17, 1.86] | 11/0/9 | 0.014 |
| silent_vendor_pair_aliased | **learning loses** | no difference | 0.82 [0.58, 1.14] | 10/6/4 | 1 | learning loses | 0.10 [0.06, 0.18] | 1/19/0 | 0.00018 |
| silent_constant_time_service_code | **no difference** | no difference | 1.00 [1.00, 1.00] | 1/0/19 | 1 | no difference | 0.81 [0.68, 0.97] | 1/7/12 | 0.16 |
| service_menu_dead_ends | **no difference** | learning wins | 3.94 [2.23, 6.95] | 18/0/2 | 0.00015 | no difference | 2.01 [1.05, 3.86] | 14/5/1 | 0.39 |
| retired_unlock_honeypot | **learning wins** | learning wins | 3.24 [1.56, 6.70] | 17/3/0 | 0.005 | learning wins | 2.43 [1.29, 4.56] | 16/3/1 | 0.003 |

Runs that found the planted state (of 20), the median iterations to it, and the median distinct fingerprints, each as learning / feedback off / blind random. The last three columns check the harness: the blind random arm against its exact expectation.

| Device | Length | Found | Median iterations | Fingerprints | Random: 1 message in | Random: found, expected | Random: hits, expected (p) |
|---|---|---|---|---|---|---|---|
| flash_undefined_opcode_hang | 3 | 20 / 20 / 20 | 74 / 110 / 49.5 | 7 / 7 / 7 | 43 | 20, 20.00 | 13788, 1.384e+04 (0.63) |
| jedec_unlock_autoselect | 3 | 12 / 0 / 0 | 21967 / >30000 / >30000 | 8 / 4 / 5 | 16777216 | 0, 0.04 | 0, 0.03576 (1) |
| sensor_register_map_debug_bank | 3 | 20 / 16 / 12 | 728.5 / 7877 / 18546 | 43 / 30 / 32 | 33288 | 12, 11.88 | 18, 18.02 (1) |
| bootloader_mass_erase_stop | 4 | 0 / 0 / 0 | >30000 / >30000 / >30000 | 6 / 6 / 5 | 4294967296 | 0, 0.00 | 0, 0.0001397 (1) |
| pin_early_exit_compare | 4 | 6 / 0 / 0 | >30000 / >30000 / >30000 | 3.5 / 2 / 2 | 4294967296 | 0, 0.00 | 0, 0.0001397 (1) |
| modem_escape_plus_plus_plus | 6 | 20 / 0 / 0 | 660.5 / >30000 / >30000 | 52 / 7 / 11.5 | 4206628 | 0, 0.14 | 0, 0.1426 (1) |
| fieldbus_frame_graded_status | 3 | 9 / 0 / 0 | >30000 / >30000 / >30000 | 3 / 2 / 2 | 16777216 | 0, 0.04 | 0, 0.03576 (1) |
| battery_command_sum_check | 3 | 11 / 1 / 0 | 22176.5 / >30000 / >30000 | 3 / 2 / 2 | 5592405 | 0, 0.11 | 0, 0.1073 (1) |
| silent_vendor_pair_aliased | 3 | 11 / 16 / 20 | 27645 / 15010.5 / 1852.5 | 2 / 2 / 2 | 2048 | 20, 20.00 | 327, 293 (0.053) |
| silent_constant_time_service_code | 4 | 1 / 1 / 7 | >30000 / >30000 / >30000 | 1 / 1 / 1 | 65536 | 7, 7.35 | 10, 9.155 (0.87) |
| service_menu_dead_ends | 4 | 18 / 0 / 16 | 3075 / >30000 / 14257 | 57 / 13 / 26 | 22017 | 16, 14.88 | 31, 27.25 (0.52) |
| retired_unlock_honeypot | 4 | 19 / 16 / 15 | 1272 / 22803 / 10553 | 28 / 11 / 13 | 21959 | 15, 14.90 | 22, 27.32 (0.36) |

- **learning wins: 6 of 12.** jedec_unlock_autoselect, sensor_register_map_debug_bank, modem_escape_plus_plus_plus, fieldbus_frame_graded_status, battery_command_sum_check, retired_unlock_honeypot
- **no difference: 5 of 12.** flash_undefined_opcode_hang, bootloader_mass_erase_stop, pin_early_exit_compare, silent_constant_time_service_code, service_menu_dead_ends
- **learning loses: 1 of 12.** silent_vendor_pair_aliased
- **excluded: 0 of 12.** 

**Learning beats both baselines (the claim): DOES NOT HOLD** (6 wins, 5 no difference, 1 losses, 0 excluded).
**Learning beats feedback off alone: HOLDS** (7 wins, 5 no difference, 0 losses, 0 excluded).
**Learning beats blind random alone: DOES NOT HOLD** (6 wins, 5 no difference, 1 losses, 0 excluded).

(492 s)

**Read after the results, so not part of the test.** On `silent_vendor_pair_aliased`, feedback off also
trails blind random (16 runs against 20, median 15010.5 against 1852.5). So at least part
of the loss seems to come from what both arms share (the mutator, its all-zero start message and the LFSR),
not from learning. A likely reason, not tested, is that the mutator stays near the messages it starts from. Mixing in some blind random messages could help on such devices. That would be a new
design, and it would need new unseen devices to test it. §9 tested such a design.

## 9. A fuzzer that mixes in random messages (pre-registered 2026-12-26)

§9.1 to §9.5 were committed before any run on the new devices. The design was frozen first (5012574). The
code is `toolchain/emu/fuzz/mixed.py` and `evaluate_mixed.py`. This is a model experiment: the chip runs
§3's unit, `unit.py` is unchanged, and no program sees a difference.

**The cause of §8's loss, measured on `silent_vendor_pair_aliased`** (feedback off, 20 development seeds,
30 000 iterations). The mutator repeats messages near its start message. Its messages cover 4 424
different first two bytes, and blind random's cover 24 063. It hits the planted state 35 times in
600 000 messages, and blind random 270 times. The LFSR is not the cause: true random draws in its place
give 33 hits and 4 436 pairs. Another start message doesn't help either (39 hits).

**The design.** After §3's step 1, the draw of step 2 also decides, by its bits 5:2, how to go on:

| Case | The message |
|---|---|
| The pick landed on an empty slot | every byte is random. Nothing learned means few slots filled, so the share of these is highest when there is nothing to learn from |
| Otherwise, bits 5:2 below 12 (12 times in 16) | one draw gives a cut `pos(d)`. The parent's bytes below it stay, and the rest are random |
| Otherwise | §3's steps 2 to 4, unchanged |

Random bytes take two draws per 4 bytes: the LFSR's 32 bits after them, low byte first. A masked byte
keeps the value the pick gave it. In wire mode the length stays the pick's. A random message that finds
nothing new costs its parent no energy.

**Development results. These are not evidence:** the design was chosen on these devices. The first set is
§6.1's four devices, §8's twelve, and 29 written by the variant's author (100 seeds). The second is 87
more that the same author's generator made (91 seeds). Each cell is a geometric mean of speeds, first set
then second. "Hint" devices are those where today's learning beats blind random.

| Design | Against today's, hint devices | Against today's, the others | Against blind random, the others |
|---|---|---|---|
| Today's learning | 1 / 1 | 1 / 1 | 0.27 / 0.21 |
| A fixed share of whole random messages, 1 in 4 | 0.89 / not run | 1.71 / not run | 0.46 / not run |
| A share that grows from 0 to 1 in 2 while nothing new is found | 0.86 / not run | 1.89 / not run | 0.50 / not run |
| Random on an empty slot only | 1.11 / 1.09 | 2.48 / 2.52 | 0.66 / 0.54 |
| ... and a random tail, 8 in 16 | 1.40 / 1.69 | 2.73 / 2.94 | 0.73 / 0.63 |
| **... and a random tail, 12 in 16 (frozen)** | **1.46 / 1.91** | **2.79 / 3.11** | **0.74 / 0.67** |
| ... and a random tail always, no other mutation | 1.05 / not run | 2.84 / not run | 0.76 / not run |

So we expect the design to be faster than today's on both kinds on average, and still about 1.5 times
slower than blind random where nothing gives a hint. The worst development device was 3.2 times slower. The design narrows
the loss, and does not remove it.

Learning also got slower on some devices: 9 of the 44 that count in the first set, and 4 of the 87 in the
second. Most of them today's learning solves within 3 000 iterations. The worst (mean iterations, today's
to mixed): `dev_noisy_silent_0` 1 191 to 4 593, `dev_noisy_map_0` 405 to 1 183, `dev_one_gate_1` 58 to 157,
`valA_end_graded_0` 1 894 to 3 838, and §8's `sensor_register_map_debug_bank` 806 to 1 547.

### 9.1 Hypothesis
On devices of §8's kind, the mixed fuzzer reaches the planted state in fewer iterations than today's
learning on more devices than it is slower on. We also expect no device to show it more than 2 times
slower than blind random.
The null hypothesis, per device and baseline, is §8.1's.

### 9.2 Design

| Item | Fixed value |
|---|---|
| Fixtures | `TableDevice`s in `heldout/devices.json`'s format, by an author who had not seen this design. File: `heldout/devices_mixed.json` (committed with the results), SHA-256 `e33d2fb7cea28eedef2896651cce3ebfea6722bad6144dc34c753427a11ad438`, devices: 16. These, and `FIXTURES_SHA256` in `evaluate_mixed.py`, were filled in one commit before the run. When this was committed, the variant's author knew only that the file had 16 devices |
| Arm 1, mixed | `MixedUnit` as frozen, otherwise §8.2's arm 1: 32 slots, a 4096-bit bitmap, the ring, one all-zero start message |
| Arm 2, today's learning | §8.2's arm 1 |
| Arm 3, feedback off | §8.2's arm 2 |
| Arm 4, blind random | §8.2's arm 3 |
| Seeds | 40 per arm, the same for every device: `aa19 497d 2e62 332a 95d2 c8df ce5b e8e5 5f35 ea59 6efa b0b5 cd6b 952f 588a 785f 81ea 50b6 c05f 7be1 f577 1a68 bdcf bb13 b2d6 cc03 ad4e 9a0c 0cdb d3d0 78e4 4c43 235d eed2 9713 c3ad a959 4b80 9851 88be` (hex). They are drawn as §8.2's, from SHA-256(`JS-ASIC mixed seed:<i>`), skipping also §8.2's seeds and the 192 used in development |
| Pairs | run `i` of each arm has seed `i` |
| Budget | 30 000 iterations per run. No early stop, and no added seeds |

### 9.3 Outcome and statistics

| Item | Choice |
|---|---|
| Primary outcome, test | §8.3's: iterations to the planted state, and the exact paired Prentice-Wilcoxon test, two-sided, on 40 pairs |
| Multiple tests | Holm at 5% over one family: every device that runs, against all three baselines (48 tests for 16 devices) |
| Speed | the baseline's mean iterations over mixed's, each run counted up to its find or the budget |
| Pooled speed against today's | the geometric mean over the devices that either of the two arms found in at least 4 of 40 runs. An exact one-sided sign-flip test over the devices, at 5%, asks if it is above 0.8 |
| Too slow against blind random | per device, the same paired test against blind random's times doubled (past the budget: censored), at 5%. It has **no** correction for multiple tests, because a false alarm here can only stop a build |
| Harness check | §8.3's, on the random arm's 1 200 000 messages per device. If it fails, the run is void |

### 9.4 Decision rule
A win and a loss against one baseline are §8.4's: adjusted p ≤ 0.05, and for a win a speed above 1.

**We build it only if all five hold.** If any one fails, we don't build it, and the chip keeps §3's unit:

1. It beats today's learning on more devices than it loses to, by an exact two-sided sign test at 5% (at
   least 6 wins with no loss).
2. It loses to today's learning on no device.
3. The pooled speed against today's learning is above 0.8, by the test above.
4. It beats feedback off on more devices than it loses to, by the same sign test.
5. No device shows it to be more than 2 times slower than blind random.

Condition 5 can stop a build, but meeting it does not show that the slowdown is below 2 times. On
made-up geometric times, one device with a true slowdown of 3 times is flagged in 17 to 34% of samples,
and one of 4 times in 38 to 78%.

"Build it" means that the design has earned its RTL work. Area, timing and verification's agreement
still decide whether it ships (§9.6).

**The claim** "it beats feedback off and blind random on most devices" is judged by §8.4's rule, unchanged,
and reported whatever the build answer is. Each baseline alone is reported as secondary. If the claim
fails, the docs may not say that the fuzzer beats blind random, even if we build it.

For 16 fixtures the claim needs 9 wins with at most 1 loss, 10 with 2, or 12 with 3. Its tests use this
section's 40 pairs and its Holm family, which also holds the tests against today's learning.

| Result | What we may write |
|---|---|
| Build, and the claim holds | On these unseen devices, in the model, the mixed fuzzer beat feedback off and blind random on most, and beat today's learning on more than it lost to |
| Build, but the claim fails | It beat today's learning and feedback off on more devices than it lost to. We did not show that it beats blind random on most devices |
| No build, but the claim holds | The claim, for a model variant that the chip does not have, together with the conditions that failed |
| Neither | It did not pass, with the conditions that failed |

In every case §8's result stands for the chip's unit, and we say that this was the second design tried.

**What the rule does on development data** (sets of devices and seeds resampled from the second set, 100
sets each, seen before this rule was fixed):

| Variant | Devices | Build | The claim holds |
|---|---|---|---|
| Mixed | 12 | 66% | 26% |
| Mixed | 16 | 62% | 45% |
| Today's learning, as its own variant | 12 | 0% | 3% |
| Today's learning, as its own variant | 16 | 0% | 0% |

These rates may be too kind: more of the first set's devices are slower than with today's learning, and
one such loss stops a build. Condition 5 stops most of the failed builds. An earlier draft had two conditions against
blind random: lose to it on no device (met in 22% of sets of 12), and beat it on more devices than it
loses to, by the sign test (met in 30%). It allowed a build in 18% of sets. After seeing that, we
dropped both and put the 2 times limit in their place, because a loss of about 1.5 times is already
expected where nothing gives a hint. The same change made condition 1 stricter: the draft asked only
for one win against today's learning. The claim keeps the strict rule.

### 9.5 Exclusions, and what happens afterwards
- **Exclusions are §8.5's:** the same five reasons, none of which depends on an arm's result. An excluded
  fixture is named and counts as not won. No run is excluded.
- **Reporting:** the whole printed output comes into this section as §9.7, and the CSV is committed.
- **If the command stops** (a crash, a kill or a reboot), the same commit is run again from the start,
  whatever the partial CSV shows. The runs are deterministic, so a restart gives the same numbers. If the
  model itself fails, or the harness check voids the run, there is no verdict. The fix is listed here, with
  the results already seen.
- **Before the arms run,** each device is compiled and each of its distinct paths is run once on the model.
  That shows no arm's result. A limit of our own tools found there is fixed and listed here first.
- **Changes after this commit** to the design, the arms or the rules are listed here with the reason, and
  whether results had been seen. One, on 12-26, before the devices were opened: an independent check asked for
  §9.4's full account of the earlier draft and its table of what we may write, condition 5's limits, and the
  two rules above. No arm, seed, test or threshold changed.
- **A second change, on 12-26, after the devices were opened and before any arm ran on them.** The run of every
  path, above, starts by compiling each device, and five of the 16 would have been excluded for our own limit:
  `motor_driver_shadow_registers`, `eeprom_locked_page_write`, `touch_controller_vendor_report`,
  `clock_chip_auto_increment_decoy` and `stepper_driver_stall_ladder`. Each state is code in the generated
  device program, and theirs came to 579 to 1227 words, over the chip's 512. The device is emulated, so that
  limit doesn't bind it: `devices.py` now compiles devices for 4096 words, all a branch target can address.
  One limit stays, and none of the 16 reaches it: the code for one message byte is at most 511 words. The
  programs of the other 11, of §8's devices and of §6.1's four are unchanged, bit for bit. The five programs,
  as generated, don't fit the chip, so for them the result is about the model only.
- **What the second change does to the rules.** No arm, seed, test or threshold changed. All 16 devices now
  run, so the Holm family is §9.3's 48 tests, not 33. An excluded device counts as not won, so the change can
  help the claim. A loss on one of the five can also stop a build.
- **Not every path is run once, for two devices.** `touch_controller_vendor_report` has 435 625 paths and
  `stepper_driver_stall_ladder` 376 539. For these two we ran every step instead (a position in the message,
  the device's state there, and the rule byte that matched, or none), from several random histories, and
  3 000 random paths each. An independent check compared the instructions both engines ran, cycle by cycle. A
  step's were the same whatever came before it, so every path is a chain of steps already run. Added up over
  the state table, the longest path takes 2 635 and 3 477 ticks, against the model's limit of 40 000.
- **What had been seen when this was written:** the devices' names, message lengths, numbers of states and
  paths, how many paths reach the planted state, program lengths and compile messages. The independent check
  also read the state tables, to compare the model with them. Nobody had seen an arm's result.
  Added after the run: the session that made the change also knew how many devices were in each difficulty and
  hint class.
- These devices are spent after the run. Another variant needs new ones.

Run it with `cd toolchain && python -m emu.fuzz.evaluate_mixed <fixtures> --csv <runs.csv>`. It refuses a
file whose SHA-256 is not the registered one. `--development` runs any file on used seeds.

### 9.6 What the RTL would cost (an estimate)

| Item | Estimate | From |
|---|---|---|
| Area | +1.8K µm² (+3.3% of the unit), about 240 NAND2s: 53 005 to 54 778 µm² | Yosys on a scratch sketch of `fuzz.v`, not simulated or laid out. The sketch tests one bit (a share of 8 in 16), and 12 in 16 needs one more gate |
| Flops | +1 (406 to 407): "this message is random" | the same |
| `fz.next` | stays below its worst case (47 of 48 cycles): the copy writes the random bytes, and the four point ops and the donor's reads are skipped | counted from the states, not proven |
| Changes | the decision in `S_PAR`, the cut in `S_ST2` (reusing `sp_q`), draws during `S_CP` and a byte multiplexer on its write data, no energy decay after a random message | the sketch |
| Risk | the LFSR's next state would reach column 2's write data in one cycle. No timing run yet | reading |

It changes §3's draw sequence, so verification would have to agree. The model, `test_fuzz.py` and
`formal/fuzz_budget` would all need to follow it.

### 9.7 Results (2026-12-26, run at 856b7e2)

**Build it: no. The claim holds.** Four of §9.4's five conditions are met. The fifth is not: on two devices the
mixed fuzzer is more than 2 times slower than blind random. So by the rule fixed before the run, we don't
build it.

**The change made after the devices were opened decided both answers.** §9.5 let in five devices that were too
long for our own limit. Both losses to blind random are among those five, and so are two of the ten wins.
With the five excluded, as they would have been, all five conditions would be met (build it), and the claim
would fail, with 8 wins and no loss of 16. The plan pushed before the file was opened already said that such a
limit of our own tools is fixed. The change was pushed before any arm ran, but whoever made it had seen the
devices' names, and one of them says "decoy".

- **What we may write** (§9.4's third row): on these 16 unseen devices, in the model, a variant that the chip
  does not have beat both feedback off and blind random on 10, showed no difference on 4 and lost on 2. It is
  not built, because on two devices it was more than 2 times slower than blind random. §8's result stands
  for the chip's unit, and this was the second design tried.
- **The claim holds by the smallest margin.** With 2 losses it needs 10 wins, and it has 10 (sign test,
  p = 0.039). One win fewer and it would fail. The weakest of the ten is `temperature_sensor_busy_window`
  (p = 0.021 against blind random).
- **Against today's learning** it wins 13 and loses none, at 2.43 times its speed (geometric mean over the 15
  devices that either arm found).
- **Against feedback off** it wins 15 and loses none.
- **The two losses** are `clock_chip_auto_increment_decoy` (0.26 of blind random's speed, so 3.8 times slower)
  and `stepper_driver_stall_ladder` (0.39, 2.6 times slower). The second is probably worse than that: mixed
  found it in 16 of 40 runs and blind random in 37, and a run without a find counts as only 30 000. Condition
  5's tests give p = 0.014 and 0.0074, without a correction for 16 tests, as §9.3 fixed. The losses themselves
  hold after correction. So §9.1's second expectation, no device more than 2 times slower, was wrong. On both
  devices mixed is still faster than today's learning.
- **`power_chip_fuse_key`** is no evidence: no arm found it in any run.
- **The device author's predictions** (`heldout/NOTES_mixed.md`, written before the run, not part of the test)
  were about any search guided by feedback. Counted by this section's outcomes, all 8 devices expected to beat
  blind random did, and so did 2 of the 8 expected not to. By §8.5's median rule, 12 of 15 were right, and
  `power_chip_fuse_key` is no evidence. The author had not seen this design, but knew from a commit title that
  the claim had failed on the first 12 devices, and had read §8.2.
- **Two lines below look alike.** "Beats today's learning on more devices than it loses to" is a build condition.
  "Beats today's learning alone" also needs wins on more than half of all the devices.
- **Another variant needs new devices** (§9.5). These 16 are spent.

The devices are in `toolchain/emu/fuzz/heldout/devices_mixed.json`, and the runs in `runs_mixed.csv` beside it (SHA-256
`d27431ce6b2dbf78581a9e4aa987aa72bd7cd64beafd5312b8dd457c13015c06`). This is everything the command printed:

Fixtures: devices_mixed.json, SHA-256 e33d2fb7cea28eedef2896651cce3ebfea6722bad6144dc34c753427a11ad438. Budget: 30000 iterations a run.
Seeds: aa19 497d 2e62 332a 95d2 c8df ce5b e8e5 5f35 ea59 6efa b0b5 cd6b 952f 588a 785f 81ea 50b6 c05f 7be1 f577 1a68 bdcf bb13 b2d6 cc03 ad4e 9a0c 0cdb d3d0 78e4 4c43 235d eed2 9713 c3ad a959 4b80 9851 88be

Speed: the baseline's mean iterations to the find over mixed's, each run counted up to the budget. The outcome rests on p, Holm-adjusted over all 48 tests.

| Device | vs today's learning | speed | p | vs feedback off | speed | p | vs blind random | speed | p |
|---|---|---|---|---|---|---|---|---|---|
| display_page_test_pattern | wins | 2.07 | 0.048 | wins | 23.79 | 8.7e-11 | wins | 4.71 | 0.00016 |
| fram_bank_window | wins | 6.43 | 3e-05 | wins | 31.59 | 8.7e-11 | wins | 22.19 | 1.4e-10 |
| motor_driver_shadow_registers | no difference | 1.24 | 1 | wins | 3.59 | 8.7e-11 | wins | 3.17 | 1.7e-08 |
| battery_gauge_access_ladder | wins | 3.17 | 1.2e-06 | wins | 5.38 | 8.7e-11 | wins | 5.38 | 8.7e-11 |
| gnss_receiver_half_checked_frame | wins | 1.89 | 5.1e-10 | wins | 1.92 | 5.1e-10 | wins | 1.92 | 5.1e-10 |
| temperature_sensor_busy_window | wins | 2.78 | 3.4e-05 | wins | 94.62 | 8.7e-11 | wins | 3.01 | 0.021 |
| eeprom_locked_page_write | wins | 2.11 | 7e-05 | wins | 38.02 | 8.7e-11 | wins | 24.10 | 8.7e-11 |
| bootloader_password_compare | wins | 1.85 | 4.7e-05 | wins | 3.12 | 8.7e-11 | wins | 3.12 | 8.7e-11 |
| secure_element_retry_backoff | wins | 2.53 | 2.1e-09 | wins | 3.26 | 1.4e-10 | wins | 3.26 | 1.4e-10 |
| pressure_sensor_partial_decode | wins | 14.33 | 1e-08 | wins | 12.15 | 4.7e-08 | no difference | 0.89 | 1 |
| serial_flash_wake_signature | no difference | 1.16 | 0.14 | wins | 1.19 | 0.033 | no difference | 1.02 | 1 |
| touch_controller_vendor_report | wins | 2.40 | 1.9e-09 | wins | 2.40 | 1.9e-09 | no difference | 1.06 | 1 |
| power_chip_fuse_key | no difference | 1.00 | 1 | no difference | 1.00 | 1 | no difference | 1.00 | 1 |
| clock_chip_auto_increment_decoy | wins | 3.30 | 0.017 | wins | 9.15 | 1.1e-08 | loses | 0.26 | 0.00034 |
| stepper_driver_stall_ladder | wins | 1.34 | 0.012 | wins | 1.39 | 0.0011 | loses | 0.39 | 0.00033 |
| radio_false_progress_calibration | wins | 1.28 | 0.048 | wins | 1.45 | 4.2e-05 | wins | 1.45 | 4.2e-05 |

Runs that found the planted state (of 40) and the median iterations to it, as mixed / today's learning / feedback off / blind random. The last column checks the blind random arm against its exact expectation.

| Device | Found | Median iterations | Random: hits, expected (p) |
|---|---|---|---|
| display_page_test_pattern | 40 / 40 / 40 / 40 | 204.5 / 421.5 / 5754.5 / 917 | 1196, 1172 (0.49) |
| fram_bank_window | 40 / 38 / 0 / 21 | 704.5 / 3750 / >30000 / 29550 | 25, 27.25 (0.76) |
| motor_driver_shadow_registers | 40 / 39 / 0 / 10 | 7856 / 10520.5 / >30000 / >30000 | 11, 12.47 (0.82) |
| battery_gauge_access_ladder | 40 / 30 / 0 / 0 | 3745.5 / 17515 / >30000 / >30000 | 0, 0.004165 (1) |
| gnss_receiver_half_checked_frame | 37 / 2 / 0 / 0 | 13858 / >30000 / >30000 / >30000 | 0, 0.003353 (1) |
| temperature_sensor_busy_window | 40 / 40 / 34 / 40 | 140 / 340.5 / 12448 / 282 | 2354, 2325 (0.56) |
| eeprom_locked_page_write | 40 / 40 / 0 / 26 | 726.5 / 1372 / >30000 / 21548.5 | 40, 36.62 (0.62) |
| bootloader_password_compare | 40 / 32 / 0 / 0 | 8770 / 18282 / >30000 / >30000 | 0, 0.0008349 (1) |
| secure_element_retry_backoff | 39 / 22 / 0 / 0 | 6171.5 / 27020.5 / >30000 / >30000 | 0, 0.07153 (1) |
| pressure_sensor_partial_decode | 40 / 40 / 40 / 40 | 330.5 / 5333.5 / 4304 / 376.5 | 2345, 2344 (0.98) |
| serial_flash_wake_signature | 14 / 4 / 3 / 15 | >30000 / >30000 / >30000 / >30000 | 21, 18.31 (0.59) |
| touch_controller_vendor_report | 35 / 0 / 0 / 35 | 9317 / >30000 / >30000 / 9861.5 | 105, 109.9 (0.69) |
| power_chip_fuse_key | 0 / 0 / 0 / 0 | >30000 / >30000 / >30000 / >30000 | 0, 0.07153 (1) |
| clock_chip_auto_increment_decoy | 40 / 36 / 23 / 40 | 2301 / 3829 / 26234.5 / 447.5 | 1681, 1686 (0.92) |
| stepper_driver_stall_ladder | 16 / 3 / 1 / 37 | >30000 / >30000 / >30000 / 5091.5 | 129, 132.9 (0.78) |
| radio_false_progress_calibration | 20 / 11 / 0 / 0 | >30000 / >30000 / >30000 / >30000 | 0, 0.2129 (1) |

Excluded: 0 of 16. 

- met: beats today's learning on more devices than it loses to, by the sign test
- met: loses to today's learning on no device
- met: keeps more than 0.8 of today's speed (pooled 2.43, p = 3.1e-05)
- met: beats feedback off on more devices than it loses to, by the sign test
- NOT MET: is more than 2 times slower than blind random on no device (clock_chip_auto_increment_decoy, stepper_driver_stall_ladder)

**Build it: NO.**

- **Mixed beats both feedback off and blind random (the claim): HOLDS** (10 wins, 4 no difference, 2 loses, 0 excluded).
- **Mixed beats today's learning alone: HOLDS** (13 wins, 3 no difference, 0 loses, 0 excluded).
- **Mixed beats feedback off alone: HOLDS** (15 wins, 1 no difference, 0 loses, 0 excluded).
- **Mixed beats blind random alone: HOLDS** (10 wins, 4 no difference, 2 loses, 0 excluded).

(9173 s)

## 10. Is response time why it wins on timing-only devices? (2026-12-28)

On these devices every answer is the same until the planted state, and only the time to answer changes. The plan and
the rules are in `toolchain/emu/fuzz/ablation_plan.md`, committed before the runs (this change's PR
keeps both commits; `main` has them squashed). The six devices had already been used in §8 and §9, so this explains a
known result. It is not new evidence on unseen devices.

> In our model, on six emulated devices whose only clue is response time, the fuzzer did better with response time fed
> back than without it on all six. It beat blind random messages on five and lost on none.
>
> The clue has to move the wait across a power of two in clock cycles: with 10 to 20 µs, or 100 to 200 µs, added to
> every answer, the same fuzzer beat random on none of the six and lost on one or two.

40 paired seeds, 30 000 messages a run, §8.3's test with one Holm family of 12. Cells: response time fed back / not fed
back / blind random. The fuzzer wins every comparison (p at most 0.0015) but one.

| Device | Found, of 40 | Median messages to it | A plain timing attack |
|---|---|---|---|
| pin_early_exit_compare | 12 / 0 / 0 | >30000 / >30000 / >30000 | 915 |
| modem_escape_plus_plus_plus | 40 / 0 / 1 | 604.5 / >30000 / >30000 | 556 |
| temperature_sensor_busy_window | 40 / 34 / 40 | 295.5 / 12260 / 335 (no difference, p = 0.41) | 305 |
| eeprom_locked_page_write | 40 / 0 / 22 | 1400 / >30000 / 18809 | 641 |
| bootloader_password_compare | 33 / 0 / 0 | 19366 / >30000 / >30000 | 778 |
| secure_element_retry_backoff | 19 / 0 / 0 | >30000 / >30000 / >30000 | 650 |

- **A plain timing attack needs fewer messages on five of the six.** It tries the 256 values of one byte at a time and
  keeps the one whose answer time stands out. It has to know that the device checks its input byte by byte.
- **`pin_early_exit_compare`** showed no difference in §8.6 on 20 other seeds. Here it wins, with 12 finds of 40.
- **Read from the runs, not printed by the report.** The fuzzer found `leak` in 40 of 40 runs, and in 0 with 10 to 20 µs
  added (arm `stock, base 400`). With a `HOLD`'s effect modelled, 1.6 µs of jitter raised `pin_early_exit_compare`'s
  median fingerprints from 4 to 153 (arms `aimed`), so jitter looks like new behaviour.
- **Not run:** a campaign with the `HOLD` of §5, and any of this on the chip or on a real device.

Everything the report prints, part 2 included, is in `ablation_output.txt`, and the runs are in `heldout/runs_timing.csv`
(SHA-256 `c0463c6ea08a72758d98e7f64bef4b7b8aed6d93a78316127b6ecb33b04f5cc3`). Run it with
`cd toolchain && python -m emu.fuzz.ablation report emu/fuzz/heldout/runs_timing.csv`. The attack and the `HOLD` are in `tests/test_fuzz_ablation.py`.
