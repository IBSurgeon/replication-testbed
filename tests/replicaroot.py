"""Scan and Change folder of a replica node through RCM (hqcluster3 plan
docs/RCM_UI_REPLICA_SCAN_ROOT_PLAN.ru.md section 7: RCM 2027.5.18, node
protocol minor 35). Needs RCM on, one master, a replica, Firebird 4.0 or 5.0
on Linux and `tb.py dbs prepare` done with at least 2 databases.

Steps, on one replica, each through the RCM API as the pages send it:
  scan    Turn to normal for 2 replica databases, then Scan: the dry run
          lists both as ORPHANED, the scan runs; RCM lists them in Orphaned
          databases and no replica row of them is LAGGING; Firebird of the
          replica restarts and firebird.log gets no "Database is not in the
          replica mode"; Remove in Orphaned databases forgets them and the
          files stay. A reinit (overwrite_non_replica) puts the second copy
          back; the first database keeps no copy on the replica.
  move    Change folder to a new empty folder while the reinit copies are
          live: the preview keeps them (stay) and orphans nothing; Apply
          without the box is refused (ack_required), with it the folder
          changes and the copies keep their paths; after a Firebird restart
          they still apply segments (rows match under load); a reinit of
          the database with no copy puts its copy in the new folder, a reinit
          of a copy that stays re-creates it where it is (same record).
  nested  Change folder to a folder inside the current one that holds a
          working database (no replica mode): the preview names it
          (not_replica_files), Apply is refused (root_change_refused), the
          folder stays. The working database and its folder are removed.

After `move` the replica's folder stays the new one (the test bed's own
replica paths then point to the old folder: run this test on a stand of its
own). A second run makes a new folder.
"""
import json
import posixpath
import time

from tblib import ops
from tblib.cluster import log
from tblib.results import Results

from . import _rcm
from ._common import add_load_args, converge_and_record, pick_replicas, replica_record

HELP = "Scan and Change folder of a replica node through RCM (node minor 35)"

STEPS = ["scan", "move", "nested"]


def add_args(p):
    p.add_argument("--steps", default=",".join(STEPS), help="comma list of: " + ", ".join(STEPS))
    p.add_argument("--replicas", default="", help="one replica; default: the first")
    p.add_argument("--minutes", type=int, default=1, help="load minutes after the folder change")
    p.add_argument("--catchup-timeout", type=int, default=900)
    add_load_args(p, tx="off")


# --- RCM helpers ---------------------------------------------------------------
def code_of(out):
    e = (out or {}).get("error") if isinstance(out, dict) else None
    return e.get("code") if isinstance(e, dict) else None


def wait_cmd(cl, cid, timeout=900):
    end = time.time() + timeout
    c = {}
    while time.time() < end:
        st, c = _rcm.api(cl, "GET", f"/v1/commands/{cid}")
        if st == 200 and isinstance(c, dict) and c.get("state") in ("succeeded", "failed", "timeout"):
            return c
        time.sleep(3)
    return {"state": "timeout", "error": f"command {cid} still running: {json.dumps(c)[:200]}"}


def start_cmd(cl, method, path, body):
    st, out = _rcm.api(cl, method, path, body)
    cid = (out or {}).get("command_id") if isinstance(out, dict) else None
    if st != 202 or not cid:
        return {"state": "refused", "error": f"HTTP {st}: {json.dumps(out)[:400]}"}
    return wait_cmd(cl, cid)


def restart_fb(cl, rid):
    return start_cmd(cl, "POST", f"/v1/nodes/{rid}/firebird/restart", {"ignore_window": True})


def node_root(cl, rid):
    """The replica's databases.root as RCM reads it from the node."""
    st, out = _rcm.api(cl, "GET", f"/v1/nodes/{rid}/config")
    cfg = ((out or {}).get("config") or {}) if isinstance(out, dict) else {}
    return (cfg.get("databases") or {}).get("root") or ""


def sides(cl, rid, ids):
    """RCM's replica rows (pair sides) of the node for these database ids:
    {db_id: [state or status_ui, ...]}."""
    _, body = _rcm.api(cl, "GET", "/v1/databases")
    out = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("node_id") == rid and o.get("db_id") in ids:
                out.setdefault(o["db_id"], []).append(o.get("state") or o.get("status_ui") or "")
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(body)
    return out


def orphan_rows(cl, rid):
    _, body = _rcm.api(cl, "GET", "/v1/orphans")
    rows = (body or {}).get("orphans") if isinstance(body, dict) else None
    return {o["db_id"]: o for o in rows or [] if isinstance(o, dict) and o.get("node_id") == rid}


def wait_for(fn, timeout, every=10):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(every)


# --- host helpers --------------------------------------------------------------
def sh(cl, n, script):
    rc, out, _ = cl.host(n).run_raw(["bash", "-c", script], check=False)
    return rc, out or ""


def live(cl, r):
    """The live copies reinit placed (a generation): what a folder change keeps."""
    return {d["db_id"]: d for d in cl.databases(r)
            if d.get("state") != "ORPHANED" and int(d.get("generation") or 0) > 0}


def fb_log(cl, r):
    return cl.host(r).join(cl.h(r)["firebird"]["root"], "firebird.log")


def under(path, root):
    return (path or "").rstrip("/").startswith(root.rstrip("/") + "/")


# --- steps ---------------------------------------------------------------------
def step_scan(cl, res, a, r, rid, dbs):
    pairs = []
    for d in dbs[:2]:
        rec = replica_record(cl, r, d["path"])
        if not rec:
            res.record("scan setup", "FAIL", note=f"the replica has no record of {d['path']}")
            return
        pairs.append((d, rec))
    ids = [rec["db_id"] for _, rec in pairs]

    for _, rec in pairs:
        c = start_cmd(cl, "POST", f"/v1/nodes/{rid}/databases/{rec['db_id']}/turntonormal", {})
        res.record(f"1. Turn to normal {rec['db_id']}", "PASS" if c.get("state") == "succeeded" else "FAIL",
                   note=str(c.get("error") or c.get("state"))[:300])

    st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/scansync", {"dry_run": True})
    orph = sorted((out or {}).get("orphaned") or []) if isinstance(out, dict) else []
    ok = st == 200 and set(ids) <= set(orph)
    res.record("1. Scan dry run lists both as ORPHANED", "PASS" if ok else "FAIL",
               note=f"HTTP {st} status={(out or {}).get('status') if isinstance(out, dict) else out} orphaned={orph}")

    c = start_cmd(cl, "POST", f"/v1/nodes/{rid}/scansync", {})
    recs = {d["db_id"]: d for d in cl.databases(r)}
    ok = c.get("state") == "succeeded" and all(recs.get(i, {}).get("state") == "ORPHANED" for i in ids)
    res.record("1. Scan: both records ORPHANED on the node", "PASS" if ok else "FAIL",
               note=f"command {c.get('state')} {str(c.get('error') or '')[:200]}; states "
                    f"{ {i: recs.get(i, {}).get('state') for i in ids} }")

    _rcm.poll_now(cl)
    rows = wait_for(lambda: (lambda o: o if set(ids) <= set(o) else None)(orphan_rows(cl, rid)), 120)
    res.record("2. RCM lists both in Orphaned databases", "PASS" if rows else "FAIL",
               note=json.dumps({i: {k: (rows or {}).get(i, {}).get(k) for k in ("kind", "unexpected", "path")} for i in ids})[:400])
    lag = wait_for(lambda: (lambda s: None if any("LAGGING" in v for vs in s.values() for v in vs) else (s or {"-": []}))(sides(cl, rid, ids)), 180, every=15)
    res.record("2. no replica row of them is LAGGING", "PASS" if lag else "FAIL", note=json.dumps(sides(cl, rid, ids))[:300])

    log_path = fb_log(cl, r)
    _, size = sh(cl, r, f"stat -c %s {log_path} 2>/dev/null || echo 0")
    c = restart_fb(cl, rid)
    time.sleep(20)
    _, hits = sh(cl, r, f"tail -c +$(({size.strip() or 0}+1)) {log_path} | grep -ci 'not in the replica mode' || true")
    n = int((hits.strip().splitlines() or ["0"])[-1] or 0)
    ok = c.get("state") == "succeeded" and n == 0
    res.record("3. Restart Firebird: no 'Database is not in the replica mode'", "PASS" if ok else "FAIL",
               note=f"restart {c.get('state')} {str(c.get('error') or '')[:150]}; lines {n}")

    unexpected = any(rows.get(i, {}).get("unexpected") for i in ids) if rows else False
    st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/databases/remove-orphaned",
                       {"db_ids": ids, "confirm_unexpected": unexpected})
    results = {x.get("db_id"): x for x in (out or {}).get("results") or []} if isinstance(out, dict) else {}
    files = {i: (cl.hostctl(r, "stat", {"path": rec["path"]}, check=False) or {}).get("exists") for i, (_, rec) in zip(ids, pairs)}
    left = {d["db_id"] for d in cl.databases(r)} & set(ids)
    ok = st == 200 and all(results.get(i, {}).get("status") == "removed" for i in ids) and all(files.values()) and not left
    res.record("4. Remove: records forgotten, the .FDB files stay", "PASS" if ok else "FAIL",
               note=f"HTTP {st} confirm_unexpected={unexpected} "
                    f"{ {i: (results.get(i, {}).get('status'), results.get(i, {}).get('code')) for i in ids} } files={files} left={sorted(left)}")

    # Only the second copy comes back: `move` needs a live copy (it stays)
    # and a database with no copy on the replica (its reinit goes to the new
    # folder).
    for d, _ in pairs[1:]:
        try:
            ops.reinit(cl, d["db_id"], r, overwrite_non_replica=True)
            rec = replica_record(cl, r, d["path"]) or {}
            ok = rec.get("state") not in (None, "ORPHANED") and int(rec.get("generation") or 0) > 0
            res.record(f"reinit {d['db_id']} back", "PASS" if ok else "FAIL", note=f"{rec.get('db_id')} {rec.get('state')}")
        except Exception as e:  # noqa: BLE001 - recorded, the next steps need it
            res.record(f"reinit {d['db_id']} back", "FAIL", note=str(e)[:400])


def step_move(cl, res, a, m, r, rid, dbs):
    old = node_root(cl, rid)
    new = posixpath.join(posixpath.dirname(old.rstrip("/")), f"tbroot-{int(time.time())}")
    st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/databases/root/prepare", {"root": new})
    res.record("5. prepare an empty folder", "PASS" if st == 200 else "FAIL", note=f"{new}: HTTP {st} {json.dumps(out)[:200]}")
    before = live(cl, r)
    if not before:
        res.record("5. live reinit copies before the change", "FAIL", note="none")
        return

    st, pv = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/replica-root/preview", {"root": new})
    pv = pv if isinstance(pv, dict) else {}
    stay = {x.get("db_id") for x in pv.get("stay") or []}
    orphan = [x.get("db_id") for x in pv.get("orphan") or []]
    ok = st == 200 and not pv.get("refuse") and set(before) <= stay and not orphan and pv.get("needs_ack")
    res.record("5. preview: the live copies stay, nothing goes ORPHANED", "PASS" if ok else "FAIL",
               note=f"HTTP {st} live={sorted(before)} stay={sorted(stay)} orphan={orphan} refuse={pv.get('refuse')} "
                    f"warn={[w.get('code') for w in pv.get('warn') or []]} scan={(pv.get('scan') or {}).get('status')} "
                    f"needs_ack={pv.get('needs_ack')} minor={pv.get('protocol_minor')}")

    st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/replica-root", {"root": new})
    res.record("5. Apply without the box: ack_required", "PASS" if st == 409 and code_of(out) == "ack_required" else "FAIL",
               note=f"HTTP {st} {code_of(out)}")
    st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/replica-root", {"root": new, "ack": True})
    out = out if isinstance(out, dict) else {}
    now = node_root(cl, rid)
    ok = st == 200 and out.get("root") == new and out.get("previous_root") == old and now == new
    res.record("5. Apply with the box: the folder changes", "PASS" if ok else "FAIL",
               note=f"HTTP {st} {code_of(out) or ''} root={out.get('root')} previous={out.get('previous_root')} node={now} "
                    f"restart_firebird={out.get('restart_firebird')} deferred={out.get('scansync_deferred')} "
                    f"scan={json.dumps(out.get('scansync'))[:200]}")
    after = {d["db_id"]: d for d in cl.databases(r)}
    bad = {i: (after.get(i) or {}).get("state") for i in before
           if (after.get(i) or {}).get("state") in (None, "ORPHANED") or after[i].get("path") != before[i]["path"]}
    res.record("5. the copies keep their records and paths", "PASS" if not bad else "FAIL", note=json.dumps(bad)[:300])

    c = restart_fb(cl, rid)
    res.record("5. Restart Firebird", "PASS" if c.get("state") == "succeeded" else "FAIL", note=str(c.get("error") or "")[:200])
    # The master databases whose copy stays (a live record) and those with
    # no copy on the replica (after `scan`: the first one).
    staying = [d for d in dbs if (replica_record(cl, r, d["path"]) or {}).get("db_id") in before]
    without = [d for d in dbs if d not in staying]
    paths = [d["path"] for d in staying]
    tag = "rroot"
    if not a.no_load:
        cl.load_stop(tag)
        cl.load_start(paths, mode=a.load_mode, tx=a.tx, conns=a.conns, tag=tag)
        time.sleep(max(1, a.minutes) * 60)
        cl.load_stop(tag)
    converge_and_record(cl, res, "5. the copies in the old folder apply segments after the restart", paths,
                        a.catchup_timeout, replicas=[r])

    mid = cl.h(m)["node_id"]
    if without:
        d0 = without[0]
        st, job = _rcm.reinit(cl, mid, d0["db_id"], rid)
        recs = [d for d in cl.databases(r) if under(d.get("path"), new) and d.get("state") != "ORPHANED"
                and int(d.get("generation") or 0) > 0]
        res.record("5. a reinit of a database with no copy puts the copy in the new folder", "PASS" if recs else "FAIL",
                   note=f"{d0['db_id']}: HTTP {st} job={(job or {}).get('status') if isinstance(job, dict) else job}; "
                        f"{[(x.get('db_id'), x.get('path'), x.get('state')) for x in recs]}")
        if recs:
            mp, rp = d0["path"], recs[0]["path"]
            same = wait_for(lambda: cl.counts(m, mp) == cl.counts(r, rp) or None, 300, every=15)
            res.record("5. the new copy matches the master", "PASS" if same else "FAIL",
                       note=f"master {json.dumps(cl.counts(m, mp))[:150]} copy {json.dumps(cl.counts(r, rp))[:150]}")
    else:
        res.record("5. a reinit of a database with no copy puts the copy in the new folder", "SKIP",
                   note="every test database has a copy on the replica (run with the scan step)")

    if not staying:
        res.record("5. a reinit of a copy that stays re-creates it where it is", "SKIP", note="no staying copy of a test database")
        return
    d1 = staying[0]
    old = replica_record(cl, r, d1["path"]) or {}
    st, job = _rcm.reinit(cl, mid, d1["db_id"], rid)
    rec = replica_record(cl, r, d1["path"]) or {}
    ok = (rec.get("db_id") == old.get("db_id") and rec.get("state") not in (None, "ORPHANED")
          and int(rec.get("generation") or 0) > int(old.get("generation") or 0))
    res.record("5. a reinit of a copy that stays re-creates it where it is", "PASS" if ok else "FAIL",
               note=f"{d1['db_id']}: HTTP {st} job={(job or {}).get('status') if isinstance(job, dict) else job}; "
                    f"{rec.get('path')} {rec.get('state')} gen {old.get('generation')} -> {rec.get('generation')}")


def step_nested(cl, res, a, r, rid):
    cur = node_root(cl, rid)
    nest = posixpath.join(cur, f"tbnest-{int(time.time())}")
    work = posixpath.join(nest, "WORK.FDB")
    src = cl.host(r).join(cl.h(r)["firebird"]["root"], "examples", "empbuild", "employee.fdb")
    cp = cl.hostctl(r, "db-copy-locked", {"db": src, "to": work, "fixup": "noseq"}, check=False) or {}
    res.record("6. a working database in a folder inside the current one", "PASS" if cp.get("copy") else "FAIL",
               note=f"{work} GUID {(cp.get('header') or {}).get('guid')}")
    try:
        st, pv = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/replica-root/preview", {"root": nest})
        pv = pv if isinstance(pv, dict) else {}
        refuse = {x.get("code"): x for x in pv.get("refuse") or []}
        warn = [w.get("code") for w in pv.get("warn") or []]
        nrf = refuse.get("not_replica_files") or {}
        ok = st == 200 and work in (nrf.get("paths") or [])
        res.record("6. preview names the working database (not_replica_files)", "PASS" if ok else "FAIL",
                   note=f"HTTP {st} refuse={sorted(refuse)} paths={nrf.get('paths')} warn={warn}")
        res.record("6. preview warns: nested", "PASS" if "nested" in warn else "FAIL", note=f"warn={warn}")
        st, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/replica-root", {"root": nest, "ack": True})
        now = node_root(cl, rid)
        ok = st == 409 and code_of(out) == "root_change_refused" and now == cur
        res.record("6. Apply is refused, the folder stays", "PASS" if ok else "FAIL",
                   note=f"HTTP {st} {code_of(out)} root={now}")
    finally:
        cl.hostctl(r, "remove-file", {"path": work}, check=False)
        cl.hostctl(r, "remove-dir", {"path": nest}, check=False)


def run(cl, a):
    res = Results("replicaroot", vars(a).copy())
    steps = [s for s in a.steps.split(",") if s]
    r = pick_replicas(cl, a.replicas or "all")[0]
    m = cl.cfg.master
    rid = cl.h(r)["node_id"]
    if not _rcm.ready(cl):
        res.record("rcm", "SKIP", note="RCM is off or secrets.rcm_user / rcm_password are not set")
        return res.finish()
    if cl.h(r)["os"] != "linux" or ops.legacy(cl, r):
        res.record("host", "SKIP", note="Linux with Firebird 4.0/5.0 only")
        return res.finish()
    minor = ops.protocol_minor(cl, r)
    if minor < 35:
        res.record("node", "SKIP", note=f"the replica node speaks minor {minor}; the test needs 35")
        return res.finish()
    dbs = cl.test_dbs()
    log(f"replicaroot: replica {r} ({rid}), minor {minor}, root {node_root(cl, rid)}, {len(dbs)} database(s)")
    if "scan" in steps:
        if len(dbs) < 2:
            res.record("scan", "SKIP", note="needs 2 test databases (dbs.count 2)")
        else:
            step_scan(cl, res, a, r, rid, dbs)
    if "move" in steps:
        step_move(cl, res, a, m, r, rid, dbs)
    if "nested" in steps:
        step_nested(cl, res, a, r, rid)
    return res.finish()
