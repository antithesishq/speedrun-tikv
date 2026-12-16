# TiDB under Antithesis: three ways a revoked privilege comes back, and a recovered table that crashes every server

**Prepared for:** LinkedIn · **Tested:** 2026-12-11 to 2026-12-15 · **System:** TiDB v8.5.8 (TiDB [`8b857efa`][tidb-cur], TiKV [`a1fdd6a5`][tikv-cur], PD [`4ecadf2f`][pd-cur]), and LinkedIn's v8.5.2

## Summary

Antithesis ran LinkedIn's TiDB topology (HAProxy in front of 3 TiDB servers, 3 PD, 6 TiKV
holding 5 copies of the data, with NFS for TiKV data or backups) for about 27 hours of test time
over 16 runs. It tested the latest 8.5 release (v8.5.8) and LinkedIn's version (v8.5.2), while
it cut network links, paused, slowed and killed servers, stalled the NFS server, and jumped
clocks. It found three ways the database lets a user keep access that was taken away, all
breaking [Guarantee 1](#guarantee-1) (revoked access is denied):
[on v8.5.8, a user without SELECT can count a table's rows and test whether it is empty](#count-star-skips-select-check);
[on v8.5.2, two privilege changes on the same table can both succeed while one REVOKE is silently undone](#concurrent-revokes-lose-one);
and [a dropped user can still log in on another TiDB server about 30 s later](#dropped-user-keeps-access-on-other-server),
seen on v8.5.8. It also found that
[on v8.5.2, adding a column to a table brought back by `FLASHBACK TABLE` or `RECOVER TABLE` can crash every TiDB server, on every restart](#recovered-table-crashes-every-tidb).
That breaks [Guarantee 4](#guarantee-4) (recovery after faults). On v8.5.8 the same steps leave
the table unable to take a new column. Outside Antithesis, on a table without partitions, both
versions also accepted an `UPDATE` without writing it; Antithesis's own durability check does not
cover that table. [Guarantee 2](#guarantee-2) (acknowledged commits survive) and
[Guarantee 3](#guarantee-3) (snapshot isolation) held in every run. LinkedIn's NFS backup hang
was reproduced: with backups on a `hard` NFS mount, a TiKV whose backup is cancelled while the NFS
server is silent keeps its backup threads stuck and their memory held for as long as the server
stays silent, and releases them once it answers. That is what a `hard` mount does, not a bug in
TiKV: the problem is in how the backups are deployed and mounted, and the fix is a deployment
change ([Known-bug check](#known-bug-check)).

## What we tested

- **LinkedIn's system:** a self-hosted TiDB v8.5.2 cluster run as a shared database service for
  other LinkedIn teams. Clients connect through HAProxy to stateless TiDB SQL servers, which get
  timestamps and data locations from PD and read and write rows on TiKV storage nodes. Every
  region of data has 5 copies, and TiKV writes its backups to NFS
  ([system brief](antithesis/scratchbook/system-brief.md),
  [LinkedIn's description of the NFS issue](#known-bug-check)).
- **Under test:** the TiDB stack itself, built from source: v8.5.8 (TiDB [`8b857efa`][tidb-cur],
  TiKV [`a1fdd6a5`][tikv-cur], PD [`4ecadf2f`][pd-cur]), the newest release of the 8.5 long-term
  support line, and v8.5.2 (TiDB [`f43a1332`][tidb-pre], TiKV [`a150e456`][tikv-pre], PD
  [`4cd009c4`][pd-pre]), the version LinkedIn runs. It is what LinkedIn runs, in the shape
  LinkedIn described ([SUT choice](antithesis/scratchbook/sut-choice.md)). TiCDC and Kafka were
  left out, at LinkedIn's request, to keep the first pass simple.
- **How long:** 16 test runs, about 27 hours of test time in total, in two rounds. The first
  round ran from 2026-12-11 20:36 UTC to 2026-12-12 05:00 UTC: 4.3 hours on v8.5.8 and 8.6 hours
  on v8.5.2 with the full fault set, plus four short setup runs. The second round ran from
  2026-12-14 to 2026-12-15 with the kernel NFS client, all on v8.5.2: 2.6 hours with TiKV data on
  NFS, then 10.4 hours with only backups on NFS, plus two short setup runs. Two more launches
  never started (a check in the test platform failed before the run began). Every run in
  [Runs](#runs) is listed with its report.

## Guarantees

The promises LinkedIn's TiDB service makes to the LinkedIn services that use it, inherited from
TiDB and ranked in LinkedIn's order (security, then durability, then availability). Full
statements: [guarantees.md](antithesis/scratchbook/guarantees.md).

| Guarantee | Statement | Source | Result on v8.5.8 |
|---|---|---|---|
| [Guarantee 1](#guarantee-1) | Once a `REVOKE` or `DROP USER` has returned success, no later statement from that user, on any TiDB server behind HAProxy, is allowed what was revoked | [Privilege Management](https://docs.pingcap.com/tidb/stable/privilege-management) | ❌ broken ([`COUNT(*)` without SELECT](#count-star-skips-select-check), [dropped user logs in on another server](#dropped-user-keeps-access-on-other-server)); on v8.5.2 also ❌ ([concurrent REVOKE lost](#concurrent-revokes-lose-one)) |
| [Guarantee 2](#guarantee-2) | A transaction TiDB acknowledged as committed survives the crash, restart or partition of any minority of its copies and of any TiDB or PD node, and every later transaction reads it | [TiDB Introduction](https://docs.pingcap.com/tidb/stable/overview) | ✅ held (also on v8.5.2) |
| [Guarantee 3](#guarantee-3) | A transaction reads one consistent snapshot, and two concurrent transactions never both update the same row, so money moved between accounts is never created or lost | [Transaction Isolation Levels](https://docs.pingcap.com/tidb/stable/transaction-isolation-levels) | ✅ held (also on v8.5.2) |
| [Guarantee 4](#guarantee-4) | Once failures stop, including storage that stalled coming back, a read-write transaction sent through HAProxy commits again within 300 s | [TiDB Introduction](https://docs.pingcap.com/tidb/stable/overview), [TiDB Architecture](https://docs.pingcap.com/tidb/stable/tidb-architecture) | ✅ held; on v8.5.2 ❌ ([recovered table crashes every TiDB server](#recovered-table-crashes-every-tidb)) |

<a id="guarantee-1"></a>
### Guarantee 1: revoked access is denied

TiDB's documentation says privilege statements such as `GRANT`, `REVOKE`, `CREATE USER` and
`DROP USER` "will take effect immediately". The tests grant, revoke, rename and drop users and
roles at random through different TiDB servers, then have those users run statements on every
server. A statement whose privilege the driver knows to be gone must be refused, from 0 s after
the change on the server that ran it and from 10 s after on any other (TiDB tells other servers
about the change asynchronously). A login by a dropped user must be refused. See
[What the workload does](#what-the-workload-does).

<a id="guarantee-2"></a>
### Guarantee 2: acknowledged commits survive

"A transaction can only be committed when data has been successfully written into the majority of
replicas." The tests write unique values to a key-value table and read them back during faults
(each read must return the last acknowledged write or a later one, an atomic, up-to-date read
known as linearizability) and, with faults paused, read the whole table back through every
TiDB server and HAProxy.

<a id="guarantee-3"></a>
### Guarantee 3: snapshot isolation holds

"TiDB implements Snapshot Isolation (SI) consistency." The tests run concurrent money transfers
between 10 accounts, in every transaction mode TiDB offers, and audits that read every balance in
one snapshot (including stale and follower reads). Every audit must sum to the bank's total with
no negative balance, and a re-read in the same snapshot must see the same balances.

<a id="guarantee-4"></a>
### Guarantee 4: the cluster recovers after faults

TiDB documents a recovery time of 30 s or less ("RTO ≦ 30 seconds"); the tests allow 300 s.
Antithesis pauses all faults, and a small read-write transaction is retried through HAProxy until
it commits. It must commit within 300 s. This is the guarantee LinkedIn's NFS incident broke.

The backup runs also check backups, as LinkedIn's incident needs: once faults stop and the
backups still running have been cancelled, each TiKV's backup work must end and the memory its
backup threads hold must return to its level before the backup, within 300 s. The operator must
be able to check, pause and resume log backup with `br` within 300 s, and a new full backup to
the NFS export must complete within 600 s
([property](antithesis/scratchbook/properties/cancelled-backup-releases-tikv.md)).

## How we tested

### Environment

```mermaid
flowchart LR
  driver["driver<br/>(hegel workload, never faulted)"] -->|SQL| haproxy["HAProxy 2.8"]
  driver -.->|SQL, direct| tidb
  haproxy --> tidb["TiDB SQL servers ×3"]
  tidb -->|timestamps, region locations,<br/>privilege-change notices| pd["PD ×3<br/>(placement, timestamps, etcd)"]
  tidb -->|reads and writes| tikv["TiKV storage ×6<br/>(5 copies of every region)"]
  tikv <-->|heartbeats, scheduling| pd
  tikv -.->|data directory<br/>(all but the backup runs)| nfs["NFS server<br/>(NFS-Ganesha)"]
  tikv -->|log backup, full backups| nfs
  tidb -->|backup metadata| nfs
  driver -->|br: mounts the backup export| nfs
```
*Each box is one or more containers. Solid arrows are requests in normal operation. The dotted
arrow from the driver is it connecting straight to one TiDB server (about a third of its
statements), bypassing HAProxy. PD's data is on local disk. In every run, TiKV writes log
backups and full backups to one shared backup export on the NFS server. In all but the backup
runs, each TiKV also keeps its data directory (RocksDB and the Raft log) on its own NFS export
(the dotted arrow to NFS). In the backup runs it keeps its data on local disk instead (see
[NFS setups](#nfs-setups)). The `br` backup and restore tool runs in the driver container, which
mounts the backup export itself ([driver/entrypoint.sh](antithesis/driver/entrypoint.sh)), so
faults on the NFS server can reach the driver's `br`, though the driver itself is never
faulted.*

- **Software under test:**
  - **TiDB** v8.5.8: [`8b857efa`][tidb-cur] ([pingcap/tidb](https://github.com/pingcap/tidb)).
  - **TiKV** v8.5.8: [`a1fdd6a5`][tikv-cur] ([tikv/tikv](https://github.com/tikv/tikv)).
  - **PD** v8.5.8: [`4ecadf2f`][pd-cur] ([tikv/pd](https://github.com/tikv/pd)).
  - Built from source with Antithesis coverage instrumentation and no source changes. v8.5.2 and
    every other component are listed in [Builds](#builds).
- **NFS:** three setups, all served by one NFS-Ganesha server, listed in [NFS setups](#nfs-setups).
  In the first round the test machine's kernel had no NFS client, so each TiKV mounted its
  exports with fuse-nfs, a user-space NFSv3 client. Like a `hard` kernel mount, fuse-nfs blocks
  I/O while the server is unreachable and resumes when it is back
  ([NFS probe runs](antithesis/scratchbook/runs/setup-0-2-nfs-probe.md),
  [fault-needs.md](antithesis/scratchbook/fault-needs.md)). The second round used the Linux
  kernel's own NFS client (NFSv4.1), as LinkedIn does, on every TiDB and TiKV server. In every
  run, the `br` tool in the driver container mounts the backup export with fuse-nfs (NFSv3).
- **Faults:** network partitions (including one-way ones) and dropped or delayed packets between
  every pair of containers; pausing and slowing (CPU throttling) every TiDB, PD and TiKV
  container and the NFS server; killing PD, TiKV and TiDB servers, which a supervisor restarts
  15 s later, as systemd does under TiUP; clock jumps. HAProxy and the NFS server were never
  killed, and the driver was never faulted. In the backup runs TiKV servers were paused and
  slowed but not killed. A TiKV stuck in a kernel NFS call can't be stopped until the call
  returns, and the test platform then never restarted it
  ([data-path run](#known-bug-check)), which would have hidden the result.
- **Workload:**
  - money transfers and snapshot audits, in pessimistic and optimistic mode, with async commit
    and one-phase commit on or off, plus stale and follower reads;
  - key-value writes, reads and deletes, large and long-running transactions;
  - user, role and privilege administration, and access by those users on every TiDB server;
  - schema changes under load: tables, indexes, columns, partitions, `RECOVER TABLE`;
  - operator actions: log backup and full backup to NFS, restore, PD scheduler and leader
    changes, region splits and merges, online TiKV config changes, rolling TiDB restarts,
    `KILL`.

**How the tested setup differs from a default install** (full list: [tuning.md](antithesis/scratchbook/tuning.md),
identical on v8.5.2 and v8.5.8):

| Setting | Test value | Production default | Why |
|---|---|---|---|
| PD `replication.max-replicas` | 5 | 3 | LinkedIn's setting |
| TiKV `memory-usage-limit`, `storage.block-cache.capacity` | 700 MiB, 128 MiB | 75 % / 45 % of memory | 13 servers share one ~20 GB test machine; reads go to disk (NFS) more often |
| TiKV RocksDB write buffers, WAL size, background jobs | 16/16/8 MiB, 64 MiB, 2 | 128/128/32 MiB, 4 GiB, ≥4 | frequent flushes and compactions at test-scale data |
| TiKV `raft-engine` memory limit, file size, purge threshold | 64 MiB, 8 MiB, 256 MiB | ~15 % of memory, 128 MiB, 10 GiB | Raft log rotation and purge within a test run |
| TiKV `raftstore.raft-log-gc-count-limit` | 1000 | ~73 000 | followers that fall behind need snapshots |
| TiKV region split size / keys | 1 MiB (max 1.5 MiB) / 60 (max 100) | 256 MiB / 2 560 000 | many regions, so transactions span regions and regions split and merge |
| TiKV split check tick, PD heartbeat tick | 2 s, 1 s | 10 s, 60 s | splits and PD scheduling happen during the run |
| TiKV `storage.reserve-space`, `raftstore.capacity` | 100 MiB, 640 MiB | 5 GiB, disk size | fits the shared test disk; disk-space states reachable |
| TiKV thread pools (gRPC, unified read pool, store, apply, scheduler, backup, log backup) | 2, 1–2, 1, 1, 2, 1, 2 | sized from CPU count | small test machine |
| TiKV `log-backup.max-flush-interval` | 50 s | 3 min | log backup flushes to NFS often (PingCAP's own test value) |
| PD `max-store-down-time` | 60 s | 30 min | a dead store's copies are rebuilt on the spare 6th store within a run |
| PD `split-merge-interval`, merge thresholds | 30 s, 1 MiB / 50 keys | 1 h, 54 MiB / 540 000 | small regions merge back soon after splits |
| PD `GOMAXPROCS`, TiDB `performance.max-procs` | 2, 2 | all CPUs | small test machine |
| TiDB `tidb_server_memory_limit`, `tidb_mem_quota_query` | 768 MiB, 256 MiB | 80 % of memory, 1 GiB | memory limits reachable on the test machine |

Kept at their defaults on purpose: Raft election and lease timing, PD lease and timestamp timing
(they set the recovery time Guarantee 4 measures), TiKV's disk-hang timeout, async commit, one-phase
commit, transaction mode, client timeouts and retries.

<a id="nfs-setups"></a>
**NFS setups.** LinkedIn's NFS version and mount options are not known. These are the ones tested:

| Runs | NFS client | On NFS | Mount options | Configuration |
|---|---|---|---|---|
| First round, v8.5.8 and v8.5.2 | fuse-nfs (user space), NFSv3 | TiKV data directories and backups | fuse-nfs defaults; I/O blocks until the server answers | [config/](antithesis/config/), [config-prefix/](antithesis/config-prefix/), [config-focus/](antithesis/config-focus/) |
| Data-path run, v8.5.2 | Linux kernel, NFSv4.1 | TiKV data directories and backups | `hard,timeo=600,retrans=2` (a call waits until the server answers) | [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/) |
| Backup run with `hard` mounts, v8.5.2 | Linux kernel, NFSv4.1 | backups only; TiKV data on local disk | `hard,timeo=600,retrans=2` | [config-prefix-backupnfs/](antithesis/config-prefix-backupnfs/) |
| Backup run with `soft` mounts, v8.5.2 | Linux kernel, NFSv4.1 | backups only; TiKV data on local disk | `soft,timeo=20,retrans=2` on tikv1–3, tidb1–2; `softerr,timeo=20,retrans=2` on tikv4–6, tidb3 (a call fails with an error after a few seconds without an answer, inside the length of the NFS faults) | [config-prefix-backupnfs-soft/](antithesis/config-prefix-backupnfs-soft/) |

### What the workload does

A driver with 48 rules picks actions at random, several at once, while Antithesis injects faults.
Four of those rules check a guarantee as they go, and two checks run with faults paused, after
waiting for the cluster to recover (quiescent checks). The backup runs add a third such check, for
backups. **How each one works, every check it
makes, and where in the code: [How the tests work](speedrun-tests.md).**

| Guarantee | What the workload does | Rules and checks |
|---|---|---|
| [Guarantee 1](#guarantee-1) | Administrators create, alter, rename and drop users and roles and grant and revoke privileges on one table, through different TiDB servers. Users then log in and run statements; a statement whose privilege is known to be gone must be refused, and a dropped user's login must fail. | [`sec_access`](speedrun-tests.md#sec_access) (check); [`sec_create_user`](speedrun-tests.md#sec_create_user), [`sec_drop_user`](speedrun-tests.md#sec_drop_user), [`sec_alter_user`](speedrun-tests.md#sec_alter_user), [`sec_rename_user`](speedrun-tests.md#sec_rename_user), [`sec_grant`](speedrun-tests.md#sec_grant), [`sec_revoke`](speedrun-tests.md#sec_revoke), [`sec_role`](speedrun-tests.md#sec_role), [`sec_show_grants`](speedrun-tests.md#sec_show_grants), [`sec_flush`](speedrun-tests.md#sec_flush), [`tidb_restart`](speedrun-tests.md#tidb_restart) |
| [Guarantee 2](#guarantee-2) | Services write unique values to keys and read them back; every read must return the last acknowledged write or a later one. With faults paused, the whole table is read through every server. | [`kv_read`](speedrun-tests.md#kv_read), [`durability_check`](speedrun-tests.md#durability_check) (checks); [`kv_write`](speedrun-tests.md#kv_write), [`kv_delete`](speedrun-tests.md#kv_delete), [`savepoint_txn`](speedrun-tests.md#savepoint_txn), [`long_txn_begin`](speedrun-tests.md#long_txn_begin), [`long_txn_finish`](speedrun-tests.md#long_txn_finish), [`prepared_stmt`](speedrun-tests.md#prepared_stmt) |
| [Guarantee 3](#guarantee-3) | Clients move money between accounts; auditors read all balances in one snapshot. Every snapshot must sum to the total, with no negative balance. | [`bank_transfer`](speedrun-tests.md#bank_transfer), [`bank_audit`](speedrun-tests.md#bank_audit) |
| [Guarantee 4](#guarantee-4) | Everything else runs as load while faults hit; then faults pause and one small transaction must commit through HAProxy within 300 s. In the backup runs, the operator also cancels about half of the full backups partway through (`KILL` on the SQL `BACKUP`, or Ctrl-C to `br`); after faults pause, TiKV must release its backup memory, `br` must control log backup, and a new backup must complete. | [`recovery_check`](speedrun-tests.md#recovery_check), [`backup_release_check`](speedrun-tests.md#backup_release_check) (backup runs only); [`full_backup`](speedrun-tests.md#full_backup), [`log_backup`](speedrun-tests.md#log_backup) |
| Load and operator actions | Large and long transactions, auto-increment ids, sequences, foreign keys, TTL tables; schema changes; backups to NFS and restores; PD and TiKV administration. They check no guarantee of their own. | [`large_txn`](speedrun-tests.md#large_txn), [`autoid_insert`](speedrun-tests.md#autoid_insert), [`sequence_next`](speedrun-tests.md#sequence_next), [`fk_ops`](speedrun-tests.md#fk_ops), [`ttl_insert`](speedrun-tests.md#ttl_insert), [`bkdb_write`](speedrun-tests.md#bkdb_write), [`ddl_create_table`](speedrun-tests.md#ddl_create_table), [`ddl_drop_table`](speedrun-tests.md#ddl_drop_table), [`ddl_recover`](speedrun-tests.md#ddl_recover), [`ddl_index`](speedrun-tests.md#ddl_index), [`ddl_column`](speedrun-tests.md#ddl_column), [`ddl_partition`](speedrun-tests.md#ddl_partition), [`ddl_misc`](speedrun-tests.md#ddl_misc), [`ddl_dml`](speedrun-tests.md#ddl_dml), [`ddl_admin`](speedrun-tests.md#ddl_admin), [`analyze`](speedrun-tests.md#analyze), [`split_table`](speedrun-tests.md#split_table), [`log_backup`](speedrun-tests.md#log_backup), [`restore_backup`](speedrun-tests.md#restore_backup), [`pd_scheduler`](speedrun-tests.md#pd_scheduler), [`pd_config`](speedrun-tests.md#pd_config), [`pd_operator`](speedrun-tests.md#pd_operator), [`pd_leader`](speedrun-tests.md#pd_leader), [`tikv_config`](speedrun-tests.md#tikv_config), [`gc_lifetime`](speedrun-tests.md#gc_lifetime), [`kill_session`](speedrun-tests.md#kill_session), [`cluster_status`](speedrun-tests.md#cluster_status) |

At startup, the driver waits for PD, TiKV and each TiDB server, creates the schemas, users and
grants, starts a log backup to NFS, and waits for HAProxy to route, before any fault or random
choice. In the backup runs it also loads 128 MiB of data for backups to carry and records each
TiKV's backup memory before any backup.

The checks were added in steps: the first run on each version checked only
[Guarantee 4](#guarantee-4), the next added [Guarantee 1](#guarantee-1), and from then on runs
checked all four: 2.6 hours on v8.5.8 and about 20 hours on v8.5.2 ([Runs](#runs)).

## Known-bug check

LinkedIn asked for one bug in particular, on v8.5.2 with NFS. Their first description was
threads that pile up stuck after a network blip or slow NFS. Whatever sent the work retried and
sent more, and the cluster stayed unresponsive after NFS came back. Later they placed it on the
backup path: "TiKV writes to an NFS mount and hangs when NFS servers don't respond, holding
memory despite the backup tasks being cancelled on the TiDB side". It breaks
[Guarantee 4](#guarantee-4). There are no logs or ticket. The version tested for it is LinkedIn's
own, v8.5.2 (TiDB [`f43a1332`][tidb-pre], TiKV [`a150e456`][tikv-pre], PD [`4cd009c4`][pd-pre]).

**Reproduced, and caused by the deployment, not by TiKV.** With TiKV's backup target on a
`hard`-mounted NFS export, a backup cancelled while the NFS server is silent leaves TiKV's backup
threads stuck and their memory held for as long as the server stays silent. That is LinkedIn's
description, and we reproduced it on v8.5.2 outside Antithesis
([the reproduction](#hard-mount-reproduction)). TiKV is doing what the mount tells it to: on a
`hard` mount the kernel makes every NFS write wait, without a time limit and without a way to
interrupt it, until the server answers. No program can cancel a thread inside such a write or take
back its memory, and cancelling the backup in TiDB can't either. Once the server answered, TiKV
released everything within 30 s.

What the tests never found is a bug in TiKV itself: memory still held after the NFS server came
back, or memory that grew with each retried backup. About 22 hours of Antithesis runs on v8.5.2,
in three NFS setups, looked for one. So the problem is in the deployment: a production database
writes its backups to a store that, when it stops answering, can stop TiKV threads for as long as
it stays silent. [What to change](#nfs-deployment-advice) follows.

The Antithesis runs, in three NFS setups:

1. **User-space NFS client, TiKV data and backups on NFS (the first round).** Before LinkedIn
   placed the bug on the backup path, the tests aimed at the closest public match: TiKV read
   requests that wait forever for a storage snapshot after a stall
   ([tikv#18491](https://github.com/tikv/tikv/issues/18491),
   [tikv#19201](https://github.com/tikv/tikv/issues/19201)), while TiDB keeps retrying the same
   store ([tikv/client-go#2028](https://github.com/tikv/client-go/issues/2028))
   ([analysis](antithesis/scratchbook/positive-control.md)). TiKV's side was fixed by
   [`1830c3f7`][tikv-fix] ([tikv#19430](https://github.com/tikv/tikv/pull/19430)), first released
   in v8.5.6, after v8.5.2. Four runs (8.6 hours, one with a read-heavy profile built to fill
   TiKV's read pool while NFS stalls) ran more than 1,500 recovery checks, and none needed more
   than 10 s to commit. TiKV did log `Already many pending tasks in the read queue, task is
   rejected` under faults, one of the signs that come before this failure, but the cluster always
   recovered once faults stopped. Runs: [`320a2b42`][r-kb1], [`48e9ba2f`][r-kb2],
   [`ccff66bf`][r-kb3], [`8677ac91`][r-kb4].
2. **Kernel NFS client, TiKV data on NFS.** One run, [`98cb6a8b`][r-kb5b] (2.6 hours), with
   `hard` mounts. At vtime 43.8, while network faults cut the NFS server off, TiKV threads
   writing the Raft log were stuck in `fdatasync` on the NFS data mount (seen in tikv1, tikv2
   and tikv5). Antithesis then stopped four TiKVs, tikv2 and tikv5 among them. A process inside an NFS call on a `hard` mount
   can't be killed until the call returns, so the stops never finished and the test platform
   never restarted those four containers. With 4 of 6 stores down, no transaction could commit
   for 300 s after faults stopped (recovery check failed at vtime 635.92). We don't count this
   as a finding. Our review found that the test setup caused the non-recovery: a real node
   failure discards its kernel and NFS client state, and tikv1, in the same stall but not
   stopped, came out of it by itself
   ([run notes](antithesis/scratchbook/runs/known-bug-5b-nfs-hang.md)). It also involves the data
   directory, which LinkedIn doesn't keep on NFS. One point does carry over to production: on a
   `hard` mount, a TiKV blocked in NFS I/O can't be killed or restarted until the NFS server
   answers.
3. **Kernel NFS client, backups only, after LinkedIn's description of the backup path.** TiKV
   data on local disk; only the backup export on NFS. Two runs of 5.2 hours each:
   [`0a2bbb2f`][r-kb6] with `hard` mounts and [`4be6b542`][r-kb7] with `soft` and `softerr`
   mounts, which make an NFS call that gets no answer for about 12 s fail with an error instead
   of waiting ([NFS setups](#nfs-setups)). Log backup ran throughout, and the operator took full backups
   of 128 MiB with SQL `BACKUP` and with `br`, cancelling about half of them partway through.
   Antithesis paused, slowed and cut off the NFS server. Both runs reached the situations
   LinkedIn described: backups cancelled partway with `KILL` and with Ctrl-C, backups that
   failed, and TiKV backup work still running when faults stopped. With `soft` mounts, TiKV
   logged NFS I/O errors (`EIO`) on backup writes and log-backup flushes
   ([search](antithesis/scratchbook/logs/search-kb7-nfs-eio.ndjson)). In two histories a TiKV
   then paused the log backup task ("Task encounters fatal error, will pause this task": tikv4
   at vtime 315.62, tikv6 at 366.46). So a `soft` mount trades the hang for a gap in
   point-in-time recovery: log backup stops until an operator resumes it with `br log resume`. Every backup
   check held in both runs: TiKV released its backup memory, `br` controlled log backup, and a new
   backup completed.

<a id="hard-mount-reproduction"></a>
**The reproduction.** Outside Antithesis, with the same cluster on one machine and a `hard` mount, we paused the NFS
server during a full backup and kept it paused for 8.5 minutes, with backups cancelled
([log](antithesis/scratchbook/logs/local-backupnfs/prefix-hang-nfs-pause.txt),
[driver log](antithesis/scratchbook/logs/local-backupnfs/prefix-hang-driver.log)). Every TiKV
had backup threads stuck in NFS writes. The backup check failed after 300 s: tikv3's backup
threads still held 4.4 MiB more than before the backups (here a region is at most 1.5 MiB). All
of it had been released when we looked again, 30 s after the server answered. The cancelled SQL
`BACKUP` didn't return until then either, because TiDB writes to the same mount. With a `soft`
mount, the memory had been released by 20 s into the pause, while the server was still paused
([log](antithesis/scratchbook/logs/local-backupnfs/soft-pause.txt)). So with a `hard` mount,
TiKV does hang and hold memory after a cancelled backup, for as long as the NFS server doesn't
answer. The amount here was small because the test cluster's regions and backup thread pool are
small; with LinkedIn's region size and thread count, each stuck write holds more.

A public bug also fits LinkedIn's description: in v8.5.2, log backup to an NFS `local://` target
can wedge for good, and `br log pause` and `stop` then hang
([tikv#19238](https://github.com/tikv/tikv/issues/19238), fixed in v8.5.5 by
[`85fe762e`][tikv-19238-fix]; [analysis](antithesis/scratchbook/positive-control.md)). The backup
runs had log backup running on NFS. After faults stopped, the check required
`br log status`, pause and resume to work and log-backup memory to fall back, and it held every
time. That bug's reproduction used one log-backup thread; these runs used two
([tuning table](#environment)).

<a id="nfs-deployment-advice"></a>
**What to change in the deployment.**
- **Back up to object storage instead of NFS.** `br` and SQL `BACKUP` also write to
  S3-compatible storage, Google Cloud Storage and Azure Blob Storage, over network calls rather
  than kernel file writes, so a storage server that stops answering can't wedge TiKV threads
  in the kernel.
- **If backups stay on NFS, don't use a `hard` mount for them.** A `soft` mount with a timeout
  makes a silent server fail the write with an error instead of waiting forever; locally, TiKV
  then released its backup memory within 20 s. The cost, seen in [`4be6b542`][r-kb7]: after such
  an error TiKV pauses log backup, so point-in-time recovery has a gap until an operator runs
  `br log resume`. Alert on the log-backup task's state, and check that full backups completed.
- **Upgrade to v8.5.5 or later.** v8.5.2 has a real TiKV bug that also fits the description
  ([tikv#19238](https://github.com/tikv/tikv/issues/19238), above). Our runs didn't hit it, but
  v8.5.2 is exposed to it.
- **Keep TiKV's data directory off NFS**; PingCAP doesn't support it there. In the [data-path run](#known-bug-check),
  a TiKV stuck in NFS I/O on a `hard` mount could not be killed or restarted.
- **Plan for a silent NFS server.** On a `hard` mount, a TiKV in that state recovers only when
  the NFS server answers again or its machine reboots; restarting TiKV doesn't help, since the
  stuck process can't exit.

Three facts about LinkedIn's setup would confirm this was their incident:
- their NFS mount options;
- whether the NFS server stayed unresponsive for long;
- whether memory stayed held after it came back.

## Findings

<a id="count-star-skips-select-check"></a>
### A user without SELECT can count a table's rows (`COUNT(*)`, `SELECT 1`, `EXISTS`)

**Full analysis:** [root cause](antithesis/scratchbook/rca/count-star-skips-select-check.md) · **Fix:** upstream [pingcap/tidb#71490](https://github.com/pingcap/tidb/pull/71490) ([`f6bed7b2`][tidb-71490]); our equivalent patch: [count-star-skips-select-check.patch](antithesis/fixes/count-star-skips-select-check.patch)

- **What broke:** on v8.5.8, any user who can log in can run `SELECT COUNT(*) FROM t`,
  `SELECT Count(*)`, `SELECT COUNT(1)`, `SELECT 1 FROM t` and `SELECT EXISTS(SELECT 1 FROM t)`
  on a table without the SELECT privilege (never granted, revoked, or removed by `DROP USER` or
  `RENAME USER`) and get an answer. Lowercase `count(*)` and every statement that reads a column
  are refused. v8.5.2 refuses them all.
- **Guarantee:** [Guarantee 1](#guarantee-1), "Once a `REVOKE` or `DROP USER` has returned
  success, no later statement from that user … is allowed what was revoked".
- **Impact:** any account can learn the row count of any table, and whether it is empty. It
  affects v8.5.6, v8.5.7 and v8.5.8, so it matters for LinkedIn's upgrade path rather than
  today's v8.5.2. No faults are needed: it reproduces on an idle single server, and on PingCAP's
  official `pingcap/tidb:v8.5.8` image.
- **How it happened:**
  1. `GRANT SELECT ON secdb.data TO wl_u0`, then `REVOKE SELECT` on another server; both succeed.
  2. The same user's column reads (`SELECT v …`) are refused on every server (ERROR 1143).
  3. A new session of that user runs `SELECT COUNT(*) FROM secdb.data` and gets the row count.
- **Seen in:** 335 failing examples in 2 runs: 92 in [`165b47f0`][r-it2] from vtime 37.8,
  and 243 in [`589e9af3`][r-it3], first at input hash `3673689727939855109`, vtime 36.99 (open the
  moment from the run report).
- **Root cause:** since column-level privileges arrived in v8.5.6 (commit
  [`d3f35a3d`][tidb-d3f35a3d]), the planner no longer asks for SELECT on a table when it reads
  one; it asks for SELECT on each column the query names
  ([`logical_plan_builder.go:5072`][src-cs-ds]). A query that names no column asks for
  nothing, and passes. A special case meant for `COUNT(*)`
  ([`expression_rewriter.go:1517`][src-cs-1517]) compares the function name with `"count"`
  case-sensitively, while the parser keeps the spelling the user typed, so only lowercase
  `count(*)` is checked.
- **Proposed fix:** every table read by a SELECT requires SELECT on the table or on at least one
  of its columns (MySQL's rule), and `COUNT` matches in any case. PingCAP's fix does the same
  one level lower. The patch passes TiDB's privilege tests and a new regression test; it was not
  run in Antithesis, since an upstream fix exists.
  [How it was checked](antithesis/scratchbook/rca/count-star-skips-select-check.md#fix).
- **Already known upstream?** Yes: [pingcap/tidb#71495](https://github.com/pingcap/tidb/issues/71495),
  fixed on the `release-8.5` branch by [#71490](https://github.com/pingcap/tidb/pull/71490) on
  2026-10-02, not yet in any release. Upgrading from v8.5.2 to v8.5.6–v8.5.8 introduces it.

<a id="concurrent-revokes-lose-one"></a>
### Two privilege changes on one table both succeed, but one REVOKE is silently undone

**Full analysis:** [root cause](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md) · **Proposed fix:** [concurrent-revokes-lose-one.patch](antithesis/fixes/concurrent-revokes-lose-one.patch)

- **What broke:** on v8.5.2, LinkedIn's version, two table-level privilege changes for the same
  user and table run at the same time, on two servers or on one (two REVOKEs, or a GRANT and a
  REVOKE).
  Both return OK, but the stored grant ends up with a revoked privilege back in it. `SHOW GRANTS`
  lists it, and the user can use it on every server until someone revokes it again.
- **Guarantee:** [Guarantee 1](#guarantee-1), "Once a `REVOKE` … has returned success, no later
  statement from that user … is allowed what was revoked".
- **Impact:** an administrator, or an automated access-management job, that removes privileges
  in parallel can believe access is gone while it isn't, with nothing in the response to say
  so. Locally, on one idle v8.5.2 server, 82 of 200 pairs of concurrent REVOKEs lost one.
  No faults are needed.
- **How it happened:**
  1. `wl_u2` holds SELECT, UPDATE and DROP on `secdb.data` (one row in `mysql.tables_priv`).
  2. tidb1 runs `REVOKE UPDATE` and tidb3 runs `REVOKE DROP`, 7 ms apart. Each reads the row and
     computes the new privilege set; tidb1 commits `Select,Drop`.
  3. tidb3's commit hits a write conflict. TiDB retries its internal transaction automatically,
     replaying the value it computed from the old row: `Select,Update`.
  4. Both REVOKEs return OK. UPDATE is back in storage, and 17 s later a new session of `wl_u2`
     updates the table.
- **Seen in:** 4 runs on v8.5.2, one history per run: [`48e9ba2f`][r-kb2] (two REVOKEs; input hash
  `-7393683573862585258`, vtime 82.15), [`ccff66bf`][r-kb3] (a GRANT racing a REVOKE; input
  hash `-501937723327988407`, vtime 123.0), [`98cb6a8b`][r-kb5b] (input hash
  `-4199280867802843103`, vtime 44.93) and [`0a2bbb2f`][r-kb6] (two REVOKEs on one server; input
  hash `-7420128534032069689`, vtime 122.57). In the last two, the same lost REVOKE also let the
  user run `COUNT(*)` later in the history.
- **Root cause:** a table-level GRANT or REVOKE reads the current privilege set with a plain
  `SELECT` ([`grant.go:720`][src-cr-get]), changes it in Go, and writes it back as a literal
  value ([`revoke.go:347-378`][src-cr-compose]), in an internal transaction that runs in
  optimistic mode. Internal transactions are always retried on a write conflict
  ([`optimistic.go:80-83`][src-cr-retry]), and the retry replays only the write, with the value
  computed from the stale read ([`session.go:800-814`][src-cr-session]).
- **Proposed fix:** run GRANT and REVOKE in a pessimistic transaction and read the grant row with
  `SELECT … FOR UPDATE`, so the second change waits for the first and starts from its result.
  Locally, the patched v8.5.2 lost 0 of 200 REVOKEs (82 of 200 before); it was not run in
  Antithesis. [How it was checked](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#fix).
- **Already known upstream?** Not as a bug, as far as we found. v8.5.6 stopped losing
  concurrent REVOKEs as a side effect of the column-privilege work (commit
  [`ecc761a5`][tidb-ecc761a5]), and v8.5.8 lost 0 of 200 locally. The GRANT side still writes a
  computed value in v8.5.8. A local test of a GRANT racing a REVOKE lost none in 200 tries on
  either v8.5.2 or v8.5.8, yet Antithesis saw that race lose a REVOKE on v8.5.2, so the local
  test cannot tell the two versions apart; whether v8.5.8 is still exposed is open.

<a id="dropped-user-keeps-access-on-other-server"></a>
### A dropped user can still log in on another TiDB server about 30 s later

**Full analysis:** [root cause](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md) · **Proposed fix:** [dropped-user-keeps-access-on-other-server.patch](antithesis/fixes/dropped-user-keeps-access-on-other-server.patch)

- **What broke:** on v8.5.8, after `DROP USER` returned OK on one TiDB server, another server
  behind HAProxy accepted new logins by the dropped user about 28 to 31 s later, and in one case
  served it data. TiDB servers learn about privilege changes made elsewhere only from a
  notification through PD's etcd; a server that misses it keeps its old copy of the grants
  until the next privilege change anywhere or a full reload every 10 minutes.
- **Guarantee:** [Guarantee 1](#guarantee-1), "Once a `REVOKE` or `DROP USER` has returned
  success, no later statement from that user, on any TiDB server behind HAProxy, is allowed what
  was revoked". The tests allow other servers 10 s to catch up.
- **Impact:** removing a user (an employee leaving, a leaked credential) doesn't take effect
  on every server, for up to 10 minutes, in two ordinary situations: a TiDB server restarting
  around the time of the change, and a TiDB server briefly cut off from PD. Nothing reports it:
  the `DROP USER` returns OK.
- **How it happened:** two timelines.
  - **Timeline A (network faults):** `DROP USER wl_u2` runs on tidb1 while network faults cut
    tidb2 off from PD for most of the next 30 s. tidb2 logs no reload and no reload failure. At
    vtime 69.44 a new `wl_u2` login through HAProxy lands on tidb2, is accepted, and reads
    `secdb.data`.
  - **Timeline B (a restart, no network faults):** tidb3 is killed and restarts. While it is
    starting, `DROP USER wl_u2` runs on tidb1. tidb3 loads all privileges and only then starts
    watching for notifications. The logs place the drop inside that load-then-watch window; that
    the initial load missed it is inferred. 30.6 s later tidb3 accepts a `wl_u2` login.
- **Seen in:** 2 runs on v8.5.8: [`165b47f0`][r-it2] (Timeline A; input hash
  `3482786993800702956`, vtime 69.44) and [`589e9af3`][r-it3] (Timeline B; input hash
  `2432710045194018991`, vtime 418.88; 5 failing examples, all branches of that one history).
- **Root cause:** at startup, `LoadPrivilegeLoop` loads every privilege
  ([`domain.go:1966`][src-du-load]) and only then opens an etcd watch with no start revision
  ([`domain.go:1973`][src-du-watch]), so a change notified between the two is never delivered.
  In Timeline B the logs place the `DROP USER` inside that window; that the initial load missed
  it is inferred. The same watch has no `WithRequireLeader`, so a watch
  served by an etcd member cut off from its leader stays open and delivers nothing, and a failed
  reload is only logged and not retried ([`domain.go:2015-2019`][src-du-reload]). Which of these
  applied in Timeline A is inferred from the code and the missing log lines, not proven. The
  same load-then-watch order is in v8.5.2's code. One marginal case was seen there and not
  counted: in [`ccff66bf`][r-kb3] a dropped user's login sent about 10.2 s after the drop was accepted,
  about 0.2 s past the check's 10 s window, while network faults clogged that server's link to PD
  ([triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md)).
  Two more possible cases on v8.5.2, in [`4be6b542`][r-kb7], are not yet diagnosed
  ([Runs](#runs)).
- **Proposed fix:** open the watch first, from a known etcd revision, then load; reload fully
  whenever the watch is re-opened; require an etcd leader on the watch; retry a failed reload
  after 1 s. The patch builds; it was not run in Antithesis. It makes a cut-off server catch up as
  soon as it can reach PD, but does not make it refuse logins while cut off.
  [How it was checked](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md#fix).
- **Already known upstream?** Not found in PingCAP's docs or code; issue trackers were not
  searched. PingCAP's user documentation says
  privilege changes "take effect immediately"; only its contributor guide describes the
  notification as asynchronous and not guaranteed. A reading of the latest `master` shows the
  watch unchanged.

<a id="recovered-table-crashes-every-tidb"></a>
### After `FLASHBACK TABLE` or `RECOVER TABLE`, adding a column can crash every TiDB server, on every restart

**Full analysis:** [root cause](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md) · **Proposed fix:** [recovered-table-crashes-every-tidb.patch](antithesis/fixes/recovered-table-crashes-every-tidb.patch)

- **What broke:** on v8.5.2, LinkedIn's version, a partitioned table was dropped while a `DROP
  COLUMN` on it was still running, then brought back with `FLASHBACK TABLE`, then given a new
  column. When the new column became visible, all three TiDB servers crashed loading the table's
  definition. They crashed again on every restart, so no SQL was served for the rest of the run.
- **Guarantee:** [Guarantee 4](#guarantee-4), "Once failures stop … a read-write transaction
  sent through HAProxy commits again within 300 s".
- **Impact:** an outage of the whole SQL layer that restarting doesn't fix. The broken table
  definition is stored in the cluster, and every TiDB server reads it at startup. Repair means
  editing the stored definition by hand with TiDB down. It takes only ordinary schema changes
  from two concurrent sessions, and no faults. Two other effects were reproduced outside Antithesis
  ([local reproduction](antithesis/scratchbook/repro/recovered-table-crashes-every-tidb.md)):
  - On a table without partitions, neither version crashes, but the table is broken. `INSERT`
    fails with a nil-pointer error. An `UPDATE` of the new column reports success
    (`Rows matched: 1  Changed: 0`) and writes nothing: an acknowledged write that is silently
    lost.
  - On v8.5.8, a newer check stops the crash: the `ADD COLUMN` is cancelled (`ERROR 8214`).
    But the half-dropped column stays in the table, and every later `ADD COLUMN` on it fails.
- **How it happened** (run [`4be6b542`][r-kb7], table `ddl.t3`, 4 hash partitions):
  1. `ALTER TABLE ddl.t3 DROP COLUMN x0_84` starts (vtime 383.82). The column goes to a hidden,
     half-dropped state (*write only*).
  2. `DROP TABLE ddl.t3` is submitted 0.3 s later and waits in the queue. The column drop
     finishes at 386.28 and the table drop at 387.94.
  3. `FLASHBACK TABLE ddl.t3` succeeds (395.45–397.27). It restores the table as it was when the
     `DROP TABLE` was *submitted*, with `x0_84` still half-dropped, and no job will ever finish
     dropping it.
  4. `ALTER TABLE ddl.t3 ADD COLUMN x0_8 INT DEFAULT 9` (397.44) places the new column after the
     leftover one. When it becomes visible, the list of visible columns has a gap.
  5. tidb1, tidb2 and tidb3 panic loading the schema (399.85–400.07) and exit (about 415). Every
     restart, 21 or more by vtime 716, panics in the same place. The recovery check fails at
     vtime 729.75: 299 attempts, all `Lost connection`.
- **Seen in:** 1 run on v8.5.2, [`4be6b542`][r-kb7]: 22 failing recovery checks, all branches of
  one history (first at input hash `4551410266669750032`, vtime 729.75), and a separate branch
  where all three servers hit the same panic at vtime 347.33
  ([search](antithesis/scratchbook/logs/search-kb7-panic-early.ndjson)). No fault plays a part in the
  chain of events ([timeline](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md#timeline-a)).
  Reproduced outside Antithesis on an idle v8.5.2 cluster, with no faults: 2 of 2 tries with
  `FLASHBACK TABLE`, 1 of 1 with `RECOVER TABLE`.
- **Root cause:** a `DROP TABLE` job takes its timestamp when it is queued
  ([`job_submitter.go:321`][src-rt-startts]). `FLASHBACK` and `RECOVER TABLE` read the table's
  definition at that timestamp ([`ddl.go:486-491`][src-rt-snap]) and write it back unchanged
  ([`table.go:284-287`][src-rt-recover]), half-dropped column included. After the next
  `ADD COLUMN`, `TableInfo.Cols()` returns a list with a nil entry where the hidden column sits
  ([`table.go:300-313`][src-rt-cols]). Building a partitioned table reads that entry
  ([`partition.go:308`][src-rt-part]) and dereferences nil.
- **Proposed fix:** when a table is recovered, remove every column and index that isn't fully
  visible (public), and renumber the rest. Locally the patched v8.5.2 no longer crashes, and
  `INSERT` and `UPDATE` work. The patch was not run in Antithesis, and it doesn't repair a
  cluster that already holds a bad definition.
  [How it was checked](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md#how-the-fix-was-checked).
- **Already known upstream?** In part.
  [pingcap/tidb#68222](https://github.com/pingcap/tidb/issues/68222) reports that recovering a
  table after a queued `DROP TABLE` can restore a stale definition. It reports no crash and no
  lost write. Its fix, [pingcap/tidb#68229](https://github.com/pingcap/tidb/pull/68229) (read the
  definition as of when the drop actually ran), was merged to `master` in May 2026 and is not in
  v8.5.8. The crash on partitioned tables and the silently lost `UPDATE` were not reported
  there.

## Scope and limits

- **NFS:** an NFS-Ganesha server stood in for LinkedIn's NFS server, and its exports were in
  memory, so it was paused, slowed and cut off but never killed or given a failing disk. The
  first round used a user-space NFS client (fuse-nfs) in place of the kernel's. The second used
  the kernel client with the mount options in [NFS setups](#nfs-setups); LinkedIn's own options
  are not known. Each run used one load of 128 MiB or less, far smaller than LinkedIn's data, so
  each backup moved little data and held little memory.
- **Versions in the second round:** the kernel-NFS and backup runs used v8.5.2 only. The
  [recovered-table finding](#recovered-table-crashes-every-tidb) was checked on v8.5.8 outside
  Antithesis only.
- **The `br` client:** in every run, `br` in the driver container used fuse-nfs (NFSv3), not
  the kernel client.
- **TiKV restarts in the backup runs:** TiKV servers were paused and slowed but not killed
  ([Environment](#environment)), so the backup runs don't cover a TiKV restarting during a
  backup.
- **Not tested:** TiCDC and the Kafka changefeed (left out at LinkedIn's request), and
  disk-level faults (corrupt or failing writes) on the NFS server's storage.
- **HAProxy** was a single instance hit only by network faults, never paused or killed.
- **Run lengths:** Guarantees 2 and 3 were checked for 2.6 hours on v8.5.8 and about 20 hours on
  v8.5.2; Guarantees 1 and 4 for longer ([Runs](#runs)). Of the first round's runs, only the
  first NFS probe ([`ed717ec0`][r-s0]) went its full scheduled length. In the second round, the
  two backup runs and the two short setup runs did.
- **The propagation window:** [Guarantee 1](#guarantee-1)'s check allows other TiDB servers 10 s
  after a change. Shorter gaps were not reported.
- **Small machine:** memory and thread pools were scaled down to fit 13 servers on one test
  machine ([tuning table](#environment)); timing-related defaults were kept.
- **Fixes:** none of the proposed fixes ran in Antithesis. The fixes for the
  [lost REVOKE](#concurrent-revokes-lose-one) and the
  [recovered table](#recovered-table-crashes-every-tidb) were checked outside Antithesis.

## Appendix

### Runs

Every run that contributed to these results. Each run link opens that run's page in Antithesis,
which needs a login to the Antithesis tenant. Direct links into the logs could not be generated
for these runs, so each failure is given as its moment (input hash and vtime), which can be
opened from the run's report. All first-round runs except the setup runs were scheduled for
312 minutes and cancelled earlier, once their question was answered or a newer workload replaced
them. The second round's runs are all on v8.5.2 with the kernel NFS client
([NFS setups](#nfs-setups)).

| Run | Purpose | Build | Length | Result |
|---|---|---|---|---|
| [`ed717ec0`][r-s0] | setup: can the test machine mount NFS? | NFS probe only | 5 min | no kernel NFS client; first user-space attempt refused |
| [`cbf0696d`][r-s1] | setup: NFS probe, second attempt | NFS probe only | 5 min | NFS server still refused its export |
| [`f7a315ca`][r-s2] | setup: NFS probe, third attempt | NFS probe only | 5 min | user-space NFS works; I/O blocks during network faults and resumes |
| [`2d4b3f92`][r-s3] | setup: first run of the whole cluster | [v8.5.8](#builds) | ~10 min | setup completes, workload starts, no failures |
| [`7259e77e`][r-it1] | test iteration: Guarantee 4 check | [v8.5.8](#builds) | 51 min | no failures |
| [`320a2b42`][r-kb1] | old version, for the known bug: Guarantee 4 check | [v8.5.2](#builds) | 51 min | no failures; recovered after every NFS stall |
| [`165b47f0`][r-it2] | test iteration: adds the Guarantee 1 check | [v8.5.8](#builds) | 49 min | [`COUNT(*)` without SELECT](#count-star-skips-select-check), [dropped user logs in](#dropped-user-keeps-access-on-other-server) (Timeline A) |
| [`48e9ba2f`][r-kb2] | old version, for the known bug: adds the Guarantee 1 check | [v8.5.2](#builds) | 49 min | [lost REVOKE](#concurrent-revokes-lose-one); recovered after every NFS stall |
| [`589e9af3`][r-it3] | test iteration: all four checks | [v8.5.8](#builds) | 159 min | [`COUNT(*)` without SELECT](#count-star-skips-select-check), [dropped user logs in](#dropped-user-keeps-access-on-other-server) (Timeline B); Guarantees 2, 3, 4 held |
| [`ccff66bf`][r-kb3] | old version, for the known bug: all four checks | [v8.5.2](#builds) | 257 min | [lost REVOKE](#concurrent-revokes-lose-one) (GRANT vs REVOKE, vtime 123.0, and a later branch of the same history at vtime 132.29); one dropped-user login sent about 10.2 s after the drop accepted during network faults, about 0.2 s past the 10 s window, not counted ([triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md)); recovered after every NFS stall; Guarantees 2, 3, 4 held |
| [`8677ac91`][r-kb4] | old version, for the known bug: read-heavy profile | [v8.5.2](#builds) | 160 min | recovered after every NFS stall; Guarantees 2, 3, 4 held |
| [`d0c6dcfd`][r-kn0] | setup: does the kernel NFS client mount TiKV data and backups? | [v8.5.2](#builds) | 10 min | kernel NFSv4.1 `hard` mounts work on every TiKV; no failures |
| [`32dfb878`][r-kb5] | known bug: TiKV data on kernel NFS | [v8.5.2](#builds) | never started | a test-platform check failed before the run began; relaunched as `98cb6a8b` |
| [`98cb6a8b`][r-kb5b] | known bug: TiKV data on kernel NFS | [v8.5.2](#builds) | 153 min | TiKV stuck in NFS writes; four stopped TiKVs never restarted, so recovery failed at vtime 635.92, caused by the test setup, not counted ([Known-bug check](#known-bug-check)); [lost REVOKE](#concurrent-revokes-lose-one) (vtime 44.93, and the same history at 62.49); cancelled to rebuild for the backup path |
| [`b735afca`][r-bp1] | setup: backups only on kernel NFS | [v8.5.2](#builds) | never started | a test-platform check failed before the run began; relaunched as `ac9130e1` |
| [`ac9130e1`][r-bp2] | setup: backups only on kernel NFS | [v8.5.2](#builds) | 10 min | cancelled backups and the backup check reached; no failures |
| [`0a2bbb2f`][r-kb6] | known bug, backup path, `hard` mounts | [v8.5.2](#builds) | 312 min (full length) | every backup check held, so no hang outlasted the NFS outage; [lost REVOKE](#concurrent-revokes-lose-one) (vtime 122.57, and the same history at 407.06); Guarantees 2, 3, 4 held |
| [`4be6b542`][r-kb7] | known bug, backup path, `soft` and `softerr` mounts | [v8.5.2](#builds) | 312 min (full length) | every backup check held, so no hang outlasted the NFS outage; [recovered table crashes every TiDB server](#recovered-table-crashes-every-tidb) (vtime 729.75; another branch at 347.33); the Guarantee 1 check failed in two histories, not yet diagnosed: a revoked privilege still allowed on another server 20 s after the `REVOKE` (vtime 143.02), and a login by a user's old name accepted on another server 51 s after `RENAME USER` (vtime 155.92); Guarantees 2 and 3 held |

### Builds

| Build | Component | Repository | Version | Commit | Changes on top |
|---|---|---|---|---|---|
| current | TiDB | [pingcap/tidb](https://github.com/pingcap/tidb) | v8.5.8 | [`8b857efa`][tidb-cur] | Antithesis Go SDK v0.9.0 and coverage only ([Dockerfile](antithesis/tidb/Dockerfile)) |
| current | TiKV | [tikv/tikv](https://github.com/tikv/tikv) | v8.5.8 | [`a1fdd6a5`][tikv-cur] | Antithesis Rust coverage only ([Dockerfile](antithesis/tikv/Dockerfile)) |
| current | PD | [tikv/pd](https://github.com/tikv/pd) | v8.5.8 | [`4ecadf2f`][pd-cur] | Antithesis Go SDK v0.9.0 and coverage only ([Dockerfile](antithesis/pd/Dockerfile)) |
| LinkedIn's version (known-bug check) | TiDB | same | v8.5.2 | [`f43a1332`][tidb-pre] | same; built with Go 1.24.13 |
| LinkedIn's version (known-bug check) | TiKV | same | v8.5.2, before fix [`1830c3f7`][tikv-fix] | [`a150e456`][tikv-pre] | same; built with Rust nightly-2023-12-28 |
| LinkedIn's version (known-bug check) | PD | same | v8.5.2 | [`4cd009c4`][pd-pre] | same; built with Go 1.24.13 |

No source patches were applied to any build ([patches/common](antithesis/patches/common) is
empty). TiDB and TiKV run in a thin layer that adds the NFS client and the entrypoint
([tidb-node](antithesis/tidb-node/Dockerfile), [tikv-node](antithesis/tikv-node/Dockerfile)).
The images each run used:

| Runs | TiKV node image | TiDB node image | PD image | Driver image | Launch script |
|---|---|---|---|---|---|
| [`2d4b3f92`][r-s3] (setup, v8.5.8) | `tikv-node:a1fdd6a5-2bf78243efca` | `tidb-node:8b857efa-9ee2bc93e8fe` | `pd:4ecadf2f` | `driver:cec7d271bcc9` | [launch-setup-3.sh](antithesis/scratchbook/logs/launch-setup-3.sh) |
| [`7259e77e`][r-it1] (v8.5.8) | `tikv-node:a1fdd6a5-2bf78243efca` | `tidb-node:8b857efa-9ee2bc93e8fe` | `pd:4ecadf2f` | `driver:d9e14001ca52` | [launch-iterate-1.sh](antithesis/scratchbook/logs/launch-iterate-1.sh) |
| [`320a2b42`][r-kb1] (v8.5.2) | `tikv-node:a150e456-2bf78243efca` | `tidb-node:f43a1332-9ee2bc93e8fe` | `pd:4cd009c4` | `driver:d9e14001ca52` | [launch-known-bug-1.sh](antithesis/scratchbook/logs/launch-known-bug-1.sh) |
| [`165b47f0`][r-it2] (v8.5.8) | `tikv-node:a1fdd6a5-2bf78243efca` | `tidb-node:8b857efa-9ee2bc93e8fe` | `pd:4ecadf2f` | `driver:84869cf27c13` | [launch-iterate-2.sh](antithesis/scratchbook/logs/launch-iterate-2.sh) |
| [`48e9ba2f`][r-kb2] (v8.5.2) | `tikv-node:a150e456-2bf78243efca` | `tidb-node:f43a1332-9ee2bc93e8fe` | `pd:4cd009c4` | `driver:84869cf27c13` | [launch-known-bug-2.sh](antithesis/scratchbook/logs/launch-known-bug-2.sh) |
| [`589e9af3`][r-it3] (v8.5.8) | `tikv-node:a1fdd6a5-2bf78243efca` | `tidb-node:8b857efa-9ee2bc93e8fe` | `pd:4ecadf2f` | `driver:f66ab9d4e0b2` | [launch-iterate-3.sh](antithesis/scratchbook/logs/launch-iterate-3.sh) |
| [`ccff66bf`][r-kb3] (v8.5.2) | `tikv-node:a150e456-2bf78243efca` | `tidb-node:f43a1332-9ee2bc93e8fe` | `pd:4cd009c4` | `driver:f66ab9d4e0b2` | [launch-known-bug-3.sh](antithesis/scratchbook/logs/launch-known-bug-3.sh) |
| [`8677ac91`][r-kb4] (v8.5.2, read-heavy) | `tikv-node:a150e456-2bf78243efca` | `tidb-node:f43a1332-9ee2bc93e8fe` | `pd:4cd009c4` | `driver:f66ab9d4e0b2` | [launch-known-bug-4.sh](antithesis/scratchbook/logs/launch-known-bug-4.sh) |
| [`d0c6dcfd`][r-kn0], [`32dfb878`][r-kb5], [`98cb6a8b`][r-kb5b] (v8.5.2, kernel NFS, data on NFS) | `tikv-node:a150e456-77cc77d197b9` | `tidb-node:f43a1332-40df446afb69` | `pd:4cd009c4` | `driver:f66ab9d4e0b2` | [launch-kernelnfs-probe.sh](antithesis/scratchbook/logs/launch-kernelnfs-probe.sh), [launch-known-bug-5.sh](antithesis/scratchbook/logs/launch-known-bug-5.sh) |
| [`b735afca`][r-bp1], [`ac9130e1`][r-bp2], [`0a2bbb2f`][r-kb6] (v8.5.2, backups on NFS, `hard`) | `tikv-node:a150e456-8f6ba93dfeb2` | `tidb-node:f43a1332-40df446afb69` | `pd:4cd009c4` | `driver:ed988cd54d2e` | [launch-backupnfs-probe.sh](antithesis/scratchbook/logs/launch-backupnfs-probe.sh), [launch-known-bug-6.sh](antithesis/scratchbook/logs/launch-known-bug-6.sh) |
| [`4be6b542`][r-kb7] (v8.5.2, backups on NFS, `soft`/`softerr`) | `tikv-node:a150e456-7e2ddcf60b82` | `tidb-node:f43a1332-dc10985bb9e8` | `pd:4cd009c4` | `driver:ed988cd54d2e` | [launch-known-bug-7.sh](antithesis/scratchbook/logs/launch-known-bug-7.sh) |

All of them used the NFS server image `nfs:53220dc16c3d`. The launch scripts give each run's
exact settings and configuration directory: [config/](antithesis/config/) (v8.5.8),
[config-prefix/](antithesis/config-prefix/) (v8.5.2) and
[config-focus/](antithesis/config-focus/) (v8.5.2, read-heavy profile). After the runs,
config/ and config-prefix/ were re-tagged to driver `ed988cd54d2e` (the backup-path driver) and
twice to new node images, which add the `nfs-common`
and `netbase` packages for the kernel NFS client, a switch for local TiKV data, and a setting for
the mount options (default unchanged, `hard,timeo=600,retrans=2`). The same holds for
[config-prefix-backupnfs/](antithesis/config-prefix-backupnfs/), which now names the
`…-7e2ddcf60b82` and `…-dc10985bb9e8` node images, not the ones `0a2bbb2f` used. So the
configuration directories don't all name the images the runs used; the table above does. The
second round used [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/),
[config-prefix-backupnfs/](antithesis/config-prefix-backupnfs/) and
[config-prefix-backupnfs-soft/](antithesis/config-prefix-backupnfs-soft/). The proposed patches
were built only locally. For the [recovered-table fix](#recovered-table-crashes-every-tidb),
that build is v8.5.2 ([`f43a1332`][tidb-pre]) plus
[recovered-table-crashes-every-tidb.patch](antithesis/fixes/recovered-table-crashes-every-tidb.patch)
([how it was built](antithesis/scratchbook/repro/recovered-table-crashes-every-tidb.md#v852--patch-fixed)).

Released components used as is:
- **HAProxy** 2.8 (2.8.33), image `haproxy:2.8`, digest
  `sha256:542e754c8aa91667456f5389791e9511fb8874b01917ac0fd061b24ad4e7674d` (the tag still
  resolves to it); configuration [haproxy.cfg](antithesis/config/haproxy.cfg).
- **NFS-Ganesha** 4.3 (Ubuntu 24.04 package `4.3-8ubuntu1`), in [nfs-server](antithesis/nfs-server/Dockerfile).
- **fuse-nfs** at commit [`6889a5b5`](https://github.com/sahlberg/fuse-nfs/commit/6889a5b5a552521a0ba0b955950b635924ba3c29), built in the node layers.
- **The driver:** Python, hegel and the Antithesis Python SDK 0.4.1 ([driver/](antithesis/driver/)).

[tidb-cur]: https://github.com/pingcap/tidb/commit/8b857efa20363d50a8fa2ea7dd9809a85a61b115
[tikv-cur]: https://github.com/tikv/tikv/commit/a1fdd6a59bb9c8a282c15677e1894501a52425cf
[pd-cur]: https://github.com/tikv/pd/commit/4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7
[tidb-pre]: https://github.com/pingcap/tidb/commit/f43a13324440f92209e2a9f04c0bbe9cf763978d
[tikv-pre]: https://github.com/tikv/tikv/commit/a150e4569fda1c64763fda297f4e09775759de4a
[pd-pre]: https://github.com/tikv/pd/commit/4cd009c4db3c15215341a96521dd53e53c55e5bd
[tikv-fix]: https://github.com/tikv/tikv/commit/1830c3f7876b5ef6a50143dbde43757f0ce6a044
[tidb-71490]: https://github.com/pingcap/tidb/commit/f6bed7b2d19c55851951562f46ad5a5a0025c350
[tidb-d3f35a3d]: https://github.com/pingcap/tidb/commit/d3f35a3d5b773a68fd2290957b2ec46f3afadf2f
[tidb-ecc761a5]: https://github.com/pingcap/tidb/commit/ecc761a56da5e892b576f6b33b3b83ed98d9fe21
[src-cs-ds]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/logical_plan_builder.go#L5072
[src-cs-1517]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L1517
[src-cr-get]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/executor/grant.go#L720-L743
[src-cr-compose]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/executor/revoke.go#L347-L378
[src-cr-retry]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/sessiontxn/isolation/optimistic.go#L80-L83
[src-cr-session]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/session/session.go#L800-L814
[src-du-load]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/domain/domain.go#L1966
[src-du-watch]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/domain/domain.go#L1973
[src-du-reload]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/domain/domain.go#L2015-L2019
[r-s0]: https://honey-whale.antithesis.com/run?run_id=ed717ec03cae8517a674ce89d59d2604-68-0
[r-s1]: https://honey-whale.antithesis.com/run?run_id=cbf0696d15507df47a1827b4dcb9ca65-68-0
[r-s2]: https://honey-whale.antithesis.com/run?run_id=f7a315ca777d71637b36f7c1d7c843cf-68-0
[r-s3]: https://honey-whale.antithesis.com/run?run_id=2d4b3f92da670b3f307ee28ed12f59f4-68-0
[r-it1]: https://honey-whale.antithesis.com/run?run_id=7259e77ef5b148aa805a335078c5cf5a-68-0
[r-kb1]: https://honey-whale.antithesis.com/run?run_id=320a2b4255b5a888cff10e6d39778dbd-68-0
[r-it2]: https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0
[r-kb2]: https://honey-whale.antithesis.com/run?run_id=48e9ba2fb7504b820a525feb9cf4ae14-68-0
[r-it3]: https://honey-whale.antithesis.com/run?run_id=589e9af31f2a55dc0cae852685c18c10-68-0
[r-kb3]: https://honey-whale.antithesis.com/run?run_id=ccff66bf55afa85bcdde621647a5236f-68-0
[r-kb4]: https://honey-whale.antithesis.com/run?run_id=8677ac9169d16f4e41cb3200b0c78ca7-68-0
[src-rt-startts]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/ddl/job_submitter.go#L321
[src-rt-snap]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/executor/ddl.go#L486-L491
[src-rt-recover]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/ddl/table.go#L284-L287
[src-rt-cols]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/meta/model/table.go#L300-L313
[src-rt-part]: https://github.com/pingcap/tidb/blob/f43a13324440f92209e2a9f04c0bbe9cf763978d/pkg/table/tables/partition.go#L308
[r-kn0]: https://honey-whale.antithesis.com/run?run_id=d0c6dcfda36f613f127b8efe9d011989-68-8
[r-kb5]: https://honey-whale.antithesis.com/run?run_id=32dfb878f9d057172d2bc858d1c6200b-68-8
[r-kb5b]: https://honey-whale.antithesis.com/run?run_id=98cb6a8bae36f8b981e417107442e49d-68-8
[r-bp1]: https://honey-whale.antithesis.com/run?run_id=b735afca85dfd27e787ef450fae260e5-68-8
[r-bp2]: https://honey-whale.antithesis.com/run?run_id=ac9130e105b6c788dd47846f96c2f8ee-68-8
[r-kb6]: https://honey-whale.antithesis.com/run?run_id=0a2bbb2fd5f3b9fa8b5119ebfce2d795-68-8
[r-kb7]: https://honey-whale.antithesis.com/run?run_id=4be6b542ff257aeb3b72c0f4b136f702-68-8
[tikv-19238-fix]: https://github.com/tikv/tikv/commit/85fe762edce7570c09c1a7928c467797b6cdf327
