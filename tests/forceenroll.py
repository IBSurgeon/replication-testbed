"""Force enroll, Force as new replica and Reset journal through RCM
(hqcluster-node docs/takeover-force-enroll-plan.ru.md, node protocol minor
33/34, RCM 2027.5.18). Needs RCM on, one master, at least one replica and
`tb.py dbs prepare` done (HQbird 2.5/3.0: the node's replconf active).
Linux hosts only.

Steps (each through the RCM API, as the pages send it):
  master_force   a database <db_root>/fe/fe1.fdb on the master with a
                 hand-written replication block and a journal with a gap
                 (one archived segment deleted). The enroll dry run with
                 force_enroll_paths gives the counts (scansync.force[0]);
                 the real run registers it; the hand block is gone; the old
                 journal is in <db>.Replaced/force-*/; Firebird restarts
                 through the node
  replica_force  on the replica, a broken copy of fe1 (a database of another
                 GUID, replica mode) with a hand-written replica block and an
                 old mailbox. The takeover preview lists it with a problem;
                 the apply with force:true takes it over (result.forced), the
                 old mailbox goes to quarantine; Firebird of the replica
                 restarts; a reinit from the master replaces the copy; the
                 rows match
  reset_journal  the dry run of reset-journal gives the counts; the real run
                 (command reset_journal) moves the journal to quarantine and
                 sets journal_reset_at; a replica that goes on stays Ok in
                 RCM; a reinit; new rows replicate
  reset_lagging  the replica is BEHIND at the reset: its node is stopped,
                 the master writes rows (archived, not shipped), the reset
                 moves those segments to quarantine, new rows follow, the
                 replica node starts again. Within 10 minutes RCM must show
                 the replica row as Error with a detail that names a reinit
                 (RCM 2027.5.18+: the master's pair is GAP_HALTED), and the
                 master's sequence_gap alert must name the journal reset
                 (node protocol minor 34+). Then a reinit; the rows match
  refusals       reset-journal on a replica node: 409 not_master; a master
                 node.json without firebird.fbagent_url: the node does not
                 start (config check), the reset through RCM does not run,
                 nothing moved (node.json is put back after). The API answer
                 fbagent_required is covered by the node's unit tests.

The hand-written blocks: Firebird 4/5 a block in replication.conf outside the
node's section; HQbird 2.5/3.0 a record in the node's replconf file with a
DBRegID that is not the node's. A second run needs a new --name.
"""
import base64
import json
import time
import uuid

from tblib import ops
from tblib import replconf as RC
from tblib.cluster import TbError, log
from tblib.remote import RemoteError
from tblib.results import Results

from . import _rcm
from ._common import pick_replicas, replica_record
from ._sm import Trace

HELP = "Force enroll, Force as new replica, Reset journal (node minor 34) through RCM"

STEPS = ["master_force", "replica_force", "reset_journal", "reset_lagging", "refusals"]
SUB = "fe"
NAME = "fe1.fdb"


def add_args(p):
    p.add_argument("--steps", default=",".join(STEPS), help="comma list of: " + ", ".join(STEPS))
    p.add_argument("--catchup-timeout", type=int, default=900)
    p.add_argument("--name", default=NAME, help="file name of the test database under <db_root>/fe (a new name for a second run)")


def b64(s):
    return base64.b64encode(s.encode()).decode()


# --- host helpers ------------------------------------------------------------
def sh(cl, n, script):
    """A shell script on host n as root. Returns (rc, out)."""
    rc, out, _ = cl.host(n).run_raw(["bash", "-c", script], check=False)
    return rc, out or ""


def files(cl, n, glob):
    return cl.hostctl(n, "files", {"glob": glob}, check=False) or []


def sql(cl, n, db, text):
    return cl.hostctl(n, "sql", {"db": db, "sql_b64": b64(text)}, check=False) or {"ok": False, "out": "hostctl failed"}


def conf_path(cl, n):
    return cl.host(n).join(cl.h(n)["firebird"]["root"], "replication.conf")


def wait_for(fn, timeout, every=5):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(every)


# --- RCM helpers -------------------------------------------------------------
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


def code_of(out):
    e = (out or {}).get("error") if isinstance(out, dict) else None
    return e.get("code") if isinstance(e, dict) else None


def restart_fb(cl, n):
    return start_cmd(cl, "POST", f"/v1/nodes/{cl.h(n)['node_id']}/firebird/restart", {"ignore_window": True})


def node_record(cl, n, path):
    p = path.replace("\\", "/").lower()
    for r in cl.databases(n):
        if r.get("path", "").replace("\\", "/").lower() == p:
            return r
    return None


def counts_match(cl, path, reps, timeout):
    ok, rep = cl.wait_converged([path], timeout=timeout, poll=15, replicas=reps)
    return ok, json.dumps(rep)[:300]


def add_rows(cl, n, db, start, count):
    vals = "\n".join(f"insert into fe_t values ({i}, 'row {i}');" for i in range(start, start + count))
    return sql(cl, n, db, vals + "\ncommit;")


# --- the hand-written blocks -------------------------------------------------
# Firebird 4/5: a block in replication.conf outside the node's section.
# HQbird 2.5/3.0: a record in the node's replconf file with a DBRegID that is
# not the node's ("hqcluster:..."), as DataGuard or a person writes one.
def hand_master_block(db):
    return (f"\n# tb forceenroll: a hand-written block\ndatabase = {db}\n{{\n"
            f"    journal_directory = {db}.ReplLog\n"
            f"    journal_archive_directory = {db}.LogArch\n"
            f"    journal_archive_timeout = 5\n}}\n")


def hand_replica_block(db, incoming):
    return (f"\n# tb forceenroll: a hand-written replica block\ndatabase = {db}\n{{\n"
            f"    journal_source_directory = {incoming}\n}}\n")


def legacy_record(db, role, log_dir="", arch_dir=""):
    return [("DBRegID", "{" + str(uuid.uuid4()).upper() + "}"), ("DatabaseFile", db), ("replica_database", ""),
            ("replication_auth", ""), ("replication_role", role), ("replication_mode", "async"),
            ("repparam_log_directory", log_dir), ("repparam_log_archive_directory", arch_dir),
            ("repparam_log_archive_command", ""), ("repparam_verbose", ""),
            ("repparam_log_archive_timeout", "5" if role == "master" else "")]


def legacy_conf(cl, n):
    st, doc = cl.api(n, "GET", "/v1/replconf", check_status=False)
    return (doc or {}).get("conf_path") if st == 200 else None


def legacy_plain(cl, n):
    _, raw = sh(cl, n, f"base64 -w0 {legacy_conf(cl, n)}")
    return base64.b64decode(raw.strip())


def add_hand_block(cl, n, db, role, incoming=""):
    """Write the hand-written block of db on host n. Returns (ok, note)."""
    if not ops.legacy(cl, n):
        text = hand_master_block(db) if role == "master" else hand_replica_block(db, incoming)
        path = conf_path(cl, n)
        rc, out = sh(cl, n, f"printf '%s' '{b64(text)}' | base64 -d >> {path}; grep -c 'tb forceenroll' {path}")
        return rc == 0, f"{path}: {out.strip()} hand block(s)"
    path = legacy_conf(cl, n)
    if not path:
        return False, "GET /v1/replconf: no conf_path"
    if role == "master":
        rec = legacy_record(db, "master", db + ".ReplLog", db + ".LogArch")
    else:
        rec = legacy_record(db, "replica", "", incoming)
    data = RC.add_records(legacy_plain(cl, n), [rec])
    cl.hostctl(n, "file-put", {"path": path, "content_b64": base64.b64encode(data).decode()})
    return RC.decode(data).get("records", 0) > 0, f"{path}: {RC.decode(data).get('records')} record(s)"


def hand_block_left(cl, n, db):
    """True while the hand-written block of db is still in the config."""
    if not ops.legacy(cl, n):
        _, conf = sh(cl, n, f"cat {conf_path(cl, n)}")
        return "journal_archive_timeout = 5\n" in conf
    plain = RC._plain(legacy_plain(cl, n))[3]
    want = "DatabaseFile=" + db.encode("latin-1").hex().upper()
    node = "DBRegID=" + "hqcluster:".encode().hex().upper()
    return any(want in rec and node not in rec for rec in plain.replace("\r", "").split("\n\n"))


# --- steps ---------------------------------------------------------------------
def step_master_force(cl, res, st):
    m = cl.cfg.master
    mid = cl.h(m)["node_id"]
    legacy = ops.legacy(cl, m)
    d = cl.master_dbs_dir(SUB)
    db = cl.host(m).join(d, st["name"])
    st["db"] = db
    sh(cl, m, f"mkdir -p {d} && chown firebird:firebird {d}")
    # The block first: a file in the root without a block is a new database
    # for the next scan.
    ok, n = add_hand_block(cl, m, db, "master")
    res.record("master_force setup: the hand-written block", "PASS" if ok else "FAIL", note=n)
    src = cl.host(m).join(cl.h(m)["firebird"]["root"], "examples", "empbuild", "employee.fdb")
    cp = cl.hostctl(m, "db-copy-locked", {"db": src, "to": db, "fixup": "noseq"}, check=False) or {}
    sh(cl, m, f"mkdir -p {db}.ReplLog {db}.LogArch && chown firebird:firebird {db}.ReplLog {db}.LogArch")
    if not legacy:
        sql(cl, m, db, "alter database enable publication;\nalter database include all to publication;\ncommit;")
    r = sql(cl, m, db, "create table fe_t (id int not null primary key, v varchar(40));\ncommit;")
    if not legacy:
        sql(cl, m, db, "alter database include table fe_t to publication;\ncommit;")
    for i in range(4):
        add_rows(cl, m, db, 1 + i * 50, 50)
        time.sleep(8)
    arch = wait_for(lambda: (lambda f: f if len(f) >= 3 else None)(files(cl, m, db + ".LogArch/*")), 120, 10) or files(cl, m, db + ".LogArch/*")
    gap = ""
    if len(arch) >= 3:
        gap = arch[1]["path"]
        cl.hostctl(m, "remove-file", {"path": gap}, check=False)
    res.record("master_force setup: a journal with a gap", "PASS" if gap else "FAIL",
               note=f"copy {cp.get('header', {}).get('guid')}, table {r.get('ok')}, LogArch {len(arch)} file(s), removed {gap}")
    st["guid"] = (cp.get("header") or {}).get("guid")

    _, ncfg = _rcm.api(cl, "GET", f"/v1/nodes/{mid}/config")
    dbc = ((ncfg or {}).get("config") or {}).get("databases") or {}
    body = {"root": dbc.get("root") or cl.h(m)["paths"]["db_root"], "recursive": True, "detect_existing": True,
            "include_paths": dbc.get("include_paths") or [], "exclude_paths": dbc.get("exclude_paths") or []}
    stc, pv = _rcm.api(cl, "POST", f"/v1/nodes/{mid}/databases/enroll", dict(body, dry_run=True, force_enroll_paths=[db], clear_journal=True))
    cands = ((pv or {}).get("scansync") or {}).get("takeover_candidates") or []
    cand = next((c for c in cands if (c.get("DBPath") or "").lower() == db.lower()), {})
    force = (((pv or {}).get("scansync") or {}).get("force") or [{}])[0]
    res.record("master_force: the takeover candidate has the journal warning",
               "PASS" if "journal_gap" in (cand.get("warnings") or []) else "FAIL",
               note=f"eligible {cand.get('Eligible')} reason {cand.get('Reason')} warnings {cand.get('warnings')}")
    res.record("master_force: the dry run gives the counts", "PASS" if stc == 200 and force.get("path") and force.get("quarantine_dir") else "FAIL",
               note=f"HTTP {stc}: {json.dumps(force)[:300]}")
    c = start_cmd(cl, "POST", f"/v1/nodes/{mid}/databases/enroll",
                  dict(body, dry_run=False, scansync=True, force_enroll_paths=[db], clear_journal=False))
    fr = (((c.get("result") or {}).get("scansync") or {}).get("force") or [{}])[0]
    res.record("master_force: the force enroll command", "PASS" if c.get("state") == "succeeded" else "FAIL",
               note=f"{c.get('state')} {c.get('error') or ''} {json.dumps(fr)[:300]}")
    q = files(cl, m, db + ".Replaced/force-*/*/*")
    res.record("master_force: the hand block is gone, the old journal is in quarantine",
               "PASS" if not hand_block_left(cl, m, db) and q else "FAIL",
               note=f"{len(q)} file(s) under {db}.Replaced/force-*/")
    rr = restart_fb(cl, m)
    rec = wait_for(lambda: node_record(cl, m, db), 120, 10)
    st["db_id"] = (rec or {}).get("db_id")
    if not legacy:
        cl.api(m, "POST", "/v1/publication/sync", {}, check_status=False)
    res.record("master_force: Firebird restarted through the node, the node has a record",
               "PASS" if rr.get("state") == "succeeded" and rec else "FAIL",
               note=f"restart {rr.get('state')} {rr.get('error') or ''}; record {json.dumps(rec)[:200]}")


def step_replica_force(cl, res, st, r, timeout):
    m = cl.cfg.master
    mid, rid = cl.h(m)["node_id"], cl.h(r)["node_id"]
    db, dbid = st.get("db"), st.get("db_id")
    if not dbid:
        res.record("replica_force", "SKIP", note="master_force did not register fe1")
        return
    rp = cl.replica_path(r, db)
    rd = rp.rsplit("/", 1)[0]
    inc = rp + ".hand-in"
    sh(cl, r, f"mkdir -p {rd} {inc} && chown firebird:firebird {rd} {inc}")
    ok, n = add_hand_block(cl, r, rp, "replica", inc)
    src = cl.host(r).join(cl.h(r)["firebird"]["root"], "examples", "empbuild", "employee.fdb")
    # Replica mode: read_only on 4/5; on HQbird 2.5/3.0 the master's GUID,
    # here a GUID of no master (a broken copy).
    mode = "{" + str(uuid.uuid4()).upper() + "}" if ops.legacy(cl, r) else "read_only"
    cp = cl.hostctl(r, "db-copy-locked", {"db": src, "to": rp, "fixup": "noseq", "replica": mode}, check=False) or {}
    n = f"{n}; copy GUID {(cp.get('header') or {}).get('guid')}"
    seg = st["name"] + ".journal-"
    sh(cl, r, f"for i in 1 2 3; do printf 'x' > {inc}/{seg}00000000$i; done; chown firebird:firebird {inc}/*; touch -d '1 minute ago' {inc}/*")
    res.record("replica_force setup: a broken copy with a hand-written replica block", "PASS" if ok else "FAIL", note=f"{rp}; {n}")

    stp, pv = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/takeover/preview", {"master": mid})
    row = next((x for x in (pv or {}).get("rows") or [] if (x.get("path") or "").lower() == rp.lower()), None)
    res.record("replica_force: the preview lists the copy with a problem",
               "PASS" if row and (row.get("problems") or row.get("match") in ("none", "") or row.get("sync") == "needs_reinit") else "FAIL",
               note=f"HTTP {stp}: problems {(row or {}).get('problems')}, match {(row or {}).get('match')}, "
                    f"sync {(row or {}).get('sync')}, ready {(row or {}).get('ready')}, guid {(row or {}).get('guid')}")
    body = {"master": mid, "databases_root": (pv or {}).get("databases_root") or "",
            "bindings": [{"path": rp, "db_id": dbid}]}
    plain = start_cmd(cl, "POST", f"/v1/nodes/{rid}/takeover/apply", body)
    refused = ((plain.get("result") or {}).get("refused") or [])
    res.record("replica_force: without force the copy is refused", "PASS" if refused or plain.get("state") != "succeeded" else "FAIL",
               note=f"{plain.get('state')}: {json.dumps(refused)[:200]}")
    body["bindings"][0]["force"] = True
    c = start_cmd(cl, "POST", f"/v1/nodes/{rid}/takeover/apply", body)
    forced = (c.get("result") or {}).get("forced") or []
    q = files(cl, r, rp + ".Replaced/force-*/*/*")
    res.record("replica_force: force takes it over, the old mailbox is in quarantine",
               "PASS" if c.get("state") == "succeeded" and forced and len(q) == 3 else "FAIL",
               note=f"{c.get('state')} {c.get('error') or ''}; forced {json.dumps(forced)[:250]}; quarantine {len(q)}")
    rr = restart_fb(cl, r)
    stx, job = _rcm.reinit(cl, mid, dbid, rid)
    res.record("replica_force: Firebird restart and reinit", "PASS" if rr.get("state") == "succeeded" and isinstance(job, dict) and job.get("status") == "ok" else "FAIL",
               note=f"restart {rr.get('state')}; reinit HTTP {stx} {json.dumps(job)[:250]}")
    add_rows(cl, m, db, 1000, 20)
    ok, rep = counts_match(cl, db, [r], timeout)
    res.record("replica_force: the rows match after the reinit", "PASS" if ok else "FAIL", note=rep)


def step_reset_journal(cl, res, st, r, timeout):
    m = cl.cfg.master
    mid, rid = cl.h(m)["node_id"], cl.h(r)["node_id"]
    db, dbid = st.get("db"), st.get("db_id")
    if not dbid:
        res.record("reset_journal", "SKIP", note="master_force did not register fe1")
        return
    add_rows(cl, m, db, 2000, 50)
    time.sleep(70)
    before = files(cl, m, db + ".Replaced/force-*/*/*")
    path = f"/v1/nodes/{mid}/databases/{dbid}/reset-journal"
    stc, pv = _rcm.api(cl, "POST", path, {"dry_run": True})
    rs = (pv or {}).get("reset") or {}
    after_dry = files(cl, m, db + ".Replaced/force-*/*/*")
    res.record("reset_journal: the dry run gives the counts and moves nothing",
               "PASS" if stc == 200 and rs.get("quarantine_dir") and len(after_dry) == len(before) else "FAIL",
               note=f"HTTP {stc}: {json.dumps(rs)[:300]}")
    rrec = replica_record(cl, r, db) or {}
    tr = Trace(cl, r, rrec.get("db_id", ""))
    rec0 = node_record(cl, m, db) or {}
    c = start_cmd(cl, "POST", path, {"clear_journal": False})
    after = files(cl, m, db + ".Replaced/force-*/*/*")
    rec = node_record(cl, m, db) or {}
    res.record("reset_journal: the command moves the journal to quarantine, journal_reset_at is new",
               "PASS" if c.get("state") == "succeeded" and c.get("type", "reset_journal") == "reset_journal" and len(after) > len(before)
               and rec.get("journal_reset_at") and rec.get("journal_reset_at") != rec0.get("journal_reset_at") else "FAIL",
               note=f"{c.get('state')} {c.get('error') or ''}; quarantine {len(before)} -> {len(after)}; "
                    f"journal_reset_at {rec0.get('journal_reset_at')} -> {rec.get('journal_reset_at')}")
    # Rows written after the reset. The reset keeps the header's sequence:
    # a replica that had every segment may go on with the next one, a
    # replica behind it stops (sequence_gap, NEEDS_REINIT). Either is right;
    # a replica that goes on with other rows than the master's is not.
    add_rows(cl, m, db, 2500, 20)
    seen = wait_for(lambda: any(s.startswith("NEEDS_REINIT") for s in tr.chain(head=False)), 120, 10)
    same, rep = (False, "") if seen else counts_match(cl, db, [r], 180)
    res.record("reset_journal: the replica stops at NEEDS_REINIT or goes on with the master's rows",
               "PASS" if seen or same else "FAIL",
               note=f"replica {rrec.get('db_id')}: {' > '.join(tr.chain())[:200]}; "
                    + ("NEEDS_REINIT" if seen else f"no NEEDS_REINIT, rows {'match' if same else 'differ'} before the reinit {rep[:150]}"))
    if same:
        # A replica in sync at the reset goes on: RCM must not mark it Error
        # (the master's pair is not GAP_HALTED).
        _rcm.poll_now(cl)
        sui, det, gaps = rcm_side(cl, dbid, rid)
        res.record("reset_journal: RCM keeps the in-sync replica Ok after the reset",
                   "PASS" if sui == "Ok" and rid not in gaps else "FAIL",
                   note=f"RCM row {rcm_row(cl, dbid, rid)} / {sui} {det!r}; gap_peers {gaps}")
    stx, job = _rcm.reinit(cl, mid, dbid, rid)
    add_rows(cl, m, db, 3000, 20)
    ok, rep = counts_match(cl, db, [r], timeout)
    res.record("reset_journal: reinit, then new rows replicate",
               "PASS" if isinstance(job, dict) and job.get("status") == "ok" and ok else "FAIL",
               note=f"reinit HTTP {stx} {(job or {}).get('status') if isinstance(job, dict) else job}; {rep}")


def rcm_row(cl, dbid, rid):
    """The status of the replica row of rid in the m2 block of master db
    dbid on the RCM Databases page ("" when not found)."""
    try:
        _rcm.poll_now(cl)
        page = _rcm.table(cl, "m2")
    except TbError as e:
        return f"table: {e}"
    for b in _rcm.blocks(page).values():
        if b.get("master_db") == dbid:
            rows = _rcm.replica_rows(b, rid)
            return ",".join(str(x.get("status")) for x in rows) if rows else "no row"
    return "no block"


def rcm_side(cl, dbid, nid):
    """The replica side of node nid in the group of master db dbid, from
    GET /v1/databases (pair.Build, what the Databases page renders):
    (status_ui, error_detail, master gap_peers); ("", "", []) when not found."""
    st, body = _rcm.api(cl, "GET", "/v1/databases")
    for g in (body or {}).get("databases") or [] if isinstance(body, dict) else []:
        ms = g.get("masters") or []
        if not any(x.get("db_id") == dbid for x in ms):
            continue
        gaps = [p for x in ms for p in (x.get("gap_peers") or [])]
        for x in g.get("replicas") or []:
            if x.get("node_id") == nid:
                return x.get("status_ui") or "", x.get("error_detail") or "", gaps
        return "", "", gaps
    return "", "", []


def gap_alert(cl, dbid):
    """The message of the open sequence_gap alert of db dbid ("" if none)."""
    for a in _rcm.alerts(cl, "sequence_gap"):
        if dbid.lower() in json.dumps(a).lower():
            return str(a.get("message") or "")
    return ""


def db_alerts(cl, rid, dbid):
    """Open RCM alerts of the replica node, or of the database, as
    "code: message"."""
    out = []
    for a in _rcm.alerts(cl):
        text = json.dumps(a).lower()
        if rid.lower() in text or dbid.lower() in text:
            out.append(f"{a.get('code')}: {str(a.get('message'))[:160]}")
    return out


def step_reset_lagging(cl, res, st, r, timeout):
    m = cl.cfg.master
    mid, rid = cl.h(m)["node_id"], cl.h(r)["node_id"]
    db, dbid = st.get("db"), st.get("db_id")
    if not dbid:
        res.record("reset_lagging", "SKIP", note="master_force did not register fe1")
        return
    # Row IDs new on every run: the step may run again on the same database.
    b = 100000 + (int(time.time()) % 100000) * 2000
    add_rows(cl, m, db, b, 10)
    ok, rep = counts_match(cl, db, [r], timeout)
    rrec = replica_record(cl, r, db) or {}
    res.record("reset_lagging setup: the replica is in sync first", "PASS" if ok else "FAIL",
               note=f"{rrec.get('db_id')} {rrec.get('state')}; {rep[:150]}")
    tr = Trace(cl, r, rrec.get("db_id", ""))
    a0 = set(db_alerts(cl, rid, dbid))
    before = files(cl, m, db + ".Replaced/force-*/*/*")
    try:
        cl.hostctl(r, "node-svc", {"action": "stop"}, check=False)
        # Rows the replica does not get: Firebird archives the segments on
        # the master (journal_archive_timeout 60 s), the node cannot ship.
        for k in range(3):
            w = add_rows(cl, m, db, b + 100 + 100 * k, 20)
            if not (isinstance(w, dict) and w.get("ok")):
                raise TbError(f"writes on the master while the replica is down: {str(w)[:200]}")
            time.sleep(70)
        unsent = len(files(cl, m, db + ".LogArch/*"))
        c = start_cmd(cl, "POST", f"/v1/nodes/{mid}/databases/{dbid}/reset-journal", {"clear_journal": False})
        after = files(cl, m, db + ".Replaced/force-*/*/*")
        res.record("reset_lagging: the reset runs while the replica is behind, the unsent segments go to quarantine",
                   "PASS" if c.get("state") == "succeeded" and len(after) > len(before) else "FAIL",
                   note=f"{c.get('state')} {c.get('error') or ''}; LogArch before the reset {unsent}; quarantine {len(before)} -> {len(after)}")
        add_rows(cl, m, db, b + 500, 20)
        time.sleep(70)
    finally:
        cl.hostctl(r, "node-svc", {"action": "start"}, check=False)
    t0 = time.time()
    seen = {}
    at = {}

    def shown():
        ch = tr.chain(head=False)
        _rcm.poll_now(cl)
        row = rcm_row(cl, dbid, rid)
        sui, det, gaps = rcm_side(cl, dbid, rid)
        msg = gap_alert(cl, dbid)
        al = [x for x in db_alerts(cl, rid, dbid) if x not in a0]
        seen.update(chain=ch, row=row, status=sui, detail=det, gaps=gaps, gap_msg=msg, alerts=al)
        # RCM f02dc2a: the replica row is Error with "reinit" in its detail
        # (the master's pair is GAP_HALTED); node 9166c91: the sequence_gap
        # text names the journal reset.
        if "row" not in at and sui == "Error" and row == "Error" and "reinit" in det.lower():
            at["row"] = int(time.time() - t0)
        if "alert" not in at and "journal of this database was reset at" in msg:
            at["alert"] = int(time.time() - t0)
        return "row" in at and "alert" in at
    hit = wait_for(shown, 600, 20)
    same, rep2 = counts_match(cl, db, [r], 30)
    res.record("reset_lagging: RCM shows the lagging replica as Error (reinit), the gap alert names the reset",
               "PASS" if hit else "FAIL",
               note=f"row Error after {at.get('row', '-')}s, alert after {at.get('alert', '-')}s; "
                    f"RCM row {seen.get('row')} / {seen.get('status')}: {seen.get('detail')!r}; gap_peers {seen.get('gaps')}; "
                    f"sequence_gap {seen.get('gap_msg')!r}; replica states {' > '.join(seen.get('chain') or [])[:160] or '(no change)'}; "
                    f"rows {'match' if same else 'differ'} {rep2[:100]}")
    stx, job = _rcm.reinit(cl, mid, dbid, rid)
    add_rows(cl, m, db, b + 1000, 20)
    ok, rep = counts_match(cl, db, [r], timeout)
    res.record("reset_lagging: reinit, then the rows match",
               "PASS" if isinstance(job, dict) and job.get("status") == "ok" and ok else "FAIL",
               note=f"reinit HTTP {stx} {(job or {}).get('status') if isinstance(job, dict) else job}; {rep}")


def step_refusals(cl, res, st, r):
    m = cl.cfg.master
    mid, rid = cl.h(m)["node_id"], cl.h(r)["node_id"]
    db, dbid = st.get("db"), st.get("db_id") or "x"
    stc, out = _rcm.api(cl, "POST", f"/v1/nodes/{rid}/databases/{dbid}/reset-journal", {"dry_run": True})
    res.record("refusals: reset-journal on a replica node", "PASS" if stc == 409 and code_of(out) == "not_master" else "FAIL",
               note=f"HTTP {stc} {code_of(out)}")
    if not st.get("db_id"):
        res.record("refusals: no fbagent", "SKIP", note="no fe1 record")
        return
    nj = cl.host(m).join(cl.h(m)["paths"]["node"], "node.json")
    rc, raw = sh(cl, m, f"cat {nj}")
    try:
        conf = json.loads(raw)
    except ValueError:
        res.record("refusals: no fbagent", "FAIL", note="node.json unreadable")
        return
    if not (conf.get("firebird") or {}).get("fbagent_url"):
        res.record("refusals: no fbagent", "FAIL", note="node.json has no firebird.fbagent_url to remove")
        return
    # node.json without firebird.fbagent_url: the node refuses the config
    # (nodeconfig Validate) and does not start, so no force or reset can run.
    # The API refusal fbagent_required is the second line (unit tests).
    before = files(cl, m, db + ".Replaced/force-*/*/*")

    def answers():
        try:
            return cl.api(m, "GET", "/v1/version", check_status=False, timeout=10)[0] == 200
        except (TbError, RemoteError):
            # hostctl node-api reads node.json too: a config the node
            # refuses fails the call itself.
            return False
    try:
        cl.hostctl(m, "node-svc", {"action": "stop"}, check=False)
        cut = json.loads(raw)
        cut["firebird"].pop("fbagent_url", None)
        cl.hostctl(m, "file-put", {"path": nj, "content_b64": b64(json.dumps(cut, indent=2))})
        cl.hostctl(m, "node-svc", {"action": "start"}, check=False)
        up = wait_for(answers, 45, 5)
        stc, out = _rcm.api(cl, "POST", f"/v1/nodes/{mid}/databases/{dbid}/reset-journal", {"dry_run": False})
        cmd = wait_cmd(cl, out["command_id"], timeout=120) if stc == 202 and isinstance(out, dict) and out.get("command_id") else {}
        _, why = sh(cl, m, "journalctl --no-pager -u 'hqclusternode*' -n 100 2>/dev/null | grep -m1 -o 'firebird.fbagent_url is required'")
        after = files(cl, m, db + ".Replaced/force-*/*/*")
        res.record("refusals: a master node without fbagent does not start, the reset does not run, nothing moved",
                   "PASS" if not up and cmd.get("state") != "succeeded" and len(after) == len(before) else "FAIL",
                   note=f"node answers {bool(up)}; RCM HTTP {stc} {code_of(out)} {cmd.get('state', '')} "
                        f"{str(cmd.get('error') or '')[:160]}; log: {why.strip()[:120]}; quarantine {len(before)} -> {len(after)}")
    finally:
        cl.hostctl(m, "node-svc", {"action": "stop"}, check=False)
        cl.hostctl(m, "file-restore", {"path": nj}, check=False)
        cl.hostctl(m, "node-svc", {"action": "start"}, check=False)
        back = wait_for(answers, 120, 5)
    res.record("refusals: node.json put back, the node answers", "PASS" if back else "FAIL")


def run(cl, a):
    if not _rcm.ready(cl):
        raise TbError("forceenroll needs RCM (rcm_enabled, secrets.rcm_user / rcm_password)")
    m = cl.cfg.master
    reps = pick_replicas(cl, "all")
    if not reps:
        raise TbError("forceenroll needs a replica")
    for n in [m] + reps:
        if cl.h(n)["os"] != "linux":
            raise TbError(f"[{n}] forceenroll runs on Linux hosts only")
    steps = [s.strip() for s in a.steps.split(",") if s.strip()]
    for s in steps:
        if s not in STEPS:
            raise TbError(f"unknown step {s} (known: {', '.join(STEPS)})")
    minor = ops.protocol_minor(cl, m)
    if minor < 34:
        raise TbError(f"[{m}] node protocol minor {minor}: forceenroll needs 34")
    res = Results("forceenroll", vars(a).copy())
    st = {"name": a.name}
    r = reps[0]
    if "master_force" in steps:
        step_master_force(cl, res, st)
    else:
        db = cl.host(m).join(cl.master_dbs_dir(SUB), a.name)
        rec = node_record(cl, m, db) or {}
        st.update(db=db, db_id=rec.get("db_id"))
    if "replica_force" in steps:
        step_replica_force(cl, res, st, r, a.catchup_timeout)
    if "reset_journal" in steps:
        step_reset_journal(cl, res, st, r, a.catchup_timeout)
    if "reset_lagging" in steps:
        step_reset_lagging(cl, res, st, r, a.catchup_timeout)
    if "refusals" in steps:
        step_refusals(cl, res, st, r)
    log(f"forceenroll: engine {cl.fb_engine(m)}, fe1 {st.get('db')} db_id {st.get('db_id')}")
    return res.finish()
