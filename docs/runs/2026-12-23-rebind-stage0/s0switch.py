#!/usr/bin/env python3
"""The master role moves to another host by the steps of the re-bind plan
(2.5 and 3.0): gfix -shut full closes the last segment, the replica record of
the third host stays, the ring files of the journal stay, the control file 0:0
is written, the new master opens before the replicas are ready. Firebird
restarts once on each host.

  s0switch.py FROM TO THIRD DB [DB ...]

Uses rbhost.py, rbswitch.py, rbship.py of 2026-12-22-rebind-25 and s0.py on
each host. Runs on hostc."""
import json
import sys
import time

import rbswitch as W

DBS = sys.argv[4:]
F, T, N = sys.argv[1:4]


def s0(host, code):
    """Runs python code with s0 imported as S on the host; the last line is JSON."""
    import subprocess
    p = subprocess.run(W.SSH + [host, "cd /root/rb && python3 -"], input="import json, os, glob, s0 as S\n" + code, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if p.returncode:
        raise W.Bad("%s: %s" % (host, p.stdout[-500:]))
    return json.loads(p.stdout.strip().splitlines()[-1])


def par(calls):
    return [f.result() for f in [W.POOL.submit(s0, *c) for c in calls]]


def hold(on):
    for d in DBS:
        for h in (F, N):
            s0(T, "p='/data/hold.%s.%s'\n%s\nprint('1')" % (d, h, "open(p,'w').close()" if on else "os.path.exists(p) and os.remove(p)"))


FENCE = """
d = '%s'; g = S.hdr(d)['guid']
S.gfix(d, '-shut', 'full', '-force', '0')
t = S.time.time()
while True:
    s = S.arch_last(d, g); h = S.hdr(d); b = S.busy(d, s)
    if h['seq'] == s and not b or S.time.time() > t + 20:
        break
    S.time.sleep(0.1)
print(json.dumps({'g': g, 's': s, 'final': h['seq'] == s and not b, 'after': round(S.time.time() - t, 1), 'h': h, 'busy': b}))"""
READY = "print(json.dumps(S.applied('%s', '%s', %d)))"
MASTER = "print(json.dumps(S.new_master('%s')))"
BIND = "S.bind('%s', '%s', old=%r); print(json.dumps([S.hdr('%s'), S.ctl('%s')]))"


def main():
    W.T0 = time.time()
    W.router("")
    fence = dict(zip(DBS, par([(F, FENCE % d) for d in DBS])))
    slow = {d: x for d, x in fence.items() if not x["final"]}
    W.say("1 %s closed, S = %s%s" % (F, {d: x["s"] for d, x in fence.items()}, ", final after %s s" % [x["after"] for x in fence.values()] if not slow else ", NOT FINAL %s" % slow))
    if slow:
        return 2
    end = time.time() + 60
    while not all(par([(h, READY % (d, x["g"], x["s"])) for h in (T, N) for d, x in fence.items()])):
        if time.time() > end:
            W.say("2 REFUSED")
            return 3
        time.sleep(0.3)
    W.say("2 both replicas applied S")
    hold(True)
    g2 = dict(zip(DBS, par([(T, MASTER % d) for d in DBS])))
    W.on(T, "roles", json.dumps({d: "master" for d in DBS}))
    W.on(T, "fb", "restart")
    W.par([(T, "online", d, "normal") for d in DBS])
    W.router(T)
    W.say("3 %s is the master and open" % T)

    def replica(h, old):
        # One restart, before the file is changed: it ends the master role of
        # the old master and the replica thread that remembers G1. An empty
        # folder keeps the new thread away from the database.
        par([(h, "S.empty('%s'); print('1')" % d) for d in DBS])
        W.on(h, "roles", json.dumps({d: "replica" for d in DBS}))
        W.on(h, "fb", "restart")
        r = par([(h, BIND % (d, g2[d], fence[d]["g"] if old else None, d, d)) for d in DBS])
        for d, (x, c) in zip(DBS, r):
            if x["seq"] or x["master"].strip("{}").upper() != g2[d].strip("{}").upper() or [v["seq"] for v in c.values()] != [0]:
                raise W.Bad("%s on %s: %s %s" % (d, h, x, c))
        for d in DBS:
            s0(T, "p='/data/hold.%s.%s'\nos.path.exists(p) and os.remove(p)\nprint('1')" % (d, h))
        W.say("%s %s is a replica of the new master" % ("5" if old else "4", h))
    a, b = W.POOL.submit(replica, N, False), W.POOL.submit(replica, F, True)
    a.result(), b.result()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except W.Bad as e:
        W.say("FAILED: %s" % e)
        sys.exit(1)
