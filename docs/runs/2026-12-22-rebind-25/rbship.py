#!/usr/bin/env python3
"""Ships finished segments of every database this host is master of to the
other hosts, in order. Stands in for the HQbird node.

  rbship.py HOST [HOST ...]

/data/roles.json names the masters; /data/ship/<db>.json keeps what each host
got. /data/hold.<db>.<host> stops one target (a link that is down).
A segment of a GUID other than the database's own is never sent."""
import json
import os
import subprocess
import sys
import time

import rbhost as H

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ControlMaster=auto",
       "-o", "ControlPath=/root/.ssh/cm-%h", "-o", "ControlPersist=120", "-o", "ConnectTimeout=4"]


def send(host, db, f):
    src = "/data/%s/LogArch/%s" % (db, f)
    d = "/data/%s/" % db
    with open(src, "rb") as fh:
        p = subprocess.run(SSH + [host, "cat > {0}.in.tmp && chown firebird:firebird {0}.in.tmp && mv {0}.in.tmp {0}Incoming/{1}".format(d, f)],
                           stdin=fh, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p.returncode == 0


def main():
    hosts = sys.argv[1:]
    os.makedirs("/data/ship", exist_ok=True)
    while True:
        try:
            roles = json.load(open("/data/roles.json"))
        except (OSError, ValueError):
            roles = {}
        for db, role in roles.items():
            if role != "master":
                continue
            own = H.hdr(db)["guid"].upper()
            st = "/data/ship/%s.json" % db
            try:
                sent = json.load(open(st))
            except (OSError, ValueError):
                sent = {}
            late = set()  # strictly in order: nothing after a segment that did not go
            for s in H.segs(db, "arch"):
                if not s["complete"] or s["guid"] != own:
                    continue
                key = "%s#%d" % (s["guid"], s["seq"])
                for h in hosts:
                    if key in sent.get(h, []) or h in late:
                        continue
                    if os.path.exists("/data/hold.%s.%s" % (db, h)):
                        late.add(h)
                        continue
                    if send(h, db, s["file"]):
                        sent.setdefault(h, []).append(key)
                        with open(st + ".tmp", "w") as f:
                            json.dump(sent, f)
                        os.replace(st + ".tmp", st)
                    else:
                        late.add(h)
        time.sleep(1)


if __name__ == "__main__":
    main()
