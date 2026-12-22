#!/usr/bin/env python3
"""The application: one writer per database, follows /data/client/master (the
address of the current master, as a router would). Every batch is one
transaction; a batch is written to the journal only after isql reports the
commit. After a switchover every journalled batch must be in the new master.

  rbload.py SECONDS TAG DB [DB ...]"""
import json
import os
import subprocess
import sys
import threading
import time

import rbhost as H

D = "/data/client/"
STOP = time.time() + float(sys.argv[1])
TAG = sys.argv[2]


def master():
    try:
        return open(D + "master").read().strip()
    except OSError:
        return ""


def batch(host, db, n):
    ev = "%s-%d" % (TAG, n)
    sql = """set term ^;
execute block as declare i int = 0; begin
  while (i < 40) do begin
    insert into t(n, v, b) values (%d, lpad('', mod(:i, 37) + 1, 'x') || '%s', rpad('doc %s ', 3000 + :i, 'abcdef '));
    i = i + 1; end
  update t set v = v || 'u' where n between %d and %d and mod(id, 7) = %d;
  delete from t where n = %d and mod(id, 11) = 0;
  insert into ev(tag) values ('%s');
end^
set term ;^
commit;
""" % (n, ev, ev, n - 3, n - 1, n % 7, n - 5, ev)
    p = subprocess.run([H.BIN + "isql", "-q", "-b", "%s/3050:%s" % (host, H.path(db))], input=sql,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=H.ENV, timeout=60)
    bad = p.returncode != 0 or "rror" in p.stdout or "tatement failed" in p.stdout
    return ev, not bad, p.stdout.strip()[-200:]


def worker(db):
    n = 10
    with open(D + "journal.%s.%s" % (TAG, db), "a", buffering=1) as j, open(D + "errors.%s.%s" % (TAG, db), "a", buffering=1) as e:
        while time.time() < STOP:
            h = master()
            if not h:
                time.sleep(0.2)
                continue
            n += 1
            try:
                ev, ok, out = batch(h, db, n)
            except subprocess.TimeoutExpired:
                ev, ok, out = "%s-%d" % (TAG, n), False, "timeout"
            if ok:
                j.write("%.2f %s %s\n" % (time.time(), h, ev))
                time.sleep(0.1)
            else:
                e.write(json.dumps([time.time(), h, ev, out]) + "\n")
                time.sleep(0.3)


os.makedirs(D, exist_ok=True)
ts = [threading.Thread(target=worker, args=(db,)) for db in sys.argv[3:]]
[t.start() for t in ts]
[t.join() for t in ts]
