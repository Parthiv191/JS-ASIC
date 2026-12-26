#!/usr/bin/env bash
# TRIAL (not for merge): how fast each engine finds the guided traces
cd "$(dirname "$0")"; logs=$(mktemp -d); export MAKEFLAGS=-j1; nproc; free -g | sed -n 2p
exp() { local n=$1 t=$2 task=$3; ( cd fetch && s=$(date +%s); timeout $t sby -f $n.sby $task > "$logs/$n.$task.log" 2>&1; echo "== $n $task exit $? $(( $(date +%s) - s )) s"
  grep -E "DONE|ERROR|failed assert" "$logs/$n.$task.log" | cut -c1-200; tail -n 3 "$logs/$n.$task.log" | cut -c1-200 ); }
sed 's/^guided: abc bmc3/guided: smtbmc yices/' fetch/fetch.sby > fetch/y.sby
sed 's/^guided: depth 400/guided: depth 400\nguided: skip 200/; s/^guided: abc bmc3/guided: smtbmc yices/' fetch/fetch.sby > fetch/ys.sby
sed 's/^guided: abc bmc3/guided: abc bmc3 -S 220/' fetch/fetch.sby > fetch/bs.sby
# the same traces with the step timing pinned (no abort, stall or wait), so only the program is free
for v in fetch y ys; do sed 's/-D GUIDED/-D GUIDED -D PIN/' fetch/$v.sby > fetch/p$v.sby; done
exp fetch 300 reach_step & exp y 300 reach_step & exp pfetch 300 reach_step & exp py 300 reach_step & wait
exp pfetch 300 reach_break & exp pys 300 reach_break & exp pfetch 300 reach_exec & exp pys 300 reach_exec & wait
exp fetch 200 prove & exp fetch 200 prove_off & wait
( cd uart_txn; MAKEFLAGS=-j4 timeout 900 sby -f uart_txn.sby > $logs/uart.log 2>&1; grep -E "DONE|ERROR|failed assert|Elapsed clock" $logs/uart.log | cut -c1-200 )
