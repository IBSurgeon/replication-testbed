"""Publication modes of a master database: all and keyed (hqcluster-node
protocol minor 39).

Mode all publishes every table and a new table joins by itself (HQbird
2024); mode keyed publishes only tables with a key, and a new table waits
for a sync. The replica must skip updates and deletes of tables without a
key (skip_upddel_without_pk), or it stops.

Steps, on the first test database (Firebird 4/5 only):
  all       switch to mode all (dry run, then the change); a new table with
            a key and one without are published with no sync; their rows
            reach the replicas;
  keyless   UPDATE and DELETE of the table without a key: the replica goes
            on, its counter skipped_upddel_records grows;
  skipoff   the skip key off on a replica: alert replica_keyless_not_skipped;
            on again: the alert clears, rows arrive;
  exclude   a table the operator took out stays out in mode all, a sync
            does not bring it back;
  verify    a verify over the published tables passes and leaves the table
            without a key out;
  reinit    a reinit keeps the publication and the mode;
  keyed     switch to mode keyed: the table without a key leaves; a new
            table is not published (alert master_tables_unpublished), one
            made with ENABLE PUBLICATION is; a sync publishes the late
            table and says so (widened, alert publication_widened);
  back      keyed to all again: the operator's list is kept, no reinit;
  rule      a second test database with no saved mode: a database the node
            synced before is keyed; after INCLUDE ALL it is all;
  rcm       the same call through RCM, and the mode in its database list.
The test tables are dropped at the end (the drop replicates).
"""
import base64
import time

from tblib import ops
from tblib.cluster import LEGACY_ENGINES, TbError, log
from tblib.results import Results

from . import _rcm
from ._common import converge_and_record, pick_replicas, replica_record
from .disasters import node_svc, wait_node

HELP = "publication modes all and keyed, tables without a key, the replica skip key (node minor 39)"

K, NK, OUT, LATE, EP = "TB_PM_K", "TB_PM_NK", "TB_PM_OUT", "TB_PM_LATE", "TB_PM_EP"
ALL_TABLES = (K, NK, OUT, LATE, EP)
SKIP_KEY = "skip_upddel_without_pk"
STEPS = "all,keyless,skipoff,exclude,verify,reinit,keyed,back,rule,rcm"


def add_args(p):
    p.add_argument("--db", default="", help="db_id; default: the first test database")
    p.add_argument("--replicas", default="all")
    p.add_argument("--steps", default=STEPS, help=f"comma list; default: {STEPS}")
    p.add_argument("--catchup-timeout", type=int, default=300)
    p.add_argument("--alert-timeout", type=int, default=240)
    p.add_argument("--keep", action="store_true", help="leave the test tables and the mode as the test made them")


def sql(cl, host, db, script, check=True):
    r = cl.hostctl(host, "sql", {"db": db, "sql_b64": base64.b64encode(script.encode()).decode()}, check=False)
    if check and (not r or not r.get("ok")):
        raise TbError(f"[{host}] sql on {db} failed: {(r or {}).get('out', '')[-400:]}")
    return (r or {}).get("out", "")


def rows(cl, host, db, table):
    counts = cl.hostctl(host, "counts", {"db": db}) or {}
    return (counts.get(table) or {}).get("rows")


def wait_rows(cl, host, db, table, want, timeout):
    end = time.time() + timeout
    n = None
    while time.time() < end:
        n = rows(cl, host, db, table)
        if n == want:
            return n
        time.sleep(8)
    return n


def insert(cl, db, table, first, count):
    sql(cl, cl.cfg.master, db, "\n".join(
        f"insert into {table} (ID, V) values ({i}, 'x');" for i in range(first, first + count)) + "\ncommit;")


def tables(cl, db_id):
    st, doc = cl.api(cl.cfg.master, "GET", f"/v1/databases/{db_id}/publication/tables", check_status=False)
    if st != 200:
        raise TbError(f"GET publication/tables: HTTP {st} {doc}")
    return doc, {t["name"]: t for t in doc.get("tables", [])}


def set_mode(cl, db_id, mode, dry_run=False):
    st, rep = cl.api(cl.cfg.master, "PUT", f"/v1/databases/{db_id}/publication/mode",
                     {"mode": mode, "dry_run": dry_run}, check_status=False)
    if st != 200:
        raise TbError(f"PUT publication/mode {mode} dry_run={dry_run}: HTTP {st} {rep}")
    return rep


def put_disabled(cl, db_id, disabled):
    st, rep = cl.api(cl.cfg.master, "PUT", f"/v1/databases/{db_id}/publication/tables",
                     {"disabled": disabled}, check_status=False)
    if st != 200:
        raise TbError(f"PUT publication/tables {disabled}: HTTP {st} {rep}")
    return rep


def alert(cl, host, code, db_id=None):
    _, al = cl.api(host, "GET", "/v1/alerts")
    hit = [x for x in (al or []) if x.get("code") == code and (db_id is None or x.get("database") == db_id)]
    return hit[0] if hit else None


def wait_alert(cl, host, code, db_id, want, timeout):
    """Waits until the alert is there (want) or gone. Returns the alert or None."""
    end = time.time() + timeout
    while True:
        a = alert(cl, host, code, db_id)
        if bool(a) == want or time.time() >= end:
            return a
        time.sleep(10)


def skipped(cl, rep, rdb_id):
    _, s = cl.api(rep, "GET", "/v1/stats")
    for d in (s or {}).get("databases", []):
        if d.get("db_id") == rdb_id:
            return d.get("skipped_upddel_records") or 0
    return None


def saved_mode(cl, db_id):
    _, s = cl.api(cl.cfg.master, "GET", "/v1/stats")
    for d in (s or {}).get("databases", []):
        if d.get("db_id") == db_id:
            return d.get("publication_mode") or ""
    return ""


def skip_set(cl, rep, rdb_id, value):
    st, r = cl.api(rep, "POST", "/v1/engine/params",
                   {"target": {"db_ids": [rdb_id]}, "set": {SKIP_KEY: value}}, check_status=False)
    if st != 200:
        raise TbError(f"[{rep}] set {SKIP_KEY}={value}: HTTP {st} {r}")
    ops.restart_firebird(cl, rep, f"test bed pubmode: {SKIP_KEY}={value}")
    return r


def check_interval(cl, sec):
    """limits.publication_check_interval_sec of the master; the node reads it
    at start. Returns the value it had."""
    m = cl.cfg.master
    _, doc = cl.api(m, "GET", "/v1/config")
    cfg = (doc or {}).get("config") or doc or {}
    was = (cfg.get("limits") or {}).get("publication_check_interval_sec")
    st, r = cl.api(m, "PUT", "/v1/config", {"limits": {"publication_check_interval_sec": sec}}, check_status=False)
    if st != 200:
        raise TbError(f"PUT /v1/config limits.publication_check_interval_sec={sec}: HTTP {st} {r}")
    node_svc(cl, m, "restart")
    if not wait_node(cl, m, 180):
        raise TbError("the master node did not come back after the restart")
    return was


def run(cl, a):
    res = Results("pubmode", vars(a).copy())
    m = cl.cfg.master
    if cl.fb_engine(m) in LEGACY_ENGINES:
        res.record("engine", "SKIP", note=f"HQbird {cl.fb_engine(m)} has no publications")
        return res.finish()
    dbs = cl.test_dbs(which=a.db or "all")
    if not dbs:
        raise TbError("no test databases (run 'tb.py dbs prepare')")
    d = dbs[0]
    db_id, path = d["db_id"], d["path"]
    reps = pick_replicas(cl, a.replicas)
    rpath = {r: cl.replica_path(r, path) for r in reps}
    steps = [s.strip() for s in a.steps.split(",") if s.strip()]
    doc, _ = tables(cl, db_id)
    mode0 = doc.get("mode")
    if not mode0:
        res.record("node", "SKIP", note="the node sends no publication mode (older than protocol minor 39)")
        return res.finish()
    log(f"{path}: mode {mode0} (saved: {saved_mode(cl, db_id) or 'no'}), replicas {reps}")
    # Tables an earlier run left behind with --keep would make CREATE fail.
    stale = [t for t in reversed(ALL_TABLES) if t in tables(cl, db_id)[1]]
    if stale and set(steps) - {"rcm", "rule"}:
        log(f"dropping the tables an earlier run left: {stale}")
        put_disabled(cl, db_id, [])
        sql(cl, m, path, "\n".join(f"drop table {t};" for t in stale) + "\ncommit;", check=False)
    k_rows = 0          # rows of K written so far: the marker that the replica goes on
    interval_was = None
    made = []

    def create(name, ddl):
        sql(cl, m, path, ddl + "\ncommit;")
        made.append(name)

    def marker(case, count=10):
        """Rows of K written now reach every replica: the replica is not stopped."""
        nonlocal k_rows
        insert(cl, path, K, k_rows + 1, count)
        k_rows += count
        got = {r: wait_rows(cl, r, rpath[r], K, k_rows, a.catchup_timeout) for r in reps}
        res.record(case, "PASS" if all(v == k_rows for v in got.values()) else "FAIL", note=f"{K} want {k_rows}, got {got}")

    try:
        # The rule for a database with no saved mode runs first, on another
        # database: this test saves the mode of its own one.
        if "rule" in steps:
            other = [x for x in cl.test_dbs(which="all") if x["db_id"] != db_id]
            unsaved = [x for x in other if not saved_mode(cl, x["db_id"])]
            if not unsaved:
                res.record("rule: a database with no saved mode", "SKIP",
                           note="every other test database has a saved mode (needs one synced only by an older node)")
            else:
                o = unsaved[0]
                od, _ = tables(cl, o["db_id"])
                res.record("rule: a database an older node synced is keyed", "PASS" if od.get("mode") == "keyed" else "FAIL",
                           note=f"mode={od.get('mode')}")
                res.record("rule: a check saves no mode", "PASS" if not saved_mode(cl, o["db_id"]) else "FAIL",
                           note=f"saved={saved_mode(cl, o['db_id'])!r}")
                sql(cl, m, o["path"], "alter database include all to publication;\ncommit;")
                od, _ = tables(cl, o["db_id"])
                res.record("rule: after INCLUDE ALL the database is all", "PASS" if od.get("mode") == "all" else "FAIL",
                           note=f"mode={od.get('mode')}")
                cl.api(m, "POST", f"/v1/databases/{o['db_id']}/publication", {})
                time.sleep(3)
                res.record("rule: the first sync saves the mode", "PASS" if saved_mode(cl, o["db_id"]) == "all" else "FAIL",
                           note=f"saved={saved_mode(cl, o['db_id'])!r}")

        put_disabled(cl, db_id, [])
        if "all" in steps:
            dry = set_mode(cl, db_id, "all", dry_run=True)
            _, by = tables(cl, db_id)
            res.record("all: a dry run changes nothing", "PASS" if tables(cl, db_id)[0].get("mode") == mode0 and dry.get("dry_run") else "FAIL",
                       note=f"mode stays {mode0}; include={len(dry.get('include') or [])} keyless={dry.get('keyless')}")
            real = set_mode(cl, db_id, "all")
            doc, by = tables(cl, db_id)
            same = (dry.get("statements") or []) == (real.get("statements") or [])
            res.record("all: the change runs what the dry run said", "PASS" if same and doc.get("mode") == "all" else "FAIL",
                       note=f"mode={doc.get('mode')} statements={real.get('statements')}")
            res.record("all: the mode is saved", "PASS" if saved_mode(cl, db_id) == "all" else "FAIL", note=saved_mode(cl, db_id))
            again = set_mode(cl, db_id, "all", dry_run=True)
            res.record("all: a second switch has nothing to do", "PASS" if not again.get("statements") else "FAIL",
                       note=str(again.get("statements")))
        create(K, f"recreate table {K} (ID integer not null primary key, V varchar(10));")
        create(NK, f"recreate table {NK} (ID integer not null, V varchar(10));")
        if "all" in steps:
            _, by = tables(cl, db_id)
            ok = by.get(K, {}).get("published") and by.get(NK, {}).get("published") and not by.get(NK, {}).get("key")
            res.record("all: new tables are published with no sync, also one without a key", "PASS" if ok else "FAIL",
                       note=f"{K}={by.get(K, {}).get('published')} {NK}={by.get(NK, {}).get('published')}")
            insert(cl, path, NK, 1, 20)
            marker("all: rows of the new table with a key reach the replicas", 20)
            got = {r: wait_rows(cl, r, rpath[r], NK, 20, a.catchup_timeout) for r in reps}
            res.record("all: inserts of the table without a key reach the replicas",
                       "PASS" if all(v == 20 for v in got.values()) else "FAIL", note=f"{NK} want 20, got {got}")

        if "keyless" in steps and "all" in steps:
            rid = {r: (replica_record(cl, r, path) or {}).get("db_id") for r in reps}
            before = {r: skipped(cl, r, rid[r]) for r in reps}
            sql(cl, m, path, f"update {NK} set V = 'y' where ID <= 5;\ndelete from {NK} where ID > 15;\ncommit;")
            marker("keyless: the replica goes on after UPDATE and DELETE of a table without a key")
            time.sleep(20)
            after = {r: skipped(cl, r, rid[r]) for r in reps}
            grew = all((after[r] or 0) > (before[r] or 0) for r in reps)
            res.record("keyless: skipped_upddel_records grows", "PASS" if grew else "FAIL", note=f"before {before}, after {after}")
            left = {r: rows(cl, r, rpath[r], NK) for r in reps}
            res.record("keyless: the replica keeps the rows the master deleted (by design)",
                       "PASS" if all(v == 20 for v in left.values()) else "FAIL",
                       note=f"master {rows(cl, m, path, NK)}, replicas {left}")
            bad = {r: (replica_record(cl, r, path) or {}).get("state") for r in reps}
            res.record("keyless: the replica database is not in a fault", "PASS" if all(v not in ("FAILED", "PAUSED") for v in bad.values()) else "FAIL",
                       note=str(bad))

        if "skipoff" in steps:
            r0 = reps[0]
            rid0 = (replica_record(cl, r0, path) or {}).get("db_id")
            code = "replica_keyless_not_skipped"
            try:
                skip_set(cl, r0, rid0, "false")
                hit = wait_alert(cl, r0, code, rid0, True, a.alert_timeout)
                res.record(f"skipoff: {r0} warns when the skip key is off", "PASS" if hit and hit.get("severity") == "warn" else "FAIL",
                           note=str(hit)[:300])
            finally:
                skip_set(cl, r0, rid0, "true")
            gone = wait_alert(cl, r0, code, rid0, False, a.alert_timeout)
            res.record(f"skipoff: the alert clears when the key is on again", "PASS" if not gone else "FAIL", note=str(gone)[:200])
            marker("skipoff: rows arrive after the key is on again")

        if "exclude" in steps:
            create(OUT, f"recreate table {OUT} (ID integer not null primary key, V varchar(10));")
            rep = put_disabled(cl, db_id, [OUT])
            insert(cl, path, OUT, 1, 10)
            marker("exclude: the replica goes on")
            got = {r: rows(cl, r, rpath[r], OUT) for r in reps}
            res.record("exclude: rows of a table taken out do not arrive", "PASS" if all(v == 0 for v in got.values()) else "FAIL",
                       note=f"{OUT} on the replicas: {got}")
            cl.api(m, "POST", f"/v1/databases/{db_id}/publication", {})
            doc, by = tables(cl, db_id)
            ok = by.get(OUT, {}).get("disabled") and not by.get(OUT, {}).get("published") and doc.get("mode") == mode_now(doc)
            res.record("exclude: a sync keeps it out", "PASS" if ok else "FAIL",
                       note=f"mode={doc.get('mode')} published={by.get(OUT, {}).get('published')} disabled={by.get(OUT, {}).get('disabled')}")

        if "verify" in steps:
            for r in reps:
                st, ver = cl.api(m, "POST", f"/v1/databases/{db_id}/verify", {"to": cl.h(r)["node_id"]},
                                 timeout=300, check_status=False)
                names = [t.get("table") for t in (ver or {}).get("tables", [])]
                src = (ver or {}).get("master_tables_source") or ((ver or {}).get("master") or {}).get("tables_source")
                if src != "publication":
                    res.record(f"verify: {r}", "SKIP", note=f"the table list is not the publication (source {src})")
                    continue
                ok = st == 200 and ver.get("ok") and NK not in names and K in names
                res.record(f"verify: {r} passes and leaves the table without a key out", "PASS" if ok else "FAIL",
                           note=f"HTTP {st} ok={(ver or {}).get('ok')} tables={len(names)} {NK} in list: {NK in names}")

        if "reinit" in steps:
            doc, by = tables(cl, db_id)
            pub0 = sorted(n for n, t in by.items() if t.get("published"))
            for r in reps:
                op = ops.reinit(cl, db_id, r, mode="standard")
                res.record(f"reinit: {r} in mode {doc.get('mode')}", "PASS" if op.get("state") == "succeeded" else "FAIL",
                           note=str(op.get("error") or ""))
            doc2, by2 = tables(cl, db_id)
            pub1 = sorted(n for n, t in by2.items() if t.get("published"))
            res.record("reinit: the publication and the mode are the same after it",
                       "PASS" if pub0 == pub1 and doc2.get("mode") == doc.get("mode") else "FAIL",
                       note=f"mode {doc.get('mode')} -> {doc2.get('mode')}, published {len(pub0)} -> {len(pub1)}")
            marker("reinit: rows arrive after the reinit")

        if "keyed" in steps:
            dry = set_mode(cl, db_id, "keyed", dry_run=True)
            real = set_mode(cl, db_id, "keyed")
            doc, by = tables(cl, db_id)
            exc = dry.get("exclude") or []
            ok = (doc.get("mode") == "keyed" and (dry.get("statements") or []) == (real.get("statements") or [])
                  and NK in exc and K not in exc and not by.get(NK, {}).get("published") and by.get(K, {}).get("published"))
            res.record("keyed: the table without a key leaves, the others stay", "PASS" if ok else "FAIL",
                       note=f"mode={doc.get('mode')} exclude={exc} statements={real.get('statements')}")
            if "exclude" in steps:
                res.record("keyed: the operator's list is kept", "PASS" if by.get(OUT, {}).get("disabled") and not by.get(OUT, {}).get("published") else "FAIL",
                           note=f"{OUT}: {by.get(OUT)}")
            interval_was = check_interval(cl, 60)
            create(LATE, f"recreate table {LATE} (ID integer not null primary key, V varchar(10));")
            insert(cl, path, LATE, 1, 5)
            _, by = tables(cl, db_id)
            res.record("keyed: a new table is not published", "PASS" if not by.get(LATE, {}).get("published") else "FAIL")
            hit = wait_alert(cl, m, "master_tables_unpublished", db_id, True, a.alert_timeout)
            res.record("keyed: the master warns of the table with a key that is not published",
                       "PASS" if hit and LATE in (hit.get("message") or "") else "FAIL", note=str(hit)[:300])
            create(EP, f"recreate table {EP} (ID integer not null primary key, V varchar(10)) enable publication;")
            insert(cl, path, EP, 1, 5)
            got = {r: wait_rows(cl, r, rpath[r], EP, 5, a.catchup_timeout) for r in reps}
            _, by = tables(cl, db_id)
            res.record("keyed: a table made with ENABLE PUBLICATION is published at once",
                       "PASS" if by.get(EP, {}).get("published") and all(v == 5 for v in got.values()) else "FAIL",
                       note=f"published={by.get(EP, {}).get('published')} rows {got}")
            st, out = cl.api(m, "POST", f"/v1/databases/{db_id}/publication", {})
            wid = (out or {}).get("widened") or []
            res.record("keyed: a sync publishes the late table and names it", "PASS" if LATE in wid else "FAIL", note=f"widened={wid}")
            hit = wait_alert(cl, m, "publication_widened", db_id, True, 60)
            res.record("keyed: alert publication_widened", "PASS" if hit else "FAIL", note=str(hit)[:300])
            gone = wait_alert(cl, m, "master_tables_unpublished", db_id, False, a.alert_timeout)
            res.record("keyed: the unpublished alert clears after the sync", "PASS" if not gone else "FAIL", note=str(gone)[:200])
            insert(cl, path, LATE, 6, 5)
            marker("keyed: the replica goes on")
            got = {r: wait_rows(cl, r, rpath[r], LATE, 5, a.catchup_timeout) for r in reps}
            res.record("keyed: only the rows written after the sync arrive", "PASS" if all(v == 5 for v in got.values()) else "FAIL",
                       note=f"{LATE}: master 10, replicas {got}")

        if "back" in steps:
            gen0 = {r: (replica_record(cl, r, path) or {}).get("generation") for r in reps}
            dry = set_mode(cl, db_id, "all", dry_run=True)
            set_mode(cl, db_id, "all")
            doc, by = tables(cl, db_id)
            inc = dry.get("include") or []
            ok = doc.get("mode") == "all" and NK in inc and by.get(NK, {}).get("published") and OUT not in inc
            res.record("back: keyed to all brings the table without a key in, not the operator's", "PASS" if ok else "FAIL",
                       note=f"mode={doc.get('mode')} include={inc}")
            marker("back: rows arrive, no reinit is needed")
            gen1 = {r: (replica_record(cl, r, path) or {}).get("generation") for r in reps}
            res.record("back: the replica generation is the same", "PASS" if gen0 == gen1 else "FAIL", note=f"{gen0} -> {gen1}")

        if "rcm" in steps:
            if not _rcm.ready(cl):
                res.record("rcm", "SKIP", note="no RCM, or no rcm_user / rcm_password in the local config")
            else:
                mid = cl.h(m)["node_id"]
                base = f"/v1/nodes/{mid}/databases/{db_id}/publication/mode"
                cur = tables(cl, db_id)[0].get("mode")
                other = "keyed" if cur == "all" else "all"
                st, plan = _rcm.api(cl, "PUT", base, {"mode": other, "dry_run": True})
                res.record("rcm: a dry run through RCM", "PASS" if st == 200 and (plan or {}).get("dry_run") and (plan or {}).get("mode") == other else "FAIL",
                           note=f"HTTP {st} {str(plan)[:200]}")
                st, bad = _rcm.api(cl, "PUT", base, {"mode": "everything"})
                res.record("rcm: a mode that is no mode is refused", "PASS" if st == 400 and ((bad or {}).get("error") or {}).get("code") == "bad_mode" else "FAIL",
                           note=f"HTTP {st} {bad}")
                st, _ = _rcm.api(cl, "PUT", base, {"mode": cur})
                _rcm.poll_now(cl)
                seen = None
                for _ in range(12):
                    st, pairs = _rcm.api(cl, "GET", "/v1/databases")
                    for g in (pairs or {}).get("databases", []):
                        for s in g.get("masters", []):
                            if s.get("node_id") == mid and s.get("db_id") == db_id:
                                seen = s.get("publication_mode")
                    if seen == cur:
                        break
                    time.sleep(10)
                res.record("rcm: the database list has the mode", "PASS" if seen == cur else "FAIL", note=f"node {cur}, RCM {seen}")
    finally:
        try:
            if interval_was is not None:
                check_interval(cl, interval_was)
            if not a.keep:
                put_disabled(cl, db_id, [])
                # Also the tables an earlier run left behind with --keep.
                left = [t for t in reversed(ALL_TABLES) if t in tables(cl, db_id)[1]]
                if left:
                    sql(cl, m, path, "\n".join(f"drop table {t};" for t in left) + "\ncommit;", check=False)
                if tables(cl, db_id)[0].get("mode") != mode0:
                    set_mode(cl, db_id, mode0)
        except TbError as e:
            log(f"cleanup: {e}")
    if not a.keep:
        converge_and_record(cl, res, "replicas match after the test tables are dropped", [path], a.catchup_timeout, reps)
    return res.finish()


def mode_now(doc):
    return doc.get("mode")
