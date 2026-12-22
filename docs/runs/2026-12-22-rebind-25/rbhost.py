#!/usr/bin/env python3
"""Host side of the HQbird 2.5 in-place re-bind check. Runs as root on a
throwaway host: it rewrites the replconf file and removes journal folders.

  rbhost.py <command> [args]     prints one JSON line

roles JSON          write the replconf file: {"db": "master"|"replica"|"none"}
fb stop|start|restart
hdr DB              gstat -h: guid, master_guid, seq, attributes
ctl DB              the replica's control file
segs DB arch|in|log segments of a folder: name, guid, seq, state, complete
shut DB full|single|multi     online DB normal|single|multi
closeseg DB         nbackup -L and -N: closes the current journal segment
newguid DB [{G}]    replica mode off, nbackup -L, -F without -SEQUENCE,
                    delta removed; with {G}: gfix -replica {G}
clean DB            move the journal folders aside, make empty ones
digest DB           counts and sums of the test tables, generator value
validate DB         gfix -v -full
log N               last N lines of replication.log
"""
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time

FB = "/opt/firebird"
BIN = FB + "/bin/"
DATA = "/data"
CONF = FB + "/replconf.rb.hqbird"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def env():
    e = dict(os.environ)
    for line in open("/opt/hqtb/secrets.env", encoding="utf-8"):
        k, _, v = line.rstrip("\r\n").partition("=")
        if k == "TB_FB_PASSWORD":
            e["ISC_PASSWORD"] = v
    e["ISC_USER"] = "SYSDBA"
    return e


ENV = env()


def path(db):
    return "%s/%s/%s.fdb" % (DATA, db, db)


def spec(db):
    return "localhost/3050:" + path(db)


def run(*cmd, inp=None, check=True):
    t = time.time()
    p = subprocess.run(cmd, input=inp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
    r = {"cmd": " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd)),
         "rc": p.returncode, "sec": round(time.time() - t, 2), "out": p.stdout.strip()[-600:]}
    STEPS.append(r)
    if check and p.returncode:
        raise RuntimeError("%s: rc %d: %s" % (r["cmd"], p.returncode, r["out"]))
    return p.stdout


STEPS = []


def hdr(db):
    t = subprocess.run([BIN + "gstat", "-h", path(db)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, env=ENV).stdout

    def f(rx):
        m = re.search(rx, t, re.I | re.M)
        return m.group(1).strip() if m else ""
    return {"guid": f(r"^\s*Database GUID:?\s*(\S+)"), "master_guid": f(r"^\s*Replication master GUID:?\s*(\S+)"),
            "seq": int(f(r"^\s*Replication sequence:?\s+(\d+)") or 0), "attributes": f(r"^\s*Attributes[ \t]*(.*)$"),
            "ods": f(r"^\s*ODS version\s+(\S+)"), "raw": "" if "Database GUID" in t else t[-300:]}


def ctl(db):
    out = []
    for p in glob.glob("%s/%s/Incoming/{*}" % (DATA, db)):
        b = open(p, "rb").read()
        r = {"name": os.path.basename(p), "size": len(b)}
        if b[:9] == b"FBREPLCTL" and len(b) >= 40:
            n = struct.unpack_from("<I", b, 12)[0]
            r.update(seq=struct.unpack_from("<Q", b, 16)[0], offset=struct.unpack_from("<I", b, 24)[0],
                     db_seq=struct.unpack_from("<Q", b, 32)[0], active=n)
        else:
            r["hex"] = b[:48].hex()
        out.append(r)
    return out


def guid_text(b):
    """16 bytes as HQbird 2.5 prints them: eight little-endian words."""
    w = struct.unpack("<8H", b)
    return "{%04X%04X-%04X-%04X-%04X-%04X%04X%04X}" % w


def seg(p):
    with open(p, "rb") as f:
        b = f.read(64)
    if b[:9] != b"FBREPLLOG" or len(b) < 48:
        return None
    ln = struct.unpack_from("<I", b, 44)[0]
    size = os.path.getsize(p)
    return {"file": os.path.basename(p), "guid": guid_text(b[16:32]), "seq": struct.unpack_from("<Q", b, 32)[0],
            "state": struct.unpack_from("<I", b, 12)[0], "len": ln, "size": size, "complete": ln == size}


DIRS = {"arch": "LogArch", "in": "Incoming", "log": "ReplLog"}


def segs(db, which):
    out = []
    for p in sorted(glob.glob("%s/%s/%s/*" % (DATA, db, DIRS[which]))):
        try:
            s = seg(p) if os.path.isfile(p) else None
        except OSError:
            s = None
        if s:
            out.append(s)
    return out


def roles(d):
    import gen_samples
    try:  # the databases not named keep their roles
        d = {**json.load(open(DATA + "/roles.json")), **d}
    except OSError:
        pass
    recs = []
    for db, role in d.items():
        for x in DIRS.values():
            os.makedirs("%s/%s/%s" % (DATA, db, x), exist_ok=True)
        base = "%s/%s/" % (DATA, db)
        subprocess.run(["chown", "-R", "firebird:firebird", base], check=True)
        if role == "none":
            continue
        m = role == "master"
        recs.append([("DBRegID", "rb:" + db + ":" + role), ("DatabaseFile", path(db)), ("replica_database", ""),
                     ("replication_auth", ""), ("replication_role", role), ("replication_mode", "async"),
                     ("repparam_log_directory", base + "ReplLog" if m else ""),
                     ("repparam_log_archive_directory", base + ("LogArch" if m else "Incoming")),
                     ("repparam_log_archive_command", ""), ("repparam_verbose", "true"),
                     ("repparam_log_archive_timeout", "5" if m else ""),
                     ("repparam_other_params", "" if m else "apply_idle_timeout=2\napply_error_timeout=5")])
    tmp = CONF + ".tmp"
    gen_samples.write(tmp, "v2.0", "2099-12-31", recs, nl="\r\n")
    shutil.chown(tmp, "firebird", "firebird")
    os.chmod(tmp, 0o644)
    os.replace(tmp, CONF)
    with open(BIN + "replconf.properties", "w") as f:
        f.write(CONF)
    with open(DATA + "/roles.json.tmp", "w") as f:
        json.dump(d, f)
    os.replace(DATA + "/roles.json.tmp", DATA + "/roles.json")
    return {"records": len(recs)}


def unit():
    return "firebird.service"


def wait_port(sec=60):
    import socket
    end = time.time() + sec
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", 3050), 1).close()
            return True
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("port 3050 does not answer")


def isql(db, sql, check=True):
    return run(BIN + "isql", "-q", "-b", "-pag", "0", spec(db), inp="set heading off;\n" + sql + "\n", check=check)


def digest(db):
    out = isql(db, "select 'D|'||count(*)||'|'||coalesce(sum(id),0)||'|'||coalesce(sum(n),0)||'|'||"
                   "coalesce(sum(mod(hash(v),1000003)),0)||'|'||coalesce(sum(octet_length(b)),0) from t;\n"
                   "select 'E|'||count(*)||'|'||coalesce(sum(id),0) from ev;\n"
                   "select 'G|'||gen_id(gt,0) from rdb$database;")
    return {x[0]: x[2:].strip() for x in (l.strip() for l in out.splitlines()) if x[1:2] == "|"}


def main():
    c, a = sys.argv[1], sys.argv[2:]
    if c == "roles":
        return roles(json.loads(a[0]))
    if c == "fb":
        if a[0] in ("stop", "restart"):
            run("systemctl", "stop", unit())
        if a[0] in ("start", "restart"):
            run("systemctl", "start", unit())
            wait_port()
        return {}
    if c == "log":
        return subprocess.run(["tail", "-n", a[0], FB + "/replication.log"], stdout=subprocess.PIPE, text=True).stdout
    db = a[0]
    if c == "hdr":
        return hdr(db)
    if c == "ctl":
        return ctl(db)
    if c == "segs":
        return segs(db, a[1])
    if c == "shut":
        run(BIN + "gfix", "-shut", a[1], "-force", "0", spec(db))
        return hdr(db)
    if c == "online":
        run(BIN + "gfix", "-online", a[1], spec(db))
        return hdr(db)
    if c == "closeseg":
        run(BIN + "nbackup", "-L", spec(db))
        run(BIN + "nbackup", "-N", spec(db))
        return segs(db, "arch")[-2:]
    if c == "newguid":
        # On 2.5 "gfix -replica {}" sets the replication sequence to 0, not
        # nbackup -F; keep: a check that must see a kept sequence.
        before = hdr(db)
        keep = "keep" in a
        a = [x for x in a if x != "keep"]
        if before["master_guid"] or not keep:
            run(BIN + "gfix", "-replica", "{}", spec(db))
        cleared = hdr(db)["seq"]
        if cleared and not keep:
            run(BIN + "gfix", "-replica", before["guid"], spec(db))
            run(BIN + "gfix", "-replica", "{}", spec(db))
        run(BIN + "nbackup", "-L", spec(db))
        run(BIN + "nbackup", "-F", spec(db))
        if os.path.exists(path(db) + ".delta"):
            os.remove(path(db) + ".delta")
        if len(a) > 1:
            run(BIN + "gfix", "-replica", a[1], spec(db))
        return {"before": before, "seq_after_clear": cleared, "after": hdr(db)}
    if c == "setmaster":
        run(BIN + "gfix", "-replica", a[1], spec(db))
        return hdr(db)
    if c == "clean":
        n = 0
        for x in DIRS.values():
            for p in glob.glob("%s/%s/%s/*" % (DATA, db, x)):
                os.remove(p)
                n += 1
        try:
            os.remove("%s/ship/%s.json" % (DATA, db))
        except OSError:
            pass
        return {"removed": n}
    if c == "digest":
        return digest(db)
    if c == "validate":
        return {"out": run(BIN + "gfix", "-v", "-full", spec(db)).strip()}
    raise RuntimeError("unknown command " + c)


if __name__ == "__main__":
    try:
        r = {"ok": True, "r": main(), "steps": STEPS}
    except Exception as e:
        r = {"ok": False, "err": str(e), "steps": STEPS}
    with open(DATA + "/steps.log", "a") as f:
        f.write(json.dumps([round(time.time(), 1), sys.argv[1:3], STEPS]) + "\n")
    print(json.dumps(r))
