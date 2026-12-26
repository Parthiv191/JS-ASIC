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
# bounded versions of the proofs: from reset, without the helper invariants
python3 - <<'P'
import re
s=open('bus/bus.sby').read()
s=s.replace('prove: depth 4\nprove_off: depth 4','prove: depth 16\nprove_off: depth 16').replace('mode prove','mode bmc').replace('declare engine.v','declare -D NO_HELPERS engine.v').replace('-D OFF engine.v','-D OFF -D NO_HELPERS engine.v')
s=re.sub(r'^reach.*\n','',s,flags=re.M); open('bus/plant.sby','w').write(s)
s=open('letgo_halt/letgo_halt.sby').read()
s=s.replace('proof: mode prove\nproof: depth 6','proof: mode bmc\nproof: depth 14'); open('letgo_halt/plant.sby','w').write(s)
f=open('fetch/fetch_formal.sv').read()
a="assert (!(start && execd && fpc == A));"
assert f.count(a)==1
for n,c in (('f2',"assert (!(start && execd && fpc == A && pf[B] != V));"),('f3',"assert (!(start && execd && exp_v && fpc != exp_pc));")):
    open(f'fetch/{n}_formal.sv','w').write(f.replace(a,c))
    open(f'fetch/{n}.sby','w').write(open('fetch/fetch.sby').read().replace('fetch_formal.sv',n+'_formal.sv').replace('guided: expect fail\n',''))
P

plant resume_skips ': dbg_rs ? fpc : next_pc' ': dbg_rs ? pc1 : next_pc' fetch f3.sby reach_exec=FAIL
sed "s/if (dbg_rs) pf_valid <= 1'b0;/if (dbg_rs) pf_valid <= pf_valid;/" "$logs/engine.v" > "$logs/e2.v"; cp "$logs/engine.v" "$logs/e1.v"; cp "$logs/e2.v" "$logs/engine.v"
plant resume_runs_exec '| abort_fetch | dbg_rs;' '| abort_fetch;' fetch f2.sby reach_exec=FAIL
cp "$logs/e1.v" "$logs/engine.v"
plant clean x x fetch f2.sby reach_exec=PASS
plant clean x x fetch f3.sby reach_exec=PASS
echo "bad=$bad"
( cd uart_txn && MAKEFLAGS=-j1 timeout 2100 sby -f uart_drift.sby bmc > "$logs/drift.log" 2>&1; echo "drift bmc exit $?"; grep -E "DONE|failed assert|Elapsed clock|No output" "$logs/drift.log" | cut -c1-200 )
exit $bad
