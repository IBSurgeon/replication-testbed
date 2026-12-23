#!/usr/bin/env python3
"""Stage 0 of the re-bind plan, one host: three databases a, b, c in one
Firebird (HQbird 2.5, 3.0, 4.0 or 5.0). No HQbird node, no RCM. Runs as root on
a throwaway host: it erases /data (S0_DATA: another folder) and rewrites the
replication settings. S0_CLOSE=1: quiesce closes the segment with nbackup when
it is still open after 1 s.

  s0.py setup                 a: master, b and c: replicas, made with nbackup
  s0.py quiesce N [MODE [M]]  N times: load, gfix -shut full, is the last
                              segment archived at once? MODE: Super, Classic,
                              SuperClassic (2.5: Classic is firebird.socket);
                              M programs that connect all the time
  s0.py txn start|check|open  the transaction counter of a closed database
  s0.py knock                 a closed database, programs try to connect
  s0.py release N             2.5/3.0: is the master role gone without a restart
  s0.py commands              2.5/3.0: what each command does to the header
  s0.py rebind                2.5/3.0: restart, a foreign segment, old ring files
  s0.py once                  2.5/3.0: the order with one restart
  s0.py lost                  2.5/3.0: lost segments, no database file
  s0.py trace                 2.5/3.0: a trace session on an applying replica

Needs gen_samples.py (IBSurgeon/replconf, test/) beside it and
/opt/hqtb/secrets.env with TB_FB_PASSWORD (tb.py hosts prepare)."""
import glob
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid

FB, D = "/opt/firebird", os.environ.get("S0_DATA", "/data")
BIN = FB + "/bin/"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DBS = ("a", "b", "c")
DIRS = ("ReplLog", "LogArch", "Incoming")


def env():
    e = dict(os.environ, ISC_USER="SYSDBA")
    for line in open("/opt/hqtb/secrets.env", encoding="utf-8"):
        k, _, v = line.rstrip("\r\n").partition("=")
        if k == "TB_FB_PASSWORD":
            e["ISC_PASSWORD"] = v
    return e


ENV = env()
MAJOR = int(re.search(r"V(\d)\.", subprocess.run([BIN + "gfix", "-z"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL, text=True, env=ENV).stdout).group(1))
LEG = MAJOR in (2, 3)
UNIT = "firebird-superserver.service" if os.path.exists("/lib/systemd/system/firebird-superserver.service") else "firebird.service"
RLOG = FB + "/replication.log"


def path(db):
    return "%s/%s/%s.fdb" % (D, db, db)


def spec(db):
    return "localhost/3050:" + path(db)


def run(*cmd, check=True, inp=None):
    p = subprocess.run(cmd, input=inp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
    if check and p.returncode:
        raise RuntimeError("%s: rc %d: %s" % (" ".join(cmd), p.returncode, p.stdout[-400:]))
    return p.stdout.strip()


def gfix(db, *a, check=True):
    return run(BIN + "gfix", *a, spec(db), check=check)


def nb(db, *a):
    return run(BIN + "nbackup", a[0], spec(db), *a[1:])


def fb(what):
    run("systemctl", "reset-failed", UNIT, check=False)  # many restarts in a row
    run("systemctl", what, UNIT)
    if what != "stop":
        import socket
        for _ in range(300):
            try:
                socket.create_connection(("127.0.0.1", 3050), 1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("port 3050 does not answer")


def isql(db, sql, check=True):
    return run(BIN + "isql", "-q", "-b", "-pag", "0", spec(db), inp="set heading off;\n" + sql + "\n", check=check)


def norm(g):
    return g.strip("{}").replace("-", "").upper()


def hdr(db):
    t = run(BIN + "gstat", "-h", path(db), check=False)

    def f(rx):
        m = re.search(rx, t, re.I | re.M)
        return m.group(1).strip() if m else ""
    return {"guid": f(r"^\s*Database GUID:?\s*(\S+)"), "master": f(r"^\s*Replication master GUID:?\s*(\S+)"),
            "seq": int(f(r"^\s*Replication sequence:?\s+(\d+)") or 0), "next": int(f(r"^\s*Next transaction\s+(\d+)") or 0),
            "attr": f(r"^\s*Attributes[ \t]*(.*)$")}


def guid_of(b):
    if LEG:
        return "{%04X%04X-%04X-%04X-%04X-%04X%04X%04X}" % struct.unpack("<8H", b)
    return "{" + str(uuid.UUID(bytes_le=b)).upper() + "}"


def seg(p):
    try:
        with open(p, "rb") as f:
            b = f.read(64)
        size = os.path.getsize(p)
    except OSError:
        return None
    if len(b) < 48:
        return None
    if b[:9] == b"FBREPLLOG":
        st, ln = struct.unpack_from("<I", b, 12)[0], struct.unpack_from("<I", b, 44)[0]
    elif b[:11] == b"FBCHANGELOG":
        st, ln = struct.unpack_from("<H", b, 14)[0], struct.unpack_from("<I", b, 40)[0]
    else:
        return None
    return {"file": os.path.basename(p), "guid": guid_of(b[16:32]), "seq": struct.unpack_from("<Q", b, 32)[0],
            "state": st, "len": ln, "done": ln == size}


def segs(db, d):
    return [s for s in (seg(p) for p in sorted(glob.glob("%s/%s/%s/*" % (D, db, d))) if os.path.isfile(p)) if s]


def arch_last(db, g):
    return max([s["seq"] for s in segs(db, "LogArch") if norm(s["guid"]) == norm(g)] or [0])


def busy(db, last):
    """Journal files that hold changes the archive lacks, as the node counts them."""
    return [(s["file"], s["seq"], s["state"], s["len"]) for s in segs(db, "ReplLog")
            if (s["state"] in (1, 2) if LEG else s["seq"] > last and s["len"] > 48)]


def ctl(db):
    r = {}
    for p in glob.glob("%s/%s/Incoming/{*}" % (D, db)):
        b = open(p, "rb").read()
        if b[:9] == b"FBREPLCTL" and len(b) >= 40:
            r[os.path.basename(p)] = {"ver": struct.unpack_from("<H", b, 10)[0], "active": struct.unpack_from("<I", b, 12)[0],
                                      "seq": struct.unpack_from("<Q", b, 16)[0], "offset": struct.unpack_from("<I", b, 24)[0]}
    return r


def ctl_zero(db, g):
    """The control file 0:0 exactly as the node writes it (version 1, 40 bytes)."""
    p = "%s/%s/Incoming/%s" % (D, db, g)
    with open(p, "wb") as f:
        f.write(b"FBREPLCTL\0" + struct.pack("<HIQIIQ", 1, 0, 0, 0, 0, 0))
    shutil.chown(p, "firebird", "firebird")
    os.chmod(p, 0o660)


def conf(roles, timeout=int(os.environ.get("S0_TIMEOUT", "60"))):
    """roles: {db: "master" | "replica" | "none"}. The archive timeout is 60 s,
    so no segment is closed by time during a check (S0_TIMEOUT: other)."""
    if LEG:
        import gen_samples
        recs = []
        for db, role in roles.items():
            if role == "none":
                continue
            base, m = "%s/%s/" % (D, db), role == "master"
            recs.append([("DBRegID", "s0:" + db + ":" + role), ("DatabaseFile", path(db)), ("replica_database", ""),
                         ("replication_auth", ""), ("replication_role", role), ("replication_mode", "async"),
                         ("repparam_log_directory", base + "ReplLog" if m else ""),
                         ("repparam_log_archive_directory", base + ("LogArch" if m else "Incoming")),
                         ("repparam_log_archive_command", ""), ("repparam_verbose", "true"),
                         ("repparam_log_archive_timeout", str(timeout) if m else ""),
                         ("repparam_other_params", "" if m else "apply_idle_timeout=1\napply_error_timeout=3")])
        c = FB + "/replconf.s0.hqbird"
        gen_samples.write(c + ".tmp", "v2.0", "2099-12-31", recs, nl="\r\n")
        shutil.chown(c + ".tmp", "firebird", "firebird")
        os.chmod(c + ".tmp", 0o644)
        os.replace(c + ".tmp", c)
        with open(BIN + "replconf.properties", "w") as f:
            f.write(c)
        return
    t = ""
    for db, role in roles.items():
        base = "%s/%s/" % (D, db)
        if role == "master":
            t += ("database = %s\n{\n  journal_directory = %sReplLog\n  journal_archive_directory = %sLogArch\n"
                  "  journal_archive_timeout = %d\n}\n" % (path(db), base, base, timeout))
        elif role == "replica":
            t += ("database = %s\n{\n  journal_source_directory = %sIncoming\n  apply_idle_timeout = 1\n"
                  "  apply_error_timeout = 3\n  verbose_logging = true\n}\n" % (path(db), base))
    with open(FB + "/replication.conf", "w") as f:
        f.write(t)
    shutil.chown(FB + "/replication.conf", "firebird", "firebird")


class Ship(threading.Thread):
    """Copies finished archive segments of the master's own GUID to the
    replicas: the node's work. skip: {(db, seq)} is lost on the way."""

    def __init__(self, master, to):
        super().__init__(daemon=True)
        self.master, self.to, self.sent, self.skip, self.hold, self.on = master, list(to), set(), set(), set(), True

    def once(self):
        g = norm(hdr(self.master)["guid"])
        for s in segs(self.master, "LogArch"):
            if not s["done"] or norm(s["guid"]) != g:
                continue
            for db in self.to:
                k = (db, g, s["seq"])
                if k in self.sent or db in self.hold:
                    continue
                self.sent.add(k)
                if (db, s["seq"]) in self.skip:
                    continue
                put("%s/%s/LogArch/%s" % (D, self.master, s["file"]), db)

    def run(self):
        while self.on:
            try:
                self.once()
            except OSError:
                pass
            time.sleep(0.3)

    def stop(self):
        self.on = False
        self.join()


def put(src, db):
    t = "%s/%s/.in.tmp" % (D, db)
    shutil.copyfile(src, t)
    shutil.chown(t, "firebird", "firebird")
    os.replace(t, "%s/%s/Incoming/%s" % (D, db, os.path.basename(src)))


def digest(db):
    o = isql(db, "select 'D|'||count(*)||'|'||coalesce(sum(n),0)||'|'||coalesce(sum(mod(hash(tag),1000003)),0) from t;")
    m = re.search(r"D\|\S+", o)
    return m.group(0) if m else o[-200:]


def wait(f, sec):
    end = time.time() + sec
    while time.time() < end:
        if f():
            return True
        time.sleep(0.2)
    return False


def applied(db, g, s):
    c = {norm(k): v for k, v in ctl(db).items()}.get(norm(g))
    return bool(c and c["seq"] == s and not c["offset"] and not c["active"])


def log_since(pos, rx):
    with open(RLOG, errors="replace") as f:
        f.seek(pos)
        t = f.read()
    seen = []
    for m in re.finditer(rx, t):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    return seen[:6]


def log_pos():
    return os.path.getsize(RLOG) if os.path.exists(RLOG) else 0


def add(db, tag, k=200, close=True):
    """k rows in one transaction; close: end the current journal segment."""
    isql(db, "set term ^;\nexecute block as declare i int = 0; begin while (i < %d) do begin\n"
             " insert into t(tag, n, v) values ('%s-' || :i, :i, rpad('x', 150, 'data ')); i = i + 1; end end^\nset term ;^\ncommit;" % (k, tag))
    if close:
        nb(db, "-L")
        nb(db, "-N")


def seed(db, src):
    g = hdr(src)["guid"]
    nb(src, "-L")
    try:
        shutil.copyfile(path(src), path(db))
    finally:
        nb(src, "-N")
    shutil.chown(path(db), "firebird", "firebird")
    os.chmod(path(db), 0o660)
    nb(db, "-F", "-SEQUENCE")
    gfix(db, "-replica", g if LEG else "read_only")


def own(db):
    for x in DIRS:
        os.makedirs("%s/%s/%s" % (D, db, x), exist_ok=True)
    run("chown", "-R", "firebird:firebird", "%s/%s" % (D, db))


def setup():
    subprocess.run(["systemctl", "disable", "--now", "hqbird.service"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    fb("stop")
    shutil.rmtree(D, ignore_errors=True)
    for db in DBS:
        own(db)
    shutil.chown(D, "firebird", "firebird")
    open(RLOG, "w").close()
    shutil.chown(RLOG, "firebird", "firebird")
    conf({x: "none" for x in DBS})
    fb("start")
    run(BIN + "isql", "-q", "-b", inp="create database '%s' page_size 8192;\ncreate table t(tag varchar(40) not null, n int, v varchar(200), "
                                      "constraint pk_t primary key(tag));\ncommit;\n%s" % (
        spec("a"), "" if LEG else "alter database enable publication;\nalter database include all to publication;\ncommit;\n"))
    conf({"a": "master", "b": "none", "c": "none"})
    add("a", "seed")
    seed("b", "a")
    seed("c", "a")
    conf({"a": "master", "b": "replica", "c": "replica"})
    fb("restart")
    print(json.dumps({"version": run(BIN + "gfix", "-z", check=False).splitlines()[0], "unit": UNIT, "a": hdr("a"), "c": hdr("c")}))


def mode(m):
    global UNIT
    if MAJOR == 2:  # Super here is the service with fb_smp_server
        fb("stop")
        UNIT = "firebird.socket" if m == "Classic" else "firebird.service"
        return fb("restart")
    p = FB + "/firebird.conf"
    t = re.sub(r"(?m)^\s*ServerMode\s*=.*\n?", "", open(p).read())
    open(p, "w").write(t.rstrip("\n") + "\nServerMode = %s\n" % m)
    fb("restart")


class Load:
    """Writers with one short transaction after another; a tag counts as
    confirmed only when isql printed it after the commit. One more connection
    keeps an open transaction: its row must never reach a replica."""

    def __init__(self, db, tag, n=5):
        self.db, self.files, self.p = db, [], []
        for w in range(n):
            f = "%s/load.%d.sql" % (D, w)
            with open(f, "w") as h:
                h.write("set heading off;\n")
                for i in range(6000):
                    h.write("insert into t(tag, n, v) values ('%s-%d-%d', %d, rpad('x', %d, 'abc'));\ncommit;\n"
                            "select 'C|%s-%d-%d' from rdb$database;\n" % (tag, w, i, i, 50 + i % 150, tag, w, i))
            out = open("%s/load.%d.out" % (D, w), "w")
            self.p.append(subprocess.Popen([BIN + "isql", "-q", "-b", "-pag", "0", "-i", f, spec(db)], stdin=subprocess.DEVNULL,
                                           stdout=out, stderr=subprocess.STDOUT, env=ENV))
        self.open = subprocess.Popen([BIN + "isql", "-q", spec(db)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, text=True, env=ENV)
        self.open.stdin.write("insert into t(tag, n) values ('OPEN-%s', 1);\nselect count(*) from t;\n" % tag)
        self.open.stdin.flush()

    def end(self):
        end = time.time() + 5  # isql 4.0 and 5.0 may wait forever after a forced shutdown
        for p in self.p:
            try:
                p.wait(max(0.1, end - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
        self.open.kill()
        got = set()
        for w in range(len(self.p)):
            got |= set(re.findall(r"C\|(\S+)", open("%s/load.%d.out" % (D, w)).read()))
        return got


class Storm:
    """A new connection every time: some are cut in the middle of the attach."""

    def __init__(self, db, n):
        self.stop = threading.Event()

        def short():
            while not self.stop.is_set():
                run("timeout", "4", BIN + "isql", "-q", "-b", spec(db), inp="select count(*) from rdb$database;\n", check=False)
        self.ts = [threading.Thread(target=short) for _ in range(n)]
        [t.start() for t in self.ts]

    def end(self):
        self.stop.set()
        [t.join() for t in self.ts]


def page0(db):
    with open(path(db), "rb") as f:
        return hashlib.md5(f.read(4096)).hexdigest()


def quiesce(rounds, m, storm=0):
    """Plan question: does gfix -shut full alone close and archive the last
    segment? Each round: closed at the first look or how long after gfix, and
    nothing changes for 4 s more. The replica c gets everything at the end: on
    2.5 and 3.0 in Classic every connection process runs its own replica
    threads, so the replicas have no records while the rounds run."""
    if m != "-":
        mode(m)
    classic = LEG and m == "Classic"
    if classic:
        conf({"a": "master", "b": "none", "c": "none"})
    ship = Ship("a", ["c"])
    ship.start()
    bad, conf_tags, late, tag0 = 0, set(), [], "q%s%d" % (m[:2], int(time.time()) % 100000)
    for r in range(rounds):
        ld, st = Load("a", "%s%d" % (tag0, r)), Storm("a", storm)
        time.sleep(2.5 + 0.37 * (r % 4))
        g = hdr("a")["guid"]
        t0 = time.time()
        gfix("a", "-shut", "full", "-force", "0")
        t1 = time.time()

        def look():
            last, h = arch_last("a", g), hdr("a")
            return last, h["seq"], busy("a", last), "full shutdown" in h["attr"]

        def final(x):
            return x[0] == x[1] and not x[2] and x[3]
        first = look()
        now = first
        while not final(now) and time.time() < t1 + 20:
            time.sleep(0.05)
            now = look()
            if os.environ.get("S0_CLOSE") and time.time() > t1 + 1 and not final(now):
                try:  # by hand: one connection is allowed, nbackup closes the segment
                    gfix("a", "-online", "single")
                    nb("a", "-L")
                    nb("a", "-N")
                except RuntimeError as e:
                    print("  taken by another program:", str(e)[-90:])
                gfix("a", "-shut", "full", "-force", "0")
                now = look()
        after = 0 if now is first else round(time.time() - t1, 2)
        n0, changed, end = hdr("a")["next"], "", time.time() + 4
        while time.time() < end and not changed:
            if look() != now or hdr("a")["next"] != n0:
                changed = "%.1f s after gfix: %s, next transaction %d -> %d" % (time.time() - t1, look(), n0, hdr("a")["next"])
            time.sleep(0.2)
        tags = ld.end()
        st.end()
        conf_tags |= tags
        good = final(now) and not changed
        bad += not good
        if after:
            late.append(after)
        print(json.dumps({"mode": m, "round": r + 1, "ok": good, "gfix_s": round(t1 - t0, 2), "S": now[0], "final_after_s": after,
                          "first_look": first if after else "final", "changed": changed, "confirmed": len(tags)}), flush=True)
        gfix("a", "-online", "normal")
        if storm:  # drops what the cut connections left in the memory of Firebird
            fb("restart")
    if classic:
        mode("Super")
        conf({"a": "master", "b": "none", "c": "replica"})
        fb("restart")
    s = arch_last("a", g)
    ok = wait(lambda: applied("c", g, s), 75)
    o = isql("c", "select 'T|'||tag from t where tag starting with '%s' or tag starting with 'OPEN-';" % tag0)
    have = set(re.findall(r"T\|(\S+)", o))
    lost = len(conf_tags - have)
    print("QUIESCE %s: closed %d of %d, late %s; replica: applied %s, equal %s, confirmed %d, lost %d, open rows %d" % (
        m, rounds - bad, rounds, late or "none", ok, digest("a") == digest("c"), len(conf_tags), lost, sum(x.startswith("OPEN-") for x in have)))
    ship.stop()


def knock():
    """Programs try to connect to the closed database: what changes in it?"""
    ld, st = Load("a", "kn%d" % (int(time.time()) % 100000), 3), Storm("a", 8)
    time.sleep(2)
    gfix("a", "-shut", "full", "-force", "0")
    text = lambda: run(BIN + "gstat", "-h", path("a")).splitlines()
    seen, last, n0, t = {}, text(), hdr("a")["next"], time.time()
    while time.time() < t + 12:
        now = text()
        for x in now:
            k = re.split(r"\t+|:|  ", x.strip())[0]
            if x not in last and "time" not in k:
                seen[k] = seen.get(k, 0) + 1
        last = now
        time.sleep(0.2)
    ld.end()
    st.end()
    print("KNOCK: header fields that changed in 12 s: %s; next transaction %d -> %d" % (seen or "none", n0, hdr("a")["next"]))


def txn(what):
    f = D + "/txn.json"
    if what == "start":
        ld = Load("a", "tx%d" % (int(time.time()) % 100000), 3)
        time.sleep(2)
        gfix("a", "-shut", "full", "-force", "0")
        ld.end()
        x = {"at": time.time(), "h": hdr("a"), "p": page0("a")}
        json.dump(x, open(f, "w"))
        print("closed:", x["h"])
        return
    x = json.load(open(f))
    h = hdr("a")
    print("after %.0f s: next %d -> %d, sequence %d -> %d, header page %s" % (
        time.time() - x["at"], x["h"]["next"], h["next"], x["h"]["seq"], h["seq"], "same" if page0("a") == x["p"] else "CHANGED"))
    if what == "check":
        return
    # The master record is gone, then somebody opens the file.
    conf({"a": "none", "b": "replica", "c": "replica"})

    def step(name, fn):
        gfix("a", "-online", "normal")
        fn()
        gfix("a", "-shut", "full", "-force", "0")
        n = hdr("a")
        print("%-28s next %d (closed at %d), sequence %d" % (name, n["next"], x["h"]["next"], n["seq"]))
    step("open and close only", lambda: None)
    step("one select", lambda: isql("a", "select first 1 n from t;"))
    step("one insert, no journal", lambda: isql("a", "insert into t(tag, n) values ('late%d', 1); commit;" % int(time.time())))
    gfix("a", "-online", "normal")
    print("rows only in a:", digest("a") != digest("c"))


def show(db, m):
    h = hdr(db)
    print("  %-34s seq %-4d guid %s master %s [%s]" % (m, h["seq"], h["guid"][:9], h["master"][:9] or "-", h["attr"]), flush=True)
    return h


def try_gfix(db, *a):
    o = gfix(db, *a, check=False)
    return "refused: " + o.splitlines()[0] if o else "ok"


def fixup(db):
    nb(db, "-L")
    nb(db, "-F")
    if os.path.exists(path(db) + ".delta"):
        os.remove(path(db) + ".delta")


def fence(m, reps):
    """Closes the master the short way and waits for the replicas; S."""
    gfix(m, "-shut", "full", "-force", "0")
    return fence_wait(m, reps)


def fence_wait(m, reps):
    g = hdr(m)["guid"]
    s = arch_last(m, g)
    h = hdr(m)
    if h["seq"] != s or busy(m, s):
        raise RuntimeError("%s: header %d, archive %d, busy %s" % (m, h["seq"], s, busy(m, s)))
    for r in reps:
        if not wait(lambda: applied(r, g, s), 40):
            raise RuntimeError("%s did not apply %d: %s" % (r, s, ctl(r)))
    return g, s


def new_master(db, old=None):
    if old:
        gfix(db, "-online", "single")
        gfix(db, "-replica", old)
    else:
        gfix(db, "-shut", "single", "-force", "0")
    gfix(db, "-replica", "{}")
    fixup(db)
    h = hdr(db)
    if h["seq"] or h["master"]:
        raise RuntimeError(str(h))
    for x in ("LogArch", "Incoming"):  # the ring files in ReplLog stay on purpose
        for p in glob.glob("%s/%s/%s/*" % (D, db, x)):
            os.remove(p)
    return h["guid"]


def bind(db, g2, old=None, zero=True, keep=()):
    """The plan's steps for a replica; old: the file is the old master's."""
    if old:
        gfix(db, "-online", "single")
        gfix(db, "-replica", old)
    else:
        gfix(db, "-shut", "single", "-force", "0")
    gfix(db, "-replica", "{}")
    fixup(db)
    h = hdr(db)
    if h["seq"]:
        raise RuntimeError(str(h))
    gfix(db, "-replica", g2)
    for p in glob.glob("%s/%s/Incoming/*" % (D, db)):
        if os.path.basename(p) not in keep:
            os.remove(p)
    if zero:
        ctl_zero(db, g2)
    gfix(db, "-online", "normal")


def empty(db):
    for p in glob.glob("%s/%s/Incoming/*" % (D, db)):
        os.remove(p)


def release(rounds):
    """The master a is closed while many programs connect, its record leaves
    the settings, no Firebird restart. Then a must not write a journal any more."""
    bad = 0
    for r in range(rounds):
        conf({"a": "master", "b": "none", "c": "none"})
        fb("restart")
        st = Storm("a", 8)
        time.sleep(1.2)
        gfix("a", "-shut", "full", "-force", "0")
        st.end()
        conf({"a": "none", "b": "none", "c": "none"})
        s0 = hdr("a")["seq"]
        gfix("a", "-online", "normal")
        isql("a", "insert into t(tag, n) values ('rel-late-%d%d', 1); commit;" % (int(time.time()), r))
        s1 = hdr("a")["seq"]
        fb("restart")
        isql("a", "insert into t(tag, n) values ('rel-rest-%d%d', 1); commit;" % (int(time.time()), r))
        s2 = hdr("a")["seq"]
        bad += s1 != s0
        print("round %d: sequence %d, a write without a restart -> %d%s, after a restart -> %d" % (
            r + 1, s0, s1, " STILL A MASTER" if s1 != s0 else "", s2), flush=True)
    print("RELEASE: still a master without a restart: %d of %d" % (bad, rounds))


def commands():
    ship = Ship("a", ["b", "c"])
    ship.start()
    for i in range(3):
        add("a", "cmd%d" % i)
    g1, s = fence("a", ["b", "c"])
    ship.stop()
    print("S = %d; c, a replica:" % s)
    show("c", "start")
    gfix("c", "-shut", "single", "-force", "0")
    fixup("c")
    show("c", "-L, -F in the replica mode")
    gfix("c", "-replica", "{}")
    show("c", "-replica {}")
    fixup("c")
    show("c", "-L, -F")
    gfix("c", "-replica", g1)
    show("c", "-replica {G}")
    print("a, the old master in full shutdown:")
    show("a", "start")
    print("  gfix -shut single:   ", try_gfix("a", "-shut", "single", "-force", "0"))
    print("  gfix -replica {}:    ", try_gfix("a", "-replica", "{}"))
    print("  gfix -online single: ", try_gfix("a", "-online", "single"))
    gfix("a", "-replica", "{}")
    show("a", "-replica {} on a master")
    fixup("a")
    show("a", "-L, -F")
    gfix("a", "-replica", g1)
    show("a", "-replica {G}")
    gfix("a", "-replica", "{}")
    show("a", "-replica {}")
    fixup("a")
    show("a", "-L, -F")


SEEN = (r"incorrect GUID \(expected \S+ found \S+\)|Required segment \d+ is missing|due to fast forward|seems to be missing, creating"
        r"|ERROR: [^\n]+")


def same(m, dbs):
    x = {d: digest(d) for d in (m, *dbs)}
    return len(set(x.values())) == 1, x


def rebind():
    # 1. a -> b. c is re-bound, its replica record never leaves the settings.
    ship = Ship("a", ["b", "c"])
    ship.start()
    for i in range(3):
        add("a", "r1-%d" % i)
    g1, s1 = fence("a", ["b", "c"])
    ship.stop()
    old = sorted(glob.glob(D + "/a/LogArch/*"))[-1]
    ring1 = {s["file"]: s for s in segs("a", "ReplLog")}
    g2 = new_master("b")
    conf({"a": "none", "b": "master", "c": "replica"})
    pos = log_pos()
    bind("c", g2)
    gfix("b", "-online", "normal")
    ship = Ship("b", ["c"])
    ship.start()
    for i in range(3):
        add("b", "r2-%d" % i)
    time.sleep(12)
    print("П-4 c without a Firebird restart: control file %s, equal %s, log %s" % (ctl("c"), same("b", ["c"])[0], log_since(pos, SEEN)), flush=True)
    pos = log_pos()
    fb("restart")
    last = arch_last("b", g2)
    ok = wait(lambda: applied("c", g2, last), 30)
    print("П-4, П-5 c after the restart: applied %s of %d, equal %s, control file %s" % (ok, last, same("b", ["c"])[0], ctl("c")), flush=True)

    # 2. the old master a joins, one segment of G1 left in its folder.
    bind("a", g2, old=g1)
    put(old, "a")
    ship.to.append("a")
    conf({"a": "replica", "b": "master", "c": "replica"})
    fb("stop")
    # The directory order decides which GUID the thread sees first: only G1 is there at the start.
    held = [p for p in glob.glob(D + "/a/Incoming/*") if "{" not in p and p != D + "/a/Incoming/" + os.path.basename(old)]
    ship.hold.add("a")
    for p in held:
        os.replace(p, D + "/a/" + os.path.basename(p) + ".held")
    pos = log_pos()
    fb("start")
    time.sleep(5)
    for p in held:
        os.replace(D + "/a/" + os.path.basename(p) + ".held", p)
    ship.hold.discard("a")
    time.sleep(8)
    print("one G1 file in a's folder: control file %s, equal %s, log %s" % (ctl("a"), same("b", ["a"])[0], log_since(pos, SEEN)), flush=True)
    for p in glob.glob(D + "/a/Incoming/" + os.path.basename(old)):
        os.remove(p)
    fb("restart")
    last = arch_last("b", g2)
    ok = wait(lambda: applied("a", g2, last), 30)
    print("  G1 file removed, restart: applied %s, equal %s" % (ok, same("b", ["a", "c"])[0]), flush=True)

    # 3. b -> a: a is a master again with the ring files of G1, one marked "used" as after a crash.
    for i in range(2):
        add("b", "r3-%d" % i)
    g2b, s2 = fence("b", ["a", "c"])
    ship.stop()
    ring = sorted(glob.glob(D + "/a/ReplLog/*"))
    if ring:
        with open(ring[0], "r+b") as f:
            f.seek(12)
            f.write(struct.pack("<I", 1))
    before = {os.path.basename(p): hashlib.md5(open(p, "rb").read()).hexdigest() for p in ring}
    g3 = new_master("a")
    conf({"a": "master", "b": "none", "c": "replica"})
    bind("c", g3)
    fb("restart")
    gfix("a", "-online", "normal")
    ship = Ship("a", ["c"])
    ship.start()
    pos = log_pos()
    for i in range(3):
        add("a", "r4-%d" % i)
    after = {os.path.basename(p): hashlib.md5(open(p, "rb").read()).hexdigest() for p in glob.glob(D + "/a/ReplLog/*")}
    a3 = [s["seq"] for s in segs("a", "LogArch") if norm(s["guid"]) == norm(g3)]
    print("П-3 a is a master beside %d ring files of G1: they changed %s, new files %d, new segments %s" % (
        len(before), [k for k in before if after.get(k) != before[k]] or "no", len(after) - len(before), a3), flush=True)
    s = arch_last("a", g3)
    print("  busy files as the node counts them today: %s" % [x[:3] for x in busy("a", s)])
    ok = wait(lambda: applied("c", g3, s), 30)
    print("  c applied %s, equal %s" % (ok, same("a", ["c"])[0]))
    ship.stop()


def once():
    """The order with one restart: empty folder, replica record, restart, and
    only then the commands that change the files. a -> b, then b -> a."""
    ship = Ship("a", ["b", "c"])
    ship.start()
    for m, t in (("a", "b"), ("b", "a")):
        st = Storm(m, 6)
        for i in range(3):
            add(m, "once-%s-%d" % (m, i))
        gfix(m, "-shut", "full", "-force", "0")
        st.end()
        g = hdr(m)["guid"]
        wait(lambda: hdr(m)["seq"] == arch_last(m, g) and not busy(m, arch_last(m, g)), 70)
        g1, s = fence_wait(m, [x for x in DBS if x != m])
        ship.stop()
        g2 = new_master(t)
        for x in (m, "c"):
            empty(x)
        conf({x: "master" if x == t else "replica" for x in DBS})
        fb("restart")
        bind(m, g2, old=g1)
        bind("c", g2)
        gfix(t, "-online", "normal")
        ship = Ship(t, [m, "c"])
        ship.start()
        for i in range(3):
            add(t, "once2-%s-%d" % (t, i))
        n = arch_last(t, g2)
        ok = [wait(lambda: applied(x, g2, n), 40) for x in (m, "c")]
        print("%s -> %s, one restart: S %d; applied %s of %d, equal %s, headers %s" % (
            m, t, s, ok, n, same(t, [m, "c"])[0], [(x, hdr(x)["seq"]) for x in (m, "c")]), flush=True)
    ship.stop()


def lost():
    """a gets a new GUID in place, b and c are bound to it. c has the control
    file 0:0 and loses segment 1; b has none and loses the first two."""
    ship = Ship("a", ["b", "c"])
    ship.start()
    add("a", "l0")
    g1, s1 = fence("a", ["b", "c"])
    ship.stop()
    conf({"a": "none", "b": "replica", "c": "replica"})
    g2 = new_master("a", g1)
    bind("c", g2)
    bind("b", g2, zero=False)
    conf({"a": "master", "b": "replica", "c": "replica"})
    ship = Ship("a", ["b", "c"])
    ship.skip = {("c", 1), ("b", 1), ("b", 2)}
    ship.hold = {"b"}
    fb("restart")
    gfix("a", "-online", "normal")
    ship.start()
    for i in range(3):
        add("a", "l1-%d" % i)
    s = arch_last("a", g2)
    pos = log_pos()
    fb("restart")
    time.sleep(8)
    print("П-2 c, control file 0:0, segment 1 lost: control file %s, equal %s, log %s" % (ctl("c"), same("a", ["c"])[0], log_since(pos, SEEN)), flush=True)
    ship.hold = set()
    time.sleep(2)
    pos = log_pos()
    fb("restart")
    ok = wait(lambda: applied("b", g2, s), 30)
    print("П-2 b, no control file, segments 1 and 2 lost: applied %s of %d, equal %s, log %s" % (ok, s, same("a", ["b"])[0], log_since(pos, SEEN)), flush=True)
    one = [x["file"] for x in segs("a", "LogArch") if x["seq"] == 1 and norm(x["guid"]) == norm(g2)][0]
    t = time.time()
    put(D + "/a/LogArch/" + one, "c")
    ok = wait(lambda: applied("c", g2, s), 80)
    print("  c, segment 1 delivered, no restart: applied %s after %.0f s, equal %s" % (ok, time.time() - t, same("a", ["c"])[0]), flush=True)
    ship.stop()
    # control file 0:0, the database file is not there at the start.
    gfix("c", "-shut", "single", "-force", "0")
    fb("stop")
    os.replace(path("c"), path("c") + ".away")
    for p in glob.glob(D + "/c/Incoming/*"):
        os.remove(p)
    ctl_zero("c", g2)
    for x in segs("a", "LogArch"):
        if norm(x["guid"]) == norm(g2):
            put(D + "/a/LogArch/" + x["file"], "c")
    pos = log_pos()
    fb("start")
    time.sleep(6)
    there = os.path.exists(path("c"))
    print("file of c missing, control file 0:0: a new file appeared %s (%s bytes, own GUID %s), log %s" % (
        there, os.path.getsize(path("c")) if there else 0, hdr("c")["guid"][:9] if there else "-", log_since(pos, SEEN)), flush=True)


def trace():
    """A trace session starts while the replica applies: does Firebird live?"""
    cfg = D + "/trace.conf"
    if MAJOR == 2:
        t = "<database>\n enabled true\n log_transactions true\n log_statement_finish true\n time_threshold 0\n</database>\n"
    else:
        t = "database\n{\n enabled = true\n log_transactions = true\n log_statement_finish = true\n time_threshold = 0\n}\n"
    open(cfg, "w").write(t)
    pid = lambda: run("pidof", "firebird", "fb_smp_server", "fbserver", check=False)
    ship = Ship("a", ["b", "c"])
    ship.start()
    add("a", "t0-%d" % time.time())
    time.sleep(6)
    p0, jl = pid(), time.strftime("%Y-%m-%d %H:%M:%S")
    out = open(D + "/trace.out", "w")
    tr = subprocess.Popen([BIN + "fbtracemgr", "-se", "localhost/3050:service_mgr", "-start", "-name", "s0", "-config", cfg],
                          stdout=out, stderr=subprocess.STDOUT, env=ENV)
    time.sleep(3)
    for i in range(6):
        add("a", "t%d-%d" % (i, time.time()))
        time.sleep(2.5)
    time.sleep(3)
    p1 = pid()
    tr.terminate()
    ship.stop()
    s = arch_last("a", hdr("a")["guid"])
    print(json.dumps({"pid_before": p0, "pid_after": p1, "trace_bytes": os.path.getsize(D + "/trace.out"), "S": s,
                      "c": ctl("c"), "equal": same("a", ["b", "c"])[0]}))
    print(run("bash", "-c", "journalctl -u %s --since '%s' --no-pager | grep -iE 'abort|core|signal|killed|exit' | tail -5; "
                            "grep -iE 'mutex|abnormal|terminat|bugcheck' %s/firebird.log | tail -5" % (UNIT, jl, FB), check=False))


def main():
    c, a = sys.argv[1], sys.argv[2:]
    if c == "quiesce":
        return quiesce(int(a[0]), a[1] if len(a) > 1 else "-", int(a[2]) if len(a) > 2 else 0)
    if c == "release":
        return release(int(a[0]))
    if c == "txn":
        return txn(a[0])
    {"setup": setup, "commands": commands, "rebind": rebind, "lost": lost, "once": once, "knock": knock, "trace": trace}[c]()


if __name__ == "__main__":
    main()
