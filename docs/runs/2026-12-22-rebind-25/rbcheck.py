#!/usr/bin/env python3
"""rbcheck.py TAG: every journalled batch is in the current master; longest gap
between two commits of the application per database."""
import subprocess, sys
import rbhost as H
T = sys.argv[1]; M = open("/data/client/master").read()
for d in ("big", "mid", "small"):
    j = [l.split() for l in open("/data/client/journal.%s.%s" % (T, d))]
    o = subprocess.run([H.BIN + "isql", "-q", "-b", "-pag", "0", "%s/3050:%s" % (M, H.path(d))], env=H.ENV, text=True,
                       input="set heading off; select '#'||tag from ev where tag starting with '%s-';\n" % T, stdout=subprocess.PIPE).stdout
    have = {l.strip()[1:] for l in o.splitlines() if l.strip().startswith("#")}
    miss = [x[2] for x in j if x[2] not in have]; extra = have - {x[2] for x in j}
    gap = max(((float(b[0]) - float(a[0])), a[1], b[1]) for a, b in zip(j, j[1:]))
    by = {}
    for x in j: by[x[1]] = by.get(x[1], 0) + 1
    print("%-9s journalled %d %s, missing in %s: %s, not journalled but there: %d, longest gap %.1f s (%s -> %s)" % (d, len(j), by, M, miss or 0, len(extra), gap[0], gap[1], gap[2]))
