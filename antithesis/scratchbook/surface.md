---
sut_path: [src/tidb, src/tikv, src/pd]
commit:
  tidb: 8b857efa20363d50a8fa2ea7dd9809a85a61b115   # v8.5.8 (same surface checked at v8.5.2 f43a1332)
  tikv: a1fdd6a59bb9c8a282c15677e1894501a52425cf
  pd: 4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7
updated: 2026-12-11
---

# Surface map: what the workload must reach

The TiDB stack as LinkedIn runs it: clients speak the MySQL protocol to HAProxy (or straight to a
TiDB server); operators use SQL admin statements, `br`, and PD's HTTP API (what `pd-ctl` wraps).
TiKV and PD have no client-facing API of their own here: TiDB's embedded client-go is their only
client, so everything below enters through TiDB, `br` or PD's API.

Priority: **P1** = what real clients depend on most, covered deeply (many variants, high weight);
**P2** = regular operator actions, covered with cooldowns; **P3** = rarely used, covered lightly;
**out** = out of scope, with the reason. Driver rule names are in `code` (antithesis/driver/).
The deep areas follow guarantees.md: privileges, transactions, DDL, operator actions incl. backups.

## 1. Operations a client can send (MySQL protocol, TiDB SQL layer)

| Operation | Branches that matter (inputs that change the handler's path) | Pri | Rule / setup |
|---|---|---|---|
| Connect / authenticate | through HAProxy vs direct to a TiDB server; root vs workload user; user locked, dropped, wrong password; new connection vs pooled session | P1 | every rule (`pick_target`), `sec_access` (fresh vs pooled), `sec_alter_user` |
| Read-write transaction | `BEGIN` / `START TRANSACTION`; pessimistic (default) vs `BEGIN OPTIMISTIC`; `REPEATABLE-READ` vs `READ-COMMITTED`; `SELECT … FOR UPDATE` vs conditional `UPDATE`; `FOR UPDATE NOWAIT`; session `tidb_enable_async_commit` / `tidb_enable_1pc` on/off (1PC vs async commit vs classic 2PC); single-region vs multi-region keys; COMMIT vs ROLLBACK | P1 | `bank_transfer` (all of these as draws) |
| Autocommit DML | `INSERT`, `INSERT … ON DUPLICATE KEY UPDATE`, `REPLACE`, `UPDATE`, `DELETE`; single row vs multi-row batch; payload size small vs large | P1 | `kv_write`, `kv_delete` |
| Large transaction | hundreds of keys → past async-commit key limit → classic 2PC; many regions | P1 | `large_txn` |
| Savepoints | `SAVEPOINT`, `ROLLBACK TO SAVEPOINT`, `RELEASE SAVEPOINT` | P3 | `savepoint_txn` |
| Long-lived transaction | txn holding locks across other traffic, committed or rolled back later (lock TTL, lock resolution by others) | P1 | `long_txn_begin`, `long_txn_finish` (state across rules) |
| Point / batch reads | `WHERE pk = ?` (point get), `WHERE pk IN (…)` (batch point get), index lookup on secondary index | P1 | `kv_read` |
| Scans / coprocessor | range scan, `COUNT`/`SUM` aggregates pushed to TiKV, `ORDER BY … LIMIT`, join | P1 | `kv_read`, `bank_audit` |
| Snapshot read-only txn | `START TRANSACTION READ ONLY`, plain snapshot in a txn | P1 | `bank_audit` |
| Stale read | `AS OF TIMESTAMP NOW() - INTERVAL n SECOND`, `START TRANSACTION READ ONLY AS OF TIMESTAMP`, session `tidb_read_staleness` | P2 | `bank_audit`, `kv_read` |
| Follower / replica read | session `tidb_replica_read` = leader / follower / leader-and-follower / closest-replicas | P2 | `bank_audit`, `kv_read` |
| Prepared statements | `PREPARE` / `EXECUTE` / `DEALLOCATE` (plan cache) | P2 | `prepared_stmt` |
| Auto-increment / auto-random ids | `AUTO_INCREMENT` (id cache per TiDB server), `AUTO_RANDOM`, inserts through different servers | P2 | `autoid_insert` |
| Sequences | `NEXTVAL` / `LASTVAL` through different servers | P3 | `sequence_next` |
| Foreign keys | child insert with/without parent, `ON DELETE CASCADE` | P3 | `fk_ops` |
| TTL table | inserts into a table with `TTL … TTL_JOB_INTERVAL='1m'` (background TTL deletes) | P3 | setup + `ttl_insert` |
| Session kill | `KILL [QUERY] <id>` (global kill, any server) | P2 | `kill_session` |
| Session/global variables | `SET SESSION` per variant above; `SET GLOBAL tidb_gc_life_time` | P2 | inside rules; `gc_lifetime` |
| Information schema / status | `SHOW PROCESSLIST`, `INFORMATION_SCHEMA.CLUSTER_INFO`, `TIKV_STORE_STATUS`, `SHOW TABLE … REGIONS`, `ADMIN SHOW DDL JOBS` | P2 | `cluster_status`, `ddl_admin`, `pd_operator` (region lookup) |

## 2. Security: users, roles, privileges (P1, deep)

| Operation | Branches | Rule |
|---|---|---|
| `CREATE USER [IF NOT EXISTS]` | with password; `ACCOUNT LOCK` | `sec_create_user` |
| `DROP USER [IF EXISTS]` | user with live sessions (sessions are not killed) | `sec_drop_user` |
| `ALTER USER` | new password; `ACCOUNT LOCK` / `UNLOCK` | `sec_alter_user` |
| `RENAME USER` | | `sec_rename_user` |
| `GRANT` privileges | global `*.*`, database `db.*`, table `db.t`, column-level `SELECT(col)`; `WITH GRANT OPTION`; issued on HAProxy or on a chosen TiDB server | `sec_grant` |
| `REVOKE` privileges | same levels; `REVOKE ALL PRIVILEGES, GRANT OPTION` | `sec_revoke` |
| Roles | `CREATE ROLE`, `GRANT <priv> TO role`, `GRANT role TO user`, `SET DEFAULT ROLE`, `SET ROLE`, `REVOKE role`, `DROP ROLE` | `sec_role` |
| `SHOW GRANTS FOR` | on each server | `sec_show_grants` |
| `FLUSH PRIVILEGES` | | `sec_flush` |
| Access as a workload user | SELECT / INSERT / UPDATE / DELETE / CREATE on `secdb`, on a server other than the one that changed the privilege, fresh login vs existing session | `sec_access` |
| Privilege propagation (background) | etcd `/tidb/privilege` watch, full reload, 10-min periodic reload (sut-analysis.md "Privilege change and propagation") | reached by the rules above + faults |

## 3. DDL (P1 for online schema change, P2/P3 for the rest)

| Operation | Branches | Rule |
|---|---|---|
| `CREATE TABLE` / `DROP TABLE` | plain, `PARTITION BY RANGE / HASH / LIST`, clustered vs non-clustered PK | `ddl_create_table`, `ddl_drop_table` |
| `ADD INDEX` / `DROP INDEX` (online reorg, fast reorg default) | unique vs non-unique, while DML runs | `ddl_index` |
| `ADD COLUMN` / `DROP COLUMN` / `MODIFY COLUMN` (type change → reorg) | instant vs reorg path | `ddl_column` |
| `TRUNCATE TABLE`, `RENAME TABLE` | | `ddl_misc` |
| Partition maintenance | `ADD`, `DROP`, `TRUNCATE`, `REORGANIZE PARTITION` | `ddl_partition` |
| DML on tables under DDL | schema-changed errors (8028), retries | `ddl_dml` |
| `RECOVER TABLE` / `FLASHBACK TABLE … TO` | after `DROP TABLE`, within GC life time | `ddl_recover` |
| `CREATE/DROP VIEW`, `CREATE/DROP DATABASE` | | `ddl_misc` |
| `ADMIN SHOW DDL JOBS`, `ADMIN CANCEL DDL JOBS`, `ADMIN CHECK TABLE` | | `ddl_admin` |
| `ANALYZE TABLE` | | `analyze` |
| `SPLIT TABLE … BETWEEN … REGIONS` | pre-split | `split_table` |

## 4. Operator actions (P2, each its own rule with a cooldown)

| Action | API | Branches | Rule |
|---|---|---|---|
| Log backup (PITR) | `br log start / pause / resume / status / stop` to `local:///mnt/backup/log` (NFS) | started once at setup; then pause/resume/status; stop then restart rarely | setup + `log_backup` |
| Full backup | SQL `BACKUP DATABASE … TO 'local:///mnt/backup/full/<n>'` on a TiDB server, or `br backup db/full` from the driver | SQL vs CLI | `full_backup` |
| Restore | SQL `RESTORE DATABASE bkdb FROM …` after `DROP DATABASE bkdb` | | `restore_backup` |
| PD schedulers | `POST/DELETE /pd/api/v1/schedulers`: evict-leader (drain a store before maintenance), shuffle-leader, shuffle-region; pause/resume balance-region / balance-leader (`POST /schedulers/{name} {"delay"}`) | add vs remove vs pause | `pd_scheduler` |
| PD config | `POST /pd/api/v1/config` (leader/region schedule limits, merge thresholds) and back to the tuned values | | `pd_config` |
| Region operators | `POST /pd/api/v1/operators`: transfer-leader, scatter-region, split-region, merge-region | | `pd_operator` |
| PD leader | `POST /pd/api/v1/leader/resign`, `/leader/transfer/{name}` | | `pd_leader` |
| TiKV online config | SQL `SET CONFIG tikv '<key>' = <v>` (raftstore / gc / split keys) and back | | `tikv_config` |
| Rolling restart of a TiDB server | SQL `SHUTDOWN` on one server; supervisor restarts it after 15 s; HAProxy routes around it | one server at a time | `tidb_restart` |
| GC tuning | `SET GLOBAL tidb_gc_life_time` 10m ↔ 20m | | `gc_lifetime` |
| Cluster status | `INFORMATION_SCHEMA.CLUSTER_INFO`, `TIKV_STORE_STATUS`, PD `/stores`, `/members` | | `cluster_status` |

## 5. Background work the system does on its own

Reached by running the traffic above at tuned (miniaturised) sizes (tuning.md); no rule drives them
directly: region split (1 MiB / 60 keys) and merge (PD, 30 s after split); PD leader/region
balancing, replica repair after a store is down 60 s, slow-store eviction; Raft log GC and
snapshots to lagging followers; RocksDB flush/compaction, raft-engine purge (all on NFS); MVCC
GC (`tidb_gc_life_time`); async-commit secondaries and lock resolution; TSO allocation and PD
leader election; DDL owner election and reorg workers; privilege-cache reload (etcd watch, 10-min
timer); auto-analyze; TTL jobs; log-backup flush every ≤ 50 s and checkpoint advance; TiDB
schema-lease reloads.

## 6. Configuration that changes behaviour

Fixed for every run (tuning.md, applied to both versions): TiKV memory/caches/region sizes/pool
sizes, PD `max-replicas = 5` and schedule timings, TiDB `max-procs`. Varied by the workload at run
time: per-session txn mode, isolation, async commit / 1PC, replica read, stale read; PD
schedulers and limits; TiKV online config; GC life time. Kept at defaults on purpose:
`tidb_txn_mode` global (pessimistic), Raft timing, client-go timeouts,
`tidb_accelerate_user_creation_update` (OFF).

## 7. The real clients

LinkedIn services use MySQL drivers (JDBC-style: connection pools, autocommit DML, explicit
transactions, prepared statements) through HAProxy; operators use TiUP/`pd-ctl`/`br` and a SQL
console on one server. The MySQL client keeps only a session (no retries, no routing), so the
**stateful-clients pattern is not needed**: the driver speaks the protocol itself with PyMySQL,
keeps a connection pool per (target, user), retries a transaction itself only where the rule says,
and records a lost connection during `COMMIT` as an unknown outcome (sut-analysis.md, "Client
semantics").

## 8. Setup before any action (driver, before setup complete)

1. Wait for PD (`/pd/api/v1/members`, 3 members, a leader), 6 TiKV stores `Up`, every TiDB server
   answering `SELECT 1`.
2. As root on tidb1: `CREATE USER haproxy_check` (HAProxy's health check login), memory sysvars
   (`tidb_server_memory_limit`, `tidb_mem_quota_query`).
3. Schema: databases `bank`, `kv`, `secdb`, `ddl`, `bkdb`, `misc`; tables `bank.accounts`,
   `kv.kv` (secondary index), `secdb.data`, `misc.autoinc`, `misc.autorand`, `misc.seq`,
   `misc.parent/child` (FK), `misc.ttl_events`, `bkdb.items`; workload users and roles.
4. Wait for HAProxy to route (`SELECT @@hostname` through it).
5. Start log backup: `br log start --task-name=pitr --storage local:///mnt/backup/log`.
6. Setup complete, then wait for `/workload-active`.

## 9. Out of scope

- TiCDC, TiFlash, TiProxy: not deployed (user decision; TiCDC deferred).
- `FLASHBACK CLUSTER TO TIMESTAMP`, `RESTORE POINT` (PITR restore) of the live cluster: they
  rewind or overwrite every table the workload models, so the model would be meaningless; restore
  is covered on the separate `bkdb` database.
- Placement policies / labels: no labels in this topology, and a policy would change the replica
  count LinkedIn runs with.
- Resource control (resource groups): the user said the known issue is not about it.
- `LOAD DATA`, `IMPORT INTO`, Lightning, Dumpling: bulk-load tools LinkedIn didn't mention; they
  need files on the TiDB host.
- Adding/removing TiKV stores or PD members (scale in/out): would change the topology LinkedIn
  runs; store drain is covered with evict-leader schedulers instead.
- TiKV restart through an API: TiKV has none (TiUP restarts it through systemd); kills come from
  Antithesis faults, and the supervisor restarts the process.
