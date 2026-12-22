#!/bin/bash
# rbsetup.sh OTHER OTHER, on each host after "tb.py hosts prepare": /root/rb holds
# these scripts and gen_samples.py (IBSurgeon/replconf, test/). hosta, hostb and
# hostc are in /etc/hosts and reach each other by ssh as root. Erases /data.
systemctl disable --now hqbird.service 2>/dev/null
systemctl stop rbship firebird 2>/dev/null; systemctl reset-failed rbship 2>/dev/null
rm -rf /data; mkdir -p /data/client /data/ship; chown firebird:firebird /data
: > /opt/firebird/replication.log; : > /opt/firebird/firebird.log
systemctl start firebird
systemd-run -q --unit rbship --setenv=HOME=/root --setenv=PYTHONDONTWRITEBYTECODE=1 -p Restart=always \
  /usr/bin/python3 /root/rb/rbship.py "$@" </dev/null
systemctl is-active rbship
