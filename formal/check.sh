#!/usr/bin/env bash
# Every formal proof and reach task (README.md; uart_txn's in full with FORMAL_ALL=1). Needs sby,
# yosys with the slang plugin, yices and yosys-abc on PATH (the OSS CAD Suite). Exits non-zero if
# any task's result isn't the expected one; the logs go to a temporary folder, named at the end.
set -u
cd "$(dirname "$0")"
logs=$(mktemp -d)
fail=0
run() {   # folder, sby file, tasks...
  local dir=$1 file=$2; shift 2
  ( cd "$dir" && rm -rf ./*_prove* ./*_reach_* && sby -f "$file" "$@" > "$logs/$dir.log" 2>&1 )
  local rc=$?
  echo "$dir: $(grep -c 'DONE (.*, rc=0)' "$logs/$dir.log") tasks as expected, exit $rc"
  [ $rc -eq 0 ] || fail=1
}
run host_spi host_spi.sby
run bus bus.sby
run fetch fetch.sby prove prove_off reach_a reach_abort reach_branch reach_run \
  reach_exec reach_refused reach_rerun reach_rewrite reach_step reach_break   # reach_host: open (README)
run host_fifo host_fifo.sby reach_word reach_empty reach_stream reach_tx reach_full
run fuzz_budget fuzz_budget.sby
run letgo_halt letgo_halt.sby
# all 10 uart_txn tasks take ~22 min on CI (12-27, #240). By default: three engine placements that
# put each party on each phase (e000, e011, e100), bmc_off and reach; FORMAL_ALL=1 adds the other five
if [ "${FORMAL_ALL:-0}" = 1 ]; then
  run uart_txn uart_txn.sby
else
  run uart_txn uart_txn.sby bmc_e000 bmc_e011 bmc_e100 bmc_off reach
fi
echo "logs: $logs"
exit $fail
