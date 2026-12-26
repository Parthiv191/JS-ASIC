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
assert '-D REAL engine.v' in s
s=s.replace('-D REAL engine.v','-D REAL -D NO_HELPERS engine.v').replace('~bmc_real: mode prove','mode bmc').replace('bmc_real: mode bmc\n','').replace('prove: depth 4\nprove_off: depth 4','prove: depth 16\nprove_off: depth 16').replace('declare engine.v','declare -D NO_HELPERS engine.v').replace('-D OFF engine.v','-D OFF -D NO_HELPERS engine.v')
s=re.sub(r'^reach.*\n','',s,flags=re.M); open('bus/plant.sby','w').write(s)
P
echo "--- today's RTL"
plant today x x bus bus.sby prove=FAIL prove_off=FAIL bmc_real=FAIL reach_frozen=FAIL
echo "--- with the trial fix"
python3 - "$logs/engine.v" <<'P'
import sys
p=sys.argv[1]; s=open(p).read()
for a,b in (("if (!detects || (cand_v && !cand_ok) || conf_old) cand_v <= 1'b0;","if (!dbg_h && (!detects || (cand_v && !cand_ok) || conf_old)) cand_v <= 1'b0;"),
            ("if (cand_v && cand_n != 8'hFF) cand_n","if (!dbg_h && cand_v && cand_n != 8'hFF) cand_n")):
    assert s.count(a)==1; s=s.replace(a,b)
open(p,'w').write(s)
P
plant fixed x x bus bus.sby prove=PASS prove_off=PASS bmc_real=PASS
plant i2c_no_prev "(~bus_i2c | (b_b & b_bp))" "(~bus_i2c | b_b)" bus plant.sby prove=FAIL prove_off=FAIL
plant early "& (cand_n >= bus_cf)" "& (cand_n + 8'd1 >= bus_cf)" bus plant.sby prove=FAIL prove_off=FAIL
plant anchor_off "$signed({16'h0, cand_n}) + EDGE_LAT :" "$signed({16'h0, cand_n}) + EDGE_LAT + 24'sd1 :" bus plant.sby prove=FAIL prove_off=FAIL
plant owner_detects "((role == 2'd2) | (bus_mo != role))" "1'b1" bus plant.sby prove=FAIL prove_off=FAIL
plant edge_drops "conf_old = detects & cand_v & cand_ok & (" "conf_old = detects & cand_v & cand_ok & ~cand_new & (" bus plant.sby prove=FAIL prove_off=FAIL
plant select_no_level "bus_i2c ? b_b : (b_a == cand_lvl)" "bus_i2c ? b_b : 1'b1" bus plant.sby prove=FAIL prove_off=FAIL

echo "--- the tables may change with a candidate pending"
sed 's/if (!runs \&\& !pv) begin/if (!runs) begin/' bus/bus_formal.sv > bus/t_formal.sv; cmp -s bus/bus_formal.sv bus/t_formal.sv && echo NOT CHANGED
sed 's/bus_formal.sv/t_formal.sv/' bus/plant.sby > bus/t.sby
plant tables_free x x bus t.sby prove=SEE prove_off=SEE
cp bus/t_prove/engine_0/trace.vcd "$logs/tables.vcd"
echo "--- the off builds reach their cases; a DBG_STEP doesn't exist there"
sed 's/-D REACH /-D OFF -D REACH /' fetch/fetch.sby > fetch/o.sby
plant off x x fetch o.sby reach_a=FAIL reach_step=PASS reach_abort=FAIL reach_branch=FAIL
sed 's/-DREACH /-DOFF -DREACH /' uart_txn/uart_txn.sby > uart_txn/o.sby
plant off x x uart_txn o.sby reach=FAIL
sed 's/^cover e0 shipped/cover e0 off/' letgo_halt/letgo_halt.sby > letgo_halt/o.sby
plant off x x letgo_halt o.sby cover=PASS
grep -h "reached cover" "$logs"/off.cover.log | cut -c1-160
echo "--- F3 takes next_pc from the RTL: a wrong successor passes"
plant wrong_successor "pc1 = fpc + 9'd1" "pc1 = fpc + 9'd2" fetch fetch.sby prove=PASS
echo "bad=$bad"; exit 0
