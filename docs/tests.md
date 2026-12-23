# Tests

`python tb.py test list` shows them. Every test writes
`state/results/<test>-<time>/results.json` and `summary.md` and exits 0 only
when every case passed.

Every "converge" step has four checks. First the rows: every replica must
match the master (row counts of keyed tables). Then, once the rows match, the
replica control files: with the load stopped, Firebird's control file
(`{GUID}` in the replica's journal source folder) must hold no active
transaction within 90 s. A transaction left there keeps the replica's OAT and
every segment after it, and Firebird replays it again after its next restart
(hqcluster-node N-14: a reinit replay that lists transactions already ended).
Last, the replica records: each replica must hold one record per database
file in `GET /v1/databases` (hqcluster-node N-12: a scan before a reinit left
a second record beside the reinit's).
Then the applied segments the master sees: within 120 s its ledger
(`GET /v1/transfer`) must show every replica's `last_applied` at its
`last_acked`. The master learns it by polling the replica; a poll that fails
(a certificate that does not match, 2026-09-27) leaves it behind for ever.

## basic

Load for `--minutes` (default 3), stop, then every replica must match the
master (row counts of keyed tables).

```bash
python tb.py test basic --minutes 10 --load-mode mixed --tx emul-safe
```

## reinit_cycles

Many reinits under load. A reinit locks the master database with nbackup
(`-L`), copies it to the replica, unlocks it, and the replica applies the
journal from that point.

Per reinit:

- the operation succeeds (a smooth reinit refused because of long
  transactions is retried every 30 s, up to `--refusal-timeout`);
- no `<db>.delta` is left on the master;
- the replica's database generation goes up.

After all cycles: no limbo transactions on the master, and every replica
matches the master.

```bash
python tb.py test reinit_cycles --cycles 10 --modes standard,smooth
python tb.py test reinit_cycles --cycles 5 --db db1 --replicas replica1 --tx full
python tb.py test reinit_cycles --cycles 5 --parallel     # all databases at once; the node queues them
```

## reinit_keyload

Smooth reinit under a load that changes primary keys (Firebird 4 and 5).

After a smooth reinit the replica replays transactions from the journal over
the image. A node before 2027.5.20 replayed every transaction that committed
in the segment `nbackup -L` closed and in the one before it, although the
image held nearly all of them. An update whose old row is gone becomes an
insert, and when the update changed the primary key, that insert breaks the
key. The replica stopped at that block for good.

The test creates `TB_KEYLOAD` (primary key `ID`), publishes it and runs
batches of small transactions on the master: an update of the primary key,
then a delete and an insert with a new key.

Per reinit:

- the operation succeeds and the replica's generation goes up;
- after `--gap` seconds the replica has none of the alerts
  `replica_replay_failed`, `replica_apply_stuck`,
  `replication_unrecoverable_error`, `apply_error`, `replication_stopped`.

After all cycles: every replica matches the master, and the count, the sum
of keys and the sum of values of `TB_KEYLOAD` are the same on both.

With a master before the fix the last check fails: the replica never catches
up. A replica from 2027.5.20 also raises `replica_replay_failed`.

```bash
python tb.py test reinit_keyload --cycles 3
python tb.py test reinit_keyload --db <db_id> --replicas replica1 --gap 60
```

## reinit_quiet

RCM gives up on a reinit that shows no change for `command_timeout_sec`
(default 600). Before RCM 2027.5.21 that also hit good reinits: the replica
checks a large image again after the copy (`SEEDING verifying`), and a second
reinit waits in the node's queue. The job became `failed` while the node
worked, and the guards of promote, switchover and automatic reinit no longer
saw the running copy.

The test makes these waits short: `command_timeout_sec` of RCM becomes
`--command-timeout` (20), and near the end of the copy the replica's node gets `--cpu-quota` (20)
percent of one processor. It fills the first test database to `--size-mb`
(1000). At the end it puts `rcm.json` and the quota back. Linux hosts only.

| Scenario | What happens | Check |
|---|---|---|
| `verify` | one reinit; the check takes longer than the timeout | the RCM job is never `failed` and ends `ok`; a node from 2027.5.21 shows the percent of the check |
| `queue` | reinits of two databases at once; the node runs one at a time | both jobs are never `failed` and end `ok` (needs `dbs prepare --count 2`) |
| `lost` | RCM cannot reach the master's node (iptables) for longer than the timeout | the job becomes `failed`, then RCM takes it back; job and command end with the real result |

```bash
python tb.py test reinit_quiet
python tb.py test reinit_quiet --scenarios verify --size-mb 2000 --cpu-quota 5
```

## applied_noverbose

A replica without `verbose_logging` (Firebird 4 and 5).

A node before 2027.5.24 took the applied segment only from the
`Segment N is replicated` lines of `replication.log`. Firebird writes them
only with `verbose_logging = true`. A replica without it reported one number
for ever: the master deleted nothing from `<db>.LogArch`, its data check
never compared, `verify` waited until its timeout, and
`retention_blocked_by_apply` blamed a replica that had applied everything.
The fixed node also reads the number from Firebird's control file.

The test turns `verbose_logging` off for one database on one replica and
restarts Firebird there. At the end it puts the value back (`--keep-off`
leaves it off, to run other tests without the verbose log). Linux hosts.

| Step (`--steps`) | What happens | Check |
|---|---|---|
| `load` | a load of `--seconds` (180); every load is the one of `reinit_keyload` | `last_applied` in the master's ledger grows, reaches `last_acked` after the load; `replication.log` got no `is replicated` line for the database |
| `retention` | the archive aged past `retention_days`, the master node restarted, `POST /v1/cleanuparchive` | the aged segments the replica applied are gone; `held_by` is not `peer_not_applied`; no `retention_blocked_by_apply` |
| `verify` | `POST /v1/databases/{id}/verify` | passes |
| `reinit` | a smooth reinit under a load of key changes, a writing transaction open for `--hold` (90) seconds before it | succeeded, no apply alert, rows and the fingerprint of `TB_KEYLOAD` match: the control file the reinit wrote did not count as applied |
| `reinit-restart` | the same, the replica's node restarts right after the reinit | the same |
| `pending` | a parameter changed on the replica, a short load | the node still says `pending_restart` until Firebird restarts |
| `restart` | the replica's node restarts | `last_applied` and the replica's `last_segment_number` do not go down |

With a replica node before the fix the steps `load` and `retention` fail.

```bash
python tb.py test applied_noverbose
python tb.py test applied_noverbose --steps load,retention,verify --seconds 120
python tb.py test applied_noverbose --keep-off     # then: test datacheck, test reinit_keyload
```

## disasters

Each scenario runs under load; after it the load stops and every replica must
catch up. Each scenario restores the host in a `finally` block.

| Scenario | What happens | Extra check |
|---|---|---|
| `replica-node-stop` | replica node service stopped for `--down` s | node answers again |
| `replica-node-kill` | replica node process killed | the service manager restarts it |
| `master-node-stop` | master node service stopped | node answers again |
| `both-nodes-stop` | both node services stopped | both answer again |
| `replica-fb-stop` | Firebird on the replica stopped | master ledger shows acked > applied while it is down |
| `master-fb-restart` | Firebird on the master restarted through the node API | restart accepted, node answers again |
| `partition` | the replica host blocks the master address on its node port (firewall) | rules removed |

```bash
python tb.py test disasters --only partition,replica-fb-stop --down 120
```

## datacheck

The node's periodic data check (hqcluster-node N-09). The test turns it on
through `PUT /v1/config` on every node (interval `--interval`, default 60 s;
quiet wait `--quiet`, default 30 s; the keyed tables as `sync_tables`) and
restarts the nodes. It runs load for `--minutes` (default 4), stops, and
waits for the rows to converge. Then:

- every node has a history (`GET /v1/databases/{db_id}/datacheck`) with at
  least one `ok` sample;
- the master's comparisons hold no `mismatch`: a pair taken under load must
  be `not_comparable`;
- within `--match-timeout` (default 600 s) every replica has a `match`;
- no `data_mismatch` alert on the master.

At the end the check is turned off again and the nodes restarted.

```bash
python tb.py test datacheck --minutes 4
```

## states

Every state of one database and the transitions between them, T1-T36 of
the state machine (hqbirdrcm `docs/REPLICATION_STATE_MACHINE.md`, section
2.3). The test makes its own database (a copy of EMPLOYEE in `--subdir`,
default `tbsm`), drives it through 18 scenarios and removes it at the end
(`--keep` keeps it).

How a transition is seen: the node journals every state change of a
database in `journal.jsonl` next to node.json before it acts on it.
`90-hostctl statelog` reads those changes from a mark on, so the test sees
every state, short ones too. A case such as `T10 IN_SYNC->LAGGING [pause,
master]` passes when the two states follow each other in the journal; the
note shows the whole chain.

| Scenario | Transitions | How |
|---|---|---|
| create | T1 T3 T6 T7 T8 T29 T30, replica T32 | `dbs prepare` of one database: scan, Firebird restart, publication, reinit |
| pause, replica-lag, blocked, backpressure | T9 T10 T11 T12 T13 T14 | paused peer; Firebird stopped on the replica; a segment removed from its mailbox; mailbox ceiling 2 |
| apply-errors, master-stop, disabled, constraint | T15 T16 T17 T21 T32 T33 | ERROR blocks appended to replication.log (simulated, see below) |
| conflict, foreign | T20 T23 | a segment pushed to the replica from the master host with the master's certificate: the last sequence with other bytes; another database's segment |
| replaced, segment-lost, disk | T24 T25 T27 | master file with a new GUID (nbackup copy, `-F`); a segment gone from the mailbox and the archive; free-space floor above the free space |
| reinit-fail, stale | T29 T31, T7 from FAILED, T26 | reinit to a stopped replica node (FAILED), then publication/sync; the master node stopped right after it released the nbackup lock (stale generation) |
| orphan, remove | T34 T35 T4 T6 T36 | the file in `exclude_paths` and back; `dbs remove` and forget |

Firebird cannot be made to log an apply error, "Replication is stopped",
"disabled" or a key violation on demand, so the test appends such blocks to
replication.log in Firebird's format: the node reads that file for what
Firebird did. The case note says "simulated".

The `disk` scenario raises the master's free-space floor for about a
minute: the retention ladder then runs for every database of the master.
Run it with the other test databases idle.

Not driven: T2 and T5 (takeover of a replication set up by hand), T18/T19 (a
segment damaged in transit), T22 (a foreign file in the mailbox as a sign of
a replaced master). T28 (retention by API) is not told apart from T27.

One more case after all scenarios: the master journal has no hop
`IN_SYNC > CONFIGURED > IN_SYNC` or `FAILED > IN_SYNC > FAILED` inside a
scenario (a master tick without a full verdict made both, hqcluster-node C3).

```bash
python tb.py test states                         # all scenarios, about 1.5 hours
python tb.py test states --only create,pause,blocked --keep
```

## gaps

Section 12 of the same document lists eight possible gaps. The test makes
each one happen and checks what an operator needs. PASS: not a real
problem. FAIL with "confirmed: ...": the problem is real, the note says what
was seen. A "setup" FAIL means the situation could not be made.

| Item | Case | What the test does |
|---|---|---|
| 1 conflict | `sequence_conflict` clears after hold/release | conflict pushed to the replica, hold released, load; the master must leave `NEEDS_ATTENTION` within `--settle` (300 s) |
| 2 disabled | DISABLED clears once segments apply again | simulated "disabled", then load; the replica must leave `DISABLED` |
| 3 failed | FAILED stops shipping to the other replicas | reinit to a stopped replica node fails; the second replica must still get segments |
| 4 frozen | stale_generation freezes the others | master stopped after the lock release (replica has the new generation, the master rolls back), publication sync; after `NEEDS_REINIT` the second replica must still get segments |
| 5, 6 crash | lock, SEEDING, next reinit after a crash | master node killed while the reinit holds the nbackup lock: no `.delta` left, `SEEDING` leaves, the next reinit succeeds; the replica's abandoned session does not block it |
| 7 rcm-jobs | RCM jobs after an RCM restart | a verify job and a command, RCM restarted right after each; both must end, not stay running |
| 8 rcm-disabled | DISABLED is visible in RCM | simulated "disabled"; RCM must show its `replication_disabled` alert (another alert of the database does not count) |
| 5b crash-unlocked | operator backup keeps its lock after a crash past the unlock | master node killed 3 s after `nbackup -N` (the reinit waits for the replica); after the start an operator `nbackup -L` must still hold 150 s later |
| 5c second-restart | lock released after a second restart | master killed under the lock and kept down; `nbackup` renamed away (`fb-tool off`), the node started (its unlock fails) and restarted again; once `nbackup` is back the `.delta` must go. Firebird merely stopped is not enough: `nbackup -N` still worked |
| 4b two-stale | a reinit to one stale replica keeps the other one NEEDS_REINIT | both replicas made stale (as item 4); a reinit to the first: the master stays `NEEDS_REINIT` for the second, which gets no segments; after a node restart too |
| C5 generation | replica generation after a reinit of an IN_SYNC replica | the replica's generation in its API must be the master's new one |

Items 5b, 5c, 4b and C5 come from the review of the v2 merge
(hqcluster-node `docs/v2-gaps-fix-plan.md`). "recover after ..." checks the
replicas too: each must be `IN_SYNC`, not only the master.

Items 3, 4 and 4b need two replicas. Items 7 and 8 need the RCM login
(`secrets.rcm_user`, `secrets.rcm_password`); without it they are SKIP. After
every item the test reinits the database until everything is `IN_SYNC`.

```bash
python tb.py test gaps
python tb.py test gaps --only conflict,disabled --settle 600
```

## upgrade

A 2027.1.x node upgraded to this build over its own state (schema 1). Run
it on a fresh install or last: it removes the node and its state on every
host. It installs the old node from `--old-dist` and makes two test
databases with it; on the old version db2 becomes `NEEDS_ATTENTION` on the
master (simulated "Replication is stopped"), a replica of db1 `NEEDS_REINIT`
(3 simulated key violations), and the master is killed under a reinit's
nbackup lock of db1 and kept down (`node-on-file --action kill-stay`: systemd
would start the old node again, and it would release the lock itself).
Then this build is installed over it. Cases: the node opens the old state
(schema 2001); this build releases the old node's lock; db1 leaves
`SEEDING`; db2 stays `NEEDS_ATTENTION/replication_log_error` over a minute
of reconcile ticks; the replica stays `NEEDS_REINIT/upgrade_needs_reinit`;
a reinit brings db1 to `IN_SYNC`. No load: fb-loadgen is not needed.

```bash
python tb.py test upgrade --old-dist state/dist-2027.1.15
```

## engineparams

Engine replication keys (`GET/POST /v1/engine/params`) on every engine: the
keys come from the node's catalog (4/5: `journal_*`, 2.5/3.0: `log_*`). On
the master a value for one database (dry run first), no Firebird restart by
the node, a restart through the API, the node default for the others, two
scans in a row (the second changes nothing). On each replica a node default
and a restart in its window; a 2.5/3.0 replica has no editable key yet
(V-22: SKIP); a 4.0 replica has no `cascade_replication`. Every change is
undone.

## legacy

HQbird 2.5/3.0 through the replconf plugin; `firebird.engine` 2.5 or 3.0 on
every node host, Linux hosts for now. `dbs prepare` already activated the
plugin on every node (`POST /v1/replconf/activate`: the node's plugin
2.1.0, `replconf.properties`, one restart). Steps (`--steps`):

| Step | What |
|---|---|
| `activation` | the node's file is its default `<root>/replconf.hqcluster.hqbird`, `replconf.properties` points to it, plugin 2.1.0; the files the engine uses and its systemd unit are recorded |
| `publications` | `POST /v1/publication/sync` answers 409 `no_publications` |
| `flow` | load, stop, every replica matches |
| `restart` | the master's Firebird restarted during the load |
| `busy_writers` | a reinit while a transaction that has written stays open (`hold-tx`) fails with `reinit_busy_writers`; once it is gone the reinit goes through |
| `properties` | a foreign edit of `replconf.properties` (to a copy of the node's file) raises `replconf_properties_changed`; the node does not repair it; restored at the end |
| `valid_date` | `firebird.replconf_valid_till` 20 days ahead raises `replconf_expiring`; the old date comes back (never a past one: HQbird then refuses every attach) |
| `turn_to_normal` | a replica database turned to normal, then seeded again |

```bash
python tb.py test legacy
python tb.py test legacy --steps activation,flow
```

## rcmtable

The database tables of the RCM **Databases** page, read as the page reads
them: a web login (`90-hostctl rcm-web`, form login and session cookie, like
a browser) and `/partials/db-table?tab=m1|m2|m3`. m1 is the master-oriented
table, m2 the replica-oriented one, m3 the combined one (a block per master
database with a row per replica, "not paired" rows with Initialize, a master
checkbox; hqcluster3 `docs/RCM_UI_DB_TABLE_MERGE_PLAN.md`). Needs the RCM login
(`secrets.rcm_user` / `rcm_password`). Load is stopped; the test ends with a
converge of every test database. Cases (`--cases`, in this order):

| Case | What |
|---|---|
| `table` | m3 and m2: a block per test database, a row per replica, nothing else; m1: a column per replica node |
| `alien` | "alien clean off" on one replica (RCM `drop-foreign`) marks every row of the block in m2 and m3, so a filter hides the whole block, never only the row with the master's cells; switched back at the end |
| `dup` | a second replica of one database on one node: the replica file copied into `<db_root>/tb-copy/...` with Firebird stopped, a scan takes it; m3 shows two rows of one block (m1: a second column for the node). At the end the copy is deleted, then removed from management (Linux replica) |
| `peer` | the last replica loses its test database files (deleted with Firebird stopped), then RCM takes them out of its management (`unmanage`): the replica holds nothing of the master but is its peer, so every m3 block has a "not paired" row with Initialize to it (m1 has no column for it at all); Initialize from RCM (`POST /v1/nodes/{master}/reinit`, the button's request) brings each database back, one block at a time (Linux replica) |

"Remove from management" of a replica whose file is still on disk is
refused by the node (`mailbox_active`: its mailbox is how segments reach
the file), after RCM has already added the file to `exclude_paths`. That is
why `dup` and `peer` delete the files first.

```bash
python tb.py test rcmtable
python tb.py test rcmtable --cases table,dup
```

## promote

"Promote to master" through RCM, as the Databases page's button does: a
replica's database is handed to the **companion**, a master-role node next to
the replica node on the same Firebird (`hosts.<replica>.companion` in the
config; `install --source local` puts it in `<paths.node>/companion`, RCM
pairs the two by one `host` label). Needs the RCM login. The last test
database (or `--db`) of the first replica with a companion (or `--replica`):

| Check | What |
|---|---|
| setup | RCM pairs the companion with the replica (role master, one `host` label in `/v1/rcm/config`); no `topology_mismatch` alert; m3 offers Promote on the donor's row |
| promote | `POST /v1/nodes/{donor}/databases/{db}/promotetomaster`; the job (`GET /v1/promotes/{id}`) ends `ok`, every step done |
| companion | the companion reports the file as its database |
| donor | the file is in the replica node's `databases.exclude_paths`; its record is at most ORPHANED (RCM hides it behind the Ghost row) |
| writable | the promoted database takes a write (`90-hostctl write-probe`) |
| old master | not Degraded and not paused (it keeps its other replica); a minute of load reaches that replica |
| rcm view | a Ghost row of the donor under the old master (`/v1/databases` and m3); a block of the new master, with no replica row of the old master's replicas; `duplicate_guid` raised (two masters, one GUID) |
| clear | Clear removes the Ghost row; m3 then shows the donor's node as "not paired" for the old master, not its ORPHANED record as a replica row |
| guard | Initialize from that row (old master to the donor's node) must not overwrite the promoted database: RCM or the node refuses, and the new master still takes writes |

The promoted database stays a master: run this test last, or remove and
prepare the databases again.

```bash
python tb.py test promote
```

## guidpromote

A promote that ends with a GUID of the new master's own, the way the planned
RCM promote step `new_guid` will do it, but through the **running** Firebird
service and **under load**. RCM promotes the last test database not promoted
yet (or `--db`) from the first replica with a companion (as `promote` does);
then on that host, through the server: replica mode off, `gfix -shut single
-force 0`, `nbackup -L`, `nbackup -F` without `-SEQUENCE`, the delta removed,
`gfix -v -full`, `gfix -online` (`90-hostctl guid-promote`; `--mode stop`
stops Firebird instead of the shutdown).

| Check | What |
|---|---|
| before | the promoted database still has the old master's GUID (reinit copies with `-SEQUENCE`); RCM groups the two masters as a duplicate GUID |
| new guid | every step returns 0; a new GUID; sequence 0 right after `-F` (a publishing master opens segment 1 once online); no replica mode, lock or shutdown; validation clean; the delta made and removed; Firebird not restarted (shutdown mode) |
| journal | the new master's segments carry the new GUID |
| rcm | the new master's group is no duplicate any more; its m3 block holds no replica of the old master |
| initialize | RCM Initialize from the new master to another replica is not refused; with `--minutes` of load on the new master the replica ends equal |
| guard | Initialize from the old master onto the promoted file is refused (now by the node: the file is no replica) and the file keeps its GUID and takes writes |
| converge | the old master and its other replica; every other database on the promoting host (the same Firebird kept applying them) |

The companion node already manages the file when its GUID changes, so it
reports it (`master_db_replaced`, journal quarantine); the test notes these:
the planned step runs before the companion enrolls the file. The promoted
database stays a master. Linux hosts only.

```bash
python tb.py test guidpromote [--db db9] [--mode shutdown|stop] [--minutes 2]
```

## guidprobe

Any engine; made for HQbird 2.5/3.0, where a replica names its master in its
own header (`Replication master GUID`, written by `gfix -replica {GUID}`).

| Check | What |
|---|---|
| pairs | per test database and replica (`gstat -h`, `90-hostctl db-header`): the replica's Database GUID against the master's; on 2.5/3.0 its Replication master GUID must equal the master's Database GUID |
| rcm | RCM puts each replica in its master's group (`/v1/databases`), none in a group without a master |
| scratch | a copy of the master made as reinit makes a replica (`90-hostctl db-copy-locked --fixup seq --replica …`) keeps the master's GUID: promoted as it is, it would publish under that GUID |
| new guid | the in-place change on that copy through the running service (`guid-promote`; replica mode off is `-replica {}` on 2.5/3.0): new GUID, sequence 0 after `-F`, no replica mode, no master GUID, validation clean, Firebird not restarted, the copy takes a write |

The copy is `<db>.tbguidprobe` beside the master database (not `*.fdb`, so the
node does not take it) and is removed at the end (`--keep` keeps it). Linux
hosts only.

```bash
python tb.py test guidprobe
```

## noseq

A replica recreated by hand without `-SEQUENCE` over a working replication,
as the HQbird guide's `nbackup -f` without `-seq` makes one. Firebird 4.0 then
skips the new segments without an error, 5.0.4+ stops with "zero sequence
number". The test looks for a sign the node could watch without
`verbose_logging`: the replica's replication sequence is 0 while the control
file `{master GUID}` in its journal source folder holds `db_sequence` > 0.

| Check | What |
|---|---|
| baseline | a fresh reinit and a short load: the replica's sequence N > 0 and its control file's `db_sequence` = N |
| recreate | the master copied under nbackup lock, `-F` without `-SEQUENCE`, `gfix -replica read_only`, put in place of the replica with Firebird stopped (`db-copy-locked --fixup noseq`, `replace-db`) |
| sign | replica sequence 0 while the control file holds `db_sequence` > 0; after the load it is still there (the control file's `sequence` moves on, `db_sequence` does not) |
| firebird | rows on the replica after `--seconds` of load and the replication.log lines about it (noted, not failed) |
| node | the node state or RCM flags the replica; FAIL when a replica that lost rows still looks healthy. Alerts are noted only: `db_file_replaced` says the file changed, not that segments are lost |
| node 2027.4.5 | a node with protocol minor 11 raises `replica_sequence_zero` and the replica is `NEEDS_REINIT` |
| restore | reinit and converge |

By default the last test database that is still a replica on the host
(`guidpromote` leaves a promoted file). Firebird 4.0/5.0 only; Linux hosts only.
The copy goes through this machine (scp), so keep the database small.

```bash
python tb.py test noseq [--db db3] [--replica replica1] [--seconds 90]
```

## replconfdate

HQbird 2.5/3.0: the valid date of the node's replconf file (hqcluster-node
`docs/replconf-valid-date-plan.md`, checks С-1..С-6). The date comes only from
`firebird.replconf_valid_till` in node.json. An empty key gets the node's
first start + 30 days; fbagent writes the licence date over it later.

Needs a fresh `install` (no `replconf_valid_till` in node.json) and
`dbs prepare` (it activates the plugin). Linux hosts only.

| Step | Plan | What |
|---|---|---|
| default | С-1 | every node: node.json has the node's first start + 30 days (journal event `replconf_default_valid_till`), `valid_till_source: default`, the node's file holds the date, `replconf_expiring` is `info`; a node restart keeps the date |
| first_start | С-6 | `firebird.log` "Valid date" lines of the fresh install and the file the engine read before the activation (noted) |
| activation | С-2 | every node: plugin 2.1.0, `replconf.properties` names the node's file; a Firebird restart and an attach add no "Valid date" line |
| auto_activate | С-2 | `replconf.properties` names a missing file: critical `replconf_properties_changed`; a replica switches back by itself at its next start; the master with Firebird running is not switched (critical alert). Firebird stopped and the node restarted (its unit starts Firebird again): HQbird 3.0 stops on the broken file and the node, checking each minute, switches it; HQbird 2.5 keeps running under fbguard (it starts the server again after each refused attach): the master keeps the critical alert, or is switched when the node finds the port closed twice; both are right |
| config_date | С-3 | what fbagent does: a new date written into node.json with the node stopped. At start the node's file has it, source `config`, no `replconf_expiring`. A past date is not written (`replconf_not_ready`). Then the default back |
| expiry | С-4 | the replica's clock moved: 6 days before the default date `replconf_expiring` is `warn`; on the date `replconf_expired` is `critical` (attaches noted); clock back: cleared, attach works |
| old_plugin | С-5, С-6 | on the replica, the engine as before the activation: the plugin HQbird installs (before 2.1.0, the copy the activation kept) and a DataGuard file in v2.0, as DataGuard writes it on Linux. 2099-12-29 and 2028-01-31 work today and 2099-12-29 works on the 30th: the plugin compares whole dates. The v1.2 template HQbird installs (`/opt/hqbird/conf/replconf.hqbird.empty`) is refused: this plugin reads no v1.2 (V-12). The node raises a critical alert, the replica switches to its file at start, attaches work |

At the end every test database must converge. The clock steps set the
replica's clock with time sync off and put it back from this machine's clock
(`hostctl clock`). С-3 does not run fbagent and goafts: the fbagent side is
covered by its unit tests (`internal/clusterprov`).

```bash
python tb.py test replconfdate [--steps default,activation] [--replica replica1]
```

## pubtables

hqcluster-node 2027.4.4, plan items N4 and N5 (Firebird 4/5; skipped on
HQbird 2.5/3.0, which have no publications). On one test database, with two
tables of the test's own (`TB_PUB_ON`, `TB_PUB_OFF`, dropped at the end):

| Case | What |
|---|---|
| sync publishes the new tables | a sync after `CREATE TABLE` leaves no keyed table unpublished |
| tables: keys and publication | `GET .../publication/tables`: every keyed table published, none without a key, `TB_PUB_ON` keyed by its primary key |
| take a table out | `PUT .../publication/tables {"disabled": ["TB_PUB_OFF"]}`; a plain sync keeps it out; its rows do not reach the replicas, `TB_PUB_ON`'s do |
| verify | with the table out, `POST .../verify` passes and marks it `not_published` |
| put it back | rows written after that arrive |
| syncs under load | ten plain syncs and two real changes (`TB_PUB_OFF` out and in) during load: the replicas match on every load table |
| off and on | `PUT .../publication/state {"enabled": false}`: off by the operator, `master_publication_off` is `info`; on again |

```bash
python tb.py test pubtables [--db DB_ID] [--minutes 2]
```

On a node with publication modes (protocol minor 39) the test switches the
database to the mode `keyed` for its run and puts the mode back at the end.

## pubmode

hqcluster-node protocol minor 39: the publication modes `all` (every table,
a new table joins by itself, as HQbird 2024) and `keyed` (only tables with a
key). Firebird 4/5; skipped on HQbird 2.5/3.0 and on a node that sends no
mode. On one test database, with tables of the test's own (`TB_PM_*`,
dropped at the end):

| Step | What |
|---|---|
| `all` | `PUT .../publication/mode {"mode":"all"}`: a dry run changes nothing, the change runs the same number of statements, the mode is saved; a new table with a key and one without are published with no sync and their rows reach the replicas |
| `keyless` | `UPDATE` and `DELETE` of the table without a key: the replica goes on, `skipped_upddel_records` grows, the replica keeps the rows the master deleted |
| `skipoff` | `skip_upddel_without_pk = false` on a replica: alert `replica_keyless_not_skipped`; `true` again: the alert clears, rows arrive |
| `exclude` | a table the operator took out gets no rows in the mode `all`, and a sync keeps it out |
| `verify` | a verify over the published tables passes and leaves the table without a key out |
| `reinit` | a reinit keeps the publication and the mode |
| `keyed` | the table without a key leaves the publication; a new table is not published (alert `master_tables_unpublished`); one made with `ENABLE PUBLICATION` is; a sync publishes the late table and names it (`widened`, alert `publication_widened`) |
| `back` | `keyed` to `all`: the operator's list is kept, the replica generation is the same |
| `rule` | another test database with no saved mode: one an older node synced is `keyed`; after `INCLUDE ALL` it is `all`; the first sync saves the mode. Skipped when every database has a saved mode |
| `rcm` | the same call through RCM (dry run, `bad_mode`), and the mode in `GET /v1/databases` |

The step `keyed` sets `limits.publication_check_interval_sec` of the master
to 60 and restarts the node service, and puts the value back at the end.

```bash
python tb.py test pubmode [--db DB_ID] [--steps all,keyless,...] [--keep]
```

## replicakeep

hqcluster-node 2027.4.4, plan item N7. Per replica: `databases.recursive`
set to false through `PUT /v1/config` (a scansync runs), so the scan no
longer sees `<root>/<master>/`, where reinit put the copies. No copy goes
`ORPHANED`, a dry-run scan orphans nothing, a node restart keeps them all,
and the replicas still converge under load. `recursive` is set back at the
end.

## reinitroot

hqcluster-node 2027.4.4, plan item N1. On one Linux replica, with a folder
of the test's own under `/databases` (removed at the end; the replica's own
root is left alone): `GET /v1/permissions?root=` fails
`databases_root_exists` and names `POST /v1/databases/root/prepare` and the
`install -d` command; prepare creates the folder 2770 with group firebird
(the test bed's own install creates the replica's root, which is why a
missing one never showed here); a second call leaves it; a relative path is
400.

## restartwait

hqcluster-node 2027.4.4, plan item N2. A database of the test's own (subdir
`tbrw`, removed at the end) and one replica whose restart window is closed
(a one-minute window 12 hours away):

| Case | What |
|---|---|
| the restarting step waits | the reinit job is done, its `restarting` step is `waiting` with a detail, `restart.state` queued or window |
| the copy is PENDING_RESTART | the replica's record, conf axis |
| the operator's restart ends the wait | `POST /v1/firebird/restart` on the replica: conf `ACTIVE`, alert `restart_required_after_reinit` gone |
| no second restart | the window opens (`always`): no `reinit_restart` line in the node's log for 90 s |
| the copy matches | after a short load |

## Not ported yet

From `hqcluster-node/examples`, still to move here as test bed tests:

- transfer faults with a `-tags faultinject` master (`fault-transfer`);
- synthetic segment pushes (checksum, duplicate, gap) from
  `live-windows-pair/30-disasters.ps1` (sequence conflict, mailbox ceiling
  and free-space floor are in `states`);
- database file safety checks (`50-db-file-safety.ps1`, `dbfile-safety.py`).

## guidsigns

Node 2027.4.5 (protocol minor 11): the master as a replica knows it
(hqcluster-node `docs/replica-own-guid-plan.md` v3). Skipped on an older node.

| Check | What |
|---|---|
| setup | reinit of the first test database to the replica and a short load converge |
| fields | `GET /v1/databases/{id}/guid` on the replica: `master_guid` = the master's GUID, `master_guid_from` `conf` (4.0/5.0) or `header` (2.5/3.0), `control_guid` = `master_guid` (4.0/5.0), `source_node_id` = the master node, `source_db_id` = the record's id; the stats row carries the same |
| control | 4.0/5.0: the control file `{master GUID}` removed from the mailbox of a working replica under load raises `replica_control_missing` and the replica is `NEEDS_REINIT`. Firebird 5.0 resets the replication ("Database sequence has been changed from 0 to N") and deletes the next segments without applying them ("is scanned, deleting"): noted with the row comparison |
| restore | reinit: the alert goes; converge |

```bash
python tb.py test guidsigns [--db db1] [--replica replica1] [--seconds 30]
```

## tracegate

HQbird 3.0.15 aborts on the next segment apply after a user trace session
appears on a replica (`docs/engine-bugs/hqbird30-replica-trace-abort.en.md`).
fbagent 2.59.0 does not start its trace tasks on an HQbird 3.0 instance with a
replica node. Skipped on any other engine.

| Check | What |
|---|---|
| agent | no `FBAgent-*` trace session on the replica (`fbtracemgr -list`); the master's sessions are noted |
| apply | under `--seconds` of load the replica converges, the server's PID stays, `firebird.log` gets no `terminated abnormally` |
| repro | `--repro`: a trace session started by hand (`hostctl trace --op start`) aborts the server on the next applied segment (PID changes or the log line); the session is stopped and the replica converges |

```bash
python tb.py test tracegate [--replica replica1] [--seconds 60] [--repro]
```

## replconfchain

The replconf chain of HQbird 2.5/3.0 as a customer gets it: goafts ->
fbagent -> node.json (hqcluster-node plans release-replconf-2027.4.3 Ш6 and
next-steps Н8). It runs on a stand that goafts manages:

```bash
python tb.py do create && python tb.py hosts prepare   # hosts with HQbird only
python tb.py goafts up        # agents enroll; goafts cluster; agents install node and RCM
python tb.py loadgen deploy --from local
python tb.py test replconfchain [--old-fbagent FILE] [--to-channel ops-test]
python tb.py goafts down --yes
```

The local config needs `goafts` (bootstrap `url`, `pin`, `admin`, `channel`)
and `goafts.cluster` (`cluster_id`, `replconf_valid_till`). Each host's
`node_id` is its member id, `paths.node` the member's folder
(`/opt/hqclusternode/master` or `.../replica`), `paths.rcm`
`/opt/hqbirdrcm`.

| Step | What |
|---|---|
| t1 install | node.json of each node came from the cluster (its node id, the cluster's `replconf_valid_till`). HQbird without a plugin (fbagent's installer, `goafts.installer_dir`): the node activated replconf itself through fbagent. HQbird's full installer (plugin and `replconf.properties` linked into `/opt/hqbird`): the node leaves that replconf alone, then the operator's `POST /v1/replconf/activate` goes through fbagent. Either way `active`, plugin version, `valid_till_source: config`; `plugins/`, `bin/`, the plugin and `replconf.properties` are root's and not writable by others; the RCM runs; one database replicates (`dbs prepare` when there is none, 30 s of load, rows match) |
| t3 date | the cluster's date + 91 days reaches node.json of every node and the node's file, Firebird keeps its PID; the date dropped from the cluster: node.json keeps it; yesterday's date: not written, the agent's log says `has already passed`; the date put back |
| t5 root | node stopped, its file removed, the Firebird root `root:root 0755`, node started: fbagent (2.59.0+) gives the root back to group firebird with `g+w` and the node writes its file, within `--root-minutes` (14) |
| t4 old agent | `--old-fbagent FILE` (an fbagent before 2.57.0, without `replconf_install`), self-update off: with the plugin and `replconf.properties` moved away, the node refuses - `activate_error` `fbagent_outdated`, or, in a goafts cluster where the old agent writes `replication_conf = <root>/replication.conf` into node.json, `config_backend_mismatch` (the note says which); nothing is written in `plugins/` or `bin/` (name, owner, mode, size, link target of each entry); with the agent back the node activates again |
| t2 update | `--to-channel CH`: the products' channel moved to CH on every host; the agents update node and RCM (the version of each node and the RCM binary change); replconf active again; rows match after a load |

t3-t5 are skipped on Firebird 4/5. `--steps t1,t3` runs a subset; `--host`
picks the host of t4/t5 (the first replica by default). An old fbagent for
t4: build its tag, e.g. `git archive v2.56.0` and `CGO_ENABLED=0 GOOS=linux
go build -trimpath -ldflags "-X fbagent/internal/buildinfo.Version=2.56.0"`.
For t2 publish newer node/RCM builds in a channel the stand does not use
(`cc2publish --channel ops-test`), and remove them after the run.

## Review 2026-10-22 scenarios

Thirteen tests check the fixes of the hqcluster-node / hqbirdrcm code review of
2026-10-22 (the finding ids are from `docs/review-2026-10-22/` in the node
repository). Each one is a plain `tb.py test <name>`; the host actions they
need live in the modules `91-journal`, `92-ident` and `93-stage1`
(`docs/modules.md`). `promote_mixed_platform` (a Linux RCM with a Windows
node) is not here: it needs a Windows pair.

| Test | Findings | What it proves |
|---|---|---|
| `restart_replay` | B-01, B-02, B-03, B-11 | replica node restarts under load (clean stop/start, kill -9, a stop with state.json unwritable) and one master restart: no state, conf or generation change, no NEEDS_REINIT; last_segment, last_received and the control-file sequence never go back; the ledger is monotonic; a clean stop rotates the journal to `.bak` (at most `journal_backups_keep`), a blocked stop keeps it; no request replay entry older than 24 h |
| `move_crash` | C-01 | a replica move killed at the journal witness or when the new file appears, and crafted crash states (backward: a partial `.hqc-move-tmp`; forward: the rename done, the mailbox left behind; opt-in conflict): the file exists once, no temp file is left, the record follows the file and is not ORPHANED, Firebird runs, the file attaches, no `db_file_missing` (except in the conflict case), a second move works |
| `logrotate_tail` | D-01 | replication.log rotated under the tail (the node's drain and copy-then-truncate, logrotate's rename and copytruncate) and drained while the node is stopped: injected probe and error blocks are read exactly once (`stats.received`, `apply_error` once with n=5), nothing is read again after a rotation or a restart; about 10 minutes |
| `reinit_stale_line` | D-02 | errors before a reinit, then constraint lines that name old segments while the copy is placed: the reinit clears `apply_error` and `replication_unrecoverable_error` and resets the counters, no NEEDS_REINIT; later old-segment lines below the limit change nothing |
| `dbid_collision` | E-01 | a second file with the same db_id (same name in another letter case, same folder): scansync lists it in `collisions[]`, the record keeps its tracked path, generation and GUID, replication.conf has no section for the copy, the alert `db_id_collision` names the copy, the same after a node restart; the copy removed: the record is unchanged (whether the alert is withdrawn is recorded as a note) |
| `bandwidth_burst0` | A-02, B-05, E-02, A-09 | `PUT /v1/limits/bandwidth` refuses bad values with 400 `bad_request` (limit 0 or negative, burst below the limit, a fraction, out of range, wrong type, no body, truncated JSON), burst 0 means the configured burst, a valid pair is in `/v1/config` and `/v1/stats` and survives a node restart; wrong-type and truncated bodies give 400 `bad_json` on scansync, shipping/resume and config; a 1 MiB/s limit still converges |
| `csrf` | G-01, G-02, G-12 (RCM) | a web login with no same-origin evidence or cross-site is 403; a session POST with a foreign `Origin`, `Sec-Fetch-Site: cross-site` or no headers is 403 `csrf`, a non-JSON body is 415, same-origin JSON reaches the route; a session GET with a foreign Origin works; Digest requests need no Origin; `X-Frame-Options: DENY` and `frame-ancestors 'none'`; the login throttle covers Digest (10 failures, then 429) and never locks the real operator out |
| `receiveonly` | receive-only replica (node minor 36) | for every replica host with `receive_only: true`: `/v1/health` says the mode, node.json has no RCM url and no peer url; with the certificate of RCM every `GET` works and every write is 403 `receive_only`, the master's certificate is 403 `denied`; with the node's own certificate a write works and `POST /v1/peers/check` is 409 `receive_only`; the node log has `receive_only_refused`; RCM's node check says `receive_only` and the master, the node is online by polling only; RCM refuses a command, a config change, a Firebird restart and a promote with 409 `receive_only_node`, and a service with the node as a replica with 400 `invalid_service`; a reinit through RCM ends ok; after load the replica has the master's rows. The test does not touch the firewall of the host |
| `firstpassword` | first RCM password (RCM plan 2026-12-08) | a second RCM in a temporary folder on the RCM host (a new manual install; the RCM of the stand is not touched): the first start prints the default user with the password `<host name>password2027` and sets `must_change`; the login page shows the host name and not the password; the CLI has no default password (rc 2); Digest with the first password is 403 `password_change_required`; the browser login goes to `/account/password`; `hqbirdrcm passwd` sets a new password, Digest then works with it and not with the first one. SKIP on an RCM without `passwd` and on a Windows RCM host |
| `ghost_autoreinit` | F-01, F-03, F-05 (RCM) | `POST /v1/nodes/{id}/reinit` without a usable `db_id` is 400 (truncated JSON: `bad_json`); a reinit RCM started survives an RCM restart while the master node is unreachable (the job stays running, ends `ok`/`done`, the replica converges); with a Ghost tombstone and autoreinit on, RCM never starts a reinit for the Ghost's node after the master needs a reinit (new GUID); `--parts b,c,a` |
| `pubtables_utf8` | E-05 | quoted table names (Cyrillic, a space): publication sync keeps the exact names, rows reach every replica, one excluded stays unpublished (verify lists it as `not_published`), put back and the rows arrive |
| `peer_removed_retention` | B-07, B-16 | `DELETE /v1/peers/{id}`: the peer leaves the peer list and the config (`config_version` moves), its ledger row is gone, the journal has `delivery_remove_peer`, cleanup now deletes the aged segments only that peer lacked, no `retention_blocked_by_apply`; the peer put back has no row yet and cleanup keeps every segment of the next load until it applied them; the peer catches up (a reinit when a gap is reported) |
| `reinit_concurrent` | C-04 | `max_concurrent_reinits` 2 (and a 2 Mbps window): two reinits start at the same moment to two replicas (two databases, then crossed); each job is `done` with the right `peer_id`, the target replica's generation moves and the other one's does not, no `stale_generation`, each replica's `db-file-ops.jsonl` has `reinit_receive` only for its own database; converge; needs 2 databases and 2 replicas |
| `newguid_fail_repeat` | C-08 | an operator's `nbackup -L` lock with rows committed into the delta, then the node's new GUID (`force`): refused (409 `backup_lock`) and nothing lost, the delta kept; after `nbackup -N` the repeat gives a new GUID (header = record), no lock, no delta, rows kept, no `newguid_interrupted`; every replica reinits and converges; `--target auto|companion|master` |
| `firebirdlog_flood` | D-03 | 2000 error entries appended to the master's firebird.log: within a minute exactly one `firebird_log_error` alert with the count and the last line, at most 5 new alerts in all, standing alerts kept; after a node restart the old lines are not replayed; one fresh line raises the alert again; run on a node up for at least a minute |

```bash
python tb.py test restart_replay [--db all] [--replica R] [--restarts 2] [--no-kill] [--no-blocked-stop] [--no-master]
python tb.py test move_crash [--db db1] [--replica R] [--kill-at witness,file,now] [--crafted backward,forward,conflict]
python tb.py test logrotate_tail [--db db1] [--replica R] [--modes drain,truncate,rename,copytruncate] [--no-restart]
python tb.py test reinit_stale_line [--db db1] [--replica R] [--mode standard]
python tb.py test dbid_collision [--db D] [--load-seconds 45] [--no-restart]
python tb.py test bandwidth_burst0 [--valid 3,7] [--tight-mbps 1] [--no-restart]
python tb.py test csrf [--no-throttle]
python tb.py test receiveonly [--replicas R] [--minutes 2] [--no-reinit] [--no-load]
python tb.py test firstpassword [--port 17444] [--rcm-dir DIR]
python tb.py test ghost_autoreinit [--parts b,c,a] [--db D] [--replica R]
python tb.py test pubtables_utf8 [--db D] [--replicas R] [--rows 20]
python tb.py test peer_removed_retention [--peer R] [--load-seconds 45]
python tb.py test reinit_concurrent [--dbs db1,db2] [--rounds 2] [--limit 2] [--window-mbps 2]
python tb.py test newguid_fail_repeat [--target auto] [--rows 200]
python tb.py test firebirdlog_flood [--host H] [--lines 2000] [--no-restart]
```

## nogoafts

A cluster RCM serves without goafts (fbagent contract §7, user guide 1.3).
Make the stand first with `tb.py rcm up`: it stages the RCM build, runs
`fbagent --cluster-init` on the RCM host, imports the releases of
`rcmcluster.releases` (vendor-signed), joins the other agents with one join
token each, stores the members and links, and waits for every node. The
local config needs a `rcmcluster` section (`config/testbed.example.json`) and
`fbagent.mode install` on every host. Linux hosts only.

| Case | What it proves |
|---|---|
| `init` | RCM runs as `hqbirdrcm`; `rcm.json` is the agent's, 0640; `rcm-data` is `hqbirdrcm`'s; `cluster-init.json` and the CAs are there; the agent's cluster source is `rcm`; 7443 listens |
| `reinit` | `--cluster-init` again: same CA hash and URL, RCM still answers |
| `badhash` | `--cluster-join` with a wrong CA hash (scratch agent): refused, nothing written, the token stays unused |
| `reuse` | a scratch agent joins and is revoked; another scratch agent with the same token is refused with `token_used` |
| `readonly` | `PUT /v1/rcm/config`: 409 `rcm_config_read_only` |
| `unsigned` | `hqbirdrcm release import` of a file without a vendor signature: refused, not listed |
| `members` | every node runs the mirror's version, managed by its agent; the master's peers are the replicas; RCM lists every node |
| `status` | `hqbirdrcm cluster status` reports every member |
| `page` | Settings → Cluster answers 200 |
| `downgrade` | (`--downgrade-wait S`, 200 or more) an older signed hqbirdrcm in the mirror does not replace the running RCM |

```bash
python tb.py rcm up
python tb.py test nogoafts [--only init,members] [--downgrade-wait 220]
python tb.py rcm down --yes
```

## easyinstall

The easy install (hqcluster-node `docs/cluster-easy-install-plan.ru.md`,
user guide 1.3): the setup makes an RCM on every host and opens the agent's
pairing window (port 7450); the operator links the hosts from one RCM. Make
the stand first with `tb.py rcm up --easy`: on every host it stages the RCM
build and the signed hqclusternode of `rcmcluster.releases`, runs
`fbagent --cluster-init <host name>` and `fbagent --cluster-pairing on`;
then `hqbirdrcm cluster link -hosts <addresses> -master <master>` on the RCM
host. Start from `tb.py install --source local --components fbagent` on a
clean stand. Linux hosts only. `rcm up --easy --no-link` stops before the
link: the operator links the hosts in the RCM (Settings → Link hosts).

| Case | What it proves |
|---|---|
| `linked` | the link job ended `done`; every node runs as `<host>-<role>`, managed by its agent; RCM lists every member; every agent's cluster source is `rcm` with the linking RCM's URL |
| `rcmoff` | the RCM of every other host is stopped and disabled, its own empty cluster is in `cluster/left/`; the linking RCM runs and is enabled |
| `port` | no host listens on 7450 after the link |
| `mirror` | the RCM host put the signed hqclusternode in `import/`; the mirror lists it; the nodes run that version |
| `again` | a host in the cluster opens its window again: the port stays closed, or the invitation is 409 `agent_in_cluster` |
| `seats` | (`--spare HOST`) a probe of the cluster hosts and one more free host: `seats_exceeded` |
| `allow` | (`--spare HOST`) `--rcm-allow` names another RCM: an invitation from this RCM is 403 `rcm_not_allowed` |
| `window` | (`--spare HOST`) `--cluster-pairing off`: the port closes |

`--spare` is a config host outside master and replicas with a test bed
fbagent; the test sets it up as the setup does and leaves it free.

```bash
python tb.py rcm up --easy
python tb.py test easyinstall [--only linked,rcmoff] [--spare ubuntu4]
python tb.py rcm down --yes
```

## switchover

The cluster switchover API (hqcluster-node `docs/cluster-switchover-api-plan.ru.md`,
stages 1-5): switchover, failover and automatic failover of an RCM service.
Make the stand with `tb.py rcm up` and a service of two hosts whose routers
(HAProxy) run on the hosts; fb-loadgen on `--load-host` (default the RCM
host). The load runs through the router of the load host for the whole test
(`50-load --dsn`). Linux hosts only.

| Case | What it proves |
|---|---|
| `switch` | `--rounds` switchovers back and forth: each ends `ok` at the next epoch with the quiesce step done; the old master is the replica again; every router routes to the new master at that epoch; the new master takes out of the publication the tables the old one did, no more (skipped for HQbird 2.5/3.0); the load commits again. At the end no new `ORPHANED` replica record is on the service's nodes (the rejoin forgets the donor's). RCM's database list is a poll snapshot (`poll_interval_sec`, 30 s by default), so the check reads it again for up to 75 s before it fails; older ones are listed in the result (`forgetdatabase` removes them). The old master's record stays `ORPHANED`, at most one per master node: it carries the generation the next switchover back continues |
| `hung` | the master's Firebird process gets `SIGSTOP`: it takes TCP connections but answers nothing. RCM moves the service to `failed` within `--hung-wait` s (node protocol minor 22, alert `firebird_not_answering`); `SIGCONT`; `resume -check` passes, `resume` brings the service back to `ok` at the same epoch and master; the load commits again |
| `failover` | the master host is powered off (`hosts.<h>.power.off`; skipped without it): `failover -check` passes, the failover with `-accept-data-loss` ends `ok` at the next epoch, the load commits again; powered on (`power.on`), the old master is fenced (the fence is in the operation's warnings); rejoin. `--fence-mode shutdown` sets the policy for the case and checks that the old database was shut down before the fence. `--disable-table T` takes `T` out of the publication of the master first: the `tables` step takes it from the old master's last stats (node protocol minor 23) and `T` is out of the publication of the new master; the list is put back at the end. Choose a table the load does not write (`COUNTRY` in the employee database) |
| `rcmcut` | auto failover on; the RCM host loses the network to the service hosts for `--cut` s: no failover (only the RCM host's router misses the master) |
| `rcmrestart` | auto failover on; RCM restarts: no failover (RCM waits `failover_delay_sec` after its start) |
| `mastercut` | auto failover on; the master host loses the network to every other host: RCM fails over by itself, the rule turns itself off, `last_auto_failover` names the witnesses; the network comes back, the old master is fenced; rejoin |

Each case puts back what it changed: blocks removed, host powered on,
Firebird continued (`SIGCONT`), the whole policy and the publication list
restored. `mastercut` sets `min_interval_sec` to 60 while it
runs, so it can run again within the hour.

`power.off` and `power.on` are commands run on the operator machine, e.g. for
an LXD container `ssh <lxd-host> lxc stop <container> --force` and
`ssh <lxd-host> lxc start <container>`. They go in the local config only.

```bash
python tb.py rcm up
python tb.py test switchover [--only switch,mastercut] [--rounds 2] [--cut 150] [--no-load]
python tb.py test switchover --only hung,failover --fence-mode shutdown --disable-table COUNTRY
```

## reseat

The switchover keeps its replicas (hqcluster-node
`docs/switchover-keep-replicas-plan.ru.md`, stage 3). At a planned switchover
A -> B the third replica C is re-bound in place to B: RCM step
`reseat_replicas`, node `POST /v1/databases/{db_id}/reseat` (protocol minor
28). Make the stand with `tb.py rcm up --easy` on three hosts (a master and a
replica node on each, `<host>-master` and `<host>-replica`) and node and RCM
builds with the reseat. The service is one database at the same path on all
three hosts: the node makes db_id from the path, and the reseat needs C's
db_id to be B's. fb-loadgen on `--load-host` (default the RCM host) writes
straight to the master's Firebird and follows the master. Linux hosts only.

The test compares data with its own digest: row count and a sum of the hash of
every column, per table. Only tables with a unique key must be equal.

The load stops when the quiesce step of a switchover starts (without a router
it would attach again to the old master's file while the rejoin turns it into
a replica: `gfix -replica` fails with "object in use") and starts again on the
new master for `--load-sec` s. Before each switchover the test waits until
`switchover -check` passes. Its own reinits go through RCM (`hqbirdrcm
reinit`): a reinit made on the node directly leaves RCM's "turned to normal"
mark of a failed switchover, and the next switchover then skips
`turn_to_normal`. The whole operation document of each switchover is saved
next to `results.json` (`op-<case>.json`).

| Case | What it proves |
|---|---|
| `setup` | makes the service `--service` from db1 of `dbs prepare --count 1 --no-seed` (enrolled on the master node when the easy install left it no `databases.root`): the master node's `databases.root` on every replica node (RCM's `exclude_donor` needs it; the one on the master host leaves out the master's file, as after a promote), the same folders on the other hosts with the master's owner and mode, the links master -> replica between every two hosts, a reinit straight from the master node to the replica node of each at the service path (an RCM reinit puts a new replica under `{root}/{source node}/{rel}`), `services put` with the three members. Skipped when the service exists |
| `fullcopy` | `--copies` (6) full copies from the master to the two replicas in turn, under load (`--load-conns`, `--load-think`): the three files are equal. On HQbird 2.5 and 3.0 a node up to 2027.5.26 lost a row here with no error, when `nbackup -L` came between the journal write of a commit and its mark in the database. `locked_again` in the results is how many locks the node took again |
| `cycle` | `--rounds` (40) switchovers A->B->C->A under load. After each: the operation `ok` at the next epoch, step `reseat_replicas` done, C of class `ready` with the result `done`, no reinit of C in its node's file audit, C's control file names B's GUID; after `--load-sec` s of load on B and with the load stopped, the three files are equal and C applied segments of B's GUID from segment 1 (no "Required segment" in `replication.log`); C is not `NEEDS_REINIT` and has no `replication_guid_mismatch` alert. A Firebird restart the reseat asks for (audit reason `reinit_load_conf`) is not a reinit. A replica left `NEEDS_REINIT` gets a reinit from the master (row `repair`), so that the next round can switch to it |
| `behind` | the shipping A -> C is paused before the switchover (`/v1/shipping/pause`): C is behind at `apply`, class `behind`, the switchover `ok`, RCM reinits C after the operation (result `reinit`); files equal |
| `seg1` | segment 1 of B's GUID is deleted on B before it reaches C: B halts the pair with a gap (alert `sequence_gap`; a node from 2027.5.20 replaces it with `segment_unavailable` after a minute), C applies nothing of B's GUID and is never `IN_SYNC` with other data; the test reinits C (and A when A missed it too); files equal |
| `kill` | C's node is killed (`kill -9`, systemd starts it again) at each point of `--kill-points`: `witness` (witness written), `lock` (after `nbackup -L`), `fixup` (after `-F`), `fixed` (header checked), `control` (control file G2:0 written), `conf` (`source_guid` written). The switchover `ok`; RCM's repeat resumes by the witness and C ends re-bound with no reinit, or RCM falls back to a reinit and the node takes it (no `target_not_replica`); after `-F` only forward; files equal |
| `noagent` | fbagent on C is stopped: C is `ready` at `apply` (the apply step; the final document says `failed`), the reseat is refused with 409 `fbagent_required`, result `failed` with a warning on C; the switchover `ok`; fbagent started again; no silent divergence; a reinit brings C back. RCM's reinit right after the operation fails while fbagent is down |
| `nolink` | the link B -> C is taken out of the cluster (`cluster apply`): class `unknown` with a warning on C, C not bound in place; the switchover `ok`; the link back; no silent divergence; a reinit brings C back. RCM's reinit right after the operation may fail while the link is down |

The old master A is bound in place too (hqcluster-node
`docs/rebind-in-place-plan.ru.md`, node protocol minor 40, RCM step
`rejoin_reseat`). `cycle` checks it after each switchover: the same file
(inode), B's GUID in its control file, no reinit in its node's audit. At the
end the three files pass Firebird's online validation. Orphan back versions are
recorded (`orphan_backversions`) and do not fail it: Firebird leaves them under
write load without any node or replication, and a full copy carries them on.
A cycle with a second service on the hosts needs `--restart-third`: Firebird of
the third host also serves the master of the other service, and RCM restarts it
only with the operator's consent. The cases of A alone:

| Case | What it proves |
|---|---|
| `oldkill` | A's replica node is killed at each point of `--kill-points` while it binds A's file. HQbird 2.5 and 3.0 have one point more, `cleared`: name it in `--kill-points`. The switchover `ok`, A bound in place, files equal |
| `oldknock` | an application tries to connect to A and to commit a row, one try after another, from the quiesce on: no row is committed, A bound in place, files equal |
| `oldtrigger` | the database has an ON CONNECT trigger that writes a row when nbackup connects: the switchover writes no such row, files equal (needs a node that runs `nbackup -L -T`) |
| `oldsegments` | the next master still has the segments of its last time as the master (old GUID, higher numbers), and its node restarted while the file was a replica: the new segments reach both replicas at once, files equal. Needs some cycles before it |
| `othermaster` | a second service (`--second`) has its master on C's host. Without `-restart-third-firebird` C is bound in place and waits for a restart of Firebird on HQbird 2.5 and 3.0 (`waits_restart`); with it RCM restarts Firebird. Files of both services equal |
| `idle` | two switchovers one after another, nobody writes to the database between them; with `--second` the other service switches between them and restarts Firebird: both `ok`, nothing copied, files equal |
| `emptyarch` | the load stops, both replicas get a full copy, so the archive of the master is empty; then a switchover: `ok`, the old master bound in place, files equal |
| `enroll` | the operator enrolls the folder again on the master nodes of the replicas' hosts: the replicas are not taken as masters; after a full copy under load the files are equal |
| `oldnode` | the old master's host runs an older node (`hqclusternode.stable` beside the binary): RCM makes a full copy, files equal |
| `oldwritten` | somebody opens A after the quiesce and commits a row, `-rejoin-mode in_place_only`: refused with `written_after_s`, no copy; `rejoin -rejoin-mode reinit` copies; files equal |
| `oldnoagent` | fbagent on A is stopped after the quiesce, `in_place_only`: refused with `fbagent_required`, no copy; fbagent back, `rejoin -rejoin-mode in_place_only` goes on in place |
| `oldhang` | Firebird on A answers nobody after the quiesce (SIGSTOP; `gfix -shut full` leaves it so now and then), `in_place_only`: the node restarts it and goes on, A bound in place, files equal |
| `oldreinit` | `-rejoin-mode reinit`: A gets a full copy, nothing is bound in place |
| `oldrcm` | RCM is killed while `rejoin_reseat` runs: it goes on after its start, A bound in place |

`setup --service <second> --db db2 --paths-differ` makes the second service of
`othermaster`, with another folder on each host. The cases run on it too.

The test runs on HQbird 2.5 and 3.0 too. On 3.0 turn off the trace tasks of
fbagent on every host first: a trace session can stop a 3.0 replica.

In every negative case C must never be `IN_SYNC` under B's GUID with data other
than B's (C applied all it has and its data differ on two polls in a row).
When RCM does not bring C back within `--recover-wait` s, the case fails and
the test reinits C itself, so the next case starts from a working service.
In `noagent` and `nolink` C is left out of sync on purpose and RCM does not
retry its reinit after the operation (finishThirds, an open RCM item): a C
that does not come back by itself within 300 s is SKIP, not FAIL, and a failed
RCM reinit of C ends the wait at once.
The wait ends early when C is `NEEDS_REINIT` with no reinit from B for 180 s,
or when RCM's reinit of C is refused with `target_not_replica` (a reseat that
stopped after `gfix -replica none`); then the test replaces the file with the
node's own reinit (`overwrite_non_replica`). Each case puts back what it changed: shipping resumed, fbagent
started, the link back, the watch scripts on the hosts stopped.

```bash
python tb.py rcm up --easy
python tb.py dbs prepare --count 1 --no-seed
python tb.py test reseat --only setup --service st3
python tb.py test reseat --only cycle --rounds 40
python tb.py test reseat --only behind,seg1,kill,noagent,nolink [--third-wait 30] [--kill-points fixup,conf]
python tb.py test reseat --only oldkill,oldknock,oldwritten,oldnoagent,oldhang,oldreinit,oldrcm,oldtrigger,oldsegments
```

## forceenroll

hqcluster-node protocol minor 34 and RCM 2027.5.18 (hqcluster-node
`docs/takeover-force-enroll-plan.ru.md`): Force enroll, Force as new replica
and Reset journal, each through the RCM API as the pages send it. Needs RCM
on, a replica and `dbs prepare`. Linux hosts, any engine (2.5, 3.0, 4.0, 5.0).

| Step | What |
|---|---|
| master_force | `<db_root>/fe/<name>` on the master: a hand-written block (4/5: in `replication.conf` outside the node's section; 2.5/3.0: a record in the node's replconf file with a foreign DBRegID), rows, one archived segment deleted. The takeover candidate has `journal_gap`; the enroll dry run with `force_enroll_paths` gives the counts; the real run registers the database, the hand block is gone, the old journal is in `<db>.Replaced/force-*/`; Firebird restarts through the node |
| replica_force | on the replica, a copy of another GUID in replica mode with a hand-written replica block and three old mailbox files. The preview lists it; the apply without force is refused; with `force` it is taken over (`result.forced`), the mailbox is in quarantine; restart, reinit, rows match |
| reset_journal | the dry run gives the counts and moves nothing; the command `reset_journal` moves the journal to quarantine and sets a new `journal_reset_at`; after new rows the replica stops at `NEEDS_REINIT` or goes on with the master's rows (the reset keeps the header's sequence); reinit; new rows replicate |
| reset_lagging | the replica node is stopped, the master archives rows it cannot ship, the reset moves them to quarantine, the replica node starts again. Within 10 minutes RCM shows the replica row as Error with a detail that names a reinit (the master's pair is `GAP_HALTED`), and the master's `sequence_gap` alert names the journal reset; reinit; rows match |
| refusals | reset-journal on a replica node: 409 `not_master`. node.json without `firebird.fbagent_url`: the node does not start, the reset through RCM does not run, nothing moved; node.json is put back |

A second run on the same stand needs a new `--name` (the first database stays
registered).

```bash
python tb.py test forceenroll [--steps master_force,replica_force,reset_journal,refusals] [--name fe2.fdb]
```

## replicaroot

RCM 2027.5.18 and hqcluster-node protocol minor 35 (hqcluster3
`docs/RCM_UI_REPLICA_SCAN_ROOT_PLAN.ru.md`, section 7): the Scan button and
Change folder of a replica node, each through the RCM API as the pages send
it. Needs RCM on, one replica, `dbs prepare` with 2 databases. Linux,
Firebird 4.0 or 5.0. Run it on a stand of its own: after `move` the replica's
folder is a new one.

| Step | What |
|---|---|
| scan | Turn to normal for 2 replica databases; the Scan dry run lists both as `ORPHANED`; the scan runs; RCM lists them in Orphaned databases (kind `excluded`) and no replica row is `LAGGING`; after a Firebird restart `firebird.log` has no "Database is not in the replica mode"; Remove forgets both records and the files stay. A reinit (`overwrite_non_replica`) puts the second copy back; the first database keeps no copy |
| move | Change folder to a new empty folder: the preview keeps the live copy (`stay`), nothing goes `ORPHANED`; Apply without `ack` is 409 `ack_required`, with it the folder changes and the copy keeps its path; after a Firebird restart and load the rows match; a reinit of the database with no copy puts the copy in the new folder; a reinit of the copy that stays re-creates it in place (same record, next generation) |
| nested | a working database (no replica mode) in a folder inside the current one: the preview refuses `not_replica_files` with its path and warns `nested`; Apply is 409 `root_change_refused`; the folder stays. The database and its folder are removed |

```bash
python tb.py test replicaroot [--steps scan,move,nested] [--minutes 1]
```
