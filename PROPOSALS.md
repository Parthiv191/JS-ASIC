# Proposals for verification (devOps, 2026-12-28). Not for main: delete this file when done.

devOps's user asked for a code quality pass over the whole repo. These are the findings in your paths. Take, change or drop any of them.

## Evidence for the first commit on this branch

| Check | Result |
|---|---|
| The whole toolchain suite on the patched tree | one failure, `test_every_reviewed_equivalent_is_a_current_mutant_with_a_reason`: seven stale entries, listed below |
| Model traces, old against new: 420 random programs from all seven families, each once in tolerance and once with clocks up to 40 % apart | 840 identical, with LEVEL, EDGE, EARLY, UNDERRUN and BUS events in them |
| The same programs with one party alone | 1260 identical |
| Not hit by the random traces | TIMEOUT: only the suite's directed tests cover its rewritten ending |

# Part 1: toolchain

**Verdict:** 20 proposals for verification in `toolchain/`, all from a3a2d48. I changed nothing in the worktree: `git status --short` is still empty.

- **Compiler, analysis and protocol edits (findings 3 to 11):** prototyped in a scratch copy. Every compiled image and every rejection I compared is identical to the original.
- **Model edits (1, 2, 12):** prototyped, but **no trace was compared**. Running the cycle model is simulation, and my brief didn't allow it. Verification must run the engine tests before taking them.
- **Findings 13 to 20:** reading and grep only, except the comment-free parts marked "in the patch".
- **One required test goes red** until verification re-reviews seven entries in its own `mutation_equivalents.json` (listed below).

Patch for 1 to 12: `toolchain-proposals.patch`. `git apply --check -p1` passes on a3a2d48. Measured size: 20 files, +237 -415. The scratch folder is temporary, so copy it if you want it.

Savings per finding are estimates. Paths below are under `toolchain/`.

## Findings, by value

**1. `emu/model/engine.py:978-996`: `_op_xfer` repeats `_xfer_src` (1068-1089).**
- Evidence: the `if src == Src.FIFO ... else` chain is the same AST in both (measured with `ast.dump`). `_xfer_codec` already calls the helper.
- Edit: replace the chain and `v &= mask` with `v = yield from self._xfer_src(src, mask)`.
- Saves 18. Risk: low by reading, since `yield from` adds no cycle. Not run.

**2. `emu/model/engine.py:376-389, 582-592, 645-649, 1301-1314, 1367-1381`: the same endings written out several times.**
- `_abort` and `_bus_exit` share one restart. `_halt` repeats its line release.
- `_xfer_clocked` writes its TIMEOUT ending twice.
- Edit:
  - `_release_lines()`: clear `_letgo`, release OD lines, `_close_gates()`.
  - `_to_abort_pc()`: `_release_lines()`, `_codec_reset()`, `tb`, `_reanchor`, `pc`, `_abort_at`.
  - A nested generator `timed_out()` in `_xfer_clocked`, called as `yield from timed_out()` then `return`.
- Saves about 15. Risk: medium-low, as this is the reference model. Not run.

**3. `emu/compiler.py:88-132`: pass 1 builds `layout`, then walks it again by index.**
- The comment at 89 is wrong. A `role_if`'s third field is the block length, not "first step idx", and `("step", step)` is really a 3-tuple.
- Edit: one loop over `groupby(desc.steps, key=lambda s: (s.block, s.lead))` that fills `layout: list[Span | Step]`, `labels` and `pc_step`, with `len(layout)` as the pc. Pass 2 becomes `for pc, s in enumerate(layout)` with `isinstance(s, Span)`.
- Saves about 25. Risk: low.

**4. `emu/compiler.py:355-473`: `_check_rules` asks `s.kind == "xfer" and isinstance(ref, LaneRef)` five times** (403, 405, 410, 426, 457).
- Edit: resolve `la = desc.lanes[...] if ... else None` once at the top and test `la is not None`.
- Drop the unused `lanes` parameter, and `step` from `lane_index` (146).
- Drop `s.block is not None and` at 470, since line 465 has already handled None.
- Saves about 8. Risk: low.

**5. `emu/compiler.py:156, 234, 245, 272, 297, 302, 310`: the fallback `desc.steps[0] if desc.steps else Step("nop", ...)` appears seven times.**
- Edit: one `anchor = ...` at the top of `lower`.
- Saves 6. Risk: none seen.

**6. `emu/analysis.py:32-67`: `successors` and `_role_successors` are the same control-flow walk.**
- They differ only in keeping a pc past the last word.
- Edit: one `_next_pcs(instrs, pc, role=None)`. `successors` returns `[q for q in _next_pcs(...) if q < len(instrs)]`.
- Saves about 15. Risk: low. Successor order is kept, so diagnostics keep their order.

**7. `emu/analysis.py:910-923`: `check_levels.step()` repeats `_leaves()` (198-217).** That docstring even says "as check_levels' step() has it".
- Edit: `v = _leaves(ins, dl, lines, lanes)`, and drop `const` and the chain.
- Saves 11. Risk: low.

**8. Shared protocol delays: copies of one loop.** All move to `emu/protocols/__init__.py`.
- `rc5.py:160` and `sirc.py:246` are the same `_delay`, and `sbus.py:88` imports the private one from rc5. Make it `delay`.
- `wiegand.py:186-199` and `quadrature.py` (closure from about 206) are the same `wait`. Both files also define `even_up`, `CHUNK` and `SPIN`. Make it `exact_wait` and `even_up`.
- `cec.py:137-144`, `dali.py:167-174` and `nec.py:164-171` are the same gap loop. Make it `gap_delay`.
- `ps2.py:123`, `dmx512.py:92` and `servo.py:248` are the same 4094 chunk loop. Make it `raw_delays`.
- Leave `hd44780.py:76` and `ws2812.py:80` alone: they chunk by 4095, so sharing would change their words.
- Saves about 45 net. Risk: debug text only (see Risks).

**9. `emu/protocols/j1850.py:139` and `sent.py:141`: the same `_cycles`.** Sent's adds `skip` and says "as j1850._cycles".
- Edit: one shared `path_cycles(d, i0, i1, who, skip=frozenset())`.
- Saves about 16. Risk: low.

**10. `emu/protocols/uart.py:40`: `fold_parity` already covers three hand-written folds.**
- `ps2.py:133-140` becomes `fold_parity(d, "r4", "r5", 9)`.
- `ps2.py:105-108` becomes `fold_parity(d, "r1", "r2", 4)`. The first fold, at 103, differs and stays.
- `wiegand.py:291-293` becomes `fold_parity(desc, acc, "r6", 16)`.
- Saves 12. Risk: debug text only.

**11. `emu/protocols/__init__.py:51-55`: a one-line import of 31 modules and a ragged list of 31 `x.SPEC`.**
- Edit: a wrapped import and `{m.SPEC.name: m.SPEC for m in (uart, spi, ...)}` in the same order (order checked equal).
- Drop the stale "(plan Task 10)" at line 1.
- Move `BIG = 65534`, defined in cec, dali, em4100, nec, rc5, sirc and spdif, here too.
- Saves about 5. Mostly readability, in a file judges open first.

**12. Dead code.**
- In the patch:
  - `rc5.py:56` `C6`, and `sirc.py:84` `BIG` (defined, never read).
  - The `_proc is not None` guard at `engine.py:387`. The equivalents file itself says "_proc is never None".
  - The `NotImplementedError` at `engine.py:631-632`. PROF, CHOICE, ARB, WAIT_ANY and CODEC are the only ops with no handler. PROF is in `UNBUILT` and the others are reserved, so all halt earlier.
  - Unused `ins` and `r` in `scl_rises` (`analysis.py:834`), the repeated `ins.op == Op.COND and` at 1227, and `j1850.py:188`'s one-key dict `loop_entry` (now an int).
- Not in the patch:
  - `em4100.py:114-124` `frame_bits`: no use anywhere in the worktree (the wiegand and sirc functions of that name are separate).
  - `hd44780.py:146` unused `rng` parameter, and `sent.py:325` unused `rise =` (keep the call).
- Saves about 20.

**13. Unreachable guards in the checks.**
- `ins.line < len(lanes)` and `succ.line < len(lanes)` in `_check_lead` (`compiler.py:515, 522, 537, 598, 661, 667, 751`), and `ins.prof < len(img.profiles) else profiles[0]` at `analysis.py:515, 1199`.
- The equivalents file already calls the lane and profile indices always in range.
- The two `is None` tests at `analysis.py:354`: `check_pulses` is called only from `compile_desc`, on instructions `lower` always fills.
- Edit: delete the guards. This also retires up to seven equivalents entries.
- Saves few lines but removes about 11 false branches. Not prototyped.

**14. Stale facts a judge can catch.**
- `sent.py:29`: "the RTL has no CRC unit" is now false. `src/project.v:34` has `CRC = 1`, and `decisions.md` has it from 12-23. Edit: "computes the CRC with ALU steps, not the chip's CRC unit".
- `analysis.py:1738`: "The model runs clocked XFER from step 3b." Delete it; the model runs it today.
- `README.md`: lists 12 protocols, but `PROTOCOLS` has 31.
- `analysis.py:1-3`: names only R2 and T1-T5, but the file also holds S-end, R2-pulse, R2-edge and R1-bus.

**15. Citations of the superseded `isa-v0.md`.**
- Places: `compiler.py:3`, `analysis.py:3, 1500, 1731`, `engine.py:159, 806`.
- `isa-v0.md` maps §4 to isa §4, §4.1-4.3 to §4.2-4.3, and §5/§6 to §5/§6.
- `analysis.py:1500` is inside a diagnostic, so that edit changes message text only.

**16. History in comments and docstrings.** Say what the code does and leave the dates to `decisions.md`.
- `uart.py:12`, `ps2.py:14`, `dmx512.py:54`, `sirc.py:55`, `i2c_reg.py:199`, `ws2812.py:51`, `compiler.py:293`, `analysis.py:1390`, `engine.py:41, 1166, 1275`.
- Keep the reason in each and cut only the "until 12-04" or "review 12-22" part.

**17. Three tidy-ups in `analysis.py`.**
- In the patch:
  - `CondKind(unpack_cond(...)[0])` at 204, 261, 316, 356, 426, 1010 and 1455 re-casts a value that is already a `CondKind`.
  - `(Op.COND, Op.HOLD, Op.XFER)` at 627, 722, 747, 875, 1095 and 1197 should be `TIMED_OPS`, which is already imported.
  - Line 1612 has a 25-space gap mid-statement.
- Not in the patch: the owner test `owner == SHARED or int(owner) == int(r)` is written at 301, 361, 421 and in `_Step.does` (1170). One `_does(owner, r)` would do.

**18. `tests/`: `assert_clean` is copied across protocol tests.** 30 files define one.
- 13 of them check exactly the same thing and differ at most in message format:
  - em4100:41, hd44780:31, nec:32, rc5:36, sirc:36, ws2812:27
  - midi:40, quadrature:69, sent:68, servo:52, wiegand:55
  - i2s:46, spdif:82
- cec:32 and j1850:54 share a stricter one (P0 must receive too), so keep that separate.
- Edit: put one in `tests/simutil.py`.
- Saves about 65. Risk: only the failure message changes.

**19. `tests/test_heldout.py:74, 125` and its `wire`: `glitches`, `kinds` and `wire` have the same bodies as in `emu/trial.py`** (measured by AST; `OFFSET` is 400 in both).
- Edit: import them from `emu.trial`.
- Saves about 35. Risk: low, but the held-out test would then depend on the grader's module. Verification may prefer the copy.

**20. Small ones.**
- Unused imports: `tests/test_cosim.py:342` `Owner`, `tests/test_i2s.py:8` `itertools`. Leave `tests/heldout/ws2812.py:58` `bisect`: that README says the modules are kept as written.
- Long docstrings: module docstrings run 81 to 104 lines in cec, dali, em4100, j1850, midi, quadrature, sent, servo, spdif, spiflash, swd and microwire. Moving measured limits to a doc would let a reader reach the code sooner. This one is a judgement call.

## What was compared (measured)

All runs compile only, old tree against new tree, through `slot.sh`:

| Check | Result |
|---|---|
| Full parameter space of the 16 touched protocols, 2448 points: words, tables, abort pc, rejections | 0 differ |
| Every protocol's defaults and up to 24 sampled points, each also at 60000 ppm, plus 150 random programs in each of the 7 `gen` families | 2361 results identical (1482 accepted, 866 rejected, 13 refused by `build`) |
| 16 test files with the model blocked: every `lower()` result and rejection | 1461 lowered and 429 rejected, all identical, including S-*, R1-* and R3-* rules |
| Same 16 files | 507 passed, 645 skipped where they would run the model |
| `pytest --collect-only` on the new tree | 4632 collected, no errors |

The random-program check used the same seeds in both trees, and `emu/gen` is untouched.

## Risks to settle

- **`tests/mutation_equivalents.json`:** `test_every_reviewed_equivalent_is_a_current_mutant_with_a_reason` fails with the patch, on seven stale entries.
  - Finding 12: delete the two `_proc is not None` entries.
  - Finding 2: the `_letgo.clear()` entries of `_abort`, `_bus_exit` and `_halt` become one, on `_release_lines`.
  - Finding 2: the `_reanchor` entry of `_bus_exit` needs a new review. Its reason holds only for bus exits, and the shared helper now serves aborts too.
  - Finding 17: re-key the `next_timed` entry to the `TIMED_OPS` text.
- **Debug text:** in a sample of 3550 entries, 70 now point at `protocols/__init__.py` instead of the protocol's file (for example `ps2.py:105` becomes `__init__.py:29`). Two wait labels are renumbered. Line numbers shift elsewhere. Words don't change. If the protocol's own line matters more, skip findings 8 and 10.
- **Before taking findings 1, 2 or 12,** run at least `test_engine_core`, `_timed`, `_clocked`, `_bus`, `test_mutation_gaps`, `test_system`, `test_fz`, `test_codec` and `test_crc`, then co-sim.

## Not read, not run

- **Not read:** `emu/gen/`, `emu/mutate.py`, `emu/mutate_rtl.py` and `emu/trial.py` beyond excerpts. `tests/`, `tests/heldout/` and `trial/` were only swept by script for unused names and exact copies.
- **Code only, module docstrings not read:** cec, dali, microwire, spiflash, midi, sbus, quadrature and swd.
- **Not run:** any model trace, co-sim, the full test suite, `formal/`. `emu/fuzz/` was out of scope.
# Part 2: co-sim, formal, host, fpga

**Verdict.** 20 proposals for verification, about 380 lines (estimate, sum of the rows). One removes duplicate simulation and one makes co-sim compare more. No finding is a test that cannot fail, and none changes a draw if made as sketched.

I changed nothing. `onlycomments.py` against a3a2d48 reports "0 files changed, 0 fail", and `git status` is clean. I ran no RTL simulation, no `formal/` run and no test suite. Two short model-only Python scripts ran through `slot.sh`.

Line counts are estimates unless marked measured. Paths are under ``.

## Ranked findings

**1. Two A30 control tests simulate each case twice.** `test/cosim/test_cosim.py:2873-2902` (`test_a30_control_in_window`, `test_a30_control_late_bounded`)
- **Evidence (measured on the model):** for all 6 image, role and flag combinations, the `today` and `before_216` Replays are `==`, trace and every engine field included. So 6 of the 12 simulated cases repeat another exactly.
- **Edit:** drop `rule` from both `parametrize` lines. Then `new, old = (_a30_run(..., r, ...) for r in A30_RULES); assert new == old`, keep the existing asserts on `new`, and call `await cosim(dut, new, role)` once. Compare the whole Replay, not only `expected` and `stimulus`, because `cosim` also reads registers, pins and ACT from the trace.
- Update `test/cosim/README.md:259` ("24 cases" becomes 18).
- **Saves:** 6 simulations, about 0 lines. **Risk:** low. The equality becomes an explicit assert.

**2. Compare `tr_sample2` always.** `test/cosim/monitor.py:25,30-34,170`, `harness.py:486-490,570`
- **Evidence:** the comment says opt-in "while tests in test/ still drop those pulses from the expected trace". No test drops them now. `toolchain/emu/cosim.py` `expected()` always emits every model sample, and `test_bus.py:153`, `test_clocked.py:338` and `test_capture.py:264` pass `sample2=True`. With the flag off, a spurious RTL `tr_sample2` goes unseen.
- **Edit:** remove the parameter, the `hasattr` guard and the arguments at `test_cosim.py:1053, 1297, 1633, 1822, 2578, 2679, 2714, 3030` and `test_cosim_debug.py:885`. Fix `README.md:118, 261, 292`.
- devOps must change `test/test_bus.py:37,42,153`, `test_clocked.py:338`, `test_capture.py:264`. The docstring at `test_clocked.py:331-333` is stale too.
- **Saves:** about 12 lines. **Risk:** strictly stronger, so a hidden mismatch could appear. It needs one full co-sim and one `test/` run. Not proven here.

**3. `host/bringup.py` repeats imports inside functions.**
- **Evidence (measured by AST):** 76 local import lines in 32 functions, 30 distinct names. No name clashes with a module-level name. `sys.path` is already set at line 42, and `emu` imports only the standard library.
- **Edit:** one block after line 42 with `# noqa: E402`.
- **Saves:** about 60 lines. **Risk:** low. `id` and `gpio` would then import the toolchain too, which is in the same clone. Check: the `host/` pytest.

**4. The device layers copy one start sequence.** `host/bringup.py:118-120, 145-147, 846-848, 868-870, 894-896, 916-919, 982-984`
- **Edit:** `def start(chip, name, role, **params): load_fresh(chip, compile_desc(get(name).build(**params))); chip.set_role(0, role); chip.run(0b01)`.
- Leave `layer_spi_target` (943-946) alone: it pushes TX between ROLE and RUN.
- **Saves:** about 12 lines. **Risk:** low, same register writes in the same order.

**5. `fpga/sim/test_bridge.py` copies its setup 17 times (measured).** Lines 287-298, 318-328, 343-346, 358-361, 373-376, 389-392, 402-405, 414-417, 432-436, 457-460, 707-710, 722-725, 736-739, 757-760, 916-919, 934-937, 945-948
- **Edit:** import `bridge` at the top. Add `async def host_chip(dut): bringup, Bridge, Chip = host_modules(); await start(dut); return bringup, Chip(Bridge(SimPort(dut)))`.
- A test that imports `emu.*` must do so after this call, which sets the path (288, 433).
- The two identical `watch()` recorders (293-296, 323-326) can be one helper. Keep them as lists: 303-307 uses `len(oe)`.
- **Saves:** about 45 lines. **Risk:** in 287-298 and 318-328 the pad watcher starts before `Chip(...)` is built. Building it takes no simulated time, by reading. CI does not run `fpga/sim`, so run it by hand.

**6. Protocol tests share a copied tail.** 25 sites in `test/cosim/test_cosim.py` (measured): 1136, 1157, 1236, 1253, 1277, 1296, 1312, 1327, 1342, 1357, 1372, 1397, 1471, 1490, 1508, 1529, 1546, 1564, 1591, 1610, 1632, 1676, 1700, 1717, 1751
- **Edit:** `async def cosim_rx(dut, rep, role, rx, **kw): et = rep.trace.engines[0]; assert et.rx == rx and et.tx_left == 0 and not et.events, (et.rx, et.tx_left, et.events); await cosim(dut, rep, role, **kw)`.
- Leave 960, 1048, 1807 and `test_cosim_codec.py:70`: other lines sit between their assert and `cosim`.
- **Saves:** about 45 lines. **Risk:** low. Same checks, and a failure now shows the values.

**7. The two-engine case table exists twice.** `test_cosim.py:1760-1794` and `host/bringup.py:329-354`
- **Evidence (measured):** all 15 cases have the same names, order, program words, table bytes and host words today. Only a count of 15 guards this (`host/test_emu_host.py:318`), so they can drift.
- **Edit:** one table in `toolchain/emu/protocols/`, read by both. Keep the names as literals for `parametrize`.
- **Saves:** about 30 lines. **Risk:** low. Acceptance: the same equality check, before against after.

**8. The line-order and pin draw is copied four times.** `test_cosim.py:2387-2392, 2442-2447, 2475-2480`, `host/bringup.py:290-295`
- **Edit:** in `emu/gen/check.py`, `place(r, seed) -> (r, img, rng)`: `Random(seed)`, then the order sample, compile, verdict check, then the pin sample. Return `rng`, because callers go on drawing from it.
- **Saves:** about 15 lines. **Risk:** draw order is load-bearing. Acceptance: images, pins, words and glitches equal before and after for every seed at CI's counts, plus the `host/` seeds.

**9. The fuzz unit's host view is duplicated.** `host/bringup.py:450-552` and `test/cosim/fz.py:12-19, 26-41, 84-107`
- **Evidence (measured):** `fz.draw` and `bringup.fz_draw` have identical bodies, apart from a local import.
- **Edit:** move the pure parts (register constants, `draw`, `model_findings`, `model_corpus`, the K and LP decode) into one module under `toolchain/emu/fuzz/`. That is devOps's path, so this is joint.
- Leave both `setup` functions: they write different `FZ_CTRL` values (1 and 0b11) on purpose.
- **Saves:** about 40 lines. **Risk:** low if `draw` moves whole.

**10. The `pin` path in `formal/uart_txn/gen.py` is dead.** Lines 34, 37, 39-41, 46-49, 53, 57-58
- **Evidence:** `PIN_FILE = {None: "image.vh"}`, so `pin` is always None. `LINE_CFG_P` replaced per-pin images. The only other user is `toolchain/tests/test_formal_images.py:13-18`.
- **Edit:** remove `pin`, `where` and `PIN_FILE`, always emit `LINE_CFG_P`, and drop the loop in that test.
- **Saves:** about 12 lines. **Risk:** very low. The test compares `image.vh` byte for byte.

**11. `expect_gap` is dead.** `test_cosim.py:2905-2915`
- **Evidence:** the only hit in the repo is its own `def`. It is also the only reader of `CosimMismatch.mismatch`; `.pin` has no reader at all.
- **Edit:** delete it. Keep the policy at `README.md:183-186`. Leave the `CosimMismatch` arguments: `test/test_fuzz.py:247,251` passes them.
- **Saves:** 12 lines. **Risk:** none, unless you want it ready for the next gap.

**12. The random tests repeat a guard pair at 11 sites.** `test_cosim.py:2520, 2590, 2602, 2621, 2633, 2645, 2677, 2691, 2712, 2772`, `test_cosim_codec.py:513`
- **Edit:** `def comparable(r, rep, both=False)` holding both asserts. Pass `both=True` at 2590 and 2633.
- Leave 2663 and 3171: they check contention only, and an added `rep.expected` assert could fail them.
- **Saves:** about 8 lines. **Risk:** low.

**13. `_stopped` and `cosim` duplicate checks in `harness.py`.**
- ACT compare at 450-453 and 633-637, TX push cycles at 427-429 and 607-609.
- **Edit:** `_check_act(mon, want, first, note="")` and `_check_pushes(mon, late)`. Leave the register and FIFO readback: one gathers errors, the other raises at once.
- **Saves:** about 8 lines. **Risk:** low.

**14. `monitor.py` keeps twin attributes for engine 1.** Lines 38-57, 69-79, 118-154, and `harness.py:170,183,189`
- `halts` is already one list per engine. The docstring at line 18 names `halted1`, which does not exist.
- **Edit:** one list per watched engine. Keep `pulses`, `run_edge` and `bad_now` as engine 0 properties, since `test/test_fuzz.py:239-245` and `test_capture.py:268` read them.
- **Saves:** about 15 lines. **Risk:** medium, it is the core sampler. At the least, fix the docstring.

**15. `host/test_emu_host.py` defines five near-identical fake chips.** Lines 439, 461, 481, 611, 639
- **Edit:** one module-level fake with `words`, a halted flag and a list of `run` calls. Its `rx_pop` should consume the words, as `Mon` does.
- `import bringup` is also repeated in 26 tests (measured) and can go to the top.
- **Saves:** about 45 lines with the imports. **Risk:** low. Check: the `host/` pytest.

**16. `test_cosim.py` repeats local imports.** Lines 125-127, 1127, 2133, 2245, 2364, 2429, 2465-2466, 2568, 2708, 2788, 2793, 2808, 2828-2829, 2846, 2856, 2896-2897, 2974, 3043-3044, 3059-3060, 3098-3099, 3130, 3261-3263, 3340-3341
- **Evidence (measured by AST):** 35 lines, no name clash. The `harness` import already sets the path.
- **Saves:** about 20 lines. **Risk:** low.

**17. Wrong or stale comments** (about 0 lines, no risk)
- `formal/check.sh:2` says "Every formal proof and reach task". It skips `host_fifo prove`, `fetch reach_host` and all of `uart_drift.sby`. Say so there. `formal/README.md:338` says "all but two" and omits the drift tasks, which only the nightly runs.
- `formal/uart_txn/uart_drift_formal.sv:125` says "frames at both extremes of the rate arrive". The assert covers `j == JMAX` only. Write "a frame at the slowest rate arrives", as the `.sby` does.
- `formal/fetch/sram_sym.v:38` says `prog_mem` writes whole words. `prog_mem` has a `bm` port now. It is `mem_port` that ties it to all 1s (`src/project.v:797`), so this holds for column 1 only.
- `fpga/arduino/fuzz_target/fuzz_target.ino:7` says "Uncompiled here". `fpga/arduino/README.md:20` says it compiles for three boards (12-14).
- The usage text of `host/bringup.py` omits `measure-loop`. It also says `all` runs layers 2-6 "`random` and `fuzz` aside", but `all` also skips the campaigns, `debug` and `measure-loop`.
- `test_cosim.py:3133-3134` splits one comment over two unrelated code lines.

**18. The `NO_HI_FIRST` block is a leftover assumption.** `formal/host_fifo/host_fifo_formal.sv:56-59`
- **Evidence:** nothing defines it. It was for exploring the RTL before #83 (`formal/README.md:241`).
- **Edit:** delete the block, and mark the README flag as since removed.
- **Saves:** 4 lines. **Risk:** none to the proof, since the block never elaborates.

**19. Unused names** (about 4 lines, no risk)
- `fpga/sim/test_bridge.py:8` `FallingEdge, Timer`, and line 304 `what`.
- `host/test_peer.py:12` `Line`.
- `select_cs` (`test_cosim.py:3182-3187`) returns a `cs` no caller uses, and `v` is unused at 3240.
- `f` prefixes without a placeholder at `host/bringup.py:708, 1277`.
- `host/bringup.py:1103` redefines `RX_DEPTH`, which is in `emu/isa.py:26`.
- `jsasic_peer.ino:99` `LATENCY_US` is used only in a comment (848). The delays are literals at 885-887, and no test ties them to `bringup.py`.

**20. Small copies** (about 10 lines, low risk)
- `test_bridge.py` 187-199 and 688-696 spell out `jb()` (478).
- `host/bringup.py` 645 and 730 share the chunk arithmetic, and 692-695 and 771-773 print the same curve table.

## Looked at and left alone
- **`.sby` read lines and the two UART harnesses** repeat a lot. A slip that gave a `prove` task `-D REACH` would pass vacuously, so I do not propose merging them.
- **`reach_host`** in `fetch.sby` is an open question in `formal/README.md:338-343`, not slop.
- **Flash, BOOT and REPORT names** in `basys3_top.v` and `basys3.xdc` match `info.yaml` and architecture §8.
- **The 32-byte SRAM test** (`test_bridge.py:127`) overlaps the 2048-byte one, but uses other data.

## Not proven
- Findings 2 to 16 need their suites run after the edit. I ran none.
- Findings 10, 17 and 18 rest on reading and grep. No formal task was run.

## Not read, or read in part
- Long table rows in `formal/README.md`, `fpga/README.md` and `fpga/arduino/README.md` were cut at 260 to 500 characters. I did not check their full text for stale claims.
- I read the rest of the four folders in full. `src/`, `test/` outside `cosim/`, and `toolchain/` I only searched for uses.
