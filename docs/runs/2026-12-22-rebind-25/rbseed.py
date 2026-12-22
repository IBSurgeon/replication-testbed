#!/usr/bin/env python3
"""rbseed.py HOST DB: on the master host: a new replica of DB on HOST by hand
while the applications work (nbackup -L, copy, -N, -F -SEQUENCE, -replica {G})."""
import json, os, subprocess, sys
import rbhost as H, rbswitch as W
h, d = sys.argv[1:]
def x(c): subprocess.run(["ssh", h, c], check=True, stdin=subprocess.DEVNULL)
W.on(h, "roles", json.dumps({d: "none"})); W.on(h, "fb", "restart")
x("rm -f /data/%s/Incoming/* /data/%s/%s.fdb.delta" % (d, d, d))
g = H.hdr(d)["guid"]
H.run(H.BIN + "nbackup", "-L", H.spec(d))
try:
    subprocess.run(["rsync", "-W", H.path(d), h + ":" + H.path(d)], check=True)
finally:
    H.run(H.BIN + "nbackup", "-N", H.spec(d))
x("""chown firebird:firebird %s; cd /root/rb; python3 -c 'import rbhost as H; H.run(H.BIN+"nbackup","-F",H.spec("%s"),"-SEQUENCE"); H.run(H.BIN+"gfix","-replica","%s",H.spec("%s")); print(H.hdr("%s"))'; rm -f %s.delta""" % (H.path(d), d, g, d, d, H.path(d)))
W.on(h, "roles", json.dumps({d: "replica"})); W.on(h, "fb", "restart")
print("seeded", d, "on", h)
