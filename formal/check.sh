#!/usr/bin/env bash
# TRIAL (not for merge): the detector bug's trace on today's RTL, then the by-hand drift tasks
cd "$(dirname "$0")"; logs=$(mktemp -d); export MAKEFLAGS=-j1
( cd bus && sed 's/bmc_real: read_slang --allow-use-before-declare/& -D NO_HELPERS/' bus.sby > tr.sby && sby -f tr.sby bmc_real > "$logs/bmc_real.log" 2>&1; echo "bmc_real exit $?"; grep -E "DONE|failed assert" "$logs/bmc_real.log" | cut -c1-200; cp tr_bmc_real/engine_0/trace.vcd "$logs/bmc_real.vcd" )
( cd uart_txn && s=$(date +%s) && MAKEFLAGS=-j4 timeout 2450 sby -f uart_drift.sby > "$logs/drift.log" 2>&1; echo "drift exit $? $(( $(date +%s) - s )) s"
  grep -E "DONE|ERROR|failed assert|Elapsed clock|asserted in" "$logs/drift.log" | cut -c1-200; grep -E "engine_0: +[0-9]+ \+" "$logs/drift.log" | tail -4 | cut -c1-160 )
