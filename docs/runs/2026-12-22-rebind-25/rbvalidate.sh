#!/bin/bash
# rbvalidate.sh, on each host: replication records off, every database validated (-n: nothing repaired)
cd /root/rb; python3 rbhost.py roles '{"big":"none","mid":"none","small":"none"}' >/dev/null; python3 rbhost.py fb restart >/dev/null
: > /opt/firebird/firebird.log
for d in big mid small; do python3 rbhost.py shut $d single >/dev/null
 python3 -c "import rbhost as H; print('$(hostname) $d:', H.run(H.BIN+'gfix','-v','-full','-n',H.spec('$d')).split() or 'clean')"; done
grep -v '^$' /opt/firebird/firebird.log | grep -iE "page|record|table|index|orphan" | cut -c1-160 | head -20
