"""Reinit steps that show no change for a long time: RCM must not call a
reinit failed while the node works on it.

RCM gives up on a reinit that shows no change for command_timeout_sec
(default 600). Before RCM 2027.5.21 that hit good reinits: the replica checks
a large image again after the copy (SEEDING verifying, 31 minutes for 231 GiB
on a slow processor), and a second reinit waits in the node's queue. The job
became "failed", and the guards of promote, switchover and automatic reinit
no longer saw the running copy.

The test makes these waits short enough to run: command_timeout_sec of RCM is
--command-timeout (rcm.json, put back at the end). Near the end of the copy the
replica's node gets --cpu-quota percent of one processor (systemd, Linux only),
because the check is SHA-256. A table fills the first test database to
--size-mb.

Scenarios:

  verify   one reinit; the check on the replica takes longer than the timeout.
           The job stays running and ends ok. A node from 2027.5.21 shows the
           percent of the check; an older one shows one word (recorded).
  queue    (two test databases) the second reinit waits in the node's queue
           longer than the timeout. Both jobs end ok.
  lost     RCM cannot reach the master's node for three timeouts during the
           reinit (iptables for RCM's user). The job becomes failed after the
           timeout; when the node answers again RCM takes it back, and the job
           and its command get the real result.
"""
import json
import time

from tblib.cluster import TbError, log
from tblib.results import Results

from . import _rcm
from ._common import pick_replicas
from .pubtables import sql
from .reinit_restart import T

HELP = "RCM keeps a reinit that shows no change for long (slow check, queue) and takes back one it lost"

ALL = "verify,queue,lost"
TABLE = "TB_QUIETFILL"


def add_args(p):
    p.add_argument("--scenarios", default=ALL, help=f"comma list (default {ALL})")
    p.add_argument("--replica", default="", help="config host of the replica; default: the first one")
    p.add_argument("--size-mb", type=int, default=1000, help="fill the first test database to this size")
    p.add_argument("--command-timeout", type=int, default=20, help="command_timeout_sec of RCM during the test")
    p.add_argument("--cpu-quota", type=int, default=20, help="percent of one processor for the replica's node")
    p.add_argument("--timeout", type=int, default=1800, help="seconds for one reinit")


class Args:
    """What tests/reinit_restart.T reads."""

    def __init__(self, cl, replica, timeout):
        self.master_host = self.master_dir = self.master_unit = self.db = ""
        self.master_node = cl.h(cl.cfg.master)["node_id"]
        self.replica_node = cl.h(replica)["node_id"]
        self.timeout = timeout
        self.no_reinit_after = False


def unit_of(t, host):
    d = t.cl.h(host)["paths"]["node"]
    _, out = t.sh(host, "for u in $(systemctl list-units --no-legend 'hqclusternode*' | awk '{print $1}'); do "
                        f"systemctl cat $u | grep -q '{d}/' && echo $u; done | head -1", check=False)
    if not out.strip():
        raise TbError(f"no systemd unit of the node in {d} on {host}")
    return out.strip()


def rcm_timeout(t, sec):
    """command_timeout_sec in rcm.json; None puts the file back. RCM restarts."""
    f = t.cl.h(t.rcm)["paths"]["rcm"] + "/rcm.json"
    if sec is None:
        s = f"[ -f {f}.tb-quiet ] && cat {f}.tb-quiet > {f} && rm -f {f}.tb-quiet; systemctl restart hqbirdrcm"
    else:
        s = (f"[ -f {f}.tb-quiet ] || cp -p {f} {f}.tb-quiet; python3 - <<'EOF'\nimport json\n"
             f"p = '{f}'\nc = json.load(open(p))\nc['command_timeout_sec'] = {int(sec)}\n"
             "open(p, 'w').write(json.dumps(c, indent=2))\nEOF\nsystemctl restart hqbirdrcm")
    t.sh(t.rcm, s)
    end = time.time() + 60
    while time.time() < end:
        time.sleep(3)
        if t.api("GET", "/v1/nodes")[0] == 200:
            return
    raise TbError("RCM did not answer after its restart")


def fill(cl, d, size_mb):
    m = cl.cfg.master
    try:
        sql(cl, m, d["path"], f"create table {TABLE} (ID integer, V varchar(8000)); commit;")
    except TbError:
        pass        # there since an earlier run
    while True:
        _, out = cl.host(m).run_raw(["bash", "-c", f"stat -c %s '{d['path']}'"], check=True)[:2]
        have = int(out.split()[0]) >> 20
        if have >= size_mb:
            log(f"{d['path']}: {have} MB")
            return
        rows = min(size_mb - have + 1, 250) * 150       # 7 KB a row
        sql(cl, m, d["path"], "set term ^;\nexecute block as declare i int = 0; declare s varchar(8000); begin\n"
                              f"  while (i < {rows}) do begin s = uuid_to_char(gen_uuid()); "
                              "while (char_length(s) < 2000) do s = s || s; "
                              f"insert into {TABLE} values (:i, :s || :s || :s); i = i + 1; end\n"
                              "end^\nset term ;^\ncommit;")


def start(t, db):
    t.db = db
    rid, cid, _ = t.start()
    return rid, cid


def slow(t, on):
    """CPUQuota of the replica's node."""
    t.sh(t.replica, f"systemctl set-property --runtime {t.unit} CPUQuota={str(t.quota) + '%' if on else ''}", check=on)


def slow_the_check(t, rid):
    """Slow the replica down once most of the copy is there: a slow copy is
    another test."""
    j = t.wait_job(rid, lambda j: j.get("status") != "running" or (j.get("percent") or 0) >= 60, 600, poll=0.3)
    slow(t, True)
    log(f"the replica's node gets {t.quota}% of a processor at {j.get('percent')}% of the copy")


def step(job, sid):
    return next((s for s in job.get("steps") or [] if s.get("id") == sid), {})


def follow(t, jobs, timeout):
    """Poll RCM's jobs (rid list) until none runs. {rid: {"last", "quiet",
    "details", "failed_at"}}: the longest time without a change, the details
    of the seeding step, and whether the job was ever failed."""
    seen = {r: {"last": {}, "quiet": 0, "details": [], "failed": "", "_fp": "", "_t": time.time()} for r in jobs}
    end = time.time() + timeout
    while time.time() < end:
        for r, s in seen.items():
            j = t.job(r)
            if not j:
                continue
            now = time.time()
            fp = json.dumps([j.get("phase"), j.get("percent"), j.get("steps")])
            if fp != s["_fp"]:
                s["_fp"], s["_t"] = fp, now
            if j.get("status") == "running":
                s["quiet"] = max(s["quiet"], now - s["_t"])
            d = step(j, "seeding").get("detail", "")
            if d and (not s["details"] or s["details"][-1] != d):
                s["details"].append(d)
            if j.get("status") == "failed" and not s["failed"]:
                s["failed"] = j.get("error", "")
                log(f"RCM job {r}: failed: {s['failed'][:150]}")
            s["last"] = j
        if all(s["last"].get("status") in ("ok", "failed", "cancelled") for s in seen.values()):
            break
        time.sleep(1)
    return seen


def node_result(t, db, timeout=600):
    """How the reinit ended on the node itself."""
    t.db = db
    end = time.time() + timeout
    b = {}
    while time.time() < end:
        st, b = t.node_reinit()
        if st == 200 and isinstance(b, dict) and b.get("phase") in ("done", "failed"):
            break
        time.sleep(3)
    return b if isinstance(b, dict) else {}


def judge(t, case, seen, rid, db):
    s = seen[rid]
    nd = node_result(t, db)
    j = t.job(rid)
    ok = j.get("status") == "ok" and not s["failed"] and nd.get("phase") == "done"
    t.res.record(f"{case}: the job stays running and ends ok", "PASS" if ok else "FAIL", db=db,
                 quiet_seconds=round(s["quiet"]), details=s["details"][:40],
                 note=f"longest time without a change {round(s['quiet'])} s; "
                      + (f"RCM failed it: {s['failed'][:120]}; the node: {nd.get('phase')}" if s["failed"] else
                         f"RCM {j.get('status')}, node {nd.get('phase')}"))


def sc_verify(t, a, dbs):
    db = dbs[0]["db_id"]
    t0 = time.time()
    rid, _ = start(t, db)
    slow_the_check(t, rid)
    seen = follow(t, [rid], a.timeout)
    judge(t, "verify", seen, rid, db)
    figures = [d for d in seen[rid]["details"] if d.startswith("verifying") and "%" in d]
    words = [d for d in seen[rid]["details"] if d == "verifying"]
    t.res.record("verify: the step shows the percent of the check", "PASS" if len(figures) > 2 else "SKIP" if words else "FAIL",
                 note=f"{len(figures)} values, e.g. {figures[len(figures) // 2]}" if figures else
                      "a node before 2027.5.21 shows one word" if words else f"details {seen[rid]['details']}",
                 seconds=round(time.time() - t0))


def sc_queue(t, a, dbs):
    if len(dbs) < 2:
        t.res.record("queue", "SKIP", note="needs two test databases (dbs prepare --count 2)")
        return
    first, second = dbs[0]["db_id"], dbs[1]["db_id"]
    r1, _ = start(t, first)
    body = {"db_id": second, "to": t.rid, "ignore_window": True, "mode": "standard", "hold_on_long_transactions": False}
    st, out = t.api("POST", f"/v1/nodes/{t.mid}/reinit", body)
    r2 = out.get("reinit_id") if isinstance(out, dict) else None
    if st != 202 or not r2:
        raise TbError(f"second reinit: HTTP {st} {json.dumps(out)[:200]}")
    slow_the_check(t, r1)
    seen = follow(t, [r1, r2], a.timeout)
    judge(t, "queue, first", seen, r1, first)
    judge(t, "queue, second", seen, r2, second)
    if seen[r2]["quiet"] <= a.command_timeout and not seen[r2]["failed"]:
        t.res.record("queue: the wait was longer than the timeout", "SKIP",
                     note=f"only {round(seen[r2]['quiet'])} s: use a larger --size-mb or a smaller --cpu-quota")


def sc_lost(t, a, dbs):
    db = dbs[0]["db_id"]
    port = int(t.cl.h(t.mh)["node_port"])
    _, user = t.sh(t.rcm, "ps -o user:40= -p $(systemctl show -p MainPID --value hqbirdrcm)")
    rule = f"OUTPUT -p tcp --dport {port} -m owner --uid-owner {user.strip()} -j REJECT"
    rid, cid = start(t, db)
    t.wait_phase(rid, ("transfer",))
    t.sh(t.rcm, f"iptables -I {rule}; ss -K dport = :{port} >/dev/null 2>&1 || true")
    try:
        j = t.wait_job(rid, lambda j: j.get("status") == "failed", 4 * a.command_timeout + 30, poll=1)
        t.res.record("lost: RCM gives up after the timeout", "PASS" if j.get("status") == "failed" else "FAIL",
                     note=f"{j.get('status')}: {j.get('error', '')[:150]}")
    finally:
        t.sh(t.rcm, f"iptables -D {rule}", check=False)
    back = t.wait_job(rid, lambda j: j.get("status") in ("running", "ok"), 60, poll=1)
    t.res.record("lost: RCM takes the job back", "PASS" if back.get("status") in ("running", "ok") else "FAIL",
                 note=f"{back.get('status')} {back.get('phase')} {back.get('percent')}%")
    nd = node_result(t, db, a.timeout)
    j = t.wait_job(rid, lambda j: j.get("status") in ("ok", "cancelled"), 60)
    time.sleep(3)
    c = t.command(cid)
    c = c.get("command", c)
    ok = j.get("status") == "ok" and nd.get("phase") == "done" and c.get("state") == "succeeded"
    t.res.record("lost: the job and its command get the real result", "PASS" if ok else "FAIL",
                 note=f"job {j.get('status')}, node {nd.get('phase')}, command {c.get('state')} {c.get('error', '') or ''}")


SCENARIOS = {"verify": sc_verify, "queue": sc_queue, "lost": sc_lost}


def run(cl, a):
    if not _rcm.ready(cl):
        raise TbError("needs RCM and secrets.rcm_user / rcm_password")
    replica = a.replica or pick_replicas(cl, "all")[0]
    dbs = sorted(cl.test_dbs(), key=lambda d: d["path"])
    if not dbs:
        raise TbError("no test databases (run 'tb.py dbs prepare')")
    res = Results("reinit_quiet", vars(a).copy())
    if cl.h(replica)["os"] != "linux" or cl.h(cl.cfg.rcm_host)["os"] != "linux":
        res.record("reinit_quiet", "SKIP", note="needs Linux hosts (systemd CPUQuota, iptables)")
        return res.finish()
    t = T(cl, Args(cl, replica, a.timeout), res)
    fill(cl, dbs[0], a.size_mb)
    t.replica, t.unit, t.quota = replica, unit_of(t, replica), a.cpu_quota
    try:
        rcm_timeout(t, a.command_timeout)
        for name in [s.strip() for s in a.scenarios.split(",") if s.strip()]:
            if name not in SCENARIOS:
                raise TbError(f"unknown scenario {name}")
            log(f"--- {name}")
            try:
                for d in dbs:
                    t.db = d["db_id"]
                    t.wait_node_idle()
                SCENARIOS[name](t, a, dbs)
            except TbError as e:
                res.record(name, "FAIL", note=str(e)[:300])
            finally:
                slow(t, False)
    finally:
        slow(t, False)
        rcm_timeout(t, None)
        log("rcm.json back, the replica's node has its processors back")
    return res.finish()
