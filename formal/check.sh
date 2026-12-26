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
    ( cd "$dir" && sby -f "$sby" "$task" > "$logs/$name.$task.log" 2>&1 )
    local got; got=$(grep -oE "DONE \((PASS|FAIL|UNKNOWN|ERROR)" "$logs/$name.$task.log" | tail -1 | cut -c7-)
    echo "$([ "$got" = "$want" ] && echo ok || { echo BAD; }) $name $dir/$task: $got (want $want) $(( $(date +%s) - s )) s $(grep -oE 'failed assertion.*' "$logs/$name.$task.log" | sort -u | head -3 | tr '\n' ';')"
    [ "$got" = "$want" ] || bad=1
  done
}
# bounded versions of the proofs: from reset, without the helper invariants
python3 - <<'P'
import re
s=open('bus/bus.sby').read()
s=s.replace('prove: depth 4\nprove_off: depth 4','prove: depth 16\nprove_off: depth 16').replace('mode prove','mode bmc').replace('declare engine.v','declare -D NO_HELPERS engine.v').replace('-D OFF engine.v','-D OFF -D NO_HELPERS engine.v')
s=re.sub(r'^reach.*\n','',s,flags=re.M); open('bus/plant.sby','w').write(s)
s=open('letgo_halt/letgo_halt.sby').read()
s=s.replace('proof: mode prove\nproof: depth 6','proof: mode bmc\nproof: depth 14'); open('letgo_halt/plant.sby','w').write(s)
s=open('fetch/fetch.sby').read()
s=s.replace('-D REACH -D GUIDED','-D NO_HELPERS -D GUIDED').replace('guided: expect fail\n',''); open('fetch/plant.sby','w').write(s)
P
N=x
plant clean $N $N fetch plant.sby reach_exec=PASS reach_break=PASS
plant se0_twice 'both_0 & (b_ap | b_bp)' 'both_0' bus plant.sby prove=FAIL prove_off=PASS
plant exec_blinds_bus 'detects = running & (' 'detects = running & ~(DEBUG[2] & dbg_exec) & (' bus plant.sby prove=FAIL prove_off=PASS
plant break_in_step "else if (bound && !start)          dbg_h <= 1'b1;" "else if ((bound && !start) || (brk_q && running && own)) dbg_h <= 1'b1;" letgo_halt plant.sby prove_e0=FAIL prove_e1=FAIL prove_off_e0=PASS prove_off_e1=PASS
plant stuff_when_off ' & (stuff_n[2] | stuff_n[1]);' ';' uart_txn uart_txn.sby bmc=FAIL bmc_off=PASS
plant break_disabled 'match <= brk[9] & (fpc == brk[8:0]);' 'match <= (fpc == brk[8:0]);' uart_txn uart_txn.sby bmc=FAIL bmc_off=PASS
plant step_running 'wire dbg_rs = dbg_h & (' 'wire dbg_rs = (dbg_h | (DEBUG[1] & dbg_step)) & (' uart_txn uart_txn.sby bmc=FAIL bmc_off=PASS
plant resume_skips ': dbg_rs ? fpc : next_pc' ': dbg_rs ? pc1 : next_pc' fetch plant.sby reach_exec=FAIL reach_break=FAIL
# the two edits together: a resume neither fetches again nor drops what DBG_EXEC loaded
sed -i "s/if (dbg_rs) pf_valid <= 1'b0;/if (dbg_rs) pf_valid <= pf_valid;/" "$logs/engine.v"
plant resume_runs_exec '| abort_fetch | dbg_rs;' '| abort_fetch;' fetch plant.sby reach_exec=FAIL
echo "bad=$bad"; exit $bad
