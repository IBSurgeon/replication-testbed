"""A receive-only replica (hqclusternode protocol minor 36, RCM of the same
release): a replica host with one inbound port. The master pushes segments
and reinit images to it; a manager (RCM) may only read it; the node opens no
connection to another host. Promote, switchover and failover do not work with
such a node.

The stand: a manual cluster (install --source local) with RCM, and
`hosts.<replica>.receive_only: true` in the local config. `install` then
writes node.json with receive_only=true, rcm.url "none" and peers without a
url. Linux hosts (module 90-hostctl node-api-rcm).

Cases, for every receive-only replica:

  node      /v1/health and /v1/config say the mode; no RCM url, no peer url
  manager   with the certificate of RCM, from the RCM host: GET works, every
            write is 403 receive_only; the master's certificate is 403 denied
  local     with the node's own certificate (the local CLI): a write works;
            a route that would dial another node is 409 receive_only
  log       the node log has receive_only_refused for the refused writes
  rcm       RCM knows the mode (node check; the node is online by polling
            only) and refuses a command, a config change and a promote with
            409 receive_only_node before anything is sent; a service does
            not take the node as a replica (400 invalid_service)
  reinit    a reinit through RCM (RCM commands the master) ends ok
  data      load on the master, then the replica has the master's rows

The firewall of the replica host is the operator's: this test does not close
or open ports. With the outgoing traffic of the host closed, every case must
give the same result.
"""
import base64
import datetime
import json
import time

from tblib.cluster import TbError, log
from tblib.results import Results

from . import _rcm
from ._common import add_load_args, converge_and_record

HELP = "receive-only replica: a manager only reads, local writes work, reinit and replication through the master (node minor 36)"

REFUSED = "receive_only"            # the node's code
REFUSED_RCM = "receive_only_node"   # RCM's code


def add_args(p):
    p.add_argument("--replicas", default="all", help="all | comma list of receive-only replica hosts")
    p.add_argument("--minutes", type=int, default=2, help="load before the data check")
    p.add_argument("--catchup-timeout", type=int, default=900)
    p.add_argument("--no-reinit", action="store_true", help="skip the reinit through RCM")
    add_load_args(p, tx="off")


def _code(body):
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("code")
    return None


def _brief(st, body):
    text = json.dumps(body, ensure_ascii=False) if not isinstance(body, str) else body
    return f"HTTP {st} {_code(body) or ''} {text[:140]}".strip()


def as_rcm(cl, replica, method, path, body=None):
    """The replica node's API with the certificate of RCM, from the RCM host."""
    h = cl.h(replica)
    args = {"addr": f"{h['addr']}:{h['node_port']}", "method": method, "path": path}
    if body is not None:
        args["body_b64"] = base64.b64encode(json.dumps(body).encode()).decode()
    r = cl.hostctl(cl.cfg.rcm_host, "node-api-rcm", args, check=False)
    if not isinstance(r, dict):
        raise TbError(f"node-api-rcm {method} {path}: no answer (is RCM installed on {cl.cfg.rcm_host}?)")
    return int(r.get("status") or 0), r.get("body")


def expect(res, case, st, body, status, code=None):
    ok = st == status and (code is None or _code(body) == code)
    res.record(case, "PASS" if ok else "FAIL", note=f"want {status} {code or ''}; got {_brief(st, body)}")
    return ok


def node_log(cl, replica, lines=600):
    """The tail of the node's log files of yesterday and today (UTC)."""
    hst, out = cl.host(replica), ""
    now = datetime.datetime.now(datetime.timezone.utc)
    for day in (now - datetime.timedelta(days=1), now, now + datetime.timedelta(days=1)):
        path = hst.join(cl.h(replica)["paths"]["node"], "logs", f"node-{day:%Y%m%d}.jsonl")
        rc, _, _, text = cl.module(replica, "90-hostctl", "tail", {"path": path, "lines": lines}, check=False)
        if rc == 0:
            out += text or ""
    return out


def check_replica(cl, res, r, a, dbs):
    h, node, master = cl.h(r), cl.h(r)["node_id"], cl.h(cl.cfg.master)["node_id"]
    addr = f"{h['addr']}:{h['node_port']}"

    # --- node ---------------------------------------------------------------
    st, health = cl.api(r, "GET", "/v1/health", check_status=False)
    ok = st == 200 and isinstance(health, dict) and health.get("receive_only") is True
    res.record(f"{r} node: health says receive_only", "PASS" if ok else "FAIL", note=_brief(st, health))
    if not ok:
        res.record(f"{r}", "FAIL", note="the node is not a receive-only replica: is it minor 36, with receive_only in node.json?")
        return
    st, conf = cl.api(r, "GET", "/v1/config", check_status=False)
    c = conf.get("config", conf) if isinstance(conf, dict) else {}
    urls = [p.get("url") for p in c.get("peers") or [] if p.get("url")]
    rcm_url = (c.get("rcm") or {}).get("url")
    ok = st == 200 and not urls and rcm_url in ("none", "")
    res.record(f"{r} node: no RCM url, no peer url", "PASS" if ok else "FAIL",
               note=f"rcm.url {rcm_url!r}, peer urls {urls}")

    # --- manager: reads only --------------------------------------------------
    for path in ("/v1/health", "/v1/stats", "/v1/databases", "/v1/config", "/v1/alerts"):
        st, body = as_rcm(cl, r, "GET", path)
        expect(res, f"{r} manager: GET {path}", st, body, 200)
    writes = [("POST", "/v1/scansync", {}), ("PUT", "/v1/config", {}), ("POST", "/v1/alerts/clear", {"all": True}),
              ("POST", "/v1/firebird/restart", {}), ("DELETE", "/v1/databases/tb-no-such-db", None)]
    for method, path, body in writes:
        st, out = as_rcm(cl, r, method, path, body)
        expect(res, f"{r} manager: {method} {path} is refused", st, out, 403, REFUSED)
    st, out = cl.api(cl.cfg.master, "POST", "/v1/scansync", {}, check_status=False, addr=addr)
    expect(res, f"{r} the master's certificate: POST /v1/scansync is refused", st, out, 403, "denied")

    # --- local: the node's own certificate -----------------------------------
    st, out = cl.api(r, "POST", "/v1/scansync", {}, check_status=False)
    expect(res, f"{r} local: POST /v1/scansync works", st, out, 200)
    st, out = cl.api(r, "POST", "/v1/peers/check", {}, check_status=False)
    expect(res, f"{r} local: POST /v1/peers/check does not dial out", st, out, 409, REFUSED)

    # --- log ------------------------------------------------------------------
    text = node_log(cl, r)
    lines = [ln for ln in text.splitlines() if "receive_only_refused" in ln]
    ok = any('"/v1/scansync"' in ln and '"rcm"' in ln for ln in lines)
    res.record(f"{r} log: the refused writes are in the node log", "PASS" if ok else "FAIL",
               note=f"{len(lines)} receive_only_refused line(s)")

    # --- RCM ------------------------------------------------------------------
    st, out = _rcm.api(cl, "POST", "/v1/rcm/nodes/check", {"node_id": node, "url": f"https://{addr}", "role": "replica"})
    ok = st == 200 and isinstance(out, dict) and out.get("ok") and out.get("receive_only") is True and master in (out.get("peers") or [])
    res.record(f"{r} RCM: node check says receive_only and the master", "PASS" if ok else "FAIL", note=_brief(st, out))
    _rcm.poll_now(cl)
    time.sleep(3)
    row = _rcm.node_ids(cl).get(node) or {}
    ok = bool(row.get("online")) and not row.get("stale")
    res.record(f"{r} RCM: the node is online by polling only", "PASS" if ok else "FAIL",
               note=f"online {row.get('online')}, stale {row.get('stale')}, last_push_at {row.get('last_push_at')!r}")
    db_id = dbs[0].get("db_id", "") if dbs else "tb-no-such-db"
    for case, method, path, body in [
            ("a command (scansync)", "POST", f"/v1/nodes/{node}/scansync", {}),
            ("a config change", "PUT", f"/v1/nodes/{node}/config", {"limits": {"backlog_warn": 33}}),
            ("a Firebird restart", "POST", f"/v1/nodes/{node}/firebird/restart", {}),
            ("a promote", "POST", f"/v1/nodes/{node}/databases/{db_id}/promotetomaster", {})]:
        st, out = _rcm.api(cl, method, path, body)
        expect(res, f"{r} RCM: {case} is refused", st, out, 409, REFUSED_RCM)
    st, out = _rcm.api(cl, "PUT", "/v1/services/tb-receiveonly",
                       {"alias": "tb-receiveonly", "members": [{"host": r, "master_node": master, "replica_node": node,
                                                               "path": "/tb/no-such.fdb"}]})
    msg = ((out or {}).get("error") or {}).get("message", "") if isinstance(out, dict) else ""
    ok = st == 400 and _code(out) == "invalid_service" and "receive-only" in msg
    res.record(f"{r} RCM: a service does not take the node as a replica", "PASS" if ok else "FAIL", note=_brief(st, out))
    if st < 300:
        _rcm.api(cl, "DELETE", "/v1/services/tb-receiveonly")

    # --- reinit through the master ---------------------------------------------
    if a.no_reinit or not dbs:
        res.record(f"{r} reinit through RCM", "SKIP", note="--no-reinit" if a.no_reinit else "no test databases")
    else:
        st, job = _rcm.reinit(cl, master, db_id, node)
        ok = st == 202 and isinstance(job, dict) and job.get("status") == "ok"
        res.record(f"{r} reinit through RCM ends ok", "PASS" if ok else "FAIL", note=_brief(st, job))


def run(cl, a):
    res = Results("receiveonly", vars(a).copy())
    if not _rcm.ready(cl):
        res.record("receiveonly", "SKIP", note="RCM is off or secrets.rcm_user / rcm_password are not set")
        return res.finish()
    reps = [r for r in cl.cfg.replicas if cl.h(r).get("receive_only")]
    if a.replicas != "all":
        reps = [r for r in reps if r in a.replicas.split(",")]
    if not reps:
        res.record("receiveonly", "SKIP", note="no replica host has receive_only: true in the config")
        return res.finish()
    if any(cl.h(n)["os"] != "linux" for n in reps + [cl.cfg.rcm_host]):
        res.record("receiveonly", "SKIP", note="Linux hosts only (90-hostctl node-api-rcm)")
        return res.finish()
    dbs = cl.test_dbs()
    try:
        for r in reps:
            check_replica(cl, res, r, a, dbs)
        if dbs and not a.no_load:
            tag = "receiveonly"
            cl.load_stop(tag)
            cl.load_start([d["path"] for d in dbs], mode=a.load_mode, tx=a.tx, conns=a.conns, tag=tag)
            log(f"load for {a.minutes} min on {len(dbs)} database(s)")
            time.sleep(a.minutes * 60)
            cl.load_stop(tag)
        for d in dbs:
            converge_and_record(cl, res, f"data {d['path']}", [d["path"]], a.catchup_timeout, reps)
    except TbError as e:
        res.record("receiveonly", "FAIL", note=str(e)[:400])
    return res.finish()
