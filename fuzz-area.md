# Fuzz unit area (unverified RTL)

Status: unverified RTL, measured with local Yosys (2026-12-03). These are synthesis numbers, not a gds result.
The RTL is `src/fuzz.v` behind `localparam FUZZ`, `SRAM_STORE` and `SLOTS` in `src/project.v`.

## Method
- Tool: Yosys (yowasp) with LibreLane's AREA 0 abc script and the typ 1.20 V liberty. This is the `~/synarea` setup, which comes within 1.1% of LibreLane's synthesis area.
- Script: `~/synarea/run.sh <name> <FUZZ> <SRAM_STORE> <SLOTS>` copies this branch's `src/*.v`, sets the three localparams in `project.v` with `sed`, and synthesises twice:
  - hierarchical, for the unit's own area;
  - flat, for the whole chip.
- Table: `~/synarea/table.py` builds it from the two reports.
- Conversions: one `sg13cmos5l_dfrbpq_1` flop is ~49 µm². Routed area is ~1.33× synthesis.
- Headroom to the 60% utilisation target is ~31K µm² at synthesis.
- Nothing is pruned: every unit output reaches a pin or a host register.
  - Engine 0: the src = FZ byte, the rd result, the hang delay.
  - The host read mux, the IRQ pin, and the column 2 port.
  - Check: at SRAM_STORE 1 with 32 slots, `fuzz` declares 390 register bits and synthesises 386 flops. The 4 missing bits are constant. No logic was pruned.
- "Unit, hier" is the `fuzz` module alone. Engine 0's share is the hierarchical engine 0 − engine 1 difference: its token, command and hang registers. The top gains a little: column 2's unit port mux and the 0x4000 read path.

## Results
| Config | Chip, flat (µm²) | Δ flat vs fz0 | Flops | Δ flops | Unit, hier (µm²) | Unit flops | Engine 0 − engine 1, hier |
|---|---|---|---|---|---|---|---|
| fz0 | 397,868 | +0 | 2,959 | +0 | 0 | 0 | +123 |
| s1_32 | 454,090 | +56,222 | 3,382 | +423 | 51,251 | 386 | +3,994 |
| s1_16 | 453,886 | +56,018 | 3,373 | +414 | 49,814 | 377 | +3,599 |
| s0_32 | 513,868 | +116,000 | 4,033 | +1,074 | 110,125 | 1037 | +3,551 |
| s0_16 | 500,610 | +102,742 | 3,847 | +888 | 95,546 | 851 | +3,699 |

Config names: `s<SRAM_STORE>_<SLOTS>` with FUZZ = 1; `fz0` is FUZZ = 0 on this branch.

- **FUZZ = 0 is today's chip.** Against the pre-unit branch head (397,317 µm², 2,959 flops), FUZZ = 0 is +551 µm² (0.14%, abc noise) with the same flop count.
- **SRAM_STORE 1 adds 56K at synthesis, about 75K routed.** That is about 25K over the 31K headroom.
  - The unit is 51K: 386 flops (~19K) and ~32K of logic.
  - Engine 0 adds 4K for its tokens, commands and hang counter.
- **16 slots save 0.2K.** With metadata in column 2 the slot count barely matters.
- **SRAM_STORE 0 (the spec's flops) adds 116K**, twice SRAM_STORE 1, even without the comparator tree.

**Recommendation:** SRAM_STORE 1 with 32 slots.
- It is the only variant tested draw for draw against the model, and the stage 1 learning results were measured with 32 slots.
- Cutting to 16 slots buys nothing.
- It still does not fit the 60% target: about 25K at synthesis must come from somewhere. These are guesses, not measured:
  - raise the target to ~63%, where Metal3, at 69% today, is the risk;
  - or cut the unit's scope (wire mode, SPLICE, a 2-entry token queue, 8-bit counters), each a few K;
  - or use the stage 2 host-driven loop.

## Shrink, behaviour kept (2026-12-03)
Unit: the unit alone, mean of the RTL and two declaration reorderings (abc moves the area by up to ~500 µm² with statement order). Top: the top module alone, one run (±50 µm²).

| Commit | Change | Unit (µm²) | Elsewhere (µm²) | Flops | Port nets |
|---|---|---|---|---|---|
| 1629e12 | `pos()` as shifts and adds (departure 11 met) | −197 | | 0 | |
| 9ca07cc | byte enables on the column 2 port (departure 18) | −442 | mem_port −254 | 0 | −28 |
| 012779f | the pick register is the parent; no clear of dead token-queue entries | −1,015 | | −5 | |
| (this section's commit) | table writes with one constant byte position per address | | top −694 | 0 | |

- Chip, flat, on this branch (it includes the staged RX FIFO write): 456,811 → 454,857 µm², 3,416 → 3,411 flops. FUZZ = 0: 399,802. The unit now costs 55,055.
- Checks: `test_fuzz` and the RTL and co-sim suites at each step. `pos()` is equal on all inputs. The table writes are proven equivalent with Yosys `equiv_simple`. The `fuzz.v` steps also ran against the old unit in a random two-copy differential test.
- Tried without gain: a ring token queue (+0.7K), an explicit shift queue (+0.4K), mutability as one AND-reduce (+0.6K), and the keep draw read from the LFSR.

## Not built in this measurement
- SRAM_STORE 0 uses the same word-serial sequencer as SRAM_STORE 1, with staging, K and LP as flop arrays. So it has no spec comparator tree (a scan finds the victim). Its area is therefore a lower bound for the spec unit. Only SRAM_STORE 1 with 32 slots is tested against the model.
- SLOTS 16 is not model-checked: `unit.py` hardcodes 32 slots, and with 16 a slot draw is `d & 15`.

## Spec departures (SRAM_STORE 1, the tested variant)
| # | Spec | This RTL |
|---|---|---|
| 1 | Bitmap 8192 bits, host-set 1K–8K (bus-fuzzer §2) | at most 4096 with 32 slots (FZ_MODE size 3 reads as 4K). 16 slots keep 8K |
| 2 | Corpus 32 × 32 B; staging in flops, copied into a slot on a save | 33 column 2 buffers. A slot's data is in buffer `phys[k]` (LP map), and a save swaps the slot's buffer with staging's: no copy. After FZ_CTRL.clear, slot k is buffer k; after saves the host must follow the map |
| 3 | Slot metadata in flops; lowest-energy pick by a comparator tree (§3.1) | metadata in column 2: K, one byte per slot `{nonempty, pinned, energy}`, and LP, a half-word `{phys, length}`. The victim is a scan of the 8 K words, rerun after every metadata change and held in flops |
| 4 | `src = FZ` reads staging | staging is in column 2; a 2-byte prefetch (F, B) refilled from column 2 serves one byte every 2 cycles (`test_fuzz_burst`) |
| 5 | Findings log: the 2 newest entries | a 2-entry ring in column 2: FINDING[k] holds the entries numbered k mod 2, and FINDINGS_COUNT says which is newer. Entry: kind [25:24] (1 new, 2 hang, 3 not saved), slot [21:16] (0x3F none), iteration [15:0] (16 bits) |
| 6 | FZ_CTRL.clear wipes the bitmap, 256 cycles | it also sets K and FL to 0 and LP to the identity map: 154 cycles. SLOT_META writes come after it |
| 7 | SLOT_META RW while stopped | write-only (reads 0); metadata reads go to column 2 raw. A write while the unit is busy is dropped |
| 8 | LFSR_SEED is a 16-bit register | each byte write loads its half of `{seed, ~seed}` straight into the LFSR; a read returns the LFSR's top half |
| 9 | Copying reads 0x00 past a slot's length | yes; the bytes past it in column 2 are not zeroed |
| 10 | A hang save fits FZ_HANG_CYCLES | the unit is idle 18 cycles after the abort, while abort_pc's first instruction starts at 15–16. Nothing can observe the 2–3 cycles: `T5-abort` puts a timed step before any FZ op, and a refill takes the port first |
| 11 | No multipliers (architecture §9) | met: `pos(d)` is six conditional shifted adds, equal to the 8 × 6 multiply on all 256 × 64 inputs |
| 12 | "raises the IRQ" | bit 2 of the global IRQ register (W1C), ORed onto the IRQ pin |
| 13 | Column 2 host access when idle | also refused while the unit is on and engine 0 runs (the prefetch may take the port); FZ_STATUS bit 3 shows `armed` |
| 14 | Setup through SLOT_META | raw column 2 writes to K or LP don't rescan the victim: metadata goes through SLOT_META |
| 15 | FZ_CTRL bit 1 resets the unit | it clears the findings, the iteration count, `token_lost` and `armed`; it doesn't reload the LFSR (write LFSR_SEED) |
| 16 | §3.1 stage budgets (fz.next 29, fz.end 22) | the stages run serially on one port: fz.next takes up to 47 of its 48 cycles, fz.end up to ~23 of 40 |
| 17 | FZ ops take fixed cycles | still true for the program. An fz.next or fz.end that arrives while the unit is busy waits inside the unit; that happens only right after a hang's rescan (by analysis 0–2 cycles of margin, untested) |
| 18 | Bit-masked column 2 writes | byte enables (4 wires, not a 32-bit mask). A bitmap set and an energy decay rewrite their byte from the word just read; a K or LP byte write sets its spare bits [7:6] to 0, which the unit never reads |

Measured cycles, from an op's start cycle (the budget is when its successor starts):
- **fz.next:** rd lands at s+32 and the unit is idle at s+47 on the slowest path (4 pick rounds, a SPLICE that splits a word, 4 active point ops; `test_fuzz_burst`). Budget 48.
- **fz.end:** the unit is idle by s+23. Budget 40.
- **Hang:** idle at abort+18.
