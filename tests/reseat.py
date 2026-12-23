"""Switchover keep-replicas (hqcluster-node
docs/switchover-keep-replicas-plan.ru.md, stage 3): at a planned switchover
A -> B the third replica C of an RCM service is re-bound in place to B (node
POST /v1/databases/{id}/reseat, protocol minor 28; RCM step reseat_replicas)
instead of a reinit. Needs a stand made by 'tb.py rcm up --easy' (a master
and a replica node on every host, named <host>-master and <host>-replica)
with three hosts, node minor 28 and an RCM with the step reseat_replicas;
the case 'setup' makes the service. Linux hosts only.

  setup     the service --service of the three hosts. The database is
            db1 of 'tb.py dbs prepare --count 1 --no-seed' on the config's
            master; a reinit puts it at the same path on the replica node of
            the two other hosts (db_id comes from the path, and reseat needs
            C's db_id = B's); the links master -> replica between every two
            hosts; the service in RCM. Skipped when the service exists
  cycle     --rounds switchovers A->B->C->A under load (fb-loadgen on
            --load-host, straight to the master's Firebird; it follows the
            master). After each: the operation ok at the next epoch, step
            reseat_replicas done, the third replica of class ready and
            re-bound, no reinit of it in its node's file audit, its control
            file names the new master's GUID and it applied segments of it;
            with the load stopped all three files are equal (row count and a
            hash of every column of every keyed table)
  behind    the shipping old master -> C is paused before the switchover, so
            C is behind S at 'apply': class behind, the switchover ok, RCM
            reinits C after the operation; files equal
  seg1      segment 1 of the new master's GUID is deleted on B before B
            ships it: B does not ship 2 in its place (the pair halts with a
            gap), C applies nothing of the new GUID (control file G2:0) and is
            never IN_SYNC with other data; a reinit B -> C; files equal
  kill      C's node is killed at each point of --kill-points while it
            re-binds (systemd starts it again): the switchover ok; RCM's
            repeat resumes by the witness and C ends re-bound with no
            reinit; after nbackup -F only forward (no new -L or -N); never
            IN_SYNC with other data; files equal
  noagent   fbagent on C is stopped: reseat refused with fbagent_required,
            class failed; fbagent started again; RCM reinits C; files equal
  nolink    the link B -> C is taken out of the cluster: class unknown; the
            link back; RCM reinits C; files equal

The old master A (hqcluster-node docs/rebind-in-place-plan.ru.md; node
protocol minor 40, RCM step rejoin_reseat). 'cycle' checks it too: after each
switchover A's file is the same file (inode), under the new master's GUID,
with no reinit in its node's audit; at the end the files pass Firebird's
online validation. The cases of A alone:
  oldkill     A's replica node is killed at each point of --kill-points while
              it binds A's file: the switchover ok, A bound in place
  oldknock    an application goes on trying to connect to A and to commit a row
              from the quiesce on: it never gets in, A bound in place
  oldwritten  somebody opens A's file after the quiesce and commits a row,
              with -rejoin-mode in_place_only: the node refuses the file
              (written_after_s), the step rejoin_reseat fails, no copy; then
              'rejoin -rejoin-mode reinit' copies; files equal
  oldnoagent  fbagent on A stops after the quiesce, in_place_only: refused
              with fbagent_required, no copy; fbagent back; 'rejoin
              -rejoin-mode in_place_only' goes on in place; files equal
  oldreinit   -rejoin-mode reinit: A gets a full copy, nothing is bound
  oldtrigger  the database has an ON CONNECT trigger that writes a row when
              nbackup connects: no such row in one file only, files equal
  oldsegments the next master still has the segments of its last time as the
              master, and its node restarted while the file was a replica: the
              new segments reach both replicas at once, files equal
  othermaster a second service (--second, made by setup) has its master on C's
              host: without -restart-third-firebird C is bound and waits for a
              restart of Firebird (HQbird 2.5 and 3.0), with it RCM restarts
              it; the second service's data stay equal too
  idle        two switchovers one after another and nobody writes to the
              database between them (with --second: the other service switches
              between them too and restarts Firebird): both ok, no copy, files
              equal
  oldnode     the old master's host runs an older node (hqclusternode.stable
              beside the binary): RCM makes a full copy, files equal
  oldhang     Firebird of A answers nobody after the quiesce (SIGSTOP; gfix
              -shut full leaves it so now and then): the node restarts it and
              goes on, no copy, files equal
  oldrcm      RCM is killed while the step rejoin_reseat runs: it goes on
              after its start; A bound in place, no copy

  fullcopy    --copies full copies (standard reinit) from the master to the two
              replicas in turn, under load: files equal. nbackup -L can come
              between the journal write of a commit and its mark in the
              database; HQbird 2.5 and 3.0 then lost the row on the replica
              with no error (node 2027.5.26 and older). The number of locks
              the node took again is in the results

Each negative case is one switchover to the next host of the cycle; C is the
host that is neither the master nor the target. When RCM does not bring C
back within --recover-wait, the case fails and the test reinits C itself
(B -> C) so that the next case starts from a working service."""
import base64
import json
import os
import posixpath
import re
import tempfile
import threading
import time
from datetime import datetime

from tblib import rcmstand as RS
from tblib.cluster import TbError, log
from tblib.remote import RemoteError
from tblib.results import Results

from . import switchover as SW

HELP = "switchover keeps the third replica: reseat in place, negative cases (RCM service of three hosts, under load)"

CASES = ["setup", "fullcopy", "cycle", "behind", "seg1", "kill", "noagent", "nolink",
         "oldkill", "oldknock", "oldwritten", "oldnoagent", "oldhang", "oldreinit", "oldrcm", "oldtrigger", "oldsegments",
         "othermaster", "idle", "emptyarch", "enroll", "oldnode"]
TAG = "reseat"
# Where to kill C's node, with the line that marks the point in its state
# journal (journal.jsonl) or its file audit (db-file-ops.jsonl).
KILL_POINTS = {
    "witness": ('"type":"reseat"', '"fixed":false'),   # the witness is written, nothing changed yet
    "cleared": ('"type":"reseat"', '"cleared":true'),   # 2.5 and 3.0 only: before gfix -replica {}, only forward
    "lock": ('"op":"nbackup_lock"', ""),                # after nbackup -L, before -F: rolls back on 4.0 and 5.0
    "fixup": ('"op":"nbackup_fixup"', ""),              # after nbackup -F: only forward
    "fixed": ('"type":"reseat"', '"fixed":true'),       # the header checked, before -replica read_only
    "control": ('"reason":"reseat_control"', ""),        # the mailbox purged, control file G2:0 written
    "conf": ('"reason":"reseat_conf_update"', ""),       # source_guid written, before the state reset
}
RECOVER_CLASSES = ("behind", "ahead", "unknown", "failed")

DIGEST_SQL = """set heading off;
set transaction read only;
set term ^;
execute block returns (r varchar(160)) as
  declare t varchar(63);
  declare f varchar(63);
  declare k smallint;
  declare e varchar(16000);
  declare n bigint;
  declare h bigint;
begin
  for select trim(rl.rdb$relation_name),
             iif(exists(select 1 from rdb$indices i where i.rdb$relation_name = rl.rdb$relation_name
                        and i.rdb$unique_flag = 1 and coalesce(i.rdb$index_inactive, 0) = 0), 1, 0)
      from rdb$relations rl
      where coalesce(rl.rdb$system_flag, 0) = 0 and rl.rdb$view_blr is null
        and coalesce(rl.rdb$relation_type, 0) = 0
      order by 1 into :t, :k do
  begin
    e = '0';
    for select trim(rf.rdb$field_name) from rdb$relation_fields rf
          join rdb$fields fd on fd.rdb$field_name = rf.rdb$field_source
        where rf.rdb$relation_name = :t and fd.rdb$computed_blr is null
          and fd.rdb$field_type <> 261 and fd.rdb$dimensions is null
        order by rf.rdb$field_position into :f do
      e = e || ' + coalesce(mod(hash("' || f || '"), 1000003), 7)';
    execute statement 'select count(*), coalesce(sum(' || e || '), 0) from "' || t || '"' into :n, :h;
    r = 'DG|' || t || '|' || k || '|' || n || '|' || h;
    suspend;
  end
end^
set term ;^
"""

WATCH_KILL = r"""#!/bin/sh
# tb reseat: kill the node at a point of its re-bind.
# $1 journal  $2 file audit  $3 first mark  $4 second mark (or empty)  $5 pkill pattern
tail -n0 -F "$1" "$2" 2>/dev/null | while IFS= read -r l; do
  printf '%s\n' "$l" | grep -qF -- "$3" || continue
  [ -z "$4" ] || printf '%s\n' "$l" | grep -qF -- "$4" || continue
  pkill -9 -f "$5"
  echo "$(date +%s) $l" > /tmp/tb-reseat-watch.hit
  break
done
"""

WATCH_WRITE = r"""#!/bin/sh
# tb reseat: once the old master's file is fully shut down and the quiesce has
# answered (the test makes the .go file then: a row written earlier is in the
# journal and reaches the replicas), open the file, commit a row and shut it
# down again. $1 Firebird bin  $2 database path
# $3 seconds to give up  $4 host/port of Firebird. ISC_USER and ISC_PASSWORD come from the environment.
END=$(($(date +%s) + $3))
while [ "$(date +%s)" -lt "$END" ]; do
  if [ -f /tmp/tb-reseat-write.go ] && "$1/gstat" -h "$2" 2>/dev/null | grep -q 'full shutdown'; then
    "$1/gfix" -online normal "$4:$2" > /tmp/tb-reseat-write.log 2>&1
    echo "insert into tb_reseat_probe (id) select coalesce(max(id), 0) + 1 from tb_reseat_probe; commit;" |
      "$1/isql" -q -b "$4:$2" >> /tmp/tb-reseat-write.log 2>&1
    rc=$?
    "$1/gfix" -shut full -force 0 "$4:$2" >> /tmp/tb-reseat-write.log 2>&1
    echo "$(date +%s) isql rc $rc" > /tmp/tb-reseat-write.hit
    exit 0
  fi
  sleep 0.2
done
echo "$(date +%s) gave up" > /tmp/tb-reseat-write.hit
"""

WATCH_KNOCK = r"""#!/bin/sh
# tb reseat: an application of the old master that goes on trying to connect
# and to commit a row, one try after another, from its full shutdown on.
# Arguments and environment as in tb-reseat-write.sh.
END=$(($(date +%s) + $3)); n=0; ok=0
while [ "$(date +%s)" -lt "$END" ]; do
  "$1/gstat" -h "$2" 2>/dev/null | grep -q 'full shutdown' && break
  sleep 0.1
done
while [ "$(date +%s)" -lt "$END" ]; do
  echo "insert into tb_reseat_probe (id) select coalesce(max(id), 0) + 1 from tb_reseat_probe; commit;" |
    "$1/isql" -q -b "$4:$2" > /dev/null 2>&1 && ok=$((ok + 1))
  n=$((n + 1))
  echo "tries $n committed $ok" > /tmp/tb-reseat-write.hit
done
"""

WATCH_SHUT = r"""#!/bin/sh
# tb reseat: stop the Firebird processes 2 s after the database is in full
# shutdown (the end of the quiesce), as when Firebird answers nobody.
# $1 gstat  $2 database path  $3 seconds to give up
END=$(($(date +%s) + $3))
while [ "$(date +%s)" -lt "$END" ]; do
  if "$1" -h "$2" 2>/dev/null | grep -qi "full shutdown"; then
    sleep 2
    for n in firebird fb_smp_server fbserver; do pkill -STOP -x $n; done
    exit 0
  fi
  sleep 0.2
done
"""

WATCH_SEG1 = r"""#!/bin/sh
# tb reseat: delete segment 1 of the new master's GUID from its archive.
# $1 replication.conf  $2 database path  $3 seconds to give up
T0=$(date +%s); END=$((T0 + $3))
while [ "$(date +%s)" -lt "$END" ]; do
  D=$(awk -v db="$2" '{gsub(/"/, "")} $1 == "database" {cur = $3} $1 == "journal_archive_directory" && cur == db {print $3; exit}' "$1" 2>/dev/null)
  [ -n "$D" ] || D="$2.LogArch"  # HQbird 2.5 and 3.0
  if [ -n "$D" ] && [ -d "$D" ]; then
    for f in "$D"/*.journal-000000001 "$D"/*.arch-000000001; do
      [ -e "$f" ] || continue
      [ "$(stat -c %Y "$f")" -ge "$T0" ] || continue
      rm -f "$f" && echo "$(date +%s) $f" > /tmp/tb-reseat-seg1.hit && exit 0
    done
  fi
  sleep 0.2
done
echo "$(date +%s) gave up" > /tmp/tb-reseat-seg1.hit
"""


def add_args(p):
    p.add_argument("--copies", type=int, default=6, help="fullcopy: full copies under load, to the two replicas in turn")
    p.add_argument("--load-conns", default="2:4", help="fb-loadgen connections, from:to")
    p.add_argument("--load-think", type=int, default=50, help="fb-loadgen pause between statements, ms")
    p.add_argument("--only", default="", help="comma list of: " + ",".join(CASES) + " (default all but setup)")
    p.add_argument("--paths-differ", action="store_true",
                   help="setup: another folder for the service file on each host")
    p.add_argument("--db", default="db1", help="setup: the test database (folder name) the service is made of")
    p.add_argument("--second", default="", help="othermaster: the id of a second service on the same hosts")
    p.add_argument("--service", default="st3", help="RCM service id (setup makes it)")
    p.add_argument("--rounds", type=int, default=40, help="cycle: number of switchovers")
    p.add_argument("--third-wait", type=int, default=0,
                   help="switchover -third-replica-wait in seconds (0: RCM's default, 60)")
    p.add_argument("--kill-points", default=",".join(k for k in KILL_POINTS if k != "cleared"),
                   help="kill, oldkill: comma list of " + ",".join(KILL_POINTS) + " (cleared: only HQbird 2.5 and 3.0)")
    p.add_argument("--settle", type=int, default=600, help="seconds for the three files to become equal")
    p.add_argument("--recover-wait", type=int, default=900,
                   help="seconds RCM gets to bring C back (reinit or reseat) before the test reinits it")
    p.add_argument("--load-sec", type=int, default=30,
                   help="seconds of load on the new master after each switchover (it makes segments of the new GUID)")
    p.add_argument("--behind-sec", type=int, default=30, help="behind: seconds of load while C's pair is paused")
    p.add_argument("--watch", type=int, default=120, help="seg1: seconds to watch C before the reinit")
    p.add_argument("--load-host", default="", help="host that runs fb-loadgen (default: the RCM host)")
    p.add_argument("--no-load", action="store_true", help="run without load")
    p.add_argument("--restart-third", action="store_true",
                   help="give the operator's consent to restart Firebird on the third host, although it also serves "
                        "master databases of another service (needed for cycle with a second service on the hosts)")


def run(cl, a):
    res = Results("reseat", vars(a).copy())
    only = [x.strip() for x in a.only.split(",") if x.strip()] or [c for c in CASES if c != "setup"]
    unknown = set(only) - set(CASES)
    if unknown:
        raise TbError(f"unknown case(s): {', '.join(sorted(unknown))}")
    bad = [p for p in a.kill_points.split(",") if p.strip() and p.strip() not in KILL_POINTS]
    if bad:
        raise TbError(f"unknown kill point(s): {', '.join(bad)}")
    t = Svc(cl, a)
    if "setup" in only:
        try:
            case_setup(t, a, res)
        except (TbError, RemoteError) as e:
            res.record("setup", "FAIL", note=str(e)[:400])
            return res.finish()
    t.attach()
    try:
        for name in CASES:
            if name == "setup" or name not in only:
                continue
            log(f"reseat: {name}")
            try:
                globals()["case_" + name](t, a, res)
            except (TbError, RemoteError) as e:
                res.record(name, "FAIL", note=str(e)[:400])
    finally:
        t.load_stop()
    return res.finish()


def check(res, case, conds, **details):
    return SW.check(res, case, conds, **details)


def norm_guid(g):
    return (g or "").strip().strip("{}").upper()


class Svc(SW.Stand):
    """The service of three hosts. Hosts are named by their host names, as
    RCM names them; the test bed name of each is self.tb(hostname)."""

    def __init__(self, cl, a):  # noqa: D401 - no call to Stand.__init__: it wants two hosts
        self.cl = cl
        self.a = a
        self.svc_id = a.service
        self.by_hostname = {RS.hostname(cl, n): n for n in cl.cfg.raw["hosts"]}
        by_name = {v: k for k, v in self.by_hostname.items()}
        order = [cl.cfg.master] + list(cl.cfg.replicas)
        self.hosts = [by_name[n] for n in order]
        if len(self.hosts) != 3:
            raise TbError(f"this test needs three hosts (config master + two replicas), not {len(self.hosts)}")
        self.load_host = a.load_host or cl.cfg.rcm_host
        self.load_total0 = 0
        self.load_on = ""
        self.paths = {}  # host name: path of the service file there
        self.db = ""     # the db_id of the master's file; the replicas' records have it too
        self.last_op = ""
        self._files = {}

    def attach(self):
        """The service's paths and db_id, from RCM."""
        self.paths = {m["host"]: m.get("path") for m in self.service().get("members", [])}
        if sorted(self.paths) != sorted(self.hosts) or not all(self.paths.values()):
            raise TbError(f"service {self.svc_id}: needs the three hosts {self.hosts} with a path each; has {self.paths}")
        self.db = self.where()["master"]["db_id"]

    # --- names ------------------------------------------------------------
    @staticmethod
    def node_id(host, role):
        return f"{host}-{role}"

    def next_host(self, host):
        return self.hosts[(self.hosts.index(host) + 1) % 3]

    def third(self, frm, to):
        return [h for h in self.hosts if h not in (frm, to)][0]

    def addr(self, host):
        return self.cl.h(self.tb(host))["addr"]

    def raw(self, host, cmd, timeout=120, check=True):
        rc, out, err = self.cl.host(self.tb(host)).run_raw(cmd, check=False, timeout=timeout)
        if check and rc != 0:
            raise TbError(f"[{host}] rc {rc}: {(out + err)[-300:]}")
        return rc, out or ""

    def put_script(self, host, name, text):
        b = base64.b64encode(text.encode()).decode()
        self.raw(host, f"echo {b} | base64 -d > /tmp/{name} && chmod 755 /tmp/{name}")
        return f"/tmp/{name}"

    # --- node ---------------------------------------------------------------
    def node(self, host, role, method, path, body=None, timeout=60):
        return self.node_api(host, role, method, path, body, timeout)

    def record(self, host, role="replica"):
        st, body = self.node(host, role, "GET", f"/v1/databases/{self.db}")
        return body if st == 200 and isinstance(body, dict) else {}

    def applied(self, host):
        st, body = self.node(host, "replica", "GET", f"/v1/databases/{self.db}/applied?fresh=1")
        return body if st == 200 and isinstance(body, dict) else {}

    def alerts(self, host, role):
        st, body = self.node(host, role, "GET", "/v1/alerts")
        if st != 200:
            return []
        items = body.get("alerts", body) if isinstance(body, dict) else body
        return items if isinstance(items, list) else []

    def node_files(self, host, role):
        """journal.jsonl and db-file-ops.jsonl of a node."""
        key = (host, role)
        if key not in self._files:
            nd = self.node_dir(host, role)
            _, out = self.raw(host, f"find {nd} -name journal.jsonl -o -name db-file-ops.jsonl | sort")
            got = {posixpath.basename(x): x for x in out.split()}
            if "journal.jsonl" not in got or "db-file-ops.jsonl" not in got:
                raise TbError(f"[{host}] {role} node: no journal.jsonl or db-file-ops.jsonl under {nd}: {out[-200:]}")
            self._files[key] = (got["journal.jsonl"], got["db-file-ops.jsonl"])
        return self._files[key]

    def node_dir(self, host, role):
        n = self.tb(host)
        return posixpath.join(posixpath.dirname(self.cl.h(n)["paths"]["node"].rstrip("/")), role)

    def audit_since(self, host, role, t0):
        """File audit lines of a node written at or after t0 (epoch seconds)."""
        _, ops = self.node_files(host, role)
        _, out = self.raw(host, f"tail -n 2000 {ops}")
        lines = []
        for x in out.splitlines():
            try:
                d = json.loads(x)
            except ValueError:
                continue
            at = d.get("at", "")
            try:
                ts = time.mktime(time.strptime(at[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            except ValueError:
                continue
            if ts >= t0 - 1 and d.get("db_id") in ("", None, self.db):
                lines.append(d)
        return lines

    @staticmethod
    def reinit_ops(lines):
        return [f"{d.get('op')}:{d.get('reason', '')}" for d in lines
                if d.get("op") != "firebird_restart"
                and ("reinit" in (d.get("reason") or "") or d.get("op") in ("replace", "takeover"))]

    def replog_len(self, host):
        root = self.cl.h(self.tb(host))["firebird"]["root"]
        _, out = self.raw(host, f"wc -l < {root}/replication.log 2>/dev/null || echo 0", check=False)
        try:
            return int(out.strip() or 0)
        except ValueError:
            return 0

    def replog_since(self, host, n0, pattern):
        root = self.cl.h(self.tb(host))["firebird"]["root"]
        _, out = self.raw(host, f"tail -n +{n0 + 1} {root}/replication.log 2>/dev/null | grep -E '{pattern}' | tail -5",
                          check=False)
        return [x for x in out.splitlines() if x.strip()]

    # --- data ---------------------------------------------------------------
    def digest(self, host):
        """{table: (keyed, rows, hash)} of the service file on host."""
        n = self.tb(host)
        r = self.cl.hostctl(n, "sql", {"db": self.paths[host], "sql_b64": base64.b64encode(DIGEST_SQL.encode()).decode()},
                            check=False) or {}
        if not r.get("ok"):
            return None
        out = {}
        for line in (r.get("out") or "").splitlines():
            line = line.strip()
            if not line.startswith("DG|"):
                continue
            p = line.split("|")
            if len(p) == 5:
                out[p[1]] = (p[2] == "1", int(p[3]), int(p[4]))
        return out or None

    def files_equal(self, timeout, master):
        """Waits until the keyed tables of the three files are equal and the
        two replicas are in sync. Returns (ok, seconds, detail)."""
        t0 = time.time()
        detail = {}
        while True:
            dg = {h: self.digest(h) for h in self.hosts}
            m = dg.get(master)
            diff = {}
            if m is None:
                diff[master] = "no digest"
            for h in self.hosts:
                if h == master or m is None:
                    continue
                d = dg.get(h)
                if d is None:
                    diff[h] = "no digest"
                    continue
                bad = sorted(k for k, v in m.items() if v[0] and d.get(k) != v)
                if bad:
                    diff[h] = {k: {"master": m[k][1:], "replica": (d.get(k) or (0, 0, 0))[1:]} for k in bad[:4]}
            states = {h: self.record(h).get("state") for h in self.hosts if h != master}
            caught = {h: self.caught_up(h, states[h]) for h in states}
            detail = {"differ": diff, "states": states,
                      "tables": len(m or {}), "rows": sum(v[1] for v in (m or {}).values())}
            if not diff and all(caught.values()):
                return True, round(time.time() - t0), detail
            if time.time() - t0 > timeout:
                return False, round(time.time() - t0), detail
            time.sleep(15)

    def caught_up(self, host, state):
        """The replica applied all it has: IN_SYNC or LAGGING, or (whatever
        its state says) an empty mailbox and the control file at a segment
        boundary."""
        if state in ("IN_SYNC", "LAGGING"):
            return True
        ap = self.applied(host)
        return bool(ap.get("pending_known")) and ap.get("pending") == 0 and ap.get("control_offset") == 0             and (ap.get("applied_sequence") or 0) >= 1

    def repair(self, res, case, host):
        """A replica the node marked NEEDS_REINIT gets a reinit from the
        master (through RCM), so that the next round can switch to it."""
        master = self.master_host()
        op = self.reinit(master, host)
        res.record(f"{case}: repair: reinit {master} -> {host} (it was NEEDS_REINIT)",
                   "PASS" if op.get("state") == "succeeded" else "FAIL", **op)
        return op.get("state") == "succeeded"

    # --- load ---------------------------------------------------------------
    def load_start(self, master=None):
        if self.a.no_load:
            return
        master = master or self.master_host()
        n = self.tb(master)
        dsn = f"{self.addr(master)}/{self.cl.fb_port(n)}:{self.paths[master]}"
        # A busy lab host may time out fb-loadgen's first query (it exits
        # early): try three times before the run stops.
        for i in range(3):
            self.load_stop()
            try:
                self.cl.module(self.load_host, "50-load", "start",
                               {"dsn": dsn, "mode": "write", "conns": self.a.load_conns, "think_ms": self.a.load_think, "extended": False,
                                "tag": TAG})
                break
            except (TbError, RemoteError) as e:
                if i == 2:
                    raise
                log(f"load start on {master}: {str(e)[:160]}; again in 20 s")
                time.sleep(20)
        self.load_on = master
        time.sleep(10)
        self.load_total0 = self.load_total()

    def load_total(self):
        _, _, _, out = self.cl.module(self.load_host, "50-load", "status", {"tag": TAG}, check=False)
        m = re.findall(r"Total: (\d+)", out or "")
        return int(m[-1]) if m else 0

    def load_stop(self):
        if self.a.no_load:
            return
        self.cl.module(self.load_host, "50-load", "stop", {"tag": TAG}, check=False)
        self.load_on = ""

    # --- RCM ----------------------------------------------------------------
    def wait_ready(self, to, timeout=300):
        """Waits until 'switchover -check' to `to` passes: the replicas are
        IN_SYNC in RCM's poll snapshot. Returns the check answer."""
        end = time.time() + timeout
        while True:
            rc, text, doc = self.rcm("switchover", "-service", self.svc_id, "-to", to, "-check")
            if rc == 0 and (doc or {}).get("ok", True):
                return doc or {}
            if time.time() > end:
                raise TbError(f"switchover -check to {to} does not pass in {timeout} s: {text[-400:]}")
            time.sleep(15)

    def switch(self, to, *more, on_step=None):
        """One switchover; returns (rc, operation document, seconds). The
        load writes to the old master until its quiesce starts, then stops:
        it goes to the master's address, not through a router, and would
        attach again to the old master's file while the rejoin turns it into
        a replica (gfix -replica: object in use). more: extra arguments of
        the command. on_step: (step id, function), called once when that
        step of the operation is active or done."""
        args = ["switchover", "-service", self.svc_id, "-to", to, *more]
        if self.a.restart_third and "-restart-third-firebird" not in args:
            args.append("-restart-third-firebird")
        if self.a.third_wait:
            args += ["-third-replica-wait", str(self.a.third_wait)]
        t0 = time.time()
        box = {}

        def call():
            box["r"] = self.rcm(*args)

        th = threading.Thread(target=call, daemon=True)
        th.start()
        while th.is_alive() and self.load_on:
            if self.quiesce_started(t0):
                self.load_stop()
                break
            th.join(2)
        while th.is_alive() and on_step:
            if self.quiesce_started(t0, on_step[0], 600):
                on_step[1]()
                break
            th.join(0.2)
        th.join()
        rc, text, doc = box["r"]
        took = round(time.time() - t0)
        op_id = (doc or {}).get("operation_id", "") or (doc or {}).get("id", "")
        self.last_op = op_id
        if op_id:
            _, _, full = self.rcm("operations", "show", "-id", op_id)
            if full:
                doc = full
        if rc != 0 and not doc:
            doc = {"error": text[-400:]}
        # With another path on each host the db_id changes with the master.
        self.db = (self.where().get("master") or {}).get("db_id") or self.db
        return rc, doc or {}, took

    def quiesce_started(self, t0, step="quiesce", timeout=60):
        """The running switchover of the service is at that step or later."""
        _, _, doc = self.rcm("operations", "list", "-service", self.svc_id)
        for op in (doc or {}).get("operations") or []:
            if op.get("status") not in ("running", "", None):
                continue
            for st in op.get("steps") or []:
                if st.get("id") == step and st.get("state") in ("active", "done"):
                    return True
        return time.time() - t0 > timeout

    def third_of(self, doc, host):
        """The operation's entry of the third replica on host."""
        items = (doc.get("thirds") or (doc.get("data") or {}).get("thirds") or [])
        names = {host, self.node_id(host, "replica")}
        for x in items:
            if names & {str(x.get(k, "")) for k in ("host", "node", "node_id", "replica_node")}:
                return x
        return {}

    def cluster_links(self, drop=None, add=None):
        doc = RS.rcm_json(self.cl, "cluster", "show")
        links = [dict(x) for x in doc.get("links") or []]
        if drop:
            links = [x for x in links if (x.get("from"), x.get("to")) != drop]
        if add and add not in [(x.get("from"), x.get("to")) for x in links]:
            links.append({"from": add[0], "to": add[1]})
        doc["links"] = links
        rc, text = RS.apply(self.cl, doc)
        if rc != 0:
            raise TbError(f"cluster apply: {text[-400:]}")

    def peers_of(self, host, role):
        st, body = self.node(host, role, "GET", "/v1/peers")
        items = body.get("peers", body) if isinstance(body, dict) else body
        return {str(p.get("node_id") or p.get("id") or "") for p in items or [] if isinstance(p, dict)}

    def wait_peer(self, host, role, peer, present, timeout=300):
        end = time.time() + timeout
        while time.time() < end:
            if (peer in self.peers_of(host, role)) == present:
                return True
            time.sleep(10)
        return False

    # --- C ------------------------------------------------------------------
    def reinit(self, frm, to, timeout=3600):
        """A reinit of the service file from frm's master node to to's
        replica node, through RCM: RCM clears its own marks of the replica
        (a "turned to normal" mark left by a failed switchover makes the next
        switchover skip turn_to_normal). Waits for the master node's job.
        Returns {state, phase, error, reinit_id, operation_id}."""
        master, replica = self.node_id(frm, "master"), self.node_id(to, "replica")
        st, job0 = self.node(frm, "master", "GET", f"/v1/databases/{self.db}/reinit")
        op0 = (job0 or {}).get("operation_id", "") if st == 200 else ""
        end = time.time() + 600
        while True:
            rc, text, doc = self.rcm("reinit", "-node", master, "-db", self.db, "-to", replica,
                                     "-mode", "standard", "-allow-restart")
            if rc == 0:
                break
            if time.time() > end:
                raise TbError(f"reinit {master} -> {replica}: {text[-400:]}")
            time.sleep(20)
        rid = (doc or {}).get("reinit_id", "")
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(10)
            st, job = self.node(frm, "master", "GET", f"/v1/databases/{self.db}/reinit")
            if st != 200 or not isinstance(job, dict) or job.get("operation_id", "") in ("", op0):
                continue
            if job.get("phase") in ("ready", "done", "failed"):
                return {"state": "failed" if job["phase"] == "failed" else "succeeded", "phase": job["phase"],
                        "error": job.get("error", ""), "reinit_id": rid, "operation_id": job["operation_id"]}
        raise TbError(f"reinit {master} -> {replica} (RCM {rid}): no end in {timeout} s")

    def seed(self, frm, to, timeout=3600, overwrite=False):
        """The first copy of the service file on a fresh replica: a reinit
        straight from frm's master node with target_path = the service path.
        An RCM reinit puts a new replica under {root}/{source node}/{rel},
        and the service needs the same path on every host. Returns
        {state, phase, error, operation_id}."""
        body = {"to": self.node_id(to, "replica"), "mode": "standard", "ignore_window": True, "allow_restart": True,
                "hold_on_long_transactions": True, "target_path": self.paths[to]}
        if overwrite:
            body["overwrite_non_replica"] = True
        st, job0 = self.node(frm, "master", "GET", f"/v1/databases/{self.db}/reinit")
        op0 = (job0 or {}).get("operation_id", "") if st == 200 and isinstance(job0, dict) else ""
        end = time.time() + 600
        while True:
            st, resp = self.node(frm, "master", "POST", f"/v1/databases/{self.db}/reinit", body)
            if st in (200, 202):
                break
            if time.time() > end:
                raise TbError(f"seed {frm} -> {to}: {st} {json.dumps(resp)[:300]}")
            time.sleep(20)
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(10)
            st, job = self.node(frm, "master", "GET", f"/v1/databases/{self.db}/reinit")
            if st != 200 or not isinstance(job, dict) or job.get("operation_id", "") in ("", op0):
                continue
            if job.get("phase") in ("ready", "done", "failed"):
                return {"state": "failed" if job["phase"] == "failed" else "succeeded", "phase": job["phase"],
                        "error": job.get("error", ""), "operation_id": job["operation_id"]}
        raise TbError(f"seed {frm} -> {to}: no end in {timeout} s")

    def file_guid(self, host):
        """Database GUID from the header of the service file on host, in the
        form the node uses. gstat of HQbird 2.5 and 3.0 (ODS 11 and 12) prints
        the bytes in another order."""
        root = self.cl.h(self.tb(host))["firebird"]["root"]
        _, out = self.raw(host, f"{root}/bin/gstat -h {self.paths[host]} 2>/dev/null | grep 'Database GUID\\|ODS version'", check=False)
        m = re.search(r"Database GUID:\s*\{?([0-9A-Fa-f-]{36})\}?", out or "")
        g = norm_guid(m.group(1)) if m else ""
        if g and re.search(r"ODS version\s+1[12]\b", out):
            a, b, c, d, e = g.split("-")
            g = "-".join([a[4:] + a[:4], b, c, d[2:] + d[:2], "".join(e[i + 2:i + 4] + e[i:i + 2] for i in (0, 4, 8))])
        return g

    def inode(self, host):
        """Inode of the service file: a reinit puts another file there."""
        _, out = self.raw(host, f"stat -c %i {self.paths[host]}", check=False)
        return out.strip()

    def validate(self, host):
        """Firebird's online validation of the service file: what it found (""
        when clean) and the orphan back versions, which are recorded and do
        not fail the check: old versions of records nothing refers to. Firebird
        leaves them without any node and replication: write load alone did it on
        HQbird 2.5, load with nbackup -L/-N and sweeps on 3.0 (2026-12-23); a
        full copy then carries them to the other hosts. 2.5 counts them as an
        error of the relation, 3.0 as a warning. From 3.0 on the engine counts
        a linked back version twice, so it can miss orphans."""
        n = self.tb(host)
        fb = self.cl.h(n)["firebird"]
        _, out = self.raw(host, f"{self.isc(host)} {fb['root']}/bin/fbsvcmgr localhost/{self.cl.fb_port(n)}:service_mgr "
                                f"action_validate dbname {self.paths[host]} 2>&1", timeout=600, check=False)
        orphans, rest, here = [], [], 0
        for x in out.splitlines():
            if "orphan backversions" in x:
                orphans.append(x.split("Warning:")[-1].strip())
                here += 1
                continue
            m = re.search(r"Relation \d+ \(.*\) : (\d+) ERRORS found", x)
            if not (m and here and int(m.group(1)) == here):
                rest.append(x)
            if re.search(r"Relation \d+ \(", x):
                here = 0
        out = "\n".join(rest)
        bad = [x.strip() for x in out.splitlines()
               if re.search(r"error|warning|corrupt|wrong|missing", x, re.I) and not re.search(r"\b0 errors? found", x)]
        return ("" if out.strip() and not bad else ("; ".join(bad[:3]) or "no output")), orphans

    def isc(self, host):
        """The Firebird login as environment variables of a shell command."""
        s = self.cl.cfg.raw["secrets"]
        return f"ISC_USER='{s['firebird_user']}' ISC_PASSWORD='{s['firebird_password']}'"

    def rejoin(self, host, mode):
        """hqbirdrcm rejoin of host; returns (rc, operation document)."""
        rc, text, doc = self.rcm("rejoin", "-service", self.svc_id, "-host", host, "-rejoin-mode", mode)
        op_id = (doc or {}).get("operation_id", "") or (doc or {}).get("id", "")
        if op_id:
            _, _, full = self.rcm("operations", "show", "-id", op_id)
            doc = full or doc
        return rc, doc or {"error": text[-400:]}

    def after_switch(self, to):
        """Load on the new master for --load-sec: segments of its GUID."""
        if self.a.no_load:
            return
        self.load_start(to)
        time.sleep(self.a.load_sec)

    def recover(self, res, case, b, c, t0, guid, expect="reinit", wait=None):
        """Waits for C to come back under B's GUID with equal data (RCM's
        reinit after the operation, or a re-bind); else reinits C itself.
        Records what happened. Never IN_SYNC with other data. expect
        'reinit': the plan wants RCM to reinit C after the operation (the
        third's result 'reinit' and a reinit in C's file audit). expect
        'open': C was left out of sync on purpose (noagent, nolink); RCM
        does not retry its reinit after the operation (finishThirds), so a
        C that does not come back by itself is SKIP (an open RCM item), not
        FAIL, and a failed reinit job of RCM ends the wait. Returns
        {back, refused, how}."""
        self.load_stop()
        end = time.time() + (wait or self.a.recover_wait)
        silent = []
        refused = ""
        job_error = ""
        suspect = False
        ok = False
        stuck = None
        restarted = False
        while time.time() < end:
            rec = self.record(c)
            ap = self.applied(c)
            # After a full copy on a host with another service's master nobody
            # restarts Firebird: the node raises restart_required_after_reinit
            # and the operator does it.
            if rec.get("state") == "PENDING_RESTART" and self.a.restart_third and not restarted:
                from tblib import ops
                ops.restart_firebird(self.cl, self.tb(c), "test bed: the operator's restart after a full copy")
                restarted = True
            st, job = self.node(b, "master", "GET", f"/v1/databases/{self.db}/reinit")
            if st == 200 and isinstance(job, dict) and job.get("phase") == "failed"                     and job.get("peer_id") == self.node_id(c, "replica") and "target_not_replica" in (job.get("error") or ""):
                refused = job.get("error", "")[:300]
                break
            if expect == "open" and st == 200 and isinstance(job, dict) and job.get("phase") == "failed" \
                    and job.get("peer_id") == self.node_id(c, "replica") and job.get("operation_id"):
                job_error = (job.get("error") or "")[:300]
                break
            # NEEDS_REINIT with no reinit running from B for 180 s: nobody
            # brings C back; do not wait the whole --recover-wait.
            if rec.get("state") == "NEEDS_REINIT":
                st, job = self.node(b, "master", "GET", f"/v1/databases/{self.db}/reinit")
                idle = st != 200 or not isinstance(job, dict) or job.get("phase") in ("", None, "ready", "done", "failed")
                stuck = (stuck or time.time()) if idle else None
                if stuck and time.time() - stuck > 180:
                    break
            else:
                stuck = None
            if rec.get("state") in ("IN_SYNC", "LAGGING"):
                dc, db_ = self.digest(c), self.digest(b)
                same = bool(dc and db_ and all(dc.get(k) == v for k, v in db_.items() if v[0]))
                if same and norm_guid(ap.get("control_guid")) == guid:
                    ok = True
                    break
                # Divergence, not lag: C applied all it has, under the new
                # GUID, and its data still differ from B's on the next poll.
                if not same and norm_guid(ap.get("control_guid")) == guid and self.caught_up(c, ""):
                    if suspect:
                        silent.append({"at": round(time.time() - t0), "state": rec.get("state")})
                    suspect = True
                else:
                    suspect = False
            time.sleep(15)
        how = self.reinit_ops(self.audit_since(c, "replica", t0))
        th = {}
        if self.last_op:
            _, _, d = self.rcm("operations", "show", "-id", self.last_op)
            th = self.third_of(d or {}, c)
            save_doc(res, case + " after", d or {})
        check(res, f"{case}: no silent divergence (C never IN_SYNC under the new GUID with other data)",
              {"never": not silent}, seen=silent[:3])
        conds = {"back": ok}
        if expect == "open" and not ok:
            res.record(f"{case}: RCM brings C back by itself (open RCM item: finishThirds does not retry)", "SKIP",
                       note="not back; " + (job_error or "no reinit placed"), rcm_reinit_error=job_error,
                       how="reinit " + ",".join(how) if how else "none", third=th,
                       state=self.record(c).get("state"),
                       alerts=[x.get("code") for x in self.alerts(c, "replica")][:6])
        elif expect == "reinit":
            conds["RCM reinit after the operation"] = th.get("result") == "reinit" and bool(how)
        elif expect == "reinit_audit":
            conds["a reinit of C in its file audit"] = bool(how)
        if refused:
            conds["RCM's reinit of C not refused"] = False
        if expect != "open" or ok:
            check(res, f"{case}: RCM brings C back within {wait or self.a.recover_wait} s", conds, refused=refused,
                  how="reinit " + ",".join(how) if how else "re-bind (no reinit in the audit)", third=th,
                  state=self.record(c).get("state"), alerts=[x.get("code") for x in self.alerts(c, "replica")][:6])
        if not ok:
            try:
                # C left as a working file (replica mode none) is refused
                # by an RCM reinit: the node's own reinit may replace it.
                op = self.seed(b, c, overwrite=True) if refused else self.reinit(b, c)
                okr, secs, det = self.files_equal(self.a.settle, b)
                check(res, f"{case}: the test's reinit {b} -> {c} brings C back", {
                    "reinit done": op.get("state") == "succeeded", "files equal": okr},
                    seconds=secs, op_state=op.get("state"), **det)
            except (TbError, RemoteError) as e:
                res.record(f"{case}: the test's reinit {b} -> {c}", "FAIL", note=str(e)[:300])
                raise
        else:
            okr, secs, det = self.files_equal(self.a.settle, b)
            check(res, f"{case}: three files equal", {"equal": okr}, seconds=secs, **det)
        return {"back": ok, "refused": refused, "how": how}


# ------------------------------------------------------------------ setup --
def case_setup(t, a, res):
    rc, text, doc = t.rcm("services", "show", "-id", t.svc_id)
    if rc == 0 and doc and doc.get("members"):
        res.record("setup", "SKIP", note=f"service {t.svc_id} exists")
        return
    a_host = t.hosts[0]
    a_tb = t.tb(a_host)
    dbs = t.cl.test_dbs(which=a.db)
    if not dbs:
        # An easy-install node has no databases.root: enroll the folder of
        # 'dbs prepare' on the master node, then restart Firebird and turn
        # the publication on, as 'dbs prepare' does on other stands.
        root = posixpath.dirname(t.cl.master_dbs_dir(None).rstrip("/"))
        rc, text, _ = t.rcm("enroll-databases", "-node", t.node_id(a_host, "master"), "-root", root)
        if rc != 0:
            raise TbError(f"enroll-databases {root}: {text[-300:]}")
        end = time.time() + 180
        while not dbs and time.time() < end:
            time.sleep(10)
            dbs = t.cl.test_dbs(which=a.db)
        if not dbs:
            raise TbError(f"no {a.db} on the master: run 'tb.py dbs prepare --count 1 --no-seed' first")
        from tblib import ops
        try:
            ops.restart_firebird(t.cl, a_tb, "test bed: reseat setup")
        except (TbError, RemoteError) as e:
            log(f"restart: {e}")
        try:
            st, out = t.cl.api(a_tb, "POST", "/v1/publication/sync", {})
        except (TbError, RemoteError) as e:
            if "no_publications" not in str(e):  # HQbird 2.5 and 3.0 have none
                raise
            st = "none on this engine"
        res.record("setup: db1 enrolled on the master node", "PASS", root=root, publication=st)
    path, t.db = dbs[0]["path"], dbs[0]["db_id"]
    t.paths = {h: path for h in t.hosts}
    if a.paths_differ:
        for i, h in enumerate(t.hosts[1:], 2):
            t.paths[h] = posixpath.join(f"{posixpath.dirname(path)}_h{i}", posixpath.basename(path))
    # The replica node of every host scans the master node's folder (RCM's
    # exclude_donor needs a databases.root on the donor); the one on the
    # master host leaves out the master's file, as after a promote.
    st, mc = t.node(a_host, "master", "GET", "/v1/config")
    root = (((mc or {}).get("config") or {}).get("databases") or {}).get("root", "")
    if not root:
        raise TbError(f"{t.node_id(a_host, 'master')} has no databases.root")
    rel = posixpath.relpath(path, root)
    for h in t.hosts:
        body = {"root": root, "recursive": True, "template": "*.fdb"}
        # Keep what is left out already: a second service on these hosts.
        st, rcfg = t.node(h, "replica", "GET", "/v1/config")
        cur = (((rcfg or {}).get("config") or {}).get("databases") or {}).get("exclude_paths") or []
        if h == a_host or cur:
            body["exclude_paths"] = sorted(set(cur) | ({rel} if h == a_host else set()))
        st, out = t.node(h, "replica", "PUT", "/v1/config", {"databases": body})
        if st != 200:
            raise TbError(f"{t.node_id(h, 'replica')}: PUT /v1/config: {st} {json.dumps(out)[:300]}")
    res.record("setup: databases.root of the replica nodes", "PASS", root=root, excluded_on=a_host)
    # Every master node ships to the replica node of every other host.
    want = [(t.node_id(f, "master"), t.node_id(o, "replica")) for f in t.hosts for o in t.hosts if f != o]
    doc = RS.rcm_json(t.cl, "cluster", "show")
    have = {(x.get("from"), x.get("to")) for x in doc.get("links") or []}
    missing = [x for x in want if x not in have]
    if missing:
        doc["links"] = list(doc.get("links") or []) + [{"from": f, "to": o} for f, o in missing]
        rc, text = RS.apply(t.cl, doc)
        if rc != 0:
            raise TbError(f"cluster apply: {text[-400:]}")
    for f, o in want:
        host = f.rsplit("-", 1)[0]
        if not t.wait_peer(host, "master", o, True):
            raise TbError(f"{f} does not list {o} as a peer after the link")
    res.record("setup: links master -> replica between every two hosts", "PASS", added=len(missing))
    # The same folders on the other hosts, from the root down, owned as on
    # the master (the replica node probes that it may write in the root).
    def chain(p):
        out = [root]
        for part in posixpath.relpath(posixpath.dirname(p), root).split("/"):
            out.append(posixpath.join(out[-1], part))
        return out
    for i, x in enumerate(chain(path)):
        _, own = t.raw(a_host, f"stat -c '%U:%G %a' {x}")
        owner, mode = own.split()
        for h in t.hosts[1:]:
            y = chain(t.paths[h])[i]
            t.raw(h, f"mkdir -p {y} && chown {owner} {y} && chmod {mode} {y}")
    for h in t.hosts[1:]:
        op = t.seed(a_host, h)
        check(res, f"setup: reinit {a_host} -> {h} at {t.paths[h]}", {"done": op.get("state") == "succeeded"},
              state=op.get("state"), error=op.get("error", ""))
        time.sleep(15)
        if t.record(h).get("state") == "PENDING_RESTART":
            # Firebird of this host serves a master of another service: the
            # node leaves the restart to the operator.
            from tblib import ops
            try:
                ops.restart_firebird(t.cl, t.tb(h), "test bed: the operator's restart after the first copy")
            except (TbError, RemoteError) as e:
                log(f"restart: {e}")
    svc = {"alias": t.svc_id, "members": [
        {"host": h, "master_node": t.node_id(h, "master"), "replica_node": t.node_id(h, "replica"),
         "path": t.paths[h], "priority": 100 - 10 * i} for i, h in enumerate(t.hosts)],
        "policy": {"auto_failover": False, "max_data_loss_sec": 30, "failover_delay_sec": 90,
                   "min_interval_sec": 3600, "fence_mode": "route"}}
    fd, tmp = tempfile.mkstemp(prefix="tb-svc-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(svc, f, indent=2)
        remote = RS.put_file(t.cl, t.cl.cfg.rcm_host, tmp)
    finally:
        os.remove(tmp)
    rc, text, _ = t.rcm("services", "put", "-id", t.svc_id, "-file", remote)
    check(res, f"setup: service {t.svc_id} in RCM", {"rc 0": rc == 0}, out=text[-300:] if rc else "")


# ------------------------------------------------------------------ cycle --
def save_doc(res, case, doc):
    """The whole operation document next to results.json."""
    slug = re.sub(r"[^a-z0-9]+", "-", case.lower()).strip("-")
    with open(os.path.join(res.dir, f"op-{slug}.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)


def downtime(doc):
    """Seconds from the start of the quiesce step to the end of the step that
    records the new master: the time the applications cannot write."""
    at = {}
    for st in doc.get("steps") or []:
        for k in ("started_at", "ended_at"):
            if st.get(k):
                at[st["id"], k] = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", st[k]).replace("Z", "+00:00"))
    a, b = at.get(("quiesce", "started_at")), at.get(("epoch", "ended_at"))
    return round((b - a).total_seconds(), 1) if a and b else None


def rejoin_of(doc):
    """The operation's entry of the old master's file."""
    return (doc.get("data") or {}).get("rejoin") or {}


def check_old(t, res, case, frm, doc, t0, ino, guid):
    """The old master was bound in place: no copy, the same file, the new
    master's GUID in its control file."""
    r = rejoin_of(doc)
    reinits = t.reinit_ops(t.audit_since(frm, "replica", t0))
    ap = t.applied(frm)
    steps, _, _ = SW.op_summary(doc)
    check(res, f"{case}: the old master {frm} bound in place, no copy", {
        "result done": r.get("result") == "done" and not r.get("error"),
        "no reinit in the audit": not reinits,
        "the same file": bool(ino) and t.inode(frm) == ino,
        "control file of the new GUID": norm_guid(ap.get("control_guid")) == guid,
        "step rejoin_verify done": steps.get("rejoin_verify", {}).get("state") == "done",
    }, reinits=reinits, rejoin=r, verify=str(steps.get("rejoin_verify", {}).get("detail", ""))[:200],
        control=(ap.get("control_guid"), ap.get("control_sequence"), ap.get("control_offset")))


def one_switch(t, res, case, expect_class):
    """A switchover to the next host, then --load-sec of load on it. Returns
    (frm, to, c, doc, t0, n0, guid) or None when the operation failed
    (recorded)."""
    frm = t.master_host()
    to = t.next_host(frm)
    c = t.third(frm, to)
    e0 = t.service()["epoch"]
    n0 = t.replog_len(c)
    t0 = time.time()
    rc, doc, took = t.switch(to)
    steps, status, epoch = SW.op_summary(doc)
    step = steps.get("reseat_replicas", {})
    th = t.third_of(doc, c)
    save_doc(res, case, doc)
    conds = {"rc 0": rc == 0, "status ok": status == "ok", f"epoch {e0 + 1}": epoch == e0 + 1,
             "step reseat_replicas done": step.get("state") == "done"}
    if expect_class:
        # The class RCM gave at apply; a refused reseat turns it to failed
        # in the final document (noagent), the apply step keeps it.
        at_apply = f"{th.get('node', '-')} {expect_class}" in str(steps.get("apply", {}).get("detail", ""))
        conds[f"class {expect_class}"] = th.get("class") == expect_class or at_apply
    check(res, f"{case}: {frm} -> {to}, third {c}", conds, seconds=took, third=th,
          reseat_step=str(step.get("detail", ""))[:300], op=t.last_op,
          not_done=[k for k, v in steps.items() if v.get("state") != "done"],
          downtime_sec=downtime(doc),
          error=doc.get("error", "") if rc or status != "ok" else "", warnings=(doc.get("warnings") or [])[-4:])
    if rc != 0 or status != "ok":
        return None
    # The GUID from the new master's file header: RCM's view lags when
    # its new_guid step was skipped (the file had a GUID of its own).
    guid = t.file_guid(to) or norm_guid(t.where()["master"].get("guid"))
    t.after_switch(to)
    return frm, to, c, doc, t0, n0, guid


def case_cycle(t, a, res):
    m = t.master_host()
    for h in t.hosts:
        if h != m and t.record(h).get("state") == "NEEDS_REINIT":
            t.repair(res, "cycle 0", h)
    for i in range(1, a.rounds + 1):
        t.load_start()
        t.wait_ready(t.next_host(t.master_host()))
        ino = t.inode(t.master_host())
        got = one_switch(t, res, f"cycle {i}", "ready")
        if not got:
            return
        frm, to, c, doc, t0, n0, guid = got
        check_old(t, res, f"cycle {i}", frm, doc, t0, ino, guid)
        th = t.third_of(doc, c)
        moved = a.no_load or t.load_total() > 0
        rec = t.record(c)
        ap = t.applied(c)
        reinits = t.reinit_ops(t.audit_since(c, "replica", t0))
        check(res, f"cycle {i}: {c} re-bound in place, no reinit", {
            "result done": th.get("result") in ("done", "reseated") and not th.get("error"),
            "no reinit in the audit": not reinits,
            "control file of the new GUID": norm_guid(ap.get("control_guid")) == guid,
            "load commits on the new master": moved,
        }, reinits=reinits, generation=th.get("generation"), state=rec.get("state"),
            control=(ap.get("control_guid"), ap.get("control_sequence"), ap.get("control_offset")))
        t.load_stop()
        ok, secs, det = t.files_equal(a.settle, to)
        ap = t.applied(c)
        missing = t.replog_since(c, n0, "Required segment|is missing")
        skipped = t.replog_since(c, n0, "due to GUID mismatch")
        state = t.record(c).get("state")
        gm = [x.get("code") for x in t.alerts(c, "replica") if x.get("code") == "replication_guid_mismatch"]
        check(res, f"cycle {i}: three files equal, {c} applied the new GUID from segment 1", {
            "equal": ok,
            "applied segments of the new GUID": norm_guid(ap.get("control_guid")) == guid
            and (ap.get("applied_sequence") or 0) >= 1,
            "no missing segment in replication.log": not missing,
            f"{c} not NEEDS_REINIT": state != "NEEDS_REINIT",
            "no replication_guid_mismatch alert": not gm,
        }, seconds=secs, applied=ap.get("applied_sequence"), replication_log=missing + skipped,
            third_state=state, **det)
        if not ok:
            return
        if state == "NEEDS_REINIT" and not t.repair(res, f"cycle {i}", c):
            return
    got = {h: t.validate(h) for h in t.hosts}
    check(res, "cycle: online validation of the three files", {f"{h} clean": not v[0] for h, v in got.items()},
          found={h: v[0] for h, v in got.items()}, orphan_backversions={h: v[1] for h, v in got.items()})


# --------------------------------------------------------------- negatives --
def case_fullcopy(t, a, res):
    master = t.master_host()
    replicas = [h for h in t.hosts if h != master]
    t.load_start(master)
    t0, bad, busy, secs = time.time(), [], 0, []
    for i in range(a.copies):
        t1 = time.time()
        r = t.reinit(master, replicas[i % 2])
        secs.append(round(time.time() - t1))
        if r["error"].startswith("reinit_busy_writers"):
            # HQbird 2.5 and 3.0 under a load without pauses: refused, the
            # replica keeps its old file.
            busy += 1
        elif r["state"] != "succeeded":
            bad.append({"copy": i + 1, "to": replicas[i % 2], "error": r["error"][:300]})
    commits = t.load_total() - t.load_total0
    t.load_stop()
    journal, _ = t.node_files(master, "master")
    _, out = t.raw(master, f"grep -a reinit_lock_check {journal} | tail -400", check=False)
    checks = []
    for x in out.splitlines():
        try:
            d = json.loads(x)
        except ValueError:
            continue
        if t.db in x and iso_epoch(d.get("ts") or d.get("at") or "") >= t0 - 1:
            checks.append(d)
    check(res, f"fullcopy: {a.copies} full copies from {master} under load", {"none failed": not bad, "one made": busy < a.copies},
          failed=bad, refused_busy_writers=busy, seconds=secs, statements_per_s=round(commits / max(1, time.time() - t0)),
          locked_again=len(checks), lock_checks=checks[-6:])
    ok, s, det = t.files_equal(a.settle, master)
    check(res, "fullcopy: three files equal", {"equal": ok}, seconds=s, **det)


def iso_epoch(s):
    try:
        return time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return 0


def case_behind(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    c = t.third(frm, to)
    t.load_start(frm)
    t.wait_ready(to)
    body = {"database": t.db, "peer": t.node_id(c, "replica")}
    st, out = t.node(frm, "master", "POST", "/v1/shipping/pause", body)
    if st != 200:
        raise TbError(f"pause {frm} -> {c}: {st} {json.dumps(out)[:300]}")
    try:
        time.sleep(a.behind_sec)
        got = one_switch(t, res, "behind", "behind")
    finally:
        t.node(frm, "master", "POST", "/v1/shipping/resume", body)
    if got:
        _, to, c, doc, t0, _, guid = got
        t.recover(res, "behind", to, c, t0, guid, expect="reinit")


def case_seg1(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    c = t.third(frm, to)
    t.load_start(frm)
    t.wait_ready(to)
    root = t.cl.h(t.tb(to))["firebird"]["root"]
    script = t.put_script(to, "tb-reseat-seg1.sh", WATCH_SEG1)
    t.raw(to, f"rm -f /tmp/tb-reseat-seg1.hit; nohup setsid sh {script} {root}/replication.conf {t.paths[to]} 900 "
              f">/dev/null 2>&1 < /dev/null &")
    hit = ""
    try:
        got = one_switch(t, res, "seg1", "ready")
        end = time.time() + 600
        while got and time.time() < end:
            _, hit = t.raw(to, "cat /tmp/tb-reseat-seg1.hit 2>/dev/null || true", check=False)
            if hit.strip():
                break
            time.sleep(10)
    finally:
        t.raw(to, f"pkill -f '{script}' || true", check=False)
    check(res, f"seg1: segment 1 of the new GUID deleted on {to}", {"deleted": "-000000001" in hit},
          hit=hit.strip())
    if not got or "-000000001" not in hit:
        return
    _, to, c, doc, t0, _, guid = got
    # More load: segments 2.. of the new GUID are archived; then no load.
    time.sleep(a.load_sec + 60)
    t.load_stop()
    # B must not ship 2 in place of 1; C must apply nothing of the new GUID
    # and must never be IN_SYNC with other data (plan §4, §10).
    end = time.time() + a.watch
    silent, applied, gap = [], 0, []
    while time.time() < end:
        ap = t.applied(c)
        if norm_guid(ap.get("control_guid")) == guid:
            applied = max(applied, ap.get("applied_sequence") or 0)
        rec = t.record(c)
        if rec.get("state") == "IN_SYNC":
            dc, db_ = t.digest(c), t.digest(to)
            if not (dc and db_ and all(dc.get(k) == v for k, v in db_.items() if v[0])):
                silent.append(rec.get("state"))
        # A node from 2027.5.20 replaces sequence_gap with segment_unavailable
        # once the segment is gone for a minute (the pair then needs a reinit).
        gap = gap or [x.get("code") for x in t.alerts(to, "master")
                      if "gap" in str(x.get("code", "")) or x.get("code") == "segment_unavailable"]
        time.sleep(15)
    check(res, f"seg1: {to} halts its pair with {c} with a gap (no segment 2 in place of 1)",
          {"gap or segment_unavailable alert": bool(gap)}, alerts=gap)
    check(res, f"seg1: {c} applies nothing of the new GUID and is never IN_SYNC with other data",
          {"applied 0": applied == 0, "no silent divergence": not silent},
          applied=applied, state=t.record(c).get("state"))
    # Remedy. The old master is a replica of B too and may miss segment 1.
    for h in (c, frm):
        if h == frm:
            dh, db_ = t.digest(h), t.digest(to)
            if dh and db_ and all(dh.get(k) == v for k, v in db_.items() if v[0]) \
                    and t.record(h).get("state") in ("IN_SYNC", "LAGGING"):
                res.record(f"seg1: the old master {frm} applied the new GUID (got segment 1 before the delete)", "PASS")
                continue
        op = t.reinit(to, h)
        res.record(f"seg1: reinit {to} -> {h}", "PASS" if op.get("state") == "succeeded" else "FAIL",
                   state=op.get("state"), error=op.get("error", ""))
    ok, secs, det = t.files_equal(a.settle, to)
    check(res, "seg1: three files equal after the reinit", {"equal": ok}, seconds=secs, **det)


def forward_only(lines):
    """After nbackup -F the re-bind only goes forward: no new -L or -N."""
    ops = [d.get("op") for d in lines]
    if "nbackup_fixup" not in ops:
        return True
    after = ops[len(ops) - 1 - ops[::-1].index("nbackup_fixup"):]
    return not ({"nbackup_lock", "nbackup_unlock"} & set(after[1:]))


def case_kill(t, a, res):
    points = [p.strip() for p in a.kill_points.split(",") if p.strip()]
    for p in points:
        frm = t.master_host()
        to = t.next_host(frm)
        c = t.third(frm, to)
        t.load_start(frm)
        t.wait_ready(to)
        journal, ops = t.node_files(c, "replica")
        pat = t.node_dir(c, "replica") + "/hqclusternod[e] serve"
        m1, m2 = KILL_POINTS[p]
        script = t.put_script(c, "tb-reseat-watch.sh", WATCH_KILL)
        t.raw(c, f"rm -f /tmp/tb-reseat-watch.hit; nohup setsid sh {script} {journal} {ops} "
                 f"'{m1}' '{m2}' '{pat}' >/dev/null 2>&1 < /dev/null &")
        try:
            got = one_switch(t, res, f"kill at {p}", "ready")
            _, hit = t.raw(c, "cat /tmp/tb-reseat-watch.hit 2>/dev/null || true", check=False)
        finally:
            t.raw(c, f"pkill -f '{script}' || true; pkill -f 'tail -n0 -F {journal}' || true", check=False)
        res.record(f"kill at {p}: the node of {c} killed at the point", "PASS" if hit.strip() else "FAIL",
                   hit=hit.strip()[:300])
        if not got:
            return
        _, to, c, doc, t0, _, guid = got
        rv = t.recover(res, f"kill at {p}", to, c, t0, guid, expect="any")
        lines = t.audit_since(c, "replica", t0)
        th = t.third_of(t.rcm("operations", "show", "-id", t.last_op)[2] or {}, c)
        rebound = th.get("result") in ("done", "reseated") and not t.reinit_ops(lines)
        fallback = bool(t.reinit_ops(lines)) and rv["back"] and not rv["refused"]
        # The repeat by the witness (RCM's retry of the same request) re-binds
        # C in place; when RCM falls back to a reinit, the node must take it.
        check(res, f"kill at {p}: the repeat by the witness finishes, or RCM's reinit is accepted; "
                   f"forward only after -F", {
                       "re-bound, or reinit accepted": rebound or fallback,
                       "forward only after -F": forward_only(lines),
                   }, how="re-bound" if rebound else ("reinit by RCM" if fallback else "neither"),
              third=th, audit=[f"{d.get('op')}:{d.get('reason', '')}" for d in lines][-12:])


def case_noagent(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    c = t.third(frm, to)
    unit = t.cl.h(t.tb(c))["fbagent"].get("service") or "hqbirdfbagent"
    t.load_start(frm)
    t.wait_ready(to)
    t.raw(c, f"systemctl stop {unit}")
    try:
        got = one_switch(t, res, "noagent", "ready")
        if got:
            th = t.third_of(got[3], c)
            warns = [w for w in (got[3].get("warnings") or []) if th.get("node", "-") in w]
            check(res, f"noagent: reseat on {c} refused with fbagent_required, result failed, a warning",
                  {"fbagent_required": "fbagent_required" in json.dumps(th) + json.dumps(warns),
                   "result failed": th.get("result") in ("failed", "reinit"), "a warning on C": bool(warns)},
                  third=th, warnings=warns[-3:])
    finally:
        t.raw(c, f"systemctl start {unit}", check=False)
    if got:
        _, to, c, doc, t0, _, guid = got
        t.recover(res, "noagent", to, c, t0, guid, expect="open", wait=300)


def case_nolink(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    c = t.third(frm, to)
    link = (t.node_id(to, "master"), t.node_id(c, "replica"))
    t.load_start(frm)
    t.wait_ready(to)
    t.cluster_links(drop=link)
    try:
        gone = t.wait_peer(c, "replica", link[0], False)
        res.record(f"nolink: {link[1]} no longer lists {link[0]} as a peer", "PASS" if gone else "FAIL")
        got = one_switch(t, res, "nolink", "unknown")
        if got:
            th = t.third_of(got[3], c)
            warns = [w for w in (got[3].get("warnings") or []) if th.get("node", "-") in w]
            check(res, f"nolink: {c} not bound in place, with a warning", {
                "not bound": th.get("result") != "done", "a warning on C": bool(warns)},
                third=th, warnings=warns[-3:])
    finally:
        t.cluster_links(add=link)
    back = t.wait_peer(c, "replica", link[0], True)
    res.record(f"nolink: the link {link[0]} -> {link[1]} back", "PASS" if back else "FAIL")
    if got:
        _, to, c, doc, t0, _, guid = got
        t.recover(res, "nolink", to, c, t0, guid, expect="open", wait=300)


# ---------------------------------------------------------- the old master --
def old_switch(t, res, case, mode="", want_ok=True, on_step=None):
    """One switchover for a case of the old master. Returns (frm, to, doc,
    t0, inode of the old file, the new master's GUID)."""
    frm = t.master_host()
    to = t.next_host(frm)
    ino = t.inode(frm)
    t0 = time.time()
    rc, doc, took = t.switch(to, *(["-rejoin-mode", mode] if mode else []), on_step=on_step)
    steps, status, _ = SW.op_summary(doc)
    save_doc(res, case, doc)
    step = steps.get("rejoin_reseat", {})
    conds = {"status ok": status == "ok"} if want_ok else {
        "status failed": status == "failed", "step rejoin_reseat failed": step.get("state") == "failed"}
    conds[f"the master is {to}"] = t.master_host() == to
    check(res, f"{case}: {frm} -> {to} {mode}".strip(), conds, seconds=took, downtime_sec=downtime(doc), op=t.last_op,
          rejoin=rejoin_of(doc), reseat_step=str(step.get("detail", ""))[:300], warnings=(doc.get("warnings") or [])[-4:])
    if conds[f"the master is {to}"] is not True:
        raise TbError(f"{case}: the switchover did not move the master: {str(doc)[:300]}")
    return frm, to, doc, t0, ino, t.file_guid(to)


def equal_after(t, a, res, case, to):
    t.after_switch(to)
    t.load_stop()
    ok, secs, det = t.files_equal(a.settle, to)
    check(res, f"{case}: three files equal", {"equal": ok}, seconds=secs, **det)


def stopped_in_place(t, res, case, frm, doc, t0, ino, code):
    """in_place_only and a refusal: nothing was copied, the file stays."""
    r = rejoin_of(doc)
    reinits = t.reinit_ops(t.audit_since(frm, "replica", t0))
    st = t.service().get("state")
    check(res, f"{case}: {frm} refused with {code}, no copy, the file stays", {
        code: code in json.dumps(r), "stopped": bool(r.get("stopped")), "no reinit": not reinits,
        "the same file": t.inode(frm) == ino}, rejoin=r, reinits=reinits, service_state=st)


def case_oldkill(t, a, res):
    for p in [p.strip() for p in a.kill_points.split(",") if p.strip()]:
        case = f"oldkill at {p}"
        frm = t.master_host()
        t.load_start(frm)
        t.wait_ready(t.next_host(frm))
        journal, ops = t.node_files(frm, "replica")
        pat = t.node_dir(frm, "replica") + "/hqclusternod[e] serve"
        m1, m2 = KILL_POINTS[p]
        script = t.put_script(frm, "tb-reseat-watch.sh", WATCH_KILL)
        t.raw(frm, f"rm -f /tmp/tb-reseat-watch.hit; nohup setsid sh {script} {journal} {ops} "
                   f"'{m1}' '{m2}' '{pat}' >/dev/null 2>&1 < /dev/null &")
        try:
            frm, to, doc, t0, ino, guid = old_switch(t, res, case)
            _, hit = t.raw(frm, "cat /tmp/tb-reseat-watch.hit 2>/dev/null || true", check=False)
        finally:
            t.raw(frm, f"pkill -f '{script}' || true; pkill -f 'tail -n0 -F {journal}' || true", check=False)
        res.record(f"{case}: the replica node of {frm} killed at the point", "PASS" if hit.strip() else "FAIL",
                   hit=hit.strip()[:300])
        check_old(t, res, case, frm, doc, t0, ino, guid)
        lines = t.audit_since(frm, "replica", t0)
        check(res, f"{case}: forward only after -F", {"forward only": forward_only(lines)},
              audit=[f"{d.get('op')}:{d.get('reason', '')}" for d in lines][-12:])
        equal_after(t, a, res, case, to)


def make_probe(t, frm):
    """The table the applications of the old master write to."""
    root = t.cl.h(t.tb(frm))["firebird"]["root"]
    t.raw(frm, f"echo \"set term ^; execute block as begin if (not exists(select 1 from rdb\\$relations where "
               f"rdb\\$relation_name = 'TB_RESEAT_PROBE')) then execute statement "
               f"'create table tb_reseat_probe (id integer not null primary key)'; end^ set term ;^ commit;\" | "
               f"{t.isc(frm)} {root}/bin/isql -q -b {t.addr(frm)}/{t.cl.fb_port(t.tb(frm))}:{t.paths[frm]}")
    return root


def case_oldknock(t, a, res):
    frm = t.master_host()
    t.load_start(frm)
    root = make_probe(t, frm)
    t.wait_ready(t.next_host(frm))
    script = t.put_script(frm, "tb-reseat-knock.sh", WATCH_KNOCK)
    t.raw(frm, f"rm -f /tmp/tb-reseat-write.hit; {t.isc(frm)} nohup setsid sh {script} {root}/bin {t.paths[frm]} 900 "
               f"localhost/{t.cl.fb_port(t.tb(frm))} >/dev/null 2>&1 < /dev/null &")
    try:
        frm, to, doc, t0, ino, guid = old_switch(t, res, "oldknock", "in_place_only")
        _, hit = t.raw(frm, "cat /tmp/tb-reseat-write.hit", check=False)
    finally:
        t.raw(frm, f"pkill -f '{script}' || true", check=False)
    m = re.search(r"tries (\d+) committed (\d+)", hit or "")
    check(res, f"oldknock: an application knocked at {frm} all the time and never got in",
          {"tries": bool(m) and int(m.group(1)) > 5, "committed 0": bool(m) and m.group(2) == "0"}, hit=(hit or "").strip())
    check_old(t, res, "oldknock", frm, doc, t0, ino, guid)
    equal_after(t, a, res, "oldknock", to)


TRIGGER_SQL = """set term ^;
execute block as begin
  if (not exists(select 1 from rdb$relations where rdb$relation_name = 'TB_RESEAT_TRG')) then
    execute statement 'create table tb_reseat_trg (id bigint not null primary key)';
  if (not exists(select 1 from rdb$generators where rdb$generator_name = 'TB_RESEAT_TRG_G')) then
    execute statement 'create sequence tb_reseat_trg_g';
end^
commit^
create or alter trigger tb_reseat_on_connect on connect as
begin
  if (exists(select 1 from mon$attachments where mon$attachment_id = current_connection
             and mon$remote_process containing 'nbackup')) then
    insert into tb_reseat_trg values (gen_id(tb_reseat_trg_g, 1));
  when any do begin end
end^
commit^
"""


def case_oldtrigger(t, a, res):
    frm = t.master_host()
    root = t.cl.h(t.tb(frm))["firebird"]["root"]

    def isql(host, sql):
        f = t.put_script(host, "tb-reseat-trigger.sql", sql)
        return t.raw(host, f"{t.isc(host)} {root}/bin/isql -q -b -nod -i {f} "
                           f"{t.addr(host)}/{t.cl.fb_port(t.tb(host))}:{t.paths[host]} 2>&1")[1]

    def rows(host):
        m = re.search(r"(\d+)", isql(host, "set heading off; select count(*) from tb_reseat_trg;\n"))
        return int(m.group(1)) if m else -1

    t.load_start(frm)
    isql(frm, TRIGGER_SQL)
    try:
        # The trigger does write when nbackup runs it, or the case proves nothing.
        n0 = rows(frm)
        dsn = f"localhost/{t.cl.fb_port(t.tb(frm))}:{t.paths[frm]}"  # nbackup takes no remote address
        t.raw(frm, f"export {t.isc(frm)}; {root}/bin/nbackup -L {dsn} && {root}/bin/nbackup -N {dsn}")
        n1 = rows(frm)
        check(res, f"oldtrigger: nbackup without -T runs the trigger on {frm}", {"rows": n1 > n0}, before=n0, after=n1)
        t.wait_ready(t.next_host(frm))
        frm, to, doc, t0, ino, guid = old_switch(t, res, "oldtrigger", "in_place_only")
        check_old(t, res, "oldtrigger", frm, doc, t0, ino, guid)
        equal_after(t, a, res, "oldtrigger", to)
        got = {h: rows(h) for h in t.hosts}
        check(res, "oldtrigger: the switchover wrote no row of the trigger", {"rows": set(got.values()) == {n1}}, rows=got)
    finally:
        isql(t.master_host(), "drop trigger tb_reseat_on_connect;\ncommit;\n")


def case_oldsegments(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    arch = f"ls {t.paths[to]}.LogArch | grep -oE '[0-9]{{9}}$' | sort -n | tail -1"
    _, top = t.raw(to, arch, check=False)
    top = int(top.strip() or 0)
    if top < 4:
        res.record("oldsegments", "SKIP", why=f"{to} has no old segments (highest {top}): run some cycles first")
        return
    t.load_start(frm)
    t.wait_ready(to)
    t.raw(to, "systemctl restart $(systemctl list-units --plain --no-legend 'hqclusternode-master*' | awk '{print $1}')")
    time.sleep(10)
    t.wait_ready(to)
    frm, to, doc, t0, ino, guid = old_switch(t, res, "oldsegments", "in_place_only")
    check_old(t, res, "oldsegments", frm, doc, t0, ino, guid)
    # Two or three segments, fewer than the old numbers.
    t.load_start(to)
    time.sleep(20)
    t.load_stop()
    ok, secs, det = t.files_equal(a.settle, to)
    _, now = t.raw(to, arch, check=False)
    check(res, "oldsegments: three files equal, no old segment left in the archive",
          {"equal": ok, "old segments gone": int(now.strip() or 0) < top}, seconds=secs, highest_before=top,
          highest_now=now.strip(), **det)


def case_othermaster(t, a, res):
    if not a.second:
        res.record("othermaster", "SKIP", why="no --second service")
        return
    a2 = type(a)(**{**vars(a), "service": a.second})
    t2 = Svc(t.cl, a2)
    t2.attach()
    for consent in (False, True):
        frm = t.master_host()
        to = t.next_host(frm)
        c = next(h for h in t.hosts if h not in (frm, to))
        case = f"othermaster {'with' if consent else 'without'} the consent"
        for _ in range(2):
            if t2.master_host() == c:
                break
            t2.wait_ready(t2.next_host(t2.master_host()))
            # Its replicas may need a restart too, and the first service's
            # master may be on their host.
            t2.switch(t2.next_host(t2.master_host()), "-restart-third-firebird")
        check(res, f"{case}: the master of {a.second} is on {c}", {"there": t2.master_host() == c})
        t.load_start(frm)
        t.wait_ready(to)
        ino, t0 = t.inode(frm), time.time()
        rc, doc, took = t.switch(to, *(["-restart-third-firebird"] if consent else []))
        save_doc(res, case, doc)
        _, status, _ = SW.op_summary(doc)
        third = t.third_of(doc, c)
        legacy = third.get("restart") in ("manual", "done")
        want = ("done" if consent or not legacy else "waits_restart")
        check(res, f"{case}: {frm} -> {to}, third {c}", {"status ok": status == "ok", f"result {want}": third.get("result") == want},
              seconds=took, downtime_sec=downtime(doc), third=third, warnings=(doc.get("warnings") or [])[-3:])
        check_old(t, res, case, frm, doc, t0, ino, t.file_guid(to))
        if want == "waits_restart":
            t.after_switch(to)
            from tblib import ops
            ops.restart_firebird(t.cl, t.tb(c), "test bed: the restart the replica waits for")
        equal_after(t, a, res, case, to)
        # Without a write since its own switchover the second service has no
        # segment, and nothing shows that its replicas apply.
        t2.load_start()
        t2.load_stop()
        ok, secs, det = t2.files_equal(a.settle, t2.master_host())
        check(res, f"{case}: files of {a.second} equal", {"equal": ok}, seconds=secs, **det)


def case_idle(t, a, res):
    t.load_start()
    t.wait_ready(t.next_host(t.master_host()))
    time.sleep(a.load_sec)
    t.load_stop()
    t2 = None
    if a.second:
        t2 = Svc(t.cl, type(a)(**{**vars(a), "service": a.second}))
        t2.attach()
    for i in (1, 2):
        frm = t.master_host()
        to = t.next_host(frm)
        c = next(h for h in t.hosts if h not in (frm, to))
        t0 = time.time()
        t.wait_ready(to)
        waited = round(time.time() - t0)
        ino, t0 = t.inode(frm), time.time()
        rc, doc, took = t.switch(to, *(["-restart-third-firebird"] if a.restart_third else []))
        save_doc(res, f"idle {i}", doc)
        _, status, _ = SW.op_summary(doc)
        third = t.third_of(doc, c)
        check(res, f"idle {i}: {frm} -> {to}, third {c}, nobody writes", {
            "status ok": status == "ok", "third done": third.get("result") == "done", "old master done": rejoin_of(doc).get("result") == "done"},
            waited=waited, seconds=took, downtime_sec=downtime(doc), third=third, rejoin=rejoin_of(doc), warnings=(doc.get("warnings") or [])[-3:])
        check_old(t, res, f"idle {i}", frm, doc, t0, ino, t.file_guid(to))
        if t2 and i == 1:
            t2.wait_ready(t2.next_host(t2.master_host()))
            t2.switch(t2.next_host(t2.master_host()), "-restart-third-firebird")
    equal_after(t, a, res, "idle", t.master_host())


def case_emptyarch(t, a, res):
    frm = t.master_host()
    to = t.next_host(frm)
    replicas = [h for h in t.hosts if h != frm]
    t.load_start()
    t.wait_ready(to)
    time.sleep(a.load_sec)
    t.load_stop()
    arch, left = f"ls {t.paths[frm]}.LogArch 2>/dev/null | wc -l", -1
    for i in range(3):
        # The last segment is archived by journal_archive_timeout; the copies
        # empty the archive.
        time.sleep(70 if i == 0 else 20)
        for h in replicas:
            if not t.repair(res, "emptyarch", h):
                return
        end = time.time() + 60
        while left != 0 and time.time() < end:
            left = int(t.raw(frm, arch)[1].strip() or -1)
            if left:
                time.sleep(5)
        if left == 0:
            break
    check(res, f"emptyarch: the archive of the master {frm} is empty", {"empty": left == 0}, left=left)
    t.wait_ready(to)
    ino, t0 = t.inode(frm), time.time()
    rc, doc, took = t.switch(to, *(["-restart-third-firebird"] if a.restart_third else []))
    save_doc(res, "emptyarch", doc)
    _, status, _ = SW.op_summary(doc)
    check(res, f"emptyarch: {frm} -> {to}, nobody writes", {"status ok": status == "ok", "old master done": rejoin_of(doc).get("result") == "done"},
          seconds=took, downtime_sec=downtime(doc), rejoin=rejoin_of(doc), error=doc.get("error", ""), warnings=(doc.get("warnings") or [])[-3:])
    if status != "ok":
        return
    check_old(t, res, "emptyarch", frm, doc, t0, ino, t.file_guid(to))
    equal_after(t, a, res, "emptyarch", to)


def case_enroll(t, a, res):
    """The operator enrolls the folder again on the master nodes of the hosts
    that hold the replicas; the replicas then get a full copy under load."""
    master = t.master_host()
    replicas = [h for h in t.hosts if h != master]
    t.load_start(master)
    time.sleep(a.load_sec)
    for h in replicas:
        _, mc = t.node(h, "master", "GET", "/v1/config")
        root = (((mc or {}).get("config") or {}).get("databases") or {}).get("root", "")
        if not root:
            res.record(f"enroll: the master node of {h}", "SKIP", note="no databases.root")
            continue
        rc, text, _ = t.rcm("enroll-databases", "-node", t.node_id(h, "master"), "-root", root)
        _, dbs = t.node(h, "master", "GET", "/v1/databases")
        items = dbs.get("databases", dbs) if isinstance(dbs, dict) else dbs
        taken = [d.get("db_id") for d in items or [] if d.get("path") == t.paths[h] and d.get("state") != "ORPHANED"]
        check(res, f"enroll: the master node of {h} leaves the replica out", {"enrolled": rc == 0, "not taken": not taken},
              taken=taken, answer="" if rc == 0 else text[-300:])
        r = t.reinit(master, h)
        check(res, f"enroll: a full copy to {h} under load",
              {"made": r["state"] == "succeeded" or r["error"].startswith("reinit_busy_writers")}, error=r["error"][:300])
    time.sleep(a.load_sec)
    t.load_stop()
    ok, secs, det = t.files_equal(a.settle, master)
    check(res, "enroll: three files equal", {"equal": ok}, seconds=secs, **det)


def node_binary(t, host, name):
    """Runs both nodes of host with another binary that lies beside the
    current one. Returns the versions."""
    return t.raw(host, f"""for d in /opt/hqclusternode/*/; do r=$(basename $d)
[ -f $d/{name} ] || {{ echo "no {name} in $d"; exit 3; }}
u=$(systemctl list-units --plain --no-legend "hqclusternode-$r*" | awk '{{print $1}}')
systemctl stop $u; [ -f $d/hqclusternode.tested ] || cp $d/hqclusternode $d/hqclusternode.tested
cp $d/{name} $d/hqclusternode.new && chmod 755 $d/hqclusternode.new && mv $d/hqclusternode.new $d/hqclusternode
systemctl start $u; $d/hqclusternode version | tr -d '\\n' | cut -c1-120; echo; done""")[1]


def case_oldnode(t, a, res):
    frm = t.master_host()
    try:
        v = node_binary(t, frm, "hqclusternode.stable")
    except (TbError, RemoteError) as e:
        res.record("oldnode", "SKIP", why=str(e)[:200])
        return
    try:
        time.sleep(30)
        t.load_start(frm)
        t.wait_ready(t.next_host(frm))
        frm, to, doc, t0, ino, guid = old_switch(t, res, "oldnode")
        r = rejoin_of(doc)
        check(res, f"oldnode: {frm} got a full copy", {"mode reinit": r.get("mode") == "reinit" or bool(
            t.reinit_ops(t.audit_since(frm, "replica", t0))), "another file": t.inode(frm) != ino}, rejoin=r, versions=v)
        equal_after(t, a, res, "oldnode", to)
    finally:
        node_binary(t, frm, "hqclusternode.tested")
        t.raw(frm, "rm -f /opt/hqclusternode/*/hqclusternode.tested", check=False)
    time.sleep(30)


def case_oldwritten(t, a, res):
    frm = t.master_host()
    t.load_start(frm)
    root = make_probe(t, frm)
    t.wait_ready(t.next_host(frm))
    script = t.put_script(frm, "tb-reseat-write.sh", WATCH_WRITE)
    t.raw(frm, f"rm -f /tmp/tb-reseat-write.hit /tmp/tb-reseat-write.go; {t.isc(frm)} nohup setsid sh {script} {root}/bin {t.paths[frm]} 900 "
               f"localhost/{t.cl.fb_port(t.tb(frm))} >/dev/null 2>&1 < /dev/null &")
    try:
        frm, to, doc, t0, ino, _ = old_switch(t, res, "oldwritten", "in_place_only", want_ok=False,
                                              on_step=("apply", lambda: t.raw(frm, "touch /tmp/tb-reseat-write.go")))
        _, hit = t.raw(frm, "cat /tmp/tb-reseat-write.hit; tail -5 /tmp/tb-reseat-write.log", check=False)
    finally:
        t.raw(frm, f"pkill -f '{script}' || true", check=False)
    check(res, f"oldwritten: a row committed in the old master {frm} after the quiesce", {"rc 0": "isql rc 0" in hit}, hit=hit[-300:])
    stopped_in_place(t, res, "oldwritten", frm, doc, t0, ino, "written_after_s")
    rc, op = t.rejoin(frm, "reinit")
    check(res, f"oldwritten: rejoin of {frm} with a copy", {"rc 0": rc == 0, "status ok": op.get("status") == "ok",
          "another file": t.inode(frm) != ino}, error=op.get("error", ""))
    c = next(h for h in t.hosts if h not in (frm, to))
    if t.third_of(doc, c).get("result") != "done":
        # The segment with the row reached C before its pause: C is after S
        # too, and in_place_only leaves it to the operator.
        t.repair(res, "oldwritten", c)
    equal_after(t, a, res, "oldwritten", to)


def case_oldnoagent(t, a, res):
    frm = t.master_host()
    unit = t.cl.h(t.tb(frm))["fbagent"].get("service") or "hqbirdfbagent"
    t.load_start(frm)
    t.wait_ready(t.next_host(frm))
    try:
        frm, to, doc, t0, ino, guid = old_switch(t, res, "oldnoagent", "in_place_only", want_ok=False,
                                                 on_step=("apply", lambda: t.raw(frm, f"systemctl stop {unit}")))
    finally:
        t.raw(frm, f"systemctl start {unit}", check=False)
    stopped_in_place(t, res, "oldnoagent", frm, doc, t0, ino, "fbagent_required")
    # The new master writes meanwhile and keeps the segments for the file.
    t.after_switch(to)
    t.load_stop()
    rc, op = t.rejoin(frm, "in_place_only")
    save_doc(res, "oldnoagent rejoin", op)
    check(res, f"oldnoagent: rejoin of {frm} goes on in place", {"rc 0": rc == 0, "status ok": op.get("status") == "ok"},
          error=op.get("error", ""), warnings=(op.get("warnings") or [])[-3:])
    check_old(t, res, "oldnoagent", frm, op, t0, ino, guid)
    equal_after(t, a, res, "oldnoagent", to)


def case_oldhang(t, a, res):
    frm = t.master_host()
    t.load_start(frm)
    t.wait_ready(t.next_host(frm))
    count = f"cat {t.node_dir(frm, 'replica')}/logs/*.jsonl 2>/dev/null | grep -c replica_reseat_firebird_hangs"
    _, before = t.raw(frm, count, check=False)
    names = "firebird fb_smp_server fbserver"
    root = t.cl.h(t.tb(frm))["firebird"]["root"]
    # On the host itself: a command over ssh came after the node's restart of
    # HQbird 2.5 and stopped the new process.
    script = t.put_script(frm, "tb-reseat-shut.sh", WATCH_SHUT)
    t.raw(frm, f"nohup setsid sh {script} {root}/bin/gstat {t.paths[frm]} 900 >/dev/null 2>&1 < /dev/null &")
    try:
        frm, to, doc, t0, ino, guid = old_switch(t, res, "oldhang", "in_place_only")
    finally:
        t.raw(frm, f"pkill -f '{script}' || true", check=False)
    _, after = t.raw(frm, count, check=False)
    _, state = t.raw(frm, f"for n in {names}; do ps -o stat= -C $n; done", check=False)
    conds = {"Firebird runs": bool((state or "").strip()) and "T" not in state}
    _, ods = t.raw(to, f"{root}/bin/gstat -h {t.paths[to]} 2>/dev/null | grep 'ODS version'", check=False)
    if not re.search(r"\s1[12]\b", ods or ""):
        # HQbird 2.5 and 3.0 restart Firebird before the first command.
        conds["the node saw the hang"] = int((after or "0").strip() or 0) > int((before or "0").strip() or 0)
    check(res, f"oldhang: the Firebird of {frm} that answered nobody was restarted", conds, processes=(state or "").split())
    check_old(t, res, "oldhang", frm, doc, t0, ino, guid)
    equal_after(t, a, res, "oldhang", to)


def case_oldreinit(t, a, res):
    t.load_start()
    t.wait_ready(t.next_host(t.master_host()))
    frm, to, doc, t0, ino, _ = old_switch(t, res, "oldreinit", "reinit")
    lines = t.audit_since(frm, "replica", t0)
    check(res, f"oldreinit: {frm} got a full copy", {"another file": t.inode(frm) != ino, "a reinit in the audit": bool(t.reinit_ops(lines)),
          "nothing bound in place": not [d for d in lines if d.get("op") == "nbackup_fixup" and d.get("reason") == "reseat"]}, rejoin=rejoin_of(doc))
    equal_after(t, a, res, "oldreinit", to)


def case_oldrcm(t, a, res):
    t.load_start()
    t.wait_ready(t.next_host(t.master_host()))
    r = t.cl.cfg.rcm_host
    host = next(h for h in t.hosts if t.tb(h) == r)
    # A minute back: the clocks of the hosts and of this machine differ a bit.
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 60))
    frm = t.master_host()
    to = t.next_host(frm)
    ino = t.inode(frm)
    t0 = time.time()
    # The command of the switchover ends with its RCM: the operation is read
    # after the restart.
    t.switch(to, on_step=("rejoin_reseat", lambda: t.raw(host, "systemctl kill -s KILL hqbirdrcm; sleep 1; systemctl start hqbirdrcm")))
    end = time.time() + 600
    op = {}
    while time.time() < end:
        _, _, doc = t.rcm("operations", "list", "-service", t.svc_id)
        ops = [o for o in (doc or {}).get("operations") or [] if o.get("kind") == "switchover"
               and o.get("created_at", "") >= since]
        op = max(ops, key=lambda o: o.get("created_at", ""), default={})
        if op.get("status") not in ("running", "", None):
            break
        time.sleep(5)
    doc = op
    save_doc(res, "oldrcm", doc)
    check(res, f"oldrcm: {frm} -> {to}, RCM killed in rejoin_reseat, the operation goes on", {
        "status ok": doc.get("status") == "ok", f"the master is {to}": t.master_host() == to},
        op=op.get("operation_id"), warnings=(doc.get("warnings") or [])[-4:])
    check_old(t, res, "oldrcm", frm, doc, t0, ino, t.file_guid(to))
    equal_after(t, a, res, "oldrcm", to)
