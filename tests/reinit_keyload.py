"""Smooth reinit under a load that changes primary keys (Firebird 4 and 5).

After a smooth reinit the replica replays transactions from the journal over
the image the master sent. A node before 2027.5.20 replayed every transaction
that committed in the segment `nbackup -L` closed and in the one before it,
although the image already held nearly all of them. Firebird cannot always
apply a change twice: an update whose old row is gone becomes an insert, and
when the update changed the primary key, that insert breaks the key. The
replica then stops at that block for good ("violation of PRIMARY or UNIQUE
KEY constraint", "At segment N, offset M"), its mailbox fills, and the master
shows LAGGING hours later.

The fixed node asks the image which commits it holds and replays only the
rest. This test puts a load of key changes on one database and reinits it
several times:

  1. create TB_KEYLOAD (primary key ID), publish it, seed 2000 rows, wait
     until every replica has them
  2. start the load, one isql call per batch of small transactions:
       - move the lowest key above the highest (an update of the primary key)
       - delete the temporary row and insert one with a new key
  3. N reinits, the load running. After each: the operation succeeded, the
     replica's generation went up, and after --gap seconds the replica has
     none of the alerts replica_replay_failed, replica_apply_stuck,
     replication_unrecoverable_error, apply_error, replication_stopped
  4. stop the load: every replica matches the master, and the fingerprint
     of TB_KEYLOAD (count, sum of keys, sum of values) is the same

With a master before the fix step 4 fails: the replica never catches up. In
step 3 a replica from 2027.5.20 raises replica_replay_failed; an older one
reports nothing.
"""
import threading
import time

from tblib import ops
from tblib.cluster import TbError, log
from tblib.results import Results

from ._common import converge_and_record, pick_replicas, replica_generation, replica_record, wait_generation_above
from .pubtables import sql

HELP = "smooth reinit under a load that changes primary keys: the replay leaves out what the image holds"

TABLE = "TB_KEYLOAD"
SEED = 2000
BAD = ("replica_replay_failed", "replica_apply_stuck", "replication_unrecoverable_error",
       "apply_error", "replication_stopped")
FINGERPRINT = (f"select 'FP=' || count(*) || ':' || coalesce(sum(ID), 0) || ':' || coalesce(sum(V), 0) "
               f"from {TABLE};")


def add_args(p):
    p.add_argument("--db", default="", help="db_id; default: the first test database")
    p.add_argument("--replicas", default="all")
    p.add_argument("--cycles", type=int, default=3)
    p.add_argument("--mode", default="smooth", help="reinit mode")
    p.add_argument("--gap", type=int, default=45, help="seconds of load after each reinit, before the alert check")
    p.add_argument("--batch", type=int, default=20,
                   help="key changes per isql call (at most 40: the script goes in one command line)")
    p.add_argument("--reinit-timeout", type=int, default=1800)
    p.add_argument("--refusal-timeout", type=int, default=600, help="smooth: retry while refused")
    p.add_argument("--catchup-timeout", type=int, default=600)


def fingerprint(cl, host, db):
    for line in sql(cl, host, db, FINGERPRINT).splitlines():
        if line.strip().startswith("FP="):
            return line.strip()[3:]
    return ""


def prepare_table(cl, db):
    master = cl.cfg.master
    try:
        fingerprint(cl, master, db)
        log(f"{TABLE} is there already")
        return
    except TbError:
        pass
    sql(cl, master, db, f"create table {TABLE} (ID bigint not null primary key, V integer, NOTE varchar(40));\n"
                        f"commit;\nalter database include table {TABLE} to publication;\ncommit;")
    sql(cl, master, db, "set term ^;\nexecute block as declare i int = 1; begin\n"
                        f"  while (i <= {SEED}) do begin insert into {TABLE} values (:i, 0, 'seed'); i = i + 1; end\n"
                        "end^\nset term ;^\ncommit;")


def batch_sql(n):
    # The new key is above every key in the table, so a move never fails on
    # the master, whatever an interrupted batch left behind.
    one = (f"update {TABLE} set ID = (select max(ID) from {TABLE}) + 1, V = V + 1, NOTE = 'moved' "
           f"where ID = (select min(ID) from {TABLE}); commit;\n"
           f"delete from {TABLE} where V < 0; commit;\n"
           f"insert into {TABLE} values ((select max(ID) from {TABLE}) + 7, -1, 'tmp'); commit;\n")
    return one * n


class KeyLoad(threading.Thread):
    """Batches of key changes on the master until stopped."""

    def __init__(self, cl, db, batch):
        super().__init__(daemon=True)
        self.cl, self.db, self.script = cl, db, batch_sql(batch)
        self.halt = threading.Event()
        self.batches, self.errors = 0, []

    def run(self):
        while not self.halt.is_set():
            try:
                sql(self.cl, self.cl.cfg.master, self.db, self.script)
                self.batches += 1
            except Exception as e:      # a reinit may drop the connection
                self.errors.append(str(e)[-200:])
                self.halt.wait(2)


def run(cl, a):
    dbs = cl.test_dbs()
    if not dbs:
        raise TbError("no test databases (run 'tb.py dbs prepare')")
    d = next((x for x in dbs if x["db_id"] == a.db), None) if a.db else dbs[0]
    if d is None:
        raise TbError(f"no test database {a.db}")
    res = Results("reinit_keyload", vars(a).copy())
    if cl.fb_engine(cl.cfg.master) not in ("4", "5"):
        res.record("reinit_keyload", "SKIP", note="needs Firebird 4 or 5 on the master (firebird.engine)")
        return res.finish()
    reps = pick_replicas(cl, a.replicas)

    prepare_table(cl, d["path"])
    seeded = fingerprint(cl, cl.cfg.master, d["path"])
    end = time.time() + min(a.catchup_timeout, 180)
    behind = list(reps)
    while behind and time.time() < end:
        for rep in list(behind):
            try:
                if fingerprint(cl, rep, cl.replica_path(rep, d["path"])) == seeded:
                    behind.remove(rep)
            except TbError:
                pass
        if behind:
            time.sleep(10)
    # A replica that differs here is not a failure of this test: every
    # reinit below replaces its copy.
    res.record("table on the replicas", "PASS",
               note=("differs before the first reinit: " + ", ".join(behind)) if behind else seeded)

    load = KeyLoad(cl, d["path"], max(1, min(a.batch, 40)))
    load.start()
    try:
        time.sleep(15)
        for cycle in range(1, a.cycles + 1):
            for rep in reps:
                case = f"c{cycle} {a.mode} -> {rep}"
                gen0 = replica_generation(cl, rep, d["path"])
                t0 = time.time()
                try:
                    op = ops.reinit(cl, d["db_id"], rep, mode=a.mode, timeout=a.reinit_timeout,
                                    refusal_timeout=a.refusal_timeout)
                except TbError as e:
                    res.record(f"{case} reinit", "FAIL", note=str(e)[:300])
                    continue
                ok = op.get("state") == "succeeded"
                log(f"{case}: {op.get('state')} in {int(time.time() - t0)}s, load batches {load.batches}")
                res.record(f"{case} reinit", "PASS" if ok else "FAIL", note=op.get("error", "") or op.get("state"))
                if not ok:
                    continue
                g = wait_generation_above(cl, rep, d["path"], gen0)
                res.record(f"{case} generation", "PASS" if g > gen0 else "FAIL", note=f"{gen0} -> {g}")
                time.sleep(a.gap)
                rec = replica_record(cl, rep, d["path"]) or {}
                raised = [x.get("code") for code in BAD
                          for x in ops.node_alerts(cl, rep, code=code, db_id=rec.get("db_id"))]
                res.record(f"{case} no apply alert", "FAIL" if raised else "PASS",
                           note=", ".join(sorted(set(raised))) or f"state {rec.get('state')}")
    finally:
        load.halt.set()
        load.join(timeout=120)
    res.record("load", "PASS" if load.batches > 0 else "FAIL",
               note=f"{load.batches} batches of key changes, {len(load.errors)} failed call(s)"
                    + (f": {load.errors[-1]}" if load.errors else ""))

    converge_and_record(cl, res, "converge", [d["path"]], a.catchup_timeout, reps)
    want = fingerprint(cl, cl.cfg.master, d["path"])
    for rep in reps:
        got, end = "", time.time() + a.catchup_timeout
        while time.time() < end:
            got = fingerprint(cl, rep, cl.replica_path(rep, d["path"]))
            if got == want:
                break
            time.sleep(10)
        res.record(f"{TABLE} on {rep}", "PASS" if got == want else "FAIL", note=f"master {want}, replica {got}")
    return res.finish()
