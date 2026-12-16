---
sut_path: [src/tidb, src/tikv, src/pd]
commit:
  tidb: 8b857efa20363d50a8fa2ea7dd9809a85a61b115
  tikv: a1fdd6a59bb9c8a282c15677e1894501a52425cf
  pd: 4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7
  client-go: c3b50791b9fb02f3a880508867d804a37da98e01
updated: 2026-12-11
external_references:
  - https://docs.pingcap.com/tidb/stable/privilege-management
  - https://docs.pingcap.com/tidb/stable/sql-statement-revoke-privileges
  - https://docs.pingcap.com/tidb/stable/overview
  - https://docs.pingcap.com/tidb/stable/tidb-architecture
  - https://docs.pingcap.com/tidb/stable/transaction-isolation-levels
  - https://docs.pingcap.com/tidb/stable/pessimistic-transaction
---

# Property catalog: LinkedIn TiDB

One entry per guarantee in [guarantees.md](guarantees.md), in rank order. Analysis:
[sut-analysis.md](sut-analysis.md). Tuning: [tuning.md](tuning.md).

<a id="revoked-access-denied"></a>
### revoked-access-denied — Revoked access is denied

| | |
|---|---|
| **Type** | Safety |
| **Property** | Once `REVOKE` or `DROP USER` has returned success, no later statement from that user, on any TiDB server, is allowed what was revoked. |
| **Invariant** | The driver revokes table-level privileges from, or drops, workload users through one TiDB server and records the acknowledgement. `Always`: a statement by that user, in a session that logged in after the ack, is refused (error 1142 / 1045 / 1044-class) — on the **issuing** server with no window (its cache is reloaded synchronously before success), on **other** servers once a 10 s propagation window has passed (etcd watch + full reload is designed to be asynchronous; see the [evidence](properties/revoked-access-denied.md)). `Always` because every checked statement must be refused. Each statement records the serving server (`@@hostname` or direct connection). |
| **Antithesis Angle** | Partitions between TiDB and PD/etcd during and after the revoke (notification put fails, watch stream breaks), TiKV unavailability while the receiving server reloads, TiDB restarts, concurrent GRANT/REVOKE from different servers (stale whole-cache overwrite), clock jumps. |
| **Why It Matters** | Security is LinkedIn's first priority: a service whose access was revoked but can still read or write is an access-control incident. The docs claim "take effect immediately" ([privilege management](https://docs.pingcap.com/tidb/stable/privilege-management)). |
| **Priority** | 1 (must-have) |
| **Status** | `implemented` |
| **Guarantee** | `guarantee-1` |

**Open Questions:**

- Whether a stale server after a *lost* notification (etcd put failed and only logged; reload failed and only logged), lasting up to the 10-minute periodic reload, is accepted design or a bug: the code makes it possible and the docs say "immediately". The check flags it; the false-positive review decides how to present it.
- Whether to also report propagation delay as a measured value (e.g. a `Sometimes` on "revoke observed on another server more than 10 s after ack") rather than only a pass/fail.
- `REVOKE ALL PRIVILEGES, GRANT OPTION` removes only global privileges in TiDB (MySQL: every level); the check follows TiDB's behaviour and doesn't flag it ([evidence](properties/revoked-access-denied.md#the-check-as-implemented)).
- Found locally (v8.5.8): `SELECT COUNT(*)` (upper case) and `SELECT 1 FROM t` need no privilege at all; checked under its own message ([evidence](properties/revoked-access-denied.md#finding-from-the-local-loop-column-less-select-bypasses-the-select-privilege-v858)).
- Sessions opened before a revoke aren't judged (new sessions only), though TiDB applies revokes to them too.

<a id="acked-commits-survive"></a>
### acked-commits-survive — Acknowledged commits survive

| | |
|---|---|
| **Type** | Safety |
| **Property** | A transaction TiDB acknowledged as committed survives the crash, restart or partition of a minority of its copies and of any TiDB or PD node, and every later transaction reads it. |
| **Invariant** | Write history in the driver (`driver/tidb_driver/kvhist.py`): every write/delete of `kv.kv` by kv_write, kv_delete, savepoint_txn, long transactions and prepared statements is an event with a unique value (`next_value`), its send sequence number and outcome (acked = OK on the autocommit statement or COMMIT; error, timeout or lost connection = maybe, allowed both ways; an UPDATE that matched no row = no effect). A read started at `rs` may return any write sent before it ended unless a write acked before `rs` was sent after it was acked (or, for a maybe write, more than 1800 s after it was sent). (1) Quiescent check (`driver/tidb_driver/durability.py`, hegel invariant with `pause_faults`, paced by `cooldowns.durability_check`): reads the whole table in one transaction through each of tidb1..3 directly and HAProxy, retrying each server ~1/s for up to 300 s (a server that never serves is skipped and named; Guarantee 4 covers availability); `Always` "every acknowledged write reads back at its last acknowledged value or a later one". (2) During normal operation, every point/batch get in `kv_read`: `Always` "a read that started after a write was acknowledged returned that write or a later one". `Always` because the property must hold at every read. Lead-ups: "durability check read back keys after a TiKV node had been restarted" (PD `start_ts` changed since the last check), "durability check ran while a TiKV store was not Up", "a kv write had an unknown outcome", "a point get returned the key's last acknowledged value". |
| **Antithesis Angle** | Kill/restart/partition of up to 2 TiKV of a region's 5 copies, region leader changes during prewrite/commit, PD leader failover (TSO), TiDB crash after async-commit ack (secondaries still locked), disk stalls and slow fsync on a minority, clock jumps, splits/merges at test scale. |
| **Why It Matters** | Durability is LinkedIn's second priority; losing acknowledged data is the classic database incident. Claim: "A transaction can only be committed when data has been successfully written into the majority of replicas" ([overview](https://docs.pingcap.com/tidb/stable/overview)). |
| **Priority** | 2 (must-have) |
| **Status** | `implemented` |
| **Guarantee** | `guarantee-2` |

**Open Questions:**

- Unknown-outcome writes stay possible for 1800 s even after a later acked write (late delivery); our choice, see the evidence file.

<a id="snapshot-isolation-holds"></a>
### snapshot-isolation-holds — Snapshot isolation holds

| | |
|---|---|
| **Type** | Safety |
| **Property** | A transaction reads one consistent snapshot of data committed before it began, and two concurrent transactions never both update the same row, so money moved between accounts is never created or lost. |
| **Invariant** | Bank workload: transfers read balances with `SELECT … FOR UPDATE` (or a conditional `UPDATE … WHERE balance >= x`) and move amounts; read-only transactions sum all balances with plain `SELECT` at their snapshot. `Always`: every snapshot sum equals the initial total (maybe-committed transfers preserve the total too), and no balance is negative. Optional second read inside the same read-only txn must return the same rows. `Always` because each snapshot read must be consistent. |
| **Antithesis Angle** | Leader changes and partitioned old leaders (9 s lease), region split/merge during 2PC, async-commit/1PC lock resolution, TSO across PD failover and clock jumps, TiDB crash mid-commit, write conflicts and deadlocks under pessimistic locking. |
| **Why It Matters** | A wrong answer served as right, silently. Claim: "TiDB implements Snapshot Isolation (SI) consistency" ([isolation levels](https://docs.pingcap.com/tidb/stable/transaction-isolation-levels)). |
| **Priority** | 3 (must-have) |
| **Status** | `implemented` |
| **Guarantee** | `guarantee-3` |

**Open Questions:**

- None.

<a id="recovers-after-faults"></a>
### recovers-after-faults — The cluster recovers after faults

| | |
|---|---|
| **Type** | Liveness |
| **Property** | Once failures stop, including storage that stalled coming back, a read-write transaction sent through HAProxy commits again within 300 s. |
| **Invariant** | Quiescent check (`driver/tidb_driver/recovery.py`, hegel invariant with `pause_faults`, paced by `cooldowns.recovery_check`): from the moment faults stop, the driver retries a small read-write transaction through HAProxy (fresh connection; INSERT a never-reused probe row into `probe.recovery`, read it back, COMMIT), 10 s client-side timeout per statement, ~1 s between attempts; timeouts count as not committed yet. `Always`: "transaction commits within 300 s after faults stop" (300 s is 10× the documented RTO ≤ 30 s and above TiDB's ~80 s single-statement backoff). Lead-up `Sometimes`: "recovery check needed more than one attempt", "recovery check started while a TiKV node was unreachable or busy". PD per-store state at start/end in the details, for diagnosis. |
| **Antithesis Angle** | NFS stalls/latency/partitions (TiKV data dirs, backup target) then heal; crashes and partitions of TiKV, PD leader, TiDB; slow-but-alive stores; correlated slowness of all stores on one NFS server (disables slow-store eviction); retry storms from clients and client-go backoff. |
| **Why It Matters** | Availability is LinkedIn's third priority, and LinkedIn runs TiDB as a shared service; a cluster that never recovers is an incident for every consumer. Claims: "RTO ≦ 30 seconds and RPO = 0" ([overview](https://docs.pingcap.com/tidb/stable/overview)); "automatic failover … transparent to applications" ([architecture](https://docs.pingcap.com/tidb/stable/tidb-architecture)). |
| **Priority** | 4 (must-have) |
| **Status** | `implemented` |
| **Guarantee** | `guarantee-4` |

**Open Questions:**

- Whether "faults stopped" covers a TiKV that exited (panic on I/O error, or fail-fast on a disk hang in v8.5.8) and must be restarted: Antithesis does not restart crashed containers by itself; the harness decides. Resolved for process exits: `config/supervise.sh` restarts tikv/tidb/pd 15 s after any exit (TiUP systemd stand-in), inside the window.

<a id="cancelled-backup-releases-tikv"></a>
### cancelled-backup-releases-tikv — A cancelled backup releases TiKV

| | |
|---|---|
| **Type** | Liveness |
| **Property** | Once failures stop and running backups are cancelled, every TiKV's backup work ends and its backup memory returns to its pre-backup level within 300 s, br can still drive log backup within 300 s, and a new full backup to the NFS export completes within 600 s. |
| **Invariant** | Quiescent check (`driver/tidb_driver/backup_release.py`, hegel invariant with `pause_faults`, paced by `cooldowns.backup_release_check`, runs only after a full backup started). Cancels the driver's running backups (KILL QUERY / SIGINT), runs `br log status` + pause/resume, scrapes every TiKV's status port: jemalloc per-thread alloc−dealloc of `bkwkr`+`backup-io` ≤ pre-backup reference + 1 MiB, log backup's `temp_file_memory_usage`+`heap_memory` ≤ baseline + 32 MiB; then SQL BACKUP through HAProxy. Three `Always`; lead-ups in `rules_ops.full_backup` (cancelled mid-flight per path, backup threads working at the cancel, backup memory rose) and in the check. Details: [properties/cancelled-backup-releases-tikv.md](properties/cancelled-backup-releases-tikv.md). |
| **Antithesis Angle** | NFS server paused/throttled/partitioned while TiKV writes backup SSTs to a hard NFS mount; backups cancelled on the TiDB side (KILL) or br interrupted; repeated cancelled backups; log backup flushing to the same export. |
| **Why It Matters** | LinkedIn's reported bug: "TiKV writes to an NFS mount and hangs when NFS servers don't respond, holding memory despite the backup tasks being cancelled on the TiDB side" ([inputs.md](inputs.md)). |
| **Priority** | 4 (must-have, known-bug hunt) |
| **Status** | `implemented` |
| **Guarantee** | `guarantee-4` |
