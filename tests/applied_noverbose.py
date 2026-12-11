"""A replica without verbose_logging: the master must still learn how far it
applied (Firebird 4 and 5).

A node before 2027.5.24 took the applied segment only from the
"Segment N is replicated" lines of replication.log. Firebird writes them only
with verbose_logging = true. A replica without it (Firebird's default, and
what a replica taken over from another tool keeps) reported one number for
ever. The master then deleted nothing from <db>.LogArch ("kept for replica
...: applied through N"), its data check never compared, verify waited until
its timeout, and retention_blocked_by_apply blamed a replica that had applied
everything.

The fixed node also reads the number from Firebird's control file in the
replica's journal source folder. The test turns verbose_logging off for one
database on one replica, restarts Firebird there, and checks the steps
below. Every load is the one of reinit_keyload (isql batches on TB_KEYLOAD).

  setup            verbose_logging is false for the database, Firebird
                   restarted
  applied moves    under a load the master's ledger shows a growing
                   last_applied for the replica
  converge         the load stopped: rows match, last_applied reaches
                   last_acked, the replica's own last_segment_number is the same
  no verbose line  replication.log got no "is replicated" line for the
                   database during the load (else the test proves nothing)
  retention        the archive aged past retention_days, the master node
                   restarted, POST /v1/cleanuparchive: the aged segments the
                   replica applied are gone (all but the
                   retention_min_kept_segments tail), held_by is not
                   peer_not_applied, no retention_blocked_by_apply
  verify           POST /v1/databases/{id}/verify passes
  reinit           a smooth reinit under a load of key changes with a writing
                   transaction left open (so the replica replays several
                   segments): succeeded, no apply alert, rows and the table's
                   fingerprint match. A control file the reinit wrote must
                   not count as applied, or the master would not send the
                   segments to replay
  reinit, restart  the same, and the replica's node restarts right after the
                   reinit (it forgets the replay window)
  pending restart  a parameter changed on the replica without a Firebird
                   restart: the node still says pending_restart while
                   segments are applied
  node restart     the replica's node restarts: last_applied in the ledger
                   and last_segment_number on the replica do not go down

finally: the load stops, verbose_logging and the changed parameter go back
(--keep-off leaves verbose_logging off, to run other tests without it), and
Firebird on the replica restarts. Linux hosts.

With a replica node before the fix "applied moves", "converge" (applied seen
by the master) and "retention" fail.
"""
import contextlib
import time

from tblib import ops
from tblib.cluster import TbError, log
from tblib.results import Results

from ._common import converge_and_record, replica_generation, replica_record, wait_generation_above
from .disasters import node_svc, wait_node
from .engineparams import _params, _pending, _post, _value
from .peer_removed_retention import age, cleanup, ledger, segs
from .reinit_keyload import BAD, TABLE, KeyLoad, fingerprint, prepare_table

HELP = "a replica without verbose_logging: the master learns the applied segment from Firebird's control file"

KEY = "verbose_logging"
OTHER = "apply_idle_timeout"


def add_args(p):
    p.add_argument("--db", default="", help="db_id; default: the first test database")
    p.add_argument("--replica", default="", help="default: the first replica")
    p.add_argument("--seconds", type=int, default=180, help="length of the first load")
    p.add_argument("--hold", type=int, default=90, help="seconds the open transaction lives before each reinit starts")
    p.add_argument("--gap", type=int, default=45, help="seconds of load after each reinit, before the alert check")
    p.add_argument("--steps", default="load,retention,verify,reinit,reinit-restart,pending,restart",
                   help="comma list of the steps to run")
    p.add_argument("--keep-off", action="store_true", help="leave verbose_logging off at the end")
    p.add_argument("--reinit-timeout", type=int, default=1800)
    p.add_argument("--refusal-timeout", type=int, default=600, help="smooth: retry while refused")
    p.add_argument("--catchup-timeout", type=int, default=600)


def applied(cl, db_id, rid):
    return int((ledger(cl, db_id, rid) or {}).get("last_applied") or 0)


def replica_segment(cl, rep, rdb):
    """last_segment_number of the replica's own statistics: what RCM shows."""
    st, doc = cl.api(rep, "GET", "/v1/stats", check_status=False)
    for x in (doc or {}).get("databases") or [] if st == 200 else []:
        if x.get("db_id") == rdb:
            return int(x.get("last_segment_number") or 0)
    return 0


def held_by(cl, db_id):
    st, doc = cl.api(cl.cfg.master, "GET", "/v1/stats", check_status=False)
    for x in (doc or {}).get("databases") or [] if st == 200 else []:
        if x.get("db_id") == db_id:
            return (x.get("retention") or {}).get("held_by")
    return None


def verbose_lines(cl, rep, rlog, rp):
    """How many "is replicated" lines replication.log has for the database."""
    prog = ('/^[^ \\t]/ {ours = 0} /^[ \\t]+Database:/ {ours = ($2 == db)} '
            '/is replicated/ {if (ours) n++} END {print n + 0}')
    _, out, _ = cl.host(rep).run_raw(["awk", "-v", "db=" + rp, prog, rlog], check=False)
    try:
        return int((out or "0").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return -1


def fb_started(cl, rep):
    """When the Firebird unit became active (a restart changes it)."""
    _, out, _ = cl.host(rep).run_raw(
        ["systemctl", "show", "-p", "ActiveEnterTimestampMonotonic", "--value", cl.fb_service(rep)], check=False)
    return (out or "").strip()


def set_param(cl, rep, rdb, key, value):
    if value is None:
        return _post(cl, rep, {"target": {"db_ids": [rdb]}, "unset": [key]})
    return _post(cl, rep, {"target": {"db_ids": [rdb]}, "set": {key: value}})


def restart_node(cl, rep):
    node_svc(cl, rep, "restart")
    if not wait_node(cl, rep, 180):
        raise TbError(f"{rep}: the node did not come back after the restart")


@contextlib.contextmanager
def key_load(cl, path):
    """The load of reinit_keyload (isql batches; needs no fb-loadgen)."""
    load = KeyLoad(cl, path, 20)
    load.start()
    try:
        yield load
    finally:
        load.halt.set()
        load.join(timeout=120)


def step_load(cl, res, a, d, rep, rid, rdb, rp, rlog):
    lines0, a0 = verbose_lines(cl, rep, rlog, rp), applied(cl, d["db_id"], rid)
    seen, end = [a0], time.time() + a.seconds
    with key_load(cl, d["path"]):
        while time.time() < end:
            time.sleep(20)
            seen.append(applied(cl, d["db_id"], rid))
    grew = sum(1 for x, y in zip(seen, seen[1:]) if y > x)
    res.record("applied moves under the load", "PASS" if grew >= 1 else "FAIL",
               note=f"last_applied {seen[0]} -> {seen[-1]}, grew in {grew} of {len(seen) - 1} looks")
    converge_and_record(cl, res, "converge", [d["path"]], a.catchup_timeout, [rep])
    row = ledger(cl, d["db_id"], rid) or {}
    own = replica_segment(cl, rep, rdb)
    res.record("the replica's last_segment_number is what the master sees",
               "PASS" if own > a0 and own >= int(row.get("last_applied") or 0) else "FAIL",
               note=f"replica {own}, ledger applied {row.get('last_applied')} acked {row.get('last_acked')}")
    lines1 = verbose_lines(cl, rep, rlog, rp)
    res.record("no 'is replicated' line in replication.log", "PASS" if lines1 == lines0 >= 0 else "FAIL",
               note=f"{lines0} -> {lines1} line(s) for {rp}")


def step_retention(cl, res, d, rid):
    m, db_id, path = cl.cfg.master, d["db_id"], d["path"]
    _, c = cl.api(m, "GET", "/v1/config")
    limits = ((c or {}).get("config") or {}).get("limits") or {}
    days = int(limits.get("retention_days") or 0) or 2
    keep = int(limits.get("retention_min_kept_segments") or 0)
    aged = age(cl, m, path, days + 1)
    # The master's archive index keeps file times in memory.
    restart_node(cl, m)
    ap, end = 0, time.time() + 120
    while time.time() < end:            # the ledger is polled again after the start
        ap = applied(cl, db_id, rid)
        if aged and ap >= max(aged):
            break
        time.sleep(10)
    now = sorted(segs(cl, m, path))
    tail = set(now[-keep:]) if keep > 0 else set()
    expect = [s for s in aged if s <= ap and s not in tail]
    st, r = cleanup(cl, m, db_id)
    left = segs(cl, m, path)
    kept = [s for s in expect if s in left]
    why = held_by(cl, db_id)
    if not expect:
        res.record("retention deletes what the replica applied", "FAIL" if aged else "SKIP",
                   note=f"{len(aged)} aged segment(s), applied {ap}, kept tail {keep}: nothing to delete")
    else:
        res.record("retention deletes what the replica applied", "PASS" if st == 200 and not kept else "FAIL",
                   note=f"HTTP {st}; stage {r.get('stage')}; {len(expect) - len(kept)} of {len(expect)} gone; "
                        f"applied {ap}; still there: {kept[:10]}")
    res.record("held_by is not peer_not_applied", "FAIL" if why == "peer_not_applied" else "PASS", note=f"held_by {why!r}")
    al = [x for x in ops.node_alerts(cl, m, "retention_blocked_by_apply", db_id) if x.get("database") == db_id]
    res.record("no retention_blocked_by_apply", "FAIL" if al else "PASS", note=f"{len(al)} alert(s)")


def step_verify(cl, res, d, rid):
    st, ver = cl.api(cl.cfg.master, "POST", f"/v1/databases/{d['db_id']}/verify",
                     {"to": rid, "tables": TABLE}, timeout=600, check_status=False)
    ver = ver if isinstance(ver, dict) else {}
    res.record("verify", "PASS" if st == 200 and ver.get("ok") else "FAIL",
               note=f"HTTP {st} ok={ver.get('ok')} {str(ver.get('error') or ver.get('message') or '')[:200]}")


def step_reinit(cl, res, a, d, rep, rid, restart):
    case = "reinit, node restart" if restart else "reinit"
    m, path = cl.cfg.master, d["path"]
    load = KeyLoad(cl, path, 20)
    load.start()
    try:
        time.sleep(10)
        # A writing transaction open across several segments: the replica
        # replays them after the reinit.
        cl.hostctl(m, "hold-tx", {"db": path, "seconds": a.hold + 60})
        time.sleep(a.hold)
        gen0 = replica_generation(cl, rep, path)
        try:
            op = ops.reinit(cl, d["db_id"], rep, mode="smooth", timeout=a.reinit_timeout,
                            refusal_timeout=a.refusal_timeout)
        except TbError as e:
            res.record(f"{case}: smooth reinit", "FAIL", note=str(e)[:300])
            return
        ok = op.get("state") == "succeeded"
        res.record(f"{case}: smooth reinit", "PASS" if ok else "FAIL", note=op.get("error", "") or op.get("state"))
        if not ok:
            return
        if restart:
            restart_node(cl, rep)
        g = wait_generation_above(cl, rep, path, gen0)
        res.record(f"{case}: generation", "PASS" if g > gen0 else "FAIL", note=f"{gen0} -> {g}")
        time.sleep(a.gap)
        rec = replica_record(cl, rep, path) or {}
        raised = [x.get("code") for code in BAD for x in ops.node_alerts(cl, rep, code=code, db_id=rec.get("db_id"))]
        res.record(f"{case}: no apply alert", "FAIL" if raised else "PASS",
                   note=", ".join(sorted(set(raised))) or f"state {rec.get('state')}")
    finally:
        load.halt.set()
        load.join(timeout=120)
    converge_and_record(cl, res, f"{case}: converge", [path], a.catchup_timeout, [rep])
    want, got, end = fingerprint(cl, m, path), "", time.time() + a.catchup_timeout
    while time.time() < end:
        got = fingerprint(cl, rep, cl.replica_path(rep, path))
        if got == want:
            break
        time.sleep(10)
    row = ledger(cl, d["db_id"], rid) or {}
    res.record(f"{case}: {TABLE} matches", "PASS" if got == want else "FAIL",
               note=f"master {want}, replica {got}; ledger applied {row.get('last_applied')} acked {row.get('last_acked')}")


def step_pending(cl, res, d, rep, rdb, changed):
    t0 = fb_started(cl, rep)
    r = set_param(cl, rep, rdb, OTHER, "11")
    changed.append(OTHER)
    a0 = applied(cl, d["db_id"], cl.h(rep)["node_id"])
    with key_load(cl, d["path"]):
        time.sleep(75)
    pend, t1, a1 = _pending(cl, rep), fb_started(cl, rep), applied(cl, d["db_id"], cl.h(rep)["node_id"])
    rec = replica_record(cl, rep, d["path"]) or {}
    note = (f"the change asked for a restart: {bool(r.get('pending_restart'))}; applied {a0} -> {a1}; "
            f"node pending_restart {pend}; database state {rec.get('state')}")
    if t1 != t0:
        res.record("pending restart stays until Firebird restarts", "PASS",
                   note=note + "; the node restarted Firebird in its window")
    else:
        res.record("pending restart stays until Firebird restarts",
                   "PASS" if pend and a1 > a0 else "FAIL", note=note)


def step_restart(cl, res, a, d, rep, rid, rdb):
    converge_and_record(cl, res, "node restart: converge before", [d["path"]], a.catchup_timeout, [rep])
    a0, s0 = applied(cl, d["db_id"], rid), replica_segment(cl, rep, rdb)
    restart_node(cl, rep)
    time.sleep(75)                      # two polls of the master, two looks of the replica
    a1, s1 = applied(cl, d["db_id"], rid), replica_segment(cl, rep, rdb)
    res.record("node restart: the applied segment does not go down",
               "PASS" if a1 >= a0 > 0 and s1 >= s0 > 0 else "FAIL",
               note=f"ledger {a0} -> {a1}; replica last_segment_number {s0} -> {s1}")


def run(cl, a):
    dbs = cl.test_dbs()
    if not dbs:
        raise TbError("no test databases (run 'tb.py dbs prepare')")
    d = next((x for x in dbs if x["db_id"] == a.db), None) if a.db else dbs[0]
    if d is None:
        raise TbError(f"no test database {a.db}")
    res = Results("applied_noverbose", vars(a).copy())
    rep = a.replica or cl.cfg.replicas[0]
    if cl.fb_engine(cl.cfg.master) not in ("4", "5") or ops.legacy(cl, rep):
        res.record("applied_noverbose", "SKIP", note="needs Firebird 4 or 5 (firebird.engine)")
        return res.finish()
    steps = [s.strip() for s in a.steps.split(",") if s.strip()]
    rid = cl.h(rep)["node_id"]
    rec = replica_record(cl, rep, d["path"])
    if not rec:
        raise TbError(f"{d['db_id']} is not a replica on {rep}")
    rdb, rp = rec["db_id"], rec.get("path") or cl.replica_path(rep, d["path"])
    rlog = cl.host(rep).join(cl.h(rep)["firebird"]["root"], "replication.log")
    was = _value(_params(cl, rep), rdb, KEY)
    log(f"replica {rep} ({rid}), database {rdb}; {KEY} was {was.get('value')!r} from {was.get('source')!r}")
    prepare_table(cl, d["path"])
    changed = []
    try:
        set_param(cl, rep, rdb, KEY, "false")
        changed.append(KEY)
        ops.restart_firebird(cl, rep, "tb applied_noverbose")
        v = _value(_params(cl, rep), rdb, KEY)
        res.record("setup: verbose_logging is false, Firebird restarted", "PASS" if v.get("value") == "false" else "FAIL",
                   note=f"value {v.get('value')!r} from {v.get('source')!r}")
        if "load" in steps:
            step_load(cl, res, a, d, rep, rid, rdb, rp, rlog)
        if "retention" in steps:
            step_retention(cl, res, d, rid)
        if "verify" in steps:
            step_verify(cl, res, d, rid)
        if "reinit" in steps:
            step_reinit(cl, res, a, d, rep, rid, restart=False)
        if "reinit-restart" in steps:
            step_reinit(cl, res, a, d, rep, rid, restart=True)
        # A reinit may have given the replica's record a new id.
        rdb = (replica_record(cl, rep, d["path"]) or {}).get("db_id") or rdb
        v = _value(_params(cl, rep), rdb, KEY)
        res.record("verbose_logging is still false", "PASS" if v.get("value") == "false" else "FAIL",
                   note=f"value {v.get('value')!r} from {v.get('source')!r}; database {rdb}")
        if "pending" in steps:
            step_pending(cl, res, d, rep, rdb, changed)
        if "restart" in steps:
            step_restart(cl, res, a, d, rep, rid, rdb)
    finally:
        try:
            rdb = (replica_record(cl, rep, d["path"]) or {}).get("db_id") or rdb
            if OTHER in changed:
                set_param(cl, rep, rdb, OTHER, None)
            if KEY in changed and not a.keep_off:
                set_param(cl, rep, rdb, KEY, was.get("value") if was.get("source") == "database" else None)
            ops.restart_firebird(cl, rep, "tb applied_noverbose undo")
            back = _value(_params(cl, rep), rdb, KEY)
            res.record("undo", "PASS" if a.keep_off or back.get("value") == was.get("value") else "FAIL",
                       note=f"{KEY} {back.get('value')!r}" + (" (kept off)" if a.keep_off else ""))
        except TbError as e:
            res.record("undo", "FAIL", note=str(e)[:300])
    return res.finish()
