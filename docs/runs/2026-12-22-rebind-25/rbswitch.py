#!/usr/bin/env python3
"""Variant B on HQbird 2.5: the master role moves to another host, every copy
stays in place. Runs on hostc (the RCM host). Other databases of the same
Firebird are not in the lists: a restart touches them too.

  rbswitch.py FROM TO THIRD DB [DB ...] [--wait SEC] [--stop-after fence|rebind] [--resume]

Exit 0: switched. Exit 3: refused before the point of no return, FROM is the
master again."""
import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ControlMaster=auto",
       "-o", "ControlPath=/root/.ssh/cm-%h", "-o", "ControlPersist=120", "-o", "ConnectTimeout=5"]
POOL = ThreadPoolExecutor(16)
T0 = time.time()


def say(m):
    print("%7.1f  %s" % (time.time() - T0, m), flush=True)


class Bad(Exception):
    pass


def on(host, *args, check=True):
    q = " ".join("'%s'" % a.replace("'", "'\\''") for a in args)
    p = subprocess.run(SSH + [host, "python3 /root/rb/rbhost.py " + q], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL)
    try:
        r = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        r = {"ok": False, "err": "rc %d: %s" % (p.returncode, p.stdout[-300:])}
    if check and not r["ok"]:
        raise Bad("%s %s: %s" % (host, " ".join(args[:2]), r["err"]))
    return r["r"] if r["ok"] else r


def par(calls):
    """[(host, args...)] at the same time; results in order; the first error raises."""
    return [f.result() for f in [POOL.submit(on, *c) for c in calls]]


def router(addr):
    with open("/data/client/master", "w") as f:
        f.write(addr)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("frm"), p.add_argument("to"), p.add_argument("third"), p.add_argument("dbs", nargs="+")
    p.add_argument("--wait", type=int, default=60)
    p.add_argument("--stop-after", default="")
    p.add_argument("--keep-seq", action="store_true", help="wrong on purpose: FROM keeps its sequence")
    p.add_argument("--resume", action="store_true", help="finish a switch stopped after step 2")
    a = p.parse_args()
    F, T, N, DBS = a.frm, a.to, a.third, a.dbs
    reps = [T, N]

    global T0
    if a.resume:
        return rebind(F, T, N, DBS, a)

    # 0. checks while the applications work
    g1 = dict(zip(DBS, [h["guid"] for h in par([(F, "hdr", d) for d in DBS])]))
    for h in reps:
        for d, x in zip(DBS, par([(h, "hdr", d) for d in DBS])):
            if x["master_guid"].strip("{}") != g1[d].strip("{}"):
                raise Bad("%s on %s follows %s, not %s" % (d, h, x["master_guid"], g1[d]))
    say("0 checked: %s is the master, %s and %s follow it" % (F, T, N))

    # 1. fence: no writer, the last segment archived
    T0 = time.time()
    router("")
    par([(F, "shut", d, "single") for d in DBS])
    par([(F, "closeseg", d) for d in DBS])
    par([(F, "shut", d, "full") for d in DBS])
    S = {d: max([s["seq"] for s in x] or [0]) for d, x in zip(DBS, par([(F, "segs", d, "arch") for d in DBS]))}
    say("1 %s closed, last segments S = %s" % (F, S))

    # 2. both replicas applied exactly S
    end = time.time() + a.wait
    while True:
        lag = []
        for h in reps:
            for d, c in zip(DBS, par([(h, "ctl", d) for d in DBS])):
                got = c[0].get("seq") if len(c) == 1 else None
                act = c[0].get("active") if len(c) == 1 else None
                if got != S[d]:
                    lag.append("%s/%s applied %s of %d" % (h, d, got, S[d]))
                elif act:
                    lag.append("%s/%s: %d open transactions in the control file" % (h, d, act))
        if not lag or time.time() > end:
            break
        time.sleep(0.5)
    if lag:
        say("2 REFUSED: " + "; ".join(lag))
        par([(F, "online", d, "normal") for d in DBS])
        router(F)
        say("  %s is open again" % F)
        return 3
    say("2 both replicas applied S")
    if a.stop_after == "fence":
        return 0
    return rebind(F, T, N, DBS, a)


def single(h, d):
    if "single-user" not in on(h, "hdr", d)["attributes"]:
        on(h, "online" if "shutdown" in on(h, "hdr", d)["attributes"] else "shut", d, "single")


def rebind(F, T, N, DBS, a):
    reps = [T, N]
    # 3-4. the point of no return: no replication records, then the new GUIDs
    none = json.dumps({d: "none" for d in DBS})
    par([(h, "roles", none) for h in (F, T, N)])
    par([(h, "fb", "restart") for h in (F, T, N)])
    say("3 replication records removed, Firebird restarted")
    [f.result() for f in [POOL.submit(single, h, d) for h in (F, T, N) for d in DBS]]
    r = par([(T, "newguid", d) for d in DBS])
    g2 = {d: x["after"]["guid"] for d, x in zip(DBS, r)}
    for d, x in zip(DBS, r):
        if x["after"]["guid"] == x["before"]["guid"] or x["after"]["seq"] or x["after"]["master_guid"]:
            raise Bad("%s on %s: %s" % (d, T, x))
    say("3 %s: new GUIDs, sequence 0: %s" % (T, g2))
    for h in (F, N):
        keep = ["keep"] if a.keep_seq and h == F else []
        REP = par([(h, "newguid", d, g2[d], *keep) for d in DBS])
        for d, x in zip(DBS, REP):
            if x["after"]["guid"] == x["before"]["guid"] or (x["after"]["seq"] and not keep) or \
                    x["after"]["master_guid"].strip("{}") != g2[d].strip("{}"):
                raise Bad("%s on %s: %s" % (d, h, x))
        say("  %s: sequences %s, after -replica {} %s" % (h, [x["before"]["seq"] for x in REP], [x["seq_after_clear"] for x in REP]))
    say("4 %s and %s: replicas of the new GUIDs, sequence 0" % (F, N))
    par([(h, "clean", d) for h in (F, T, N) for d in DBS])

    if a.stop_after == "rebind":
        return 0

    # 5-6. records, restart, open
    par([(T, "roles", json.dumps({d: "master" for d in DBS}))] +
        [(h, "roles", json.dumps({d: "replica" for d in DBS})) for h in (F, N)])
    par([(h, "online", d, "normal") for h in (F, N) for d in DBS])
    par([(h, "fb", "restart") for h in (F, T, N)])
    say("5 records written, Firebird restarted on the three hosts")
    par([(T, "online", d, "normal") for d in DBS])
    router(T)
    say("6 %s is open for the applications" % T)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Bad as e:
        say("FAILED: %s" % e)
        sys.exit(1)
