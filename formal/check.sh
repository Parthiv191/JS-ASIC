#!/usr/bin/env bash
# TRIAL (not for merge): the changed folders only, in parallel, failures printed
cd "$(dirname "$0")"; logs=$(mktemp -d); fail=0
run() { local dir=$1 file=$2 j=$3; shift 3; local s=$(date +%s)
  ( cd "$dir" && MAKEFLAGS=-j$j timeout 2000 sby -f "$file" "$@" > "$logs/$dir.log" 2>&1 ); local rc=$?
  echo "== $dir exit $rc $(( $(date +%s) - s )) s"; [ $rc = 0 ] || fail=1
  grep -E "DONE|ERROR|failed assert|reached cover|Unreached|Elapsed clock" "$logs/$dir.log" | sort -u -k3 | cut -c1-220; }
run letgo_halt letgo_halt.sby 4
run bus bus.sby 4
run fetch fetch.sby 2 reach_step reach_break reach_exec reach_rewrite prove prove_off
run uart_txn uart_txn.sby 4
exit $fail
