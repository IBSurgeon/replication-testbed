#!/usr/bin/env python3
"""rbcmp.py SECONDS MASTER REPLICA... : digests equal on every host within SECONDS."""
import sys, time
import rbswitch as W
DBS = ["big", "mid", "small"]
end = time.time() + float(sys.argv[1]); hosts = [x for x in sys.argv[2:] if x not in DBS]; DBS = [x for x in sys.argv[2:] if x in DBS] or DBS; t0 = time.time()
while True:
    r = W.par([(h, "digest", d) for d in DBS for h in hosts])
    n = len(hosts); bad = [d for i, d in enumerate(DBS) if len({str(x) for x in r[i * n:i * n + n]}) != 1]
    if not bad or time.time() > end:
        break
    time.sleep(1)
for i, d in enumerate(DBS):
    print("%-9s %s" % (d, "SAME" if d not in bad else "DIFFERENT"), dict(zip(hosts, r[i * n:i * n + n])) if d in bad else r[i * n])
print("%s after %.0f s" % ("ALL SAME" if not bad else "FAIL", time.time() - t0))
