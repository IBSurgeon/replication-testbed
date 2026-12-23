#!/bin/bash
# s0ten.sh COUNT [FIRST]: on hostc: switchovers under load, the master goes
# hosta -> hostb -> hostc -> hosta; after each one: confirmed batches, data.
cd /root/rb; H=(hosta hostb hostc); N=$1; I=${2:-0}; bad=0
for ((k = I; k < I + N; k++)); do
  F=${H[$((k % 3))]} T=${H[$(((k + 1) % 3))]} C=${H[$(((k + 2) % 3))]}
  echo "== switchover $((k + 1)): $F -> $T, third $C"
  printf $F > /data/client/master
  python3 rbload.py 26 s$k big mid small & sleep 6
  python3 s0switch.py $F $T $C big mid small || { echo "switch rc $?"; wait; exit 1; }
  wait
  python3 rbcheck.py s$k | tee /tmp/check; grep -q "missing in $T: 0," /tmp/check || bad=1
  python3 rbcmp.py 60 $T $F $C > /tmp/cmp; tail -1 /tmp/cmp; grep -q "^ALL SAME" /tmp/cmp || { cat /tmp/cmp; bad=1; }
done
echo "TEN rc $bad"
