#!/bin/bash
# Firewall of a receive-only replica host (lab).
#   fw-receiveonly.sh on <master-addr> <node-port>   close the host
#   fw-receiveonly.sh off                            open it again
#   fw-receiveonly.sh show                           counters and the log of refused packets
# In:  only the node port, from the master/RCM address. Out: no new connection.
# Every refused packet goes to NFLOG group 5 (in) / 6 (out); tcpdump writes
# them to /root/tbro-in.log and /root/tbro-out.log. DHCP and ICMP stay open
# (the container keeps its address by DHCP).
set -u
off() {
  iptables -D INPUT -j TBRO_IN 2>/dev/null
  iptables -D OUTPUT -j TBRO_OUT 2>/dev/null
  for c in TBRO_IN TBRO_OUT; do iptables -F $c 2>/dev/null; iptables -X $c 2>/dev/null; done
  systemctl stop tbro-in tbro-out 2>/dev/null
  systemctl reset-failed tbro-in tbro-out 2>/dev/null
  return 0
}
case "${1:-}" in
on)
  M=$2; P=$3
  off
  iptables -N TBRO_IN; iptables -N TBRO_OUT
  iptables -A TBRO_IN -i lo -j ACCEPT
  iptables -A TBRO_IN -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  iptables -A TBRO_IN -p tcp -s "$M" --dport "$P" -j ACCEPT
  iptables -A TBRO_IN -p udp --dport 68 -j ACCEPT
  iptables -A TBRO_IN -p icmp -j ACCEPT
  iptables -A TBRO_IN -j NFLOG --nflog-group 5
  iptables -A TBRO_IN -j DROP
  iptables -A TBRO_OUT -o lo -j ACCEPT
  iptables -A TBRO_OUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  iptables -A TBRO_OUT -p udp --dport 67 -j ACCEPT
  iptables -A TBRO_OUT -p icmp -j ACCEPT
  for u in firebird root; do
    iptables -A TBRO_OUT -m owner --uid-owner $u -m comment --comment "new-by-$u"
  done
  iptables -A TBRO_OUT -j NFLOG --nflog-group 6
  iptables -A TBRO_OUT -j DROP
  iptables -I INPUT 1 -j TBRO_IN
  iptables -I OUTPUT 1 -j TBRO_OUT
  : > /root/tbro-in.log; : > /root/tbro-out.log
  systemd-run --quiet --unit tbro-in  bash -c 'exec tcpdump -l -nn -tttt -i nflog:5 >> /root/tbro-in.log 2>&1'
  systemd-run --quiet --unit tbro-out bash -c 'exec tcpdump -l -nn -tttt -i nflog:6 >> /root/tbro-out.log 2>&1'
  sleep 1
  systemctl is-active tbro-in tbro-out
  ;;
off) off ;;
show)
  iptables -L TBRO_OUT -v -n -x 2>/dev/null
  iptables -L TBRO_IN -v -n -x 2>/dev/null
  echo "== out log: $(grep -c ' IP' /root/tbro-out.log 2>/dev/null) packets =="
  grep ' IP' /root/tbro-out.log 2>/dev/null | awk '{sub(/\.[0-9]+$/,"",$4); print $4,$5,$6,$7}' | sort | uniq -c | sort -rn | head -${2:-25}
  echo "== in log: $(grep -c ' IP' /root/tbro-in.log 2>/dev/null) packets =="
  grep ' IP' /root/tbro-in.log 2>/dev/null | awk '{sub(/\.[0-9]+$/,"",$4); print $4,$5,$6}' | sort | uniq -c | sort -rn | head -10
  ;;
*) echo "usage: fw-receiveonly.sh on <master-addr> <node-port> | off | show"; exit 2 ;;
esac
