#!/usr/bin/env bash
# TRIAL (not for merge): plant one RTL bug at a time and check that the shipped-configuration task finds it
# from reset, while the same bug passes with CODEC = 0 and DEBUG = 0. Helpers off, so only the claims count.
cd "$(dirname "$0")"; logs=$(mktemp -d); bad=0; cp ../src/engine.v "$logs/engine.v"
plant() {  # name, old, new, folder, edited sby, then task=expected...
  local name=$1 old=$2 new=$3 dir=$4 sby=$5; shift 5
  cp "$logs/engine.v" ../src/engine.v
  OLD=$old NEW=$new python3 - <<'P' || { echo "$name: NOT PLANTED"; bad=1; return; }
import os
p='../src/engine.v'; s=open(p).read(); o,n=os.environ['OLD'],os.environ['NEW']
assert o==n or s.count(o)==1,(s.count(o),o); open(p,'w').write(s.replace(o,n) if o!=n else s)
P
  local t; for t in "$@"; do
    local task=${t%=*} want=${t#*=} s=$(date +%s)
    ( cd "$dir" && timeout 400 sby -f "$sby" "$task" > "$logs/$name.$task.log" 2>&1 )
    local got; got=$(grep -oE "DONE \((PASS|FAIL|UNKNOWN|ERROR)" "$logs/$name.$task.log" | tail -1 | cut -c7-)
    echo "$([ "$got" = "$want" ] && echo ok || { echo BAD; }) $name $dir/$task: $got (want $want) $(( $(date +%s) - s )) s $(grep -oE 'failed assertion.*' "$logs/$name.$task.log" | sort -u | head -3 | tr '\n' ';')"
    [ "$got" = "$want" ] || bad=1
  done
}

python3 - <<'P'
import re
s=open('bus/bus.sby').read()
s=s.replace('~bmc_real: mode prove','mode bmc').replace('bmc_real: mode bmc\n','').replace('prove: depth 4\nprove_off: depth 4','prove: depth 16\nprove_off: depth 16').replace('declare engine.v','declare -D NO_HELPERS engine.v').replace('-D OFF engine.v','-D OFF -D NO_HELPERS engine.v')
s=re.sub(r'^reach.*\n','',s,flags=re.M); open('bus/plant.sby','w').write(s)
P
echo "--- today's RTL"
plant today x x bus bus.sby prove=FAIL prove_off=FAIL bmc_real=FAIL reach_frozen=FAIL
plant today_no_helpers x x bus plant.sby prove=FAIL prove_off=FAIL bmc_real=FAIL
echo "--- with the trial fix"
python3 - "$logs/engine.v" <<'P'
import sys
p=sys.argv[1]; s=open(p).read()
for a,b in (("if (!detects || (cand_v && !cand_ok) || conf_old) cand_v <= 1'b0;","if (!dbg_h && (!detects || (cand_v && !cand_ok) || conf_old)) cand_v <= 1'b0;"),
            ("if (cand_v && cand_n != 8'hFF) cand_n","if (!dbg_h && cand_v && cand_n != 8'hFF) cand_n")):
    assert s.count(a)==1; s=s.replace(a,b)
open(p,'w').write(s)
P
plant fixed x x bus bus.sby prove=PASS prove_off=PASS bmc_real=PASS reach_start=FAIL reach_stop=FAIL reach_window=FAIL reach_both=FAIL reach_drop=FAIL reach_frozen=FAIL reach_se0=FAIL
plant count_runs_on 'if (!dbg_h && cand_v && cand_n' 'if (cand_v && cand_n' bus plant.sby prove=FAIL prove_off=FAIL bmc_real=FAIL
plant halt_keeps_it 'if (!dbg_h && (!detects' 'if (!halted && (!detects' bus plant.sby prove=FAIL prove_off=FAIL
plant seen_while_stopped 'detects = running & (' 'detects = (running | dbg_h) & (' bus plant.sby prove=FAIL prove_off=FAIL bmc_real=FAIL
plant se0_twice 'both_0 & (b_ap | b_bp)' 'both_0' bus plant.sby prove=FAIL prove_off=PASS
plant exec_blinds_bus 'detects = running & (' 'detects = running & ~(DEBUG[2] & dbg_exec) & (' bus plant.sby prove=FAIL prove_off=PASS
plant fixed x x fetch fetch.sby prove=PASS prove_off=PASS reach_rerun=FAIL
echo "bad=$bad"; exit $bad
