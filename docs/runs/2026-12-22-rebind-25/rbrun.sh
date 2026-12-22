#!/bin/bash
# rbrun.sh TAG FROM TO THIRD SECONDS WARM [rbswitch args]: load, switch, load; on hostc
cd /root/rb; T=$1 F=$2 TO=$3 N=$4 SEC=$5 W=$6; shift 6
printf $F > /data/client/master
python3 rbload.py $SEC $T big mid small & sleep $W
python3 rbswitch.py $F $TO $N big mid small "$@"; echo "switch rc $?"
wait
python3 rbcheck.py $T
