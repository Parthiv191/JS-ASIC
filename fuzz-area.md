# Fuzz unit area (unverified RTL)

Status: unverified RTL, measured with local Yosys (2026-12-03). Not a gds result.

## Method
- Yosys (yowasp) with LibreLane's AREA 0 abc script and the typ 1.20 V liberty: the `~/synarea` setup, which comes within 1.1% of LibreLane's synthesis area.
- `~/synarea/run.sh <name> <FUZZ> <SRAM_STORE> <SLOTS>` copies this branch's `src/*.v`, sets the three localparams in `project.v`, and synthesises it twice:
  - hierarchical, for the per-module areas;
  - flat, for the whole chip.
- One `sg13cmos5l_dfrbpq_1` flop is ~49 µm². Routed area is ~1.33× synthesis.
- Headroom to the 60% utilisation target is ~31K µm² at synthesis.

## Results
| Config | Chip, flat (µm²) | Chip, hier (µm²) | Flops, flat | Δ chip vs FUZZ=0, flat |
|---|---|---|---|---|
| FUZZ=0 (base, before this branch's unit) | 397,317 | 408,256 | 2,959 | – |
