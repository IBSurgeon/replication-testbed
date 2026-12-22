#!/usr/bin/env python3
"""On hosta: three databases (big with FILL rows of 30 KB), master role,
copies on hostb and hostc as HQbird 2.5 makes a replica by hand."""
import json, os, subprocess, sys, time
import rbhost as H
FILL = {"big": int(sys.argv[1]), "mid": 2000, "small": 0}
DBS = list(FILL)
none = json.dumps({d: "none" for d in DBS})
for h in ("hosta", "hostb", "hostc"):
    subprocess.run(["ssh", h, "python3 /root/rb/rbhost.py roles '%s' && python3 /root/rb/rbhost.py fb restart" % none], check=True, stdout=subprocess.DEVNULL)
def x(cmd): subprocess.run(cmd, shell=True, check=True)
for d, n in FILL.items():
    p = subprocess.run([H.BIN + "isql", "-q", "-b"], input="""create database '%s' page_size 16384 default character set win1251;
create table t(id bigint not null, n int, v varchar(120), b blob sub_type 0, constraint pk_t primary key(id));
create table ev(id bigint not null primary key, tag varchar(40));
create generator gt; create generator ge;
create index i_t_n on t(n);
set term ^;
create trigger t_bi for t before insert as begin if (new.id is null) then new.id = gen_id(gt,1); end^
create trigger ev_bi for ev before insert as begin if (new.id is null) then new.id = gen_id(ge,1); end^
commit^
execute block as declare i int = 0; begin while (i < %d) do begin
 insert into t(n, v, b) values (0, 'fill ' || :i, rpad('fill ' || :i || ' ', 30000, 'q1w2e3r4t5')); i = i + 1; end end^
commit^
""" % (H.spec(d), n), env=H.ENV, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(d, p.returncode, p.stdout.strip()[-300:], os.path.getsize(H.path(d)) >> 20, "MB", H.hdr(d))
H.roles({d: "master" for d in DBS})
for d in DBS:
    H.isql(d, "select count(*) from ev;")
for d in DBS:
    g = H.hdr(d)["guid"]
    H.run(H.BIN + "nbackup", "-L", H.spec(d))
    t = time.time()
    x("for h in hostb hostc; do rsync -W %s $h:%s & done; wait" % (H.path(d), H.path(d)))
    H.run(H.BIN + "nbackup", "-N", H.spec(d))
    for h in ("hostb", "hostc"):
        x("""ssh %s "chown firebird:firebird %s && cd /root/rb && python3 -c 'import rbhost as H; H.run(H.BIN+\\"nbackup\\",\\"-F\\",H.spec(\\"%s\\"),\\"-SEQUENCE\\"); H.run(H.BIN+\\"gfix\\",\\"-replica\\",\\"%s\\",H.spec(\\"%s\\")); print(H.hdr(\\"%s\\"))'" """ % (h, H.path(d), d, g, d, d))
    print(d, "copied in %.1f s" % (time.time() - t), H.hdr(d))
import rbswitch as W
W.par([(h, "roles", json.dumps({d: "replica" for d in DBS})) for h in ("hostb", "hostc")])
W.par([(h, "fb", "restart") for h in ("hostb", "hostc")])
x("for h in hostb hostc; do ssh $h 'rm -f /data/*/*.delta; cat /data/roles.json; ls /data/*/'; done")
