"""A reinit the master node lost in a restart (hqcluster3
docs/plan-reinit-interrupted-by-restart.md, section 9, lab scenarios).

The bug: the host with RCM and the master node crashed during a reinit
transfer or pause. After the reboot RCM showed the job paused with Resume and
Cancel, and both failed with "no reinit running". The fix (RCM, any node):
RCM ends such a job at once as failed / reinit_interrupted, closes its
command, and answers Resume/Cancel with 409 and the job. A node of protocol
minor 31 also answers the status of the lost reinit (code
reinit_interrupted, interrupted_phase).

The master and the replica are named by RCM node id (--master-node,
--replica-node); the master node's host and folder by --master-host and
--master-dir, so a master node that is not the config's master works too.
A "crash" kills RCM (SIGKILL, then held stopped) and powers the master's
host off (hosts.<h>.power.off/on of the local config), waits --down-seconds,
powers it on, waits for the node, then starts RCM: what a crash of one
machine with both does.

Scenarios (--scenarios, in this order; the number is the plan's):

  reinit             a plain reinit through RCM (after a crash of an earlier run)
  crash         1/9  crash during the transfer
  pause-crash   2    Pause, then crash; the node's lock recovery is timed
  remove-old    3    as 1 with remove_old_replica: the text names the removed copy
  catchup-crash 4    the node killed in catchup (a watcher on the master's host,
                     a write load during the transfer); SKIP when not seen
  rcm-restart   5    only RCM restarts during the transfer: the job ends done
  rcm-pause     6    only RCM restarts during a pause: Resume works, done
  node-restart  7    only the node restarts (systemctl), RCM lives: the job and
                     the command end at once, no timeout
  autoreinit    10   autoreinit on for the master node; a new GUID on the master
                     makes autoreinit start the reinit; crash in its transfer:
                     no snooze, autoreinit tries again and ends done, no stream
                     of reinit_lock_recovery_pending jobs. Where fbagent owns
                     rcm.json (API 409) the test writes auto_reinit into the
                     file and puts it back after (FILE.tb-ar)

After a crash scenario the test starts the reinit again and waits for done
(the plan: "Initialize passes"). Scenario 8 (HQbird update through fbagent)
is not here: fbagent restarts the node service as scenario 7 does.
"""
import json
import subprocess
import time
import urllib.parse

from tblib.cluster import TbError, log, parse_output
from tblib.remote import b64
from tblib.results import Results

from . import _rcm
from .ghost_autoreinit import closed_window

HELP = "a reinit the master node lost in a restart: RCM ends it (reinit_interrupted), Resume/Cancel, autoreinit"

ALL = "crash,pause-crash,remove-old,catchup-crash,rcm-restart,rcm-pause,node-restart,autoreinit"
CRASHES = ("crash", "pause-crash", "remove-old", "catchup-crash", "autoreinit")
CODE = "reinit_interrupted"


def add_args(p):
    p.add_argument("--scenarios", default=ALL, help=f"comma list, in order (default {ALL})")
    p.add_argument("--master-host", default="", help="config host of the master node; default: the config master")
    p.add_argument("--master-dir", default="", help="folder of the master node on that host; default: paths.node")
    p.add_argument("--master-unit", default="", help="systemd unit of the master node (node-restart); "
                   "default: found by the folder")
    p.add_argument("--master-node", required=True, help="RCM node id of the master node")
    p.add_argument("--replica-node", required=True, help="RCM node id of the replica node")
    p.add_argument("--db", default="", help="db_id on the master; default: its only database")
    p.add_argument("--down-seconds", type=int, default=15, help="how long the crashed host stays off")
    p.add_argument("--transfer-seconds", type=int, default=8, help="crash this long after the transfer started")
    p.add_argument("--end-within", type=int, default=60,
                   help="seconds after RCM's start (or the node's restart) in which the job must end")
    p.add_argument("--timeout", type=int, default=3600, help="seconds for one full reinit")
    p.add_argument("--check-interval", type=int, default=15, help="autoreinit: check_interval_sec")
    p.add_argument("--watch-seconds", type=int, default=300, help="autoreinit: how long to wait for its retry")
    p.add_argument("--no-reinit-after", action="store_true", help="do not reinit again after a crash")


class T:
    def __init__(self, cl, a, res):
        self.cl, self.a, self.res = cl, a, res
        self.mh = a.master_host or cl.cfg.master
        self.mdir = a.master_dir or cl.h(self.mh)["paths"]["node"]
        self.rcm = cl.cfg.rcm_host
        self.mid, self.rid = a.master_node, a.replica_node
        self.db = a.db

    # --- calls ----------------------------------------------------------------
    def node(self, method, path, body=None, timeout=30):
        """The master node's API, on its host. (status, body); status 0 when
        the host or the node does not answer."""
        argv = ["node-api", "--node-dir", self.mdir, "--method", method, "--path", path, "--timeout", str(timeout)]
        if body is not None:
            argv += ["--body-b64", b64(json.dumps(body))]
        try:
            self.cl.ready(self.mh)
            rc, out, _ = self.cl.host(self.mh).module("90-hostctl", argv, stream=False, check=False,
                                                      timeout=timeout + 60)
        except Exception as e:  # the host is off
            return 0, str(e)[:200]
        r, _ = parse_output(out)
        if not isinstance(r, dict) or "status" not in r:
            return 0, out[-200:]
        return int(r["status"]), r.get("body")

    def api(self, method, path, body=None):
        try:
            return _rcm.api(self.cl, method, path, body)
        except TbError as e:
            return 0, str(e)[:200]

    def sh(self, host, script, check=True, timeout=300):
        rc, out, err = self.cl.host(host).run_raw(["bash", "-c", script], check=check, timeout=timeout)
        return rc, (out or "") + (err or "")

    def power(self, what):
        cmd = self.cl.h(self.mh)["power"][what]
        if not cmd:
            raise TbError(f"hosts.{self.mh}.power.{what} is not set")
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            raise TbError(f"power {what} of {self.mh}: rc {p.returncode}: {(p.stdout + p.stderr)[-300:]}")

    def ctl(self, op):
        q = urllib.parse.quote(self.db, safe="")
        return self.api("POST", f"/v1/nodes/{self.mid}/databases/{q}/reinit/{op}", {})

    def node_reinit(self):
        return self.node("GET", f"/v1/databases/{urllib.parse.quote(self.db, safe='')}/reinit")

    def job(self, rid):
        st, j = self.api("GET", f"/v1/reinit/{rid}")
        return j if st == 200 and isinstance(j, dict) else {}

    def command(self, cid):
        st, c = self.api("GET", f"/v1/commands/{cid}")
        return c if st == 200 and isinstance(c, dict) else {}

    # --- steps ----------------------------------------------------------------
    def pick_db(self):
        if self.db:
            return
        st, b = self.node("GET", "/v1/databases")
        rows = b.get("databases", b) if isinstance(b, dict) else b
        ids = [r.get("db_id") for r in rows or [] if isinstance(r, dict)]
        if len(ids) != 1:
            raise TbError(f"master {self.mid} has {len(ids)} databases ({ids}): pass --db")
        self.db = ids[0]

    def wait_node_idle(self, timeout=900):
        end = time.time() + timeout
        while time.time() < end:
            st, b = self.node_reinit()
            if st == 404 or (st == 200 and isinstance(b, dict) and b.get("phase") in ("done", "failed")):
                return
            time.sleep(5)
        raise TbError(f"the master still runs a reinit of {self.db}")

    def start(self, remove_old=False, retry=600):
        """POST the reinit through RCM; a refusal while the node releases the
        backup lock of the lost reinit is retried. Returns (reinit_id, command_id, refusals)."""
        body = {"db_id": self.db, "to": self.rid, "ignore_window": True, "mode": "standard",
                "hold_on_long_transactions": False}
        if remove_old:
            body["remove_old_replica"] = True
        end = time.time() + retry
        refusals = []
        while True:
            st, out = self.api("POST", f"/v1/nodes/{self.mid}/reinit", body)
            rid = out.get("reinit_id") if isinstance(out, dict) else None
            if st == 202 and rid:
                cid = out.get("command_id")
                j = self.wait_job(rid, lambda j: j.get("status") != "running" or j.get("phase") not in ("", "prepare", "queued"), 180)
                if j.get("status") == "failed" and j.get("code") == "reinit_lock_recovery_pending" and time.time() < end:
                    refusals.append(j.get("code"))
                    log(f"refused: {j.get('code')}; retry in 20 s")
                    time.sleep(20)
                    continue
                log(f"RCM reinit {rid} (command {cid}) {self.db} -> {self.rid}")
                return rid, cid, refusals
            if time.time() > end:
                raise TbError(f"RCM reinit {self.db} -> {self.rid}: HTTP {st} {json.dumps(out)[:300]}")
            refusals.append(f"HTTP {st}")
            log(f"RCM reinit: HTTP {st} {json.dumps(out)[:200]}; retry in 20 s")
            time.sleep(20)

    def wait_job(self, rid, cond, timeout, poll=2):
        end = time.time() + timeout
        j = {}
        while time.time() < end:
            j = self.job(rid)
            if j and cond(j):
                return j
            time.sleep(poll)
        return j

    def wait_phase(self, rid, phases, timeout=None):
        j = self.wait_job(rid, lambda j: j.get("phase") in phases or j.get("status") != "running",
                          timeout or self.a.timeout, poll=1)
        if j.get("phase") not in phases:
            raise TbError(f"job {rid} did not reach {phases}: {j.get('status')} {j.get('phase')} {j.get('error', '')[:200]}")
        return j

    def full_reinit(self, case, remove_old=False):
        """Initialize again after a crash: must end done."""
        if self.a.no_reinit_after:
            return
        t0 = time.time()
        try:
            rid, _, refusals = self.start(remove_old=remove_old)
            j = self.wait_job(rid, lambda j: j.get("status") != "running", self.a.timeout, poll=10)
            ok = j.get("status") == "ok"
            self.res.record(f"{case}: Initialize again ends done", "PASS" if ok else "FAIL",
                            seconds=round(time.time() - t0), refusals=refusals,
                            note="" if ok else f"{j.get('status')} {j.get('code')} {j.get('error', '')[:200]}")
        except TbError as e:
            self.res.record(f"{case}: Initialize again ends done", "FAIL", note=str(e)[:300])

    def crash(self):
        """RCM killed and held, the master's host off and on, the node back,
        then RCM. Returns the time RCM started."""
        self.sh(self.rcm, "systemctl kill -s KILL hqbirdrcm; sleep 1; systemctl stop hqbirdrcm")
        self.power("off")
        log(f"crash: RCM killed, {self.mh} off for {self.a.down_seconds} s")
        time.sleep(self.a.down_seconds)
        self.power("on")
        end = time.time() + 300
        while time.time() < end:
            st, _ = self.node("GET", "/v1/status", timeout=10)
            if st == 200:
                break
            time.sleep(3)
        else:
            raise TbError(f"the master node on {self.mh} did not come back in 300 s")
        node_up = time.time()
        self.sh(self.rcm, "systemctl start hqbirdrcm")
        rcm_up = time.time()
        log(f"crash: node back, RCM started ({round(rcm_up - node_up)} s later)")
        return rcm_up

    def check_ended(self, case, rid, cid, since, want_removed=False, phase="", sent=None):
        """The job must end failed / reinit_interrupted soon after `since`,
        with no pause and no control; the command too; Resume answers 409."""
        j = self.wait_job(rid, lambda j: j.get("status") != "running", self.a.end_within + 120)
        took = round(time.time() - since)
        ok = j.get("status") == "failed" and j.get("code") == CODE
        self.res.record(f"{case}: the job ends reinit_interrupted", "PASS" if ok and took <= self.a.end_within else "FAIL",
                        seconds=took, job_status=j.get("status"), code=j.get("code"), error=(j.get("error") or "")[:400])
        self.res.record(f"{case}: no pause and no control left",
                        "PASS" if not j.get("paused") and not j.get("can_cancel") and not j.get("can_pause") else "FAIL",
                        paused=j.get("paused"), can_cancel=j.get("can_cancel"), can_pause=j.get("can_pause"))
        if want_removed:
            # The replica removes its old copy only when it is short of space
            # (the node's ReclaimNeeded); the text must say so exactly then.
            removed = bool(j.get("old_copy_removed"))
            says = "old replica copy was removed" in (j.get("error") or "")
            self.res.record(f"{case}: the text names the removed old copy only when it was removed",
                            "PASS" if says == removed else "FAIL", old_copy_removed=removed, text_says=says,
                            note="" if removed else "enough space: the replica kept its old copy")
        c = self.command(cid) if cid else {}
        self.res.record(f"{case}: the command is closed", "PASS" if c.get("state") == "failed" else "FAIL",
                        state=c.get("state"), error=(c.get("error") or "")[:200])
        st, b = self.node_reinit()
        minor31 = st == 200 and isinstance(b, dict) and b.get("code") == CODE
        self.res.record(f"{case}: node status after the restart", "PASS",
                        http=st, code=(b or {}).get("code") if isinstance(b, dict) else None,
                        interrupted_phase=(b or {}).get("interrupted_phase") if isinstance(b, dict) else None,
                        note="minor 31 answer" if minor31 else "no job on the node (older node, or a later job)")
        nphase = b.get("interrupted_phase") if minor31 else ""
        if phase and minor31:
            # A crash meant for the transfer may come after the complete went
            # out: a node of 2027.5.17 keeps the phase seeding from then on.
            got = b.get("interrupted_phase")
            self.res.record(f"{case}: interrupted_phase is the phase of the crash",
                            "PASS" if got == phase or (phase == "transfer" and got == "seeding") else "FAIL",
                            got=got, want=phase)
        if sent is not None:
            # After the image was sent the replica places it on its own: the
            # text must say "may have placed", and before that it must not.
            # Sent: the scenario says so, or (RCM's rule) the job's copy step
            # is done, its seeding step was reached, or the node's phase is
            # seeding or catchup.
            steps = {x.get("id"): x.get("state") for x in j.get("steps") or []}
            sent_seen = (steps.get("copying") == "done" or steps.get("seeding") in ("active", "done", "failed")
                         or nphase in ("seeding", "catchup"))
            want = sent or sent_seen
            says = "may have placed" in (j.get("error") or "")
            self.res.record(f"{case}: the text says the replica may have placed the image only after it was sent",
                            "PASS" if says == want else "FAIL", image_sent=want, text_says=says,
                            copying=steps.get("copying"), seeding=steps.get("seeding"), node_phase=nphase)
        for op in ("resume", "cancel"):
            st, out = self.ctl(op)
            code = ((out or {}).get("error") or {}).get("code") if isinstance(out, dict) else None
            self.res.record(f"{case}: {op} answers 409 reinit_ended", "PASS" if st == 409 and code == "reinit_ended" else "FAIL",
                            http=st, code=code)
        return j

    def lock_recovery_log(self, since_epoch):
        _, out = self.sh(self.mh, f"journalctl --since @{int(since_epoch)} --no-pager -o short-unix | "
                                  "grep -E 'reinit_lock_recovery|nbackup' | tail -6", check=False)
        return out.strip()[-800:]


# --- scenarios ----------------------------------------------------------------
def sc_crash(t, case, remove_old=False, pause=False, phase="transfer"):
    t.wait_node_idle()
    rid, cid, _ = t.start(remove_old=remove_old)
    j = t.wait_phase(rid, (phase,))
    if phase == "transfer":
        time.sleep(t.a.transfer_seconds)
    if pause:
        st, out = t.ctl("pause")
        if st not in (200, 202):
            raise TbError(f"pause: HTTP {st} {json.dumps(out)[:200]}")
        t.wait_job(rid, lambda j: j.get("paused"), 60)
        time.sleep(5)
    j = t.job(rid)
    t.res.record(f"{case}: state before the crash", "PASS", phase=j.get("phase"), paused=j.get("paused"),
                 old_copy_removed=j.get("old_copy_removed"))
    t_off = time.time()
    since = t.crash()
    t.check_ended(case, rid, cid, since, want_removed=remove_old, phase=phase, sent=False)
    t.res.record(f"{case}: lock recovery on the node", "PASS", log=t.lock_recovery_log(t_off))
    t.full_reinit(case)


def db_path(t):
    _, dbs = t.node("GET", "/v1/databases")
    return next((r.get("path") for r in (dbs.get("databases", dbs) if isinstance(dbs, dict) else dbs) or []
                 if isinstance(r, dict) and r.get("db_id") == t.db), "")


def sc_catchup(t, case):
    """The node process is killed (SIGKILL; systemd starts it again) the
    moment its job enters catchup. RCM's poll is too slow to hit that phase,
    so a watcher on the master's host polls the node and kills it; a write
    load during the transfer makes catchup longer."""
    import threading
    unit = node_unit(t)
    path = db_path(t)
    hc = f"{t.cl.host(t.mh).work}/modules/90-hostctl.sh"
    q = urllib.parse.quote(t.db, safe="")
    # Kill when the replica places the image (UI step seeding active; the
    # job phase is still transfer) or in catchup, whichever is seen first.
    probe = "\n".join([
        "import json, sys",
        "l = [x for x in sys.stdin.read().splitlines() if x.startswith('TBRESULT')]",
        "b = (json.loads(l[-1][9:]).get('body') or {}) if l else {}",
        "st = {x.get('id'): x.get('state') for x in b.get('steps') or []}",
        "p = b.get('phase')",
        "print('HIT' if p == 'catchup' or st.get('seeding') == 'active' else ('END' if p in ('done', 'failed') else 'WAIT'))",
    ])
    watcher = (f"echo {b64(probe)} | base64 -d > /tmp/tb-cu.py; "
               f"end=$((SECONDS+{t.a.timeout})); while [ $SECONDS -lt $end ]; do "
               f"r=$(bash {hc} node-api --node-dir {t.mdir} --method GET --path /v1/databases/{q}/reinit --timeout 5 2>/dev/null | python3 /tmp/tb-cu.py); "
               f"case $r in HIT) systemctl kill -s KILL {unit}; echo KILLED; exit 0;; END) echo ENDED; exit 0;; esac; done; echo TIMEOUT")
    stop = threading.Event()

    def load():
        while not stop.is_set():
            t.cl.hostctl(t.mh, "write-probe", {"db": path}, check=False)

    t.wait_node_idle()
    rid, cid, _ = t.start()
    t.wait_phase(rid, ("transfer",))
    th = threading.Thread(target=load, daemon=True)
    th.start()
    try:
        _, out = t.sh(t.mh, watcher, check=False, timeout=t.a.timeout + 60)
    finally:
        stop.set()
    since = time.time()
    if "KILLED" not in out:
        t.res.record(f"{case}: crash in catchup", "SKIP", note=f"catchup not seen by the watcher: {out.strip()[-200:]}")
        t.wait_job(rid, lambda j: j.get("status") != "running", t.a.timeout, poll=10)
        return
    j0 = t.job(rid)
    seeding = next((x.get("state") for x in j0.get("steps") or [] if x.get("id") == "seeding"), "")
    log(f"late crash: the node was killed (RCM saw phase {j0.get('phase')}, seeding {seeding})")
    t.res.record(f"{case}: where the node was killed", "PASS", rcm_phase=j0.get("phase"), seeding=seeding)
    copied = next((x.get("state") for x in j0.get("steps") or [] if x.get("id") == "copying"), "")
    t.check_ended(case, rid, cid, since, sent=copied == "done" or seeding in ("active", "done"))
    time.sleep(20)
    st, b = t.api("GET", "/v1/nodes")
    rep = next((n for n in (b or {}).get("nodes", []) if n.get("node_id") == t.rid), {}) if isinstance(b, dict) else {}
    t.res.record(f"{case}: replica state after the crash", "PASS", databases_by_state=rep.get("databases_by_state"))
    t.full_reinit(case)


def sc_rcm_restart(t, case, pause=False):
    t.wait_node_idle()
    rid, cid, _ = t.start()
    t.wait_phase(rid, ("transfer",))
    time.sleep(t.a.transfer_seconds)
    if pause:
        t.ctl("pause")
        t.wait_job(rid, lambda j: j.get("paused"), 60)
    t.sh(t.rcm, "systemctl restart hqbirdrcm")
    time.sleep(10)
    j = t.wait_job(rid, lambda j: True, 60)
    t.res.record(f"{case}: the job still runs after RCM's restart",
                 "PASS" if j.get("status") == "running" and bool(j.get("paused")) == pause else "FAIL",
                 job_status=j.get("status"), paused=j.get("paused"), error=(j.get("error") or "")[:200])
    if pause:
        st, out = (0, None)
        end = time.time() + 60
        while time.time() < end:
            st, out = t.ctl("resume")
            if st in (200, 202):
                break
            time.sleep(5)
        t.res.record(f"{case}: Resume works after RCM's restart", "PASS" if st in (200, 202) else "FAIL",
                     http=st, body=json.dumps(out)[:200])
    j = t.wait_job(rid, lambda j: j.get("status") != "running", t.a.timeout, poll=10)
    t.res.record(f"{case}: the job ends done", "PASS" if j.get("status") == "ok" else "FAIL",
                 job_status=j.get("status"), code=j.get("code"), error=(j.get("error") or "")[:200])


def node_unit(t):
    if t.a.master_unit:
        return t.a.master_unit
    _, out = t.sh(t.mh, "systemctl show -p Id,ExecStart 'hqclusternode-*' --no-pager | "
                        f"grep -B1 -A0 'path={t.mdir}/' | grep -o 'hqclusternode-[a-z0-9.-]*service' | head -1",
                  check=False)
    u = out.strip()
    if not u:
        _, out = t.sh(t.mh, "for u in $(systemctl list-units --no-legend 'hqclusternode-*' | awk '{print $1}'); do "
                            f"systemctl cat $u | grep -q '{t.mdir}/' && echo $u; done | head -1", check=False)
        u = out.strip()
    if not u:
        raise TbError(f"no systemd unit of the node in {t.mdir}: pass --master-unit")
    return u


def sc_node_restart(t, case):
    unit = node_unit(t)
    t.wait_node_idle()
    rid, cid, _ = t.start()
    t.wait_phase(rid, ("transfer",))
    time.sleep(t.a.transfer_seconds)
    since = time.time()
    t.sh(t.mh, f"systemctl restart {unit}")
    log(f"node restart: {unit}")
    t.check_ended(case, rid, cid, since, phase="transfer", sent=False)
    t.full_reinit(case)


def rcm_file_autoreinit(t, ar):
    """auto_reinit written into rcm.json on the RCM host (a stand where fbagent
    owns rcm.json: the API answers 409 rcm_config_read_only). ar None puts the
    file back from FILE.tb-ar. RCM is restarted."""
    f = t.cl.h(t.rcm)["paths"]["rcm"] + "/rcm.json"
    if ar is None:
        script = f"[ -f {f}.tb-ar ] && cat {f}.tb-ar > {f} && rm -f {f}.tb-ar; systemctl restart hqbirdrcm"
    else:
        val = b64(json.dumps(ar))
        script = (f"[ -f {f}.tb-ar ] || cp -p {f} {f}.tb-ar; python3 - <<'EOF'\n"
                  "import base64, json\n"
                  f"p = '{f}'\nc = json.load(open(p))\n"
                  f"c['auto_reinit'] = json.loads(base64.b64decode('{val}'))\n"
                  "open(p, 'w').write(json.dumps(c, indent=2))\nEOF\nsystemctl restart hqbirdrcm")
    t.sh(t.rcm, script)
    time.sleep(5)


def restart_rcm(t):
    """RCM reads auto_reinit at start: a PUT answers restart_required."""
    t.sh(t.rcm, "systemctl restart hqbirdrcm")
    time.sleep(5)


def rcm_jobs(t, since):
    r = t.cl.module(t.rcm, "92-ident", "rcm-reinits", {"rcm_dir": t.cl.h(t.rcm)["paths"]["rcm"]}, check=False)[1]
    return [j for j in (r or {}).get("reinits") or []
            if j.get("master_node") == t.mid and (j.get("created_at") or "") >= since]


def replica_states(t):
    """databases_by_state of the replica node as RCM sees it ({} if not known)."""
    _, b = t.api("GET", "/v1/nodes")
    nodes = (b or {}).get("nodes", []) if isinstance(b, dict) else []
    rep = next((n for n in nodes if n.get("node_id") == t.rid), {})
    return rep.get("databases_by_state") or {}


def snoozes(t):
    _, out = t.sh(t.rcm, "python3 -c \"import json,glob;[print(json.dumps(json.load(open(p)).get('auto_reinit_snoozes') or {})) "
                         f"for p in glob.glob('{t.cl.h(t.rcm)['paths']['rcm']}/rcm-data/state.json')]\"", check=False)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def sc_autoreinit(t, case):
    """Autoreinit starts the reinit itself (the master got a new GUID); the
    crash comes during its transfer. After the restart autoreinit must try
    again (no snooze), at most a few lock_recovery refusals, and end done."""
    _, now = t.sh(t.rcm, "date +%H:%M", check=False)
    ar = {"enabled": True, "default_window": closed_window(now.strip()), "check_interval_sec": t.a.check_interval,
          "max_concurrent": 1, "nodes": {t.mid: {"window": "always"}}}
    _, conf = t.api("GET", "/v1/rcm/config")
    old = ((conf or {}).get("config") or {}).get("auto_reinit") if isinstance(conf, dict) else None
    by_file = False
    try:
        st, out = t.api("PUT", "/v1/rcm/config", {"auto_reinit": ar})
        if st == 409 and "rcm_config_read_only" in json.dumps(out):
            rcm_file_autoreinit(t, ar)
            by_file = True
        elif "auto_reinit" in ((out or {}).get("restart_required") or [] if isinstance(out, dict) else []):
            restart_rcm(t)
        _, conf = t.api("GET", "/v1/rcm/config")
        run_ar = ((conf or {}).get("running") or {}).get("auto_reinit") or {} if isinstance(conf, dict) else {}
        t.res.record(f"{case}: autoreinit on for the master node only", "PASS" if run_ar.get("enabled") else "FAIL",
                     by_file=by_file, running=json.dumps(run_ar)[:200])
        if not run_ar.get("enabled"):
            return
        t.wait_node_idle()
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 2))
        q = urllib.parse.quote(t.db, safe="")
        st, out = t.node("POST", f"/v1/databases/{q}/newguid", {"force": True}, timeout=600)
        if st != 200:
            raise TbError(f"newguid: HTTP {st} {json.dumps(out)[:300]}")
        log(f"new GUID {out.get('old_guid')} -> {out.get('guid')}")
        _, dbs = t.node("GET", "/v1/databases")
        path = next((r.get("path") for r in (dbs.get("databases", dbs) if isinstance(dbs, dict) else dbs) or []
                     if isinstance(r, dict) and r.get("db_id") == t.db), "")
        end = time.time() + 600
        job = None
        while time.time() < end and not job:
            t.cl.hostctl(t.mh, "write-probe", {"db": path}, check=False)
            time.sleep(10)
            jobs = rcm_jobs(t, since)
            job = jobs[0] if jobs else None
        if not job:
            raise TbError("autoreinit started no reinit in 600 s after the new GUID")
        log(f"autoreinit job {job.get('id')}")
        t.res.record(f"{case}: autoreinit started the reinit", "PASS", job=job.get("id"))
        t.wait_phase(job["id"], ("transfer",))
        time.sleep(t.a.transfer_seconds)
        t_crash = time.time()
        rcm_up = t.crash()
        t.check_ended(case, job["id"], job.get("command_id"), rcm_up, phase="transfer", sent=False)
        sz = snoozes(t)
        t.res.record(f"{case}: no snooze of the pair", "PASS" if sz is not None and not any(
            t.mid in k for k in sz) else "FAIL", snoozes=sz)
        # The retry: autoreinit's next job of the pair must end done.
        end = time.time() + t.a.watch_seconds + t.a.timeout
        last = None
        while time.time() < end:
            time.sleep(t.a.check_interval)
            jobs = [j for j in rcm_jobs(t, since) if j.get("id") != job["id"]]
            done = [j for j in jobs if j.get("status") == "ok"]
            last = jobs
            if done:
                break
            if not jobs and time.time() - t_crash > t.a.watch_seconds:
                break
        jobs = last or []
        lrp = [j for j in jobs if "being released" in (j.get("error") or "")]
        ok = any(j.get("status") == "ok" for j in jobs)
        note = ""
        if not ok and not jobs:
            by_state = replica_states(t)
            if by_state and set(by_state) == {"IN_SYNC"}:
                ok, note = True, "the replica placed the image and is IN_SYNC: nothing to retry"
        t.res.record(f"{case}: autoreinit tried again and ended done", "PASS" if ok else "FAIL",
                     jobs=[(j.get("id")[:8], j.get("status"), (j.get("error") or "")[:60]) for j in jobs][:12],
                     note=note)
        t.res.record(f"{case}: no stream of lock_recovery_pending jobs", "PASS" if len(lrp) <= 2 else "FAIL",
                     lock_recovery=len(lrp))
    finally:
        if by_file:
            rcm_file_autoreinit(t, None)
            log("rcm.json back, RCM restarted")
        elif old is not None:
            st, out = t.api("PUT", "/v1/rcm/config", {"auto_reinit": old})
            if "auto_reinit" in ((out or {}).get("restart_required") or [] if isinstance(out, dict) else []):
                restart_rcm(t)
            log(f"auto_reinit back (HTTP {st})")


def run(cl, a):
    res = Results("reinit_restart", vars(a).copy())
    t = T(cl, a, res)
    try:
        t.pick_db()
        log(f"master {t.mid} ({t.mh}:{t.mdir}) db {t.db} -> replica {t.rid}")
        st, b = t.node("GET", "/v1/status")
        res.record("master node", "PASS" if st == 200 else "FAIL",
                   protocol_minor=(b or {}).get("protocol_minor") if isinstance(b, dict) else None,
                   version=(b or {}).get("version") if isinstance(b, dict) else None)
        for s in [x.strip() for x in a.scenarios.split(",") if x.strip()]:
            log(f"===== {s}")
            try:
                if s == "reinit":
                    t.wait_node_idle()
                    t.full_reinit(s)
                elif s == "crash":
                    sc_crash(t, s)
                elif s == "pause-crash":
                    sc_crash(t, s, pause=True)
                elif s == "remove-old":
                    sc_crash(t, s, remove_old=True)
                elif s == "catchup-crash":
                    sc_catchup(t, s)
                elif s == "rcm-restart":
                    sc_rcm_restart(t, s)
                elif s == "rcm-pause":
                    sc_rcm_restart(t, s, pause=True)
                elif s == "node-restart":
                    sc_node_restart(t, s)
                elif s == "autoreinit":
                    sc_autoreinit(t, s)
                else:
                    res.record(s, "FAIL", note="unknown scenario")
            except Exception as e:  # noqa: BLE001 - one scenario must not stop the others
                res.record(s, "FAIL", note=f"{type(e).__name__}: {str(e)[:400]}")
                # The stand back: RCM running, the host on.
                t.sh(t.rcm, "systemctl start hqbirdrcm", check=False)
                try:
                    t.power("on")
                except TbError:
                    pass
    except TbError as e:
        res.record("reinit_restart", "FAIL", note=str(e)[:400])
    return res.finish()
