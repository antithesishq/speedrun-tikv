# Adversarial review: recovered-table-crashes-every-tidb

Brief: defend TiDB v8.5.2. Explain the violation as a harness, configuration, fault-scope,
checker or documentation artifact if possible.
Evidence: [violations/recovered-table-crashes-every-tidb.md](../violations/recovered-table-crashes-every-tidb.md).
Logs: [logs/kb7-timeline-380-431.txt.gz](../logs/kb7-timeline-380-431.txt.gz) (cause; line numbers below
refer to this file unless marked otherwise), [logs/kb7-timeline-729.txt.gz](../logs/kb7-timeline-729.txt.gz).
Source: `src/tidb@prefix` = TiDB tag v8.5.2 (`f43a1332`), clean tree; the image build only adds
Antithesis instrumentation (`antithesis-go-toolexec`), no source patches.

**Verdict: stands.** I could not explain this away. It is a TiDB bug in RECOVER/FLASHBACK TABLE,
reached by five ordinary client DDL statements from two concurrent sessions, with no fault in the
causal chain and default TiDB configuration. The stale-snapshot half of it is a known upstream
issue, [pingcap/tidb#68222](https://github.com/pingcap/tidb/issues/68222) ("recover table may
restore stale table metadata after queued drop table"), fixed on master by
[pingcap/tidb#68229](https://github.com/pingcap/tidb/pull/68229) (merged 2026-05-13) but **not
backported**: v8.5.8 and `release-8.5` still read the snapshot at `job.StartTS`. The upstream
issue describes only an extra stale column in the recovered metadata. This run shows the worse
consequence: when the earlier DDL is mid-flight, the recovered table keeps a column in a
**non-public schema state forever**. On a partitioned table, the next ADD COLUMN then makes every
TiDB server panic on schema load and on every restart.

## Root cause (what metadata is broken, and why)

Table `ddl.t3` (ID 159) is created by the driver as
`(id BIGINT PRIMARY KEY, a INT, b VARCHAR(64), c BIGINT)` with RANGE/HASH/LIST partitioning
([rules_ddl.py](../../driver/tidb_driver/rules_ddl.py) `ddl_create_table`), plus an extra column
`x0_84` added earlier by `ddl_column`.

1. **Job 206 `ALTER TABLE ddl.t3 DROP COLUMN x0_84`** (tidb2's session, owner tidb2) is submitted at
   383.82 (l.17256). Its first step commits schema version 224 with `x0_84` in **write only** and
   moved to the last offset (`tblInfo.MoveColumnInfo(colInfo.Offset, len(tblInfo.Columns)-1)`,
   `pkg/ddl/column.go` ~l.162–164; l.18126 `mdl gets lock … jobID=206 version=224` at 384.06;
   l.18413 confirms `ver=224 … SchemaState:write only`).
2. **Job 207 `DROP TABLE ddl.t3`** is submitted from another session on tidb3 at 384.12 (l.18328,
   l.18334, job `start time: 14:09:54.121`). `job.StartTS` is the TSO of the submitting
   transaction (`pkg/ddl/job_submitter.go` l.321/381), i.e. a snapshot where the table is at
   version 224 and `x0_84` is write only. Version 225 (job 208, other schema) and 226 (206 →
   delete only) come later (l.20624–20686, 384.69–384.70).
3. TiDB serialises the two jobs correctly: 206 runs to `synced` at 386.28 (l.28783), and only then
   does 207 run (l.31134, 386.63) and finish at 387.94 (l.38330). So the live schema is right: the
   table dropped by 207 has columns `id, a, b, c` only.
4. **Job 213 `FLASHBACK TABLE ddl.t3`** at 395.45 (l.86506). `executeFlashbackTable` →
   `getRecoverTableByTableName` → `GetDropOrTruncateTableInfoFromJobsByStore` reads the table info
   from the snapshot at the drop job's **`StartTS`** (`pkg/executor/ddl.go` l.495–594,
   `pkg/ddl/ddl.go` l.1198–1218: `getTable(job.StartTS, …)`). That snapshot is step 2's version:
   columns `id, a, b, c` public at offsets 0–3, and `x0_84` with `State = StateWriteOnly` at
   offset 4. `onRecoverTable` (`pkg/ddl/table.go` l.148ff.) only sets the *table* state; it does
   not touch column states. Job 213 finishes at 397.27 (l.96569). The restored table now carries
   a half-dropped column that no running job owns, so nothing will ever finish dropping it.
   Loading this table still works because `TableInfo.Cols()` skips non-public columns and offsets
   0–3 are contiguous.
5. **Job 214 `ALTER TABLE ddl.t3 ADD COLUMN x0_8 INT DEFAULT 9`** at 398.01 (l.99996). The new
   column gets `"id":7,"offset":5` (l.99998). Offset 5 = `len(tblInfo.Columns)`, which counts the
   hidden write-only `x0_84`. Versions 237–239 (delete only → write only → write reorg, l.101411,
   l.105146, l.106224) load fine, because `x0_8` is not yet public either.
6. Version **240** makes `x0_8` public (owner waits on it, l.111272). Now `TableInfo.Cols()`
   (`pkg/meta/model/table.go` l.300–313) builds `publicColumns[col.Offset] = col` for public
   columns only: offsets 0,1,2,3,5 are filled, `maxOffset = 5`, and **slot 4 is nil**.
   `newPartitionExpr` (`pkg/table/tables/partition.go` l.308) passes `tblInfo.Cols()` to
   `expression.ColumnInfos2ColumnsAndNames`, which dereferences `col.Name` at
   `pkg/expression/expression.go` l.1076 → nil pointer. This is exactly the stack at 399.85
   (tidb1, l.107601), 399.85 (tidb2, l.107633) and 400.07 (tidb3, l.108421), and on every restart
   from 429.99 (l.207230, l.207294) during `Domain.Init`.

**Broken metadata in one sentence:** the table info of `ddl.t3` restored by FLASHBACK TABLE
(job 213) was read from DROP TABLE job 207's queue-time snapshot, so it contains column `x0_84` stuck
in `write only` at offset 4; after ADD COLUMN puts `x0_8` public at offset 5, the public-column
list has a nil hole at offset 4, and the partition-expression builder dereferences it.

Only partitioned tables build an expression from `Cols()` at load time, which is why it panics
in the infoschema builder instead of failing later in a query. Both `Cols()` and the
`StartTS` snapshot are unchanged in v8.5.8 (checked on GitHub at tag `v8.5.8`).

## 1. Harness intervention: none in the causal chain

- Every step is a client SQL statement issued by the driver through a normal MySQL connection:
  `ddl_column` (drop), `ddl_drop_table`, `ddl_recover` (verb picked from RECOVER/FLASHBACK),
  `ddl_column` (add). No ADMIN CANCEL, no failpoint, no direct meta/KV writes, no restarts by the
  harness between 380 and 399.85.
- The "race" is two developers' sessions on different TiDB servers (tidb2 and tidb3) issuing DDL
  on the same table 0.3 s apart. TiDB accepts both and orders them itself. Nothing about it is
  exotic. Upstream's own reproduction for #68222 uses the same ordering (queue DROP TABLE while
  DROP COLUMN is unfinished).
- After the panic, `supervise.sh` restarting tidb-server only shows that the crash recurs. It
  does not cause it. The servers exit on their own, about 15 s after the panic stops schema loading (status 1 at
  414.86–415.09; the reason is not logged at info level). Every restart then panics with status 2.

## 2. Configuration and tuning: default where it matters

- [tidb.toml](../../config-prefix-backupnfs-soft/tidb.toml) sets only `performance.max-procs = 2`
  and `log.level = "info"`. The driver sets two memory sysvars. Metadata lock, fast-create,
  infoschema v2 and the DDL framework are all at v8.5.2 defaults (the log shows `fast_create=true`
  and `applyTableUpdateV2`, which are the defaults).
- Default GC life time (10 min) is what lets FLASHBACK find the drop job at all. That is the
  documented, intended use.
- The NFS backup mounts (the point of known-bug-7) play no part: the failing path is schema
  loading from TiKV metadata, and TiKV was healthy (all six stores `Up` at 729).

## 3. Faults beyond the promise: none needed

- Fault-injector lines from 380 to 431: only `FAULT node/throttle max=4.2s
  nodes=linkedin-tidb-tidb3` at 381.58 (l.7214), and `node/throttle` on tikv1 at 420.43
  (l.186719, after the panic). Faults are paused at 429.54 (l.206973). There is also the
  background `baseline_network_profile` (≈1.8 % packet drop).
- No partition, pause, kill or clock skip touched the DDL owner (tidb2) or any TiDB during jobs
  203–214. The tidb3 CPU throttle overlaps the DROP TABLE submission (384.12) at most. It can only
  shift *when* a client statement arrives. It does not create the ordering. That ordering only
  needs DROP TABLE to be submitted during a DROP COLUMN that takes ≈2.5 s (four schema-version
  round trips; normal on a 3-TiDB cluster). The panic itself is deterministic given the metadata.
- Guarantee 4 assumes faults have stopped. They had (paused 429.5 to 729.7), and the cluster
  still never served a transaction. Recovery after faults stop is exactly what Guarantee 4
  promises. The failure would happen with no faults at all.

## 4. Checker: correct

- At 729.75 the recovery check made 299 attempts in 300 s through HAProxy, and all failed with
  `2013 Lost connection` because no tidb-server stays up. TiDB's own logs confirm SQL was down,
  not just slow: 21+ restarts all panic in `Domain.Init`. No transaction could commit, whatever
  the timeout.
- One could argue the check is about faults and this outage is workload-caused. Guarantee 4 says
  a transaction commits again once faults stop. It makes no exception for a DDL history the
  database accepted. In any case, an every-server crash loop from accepted DDL breaks TiDB's
  availability claim more directly than any fault does.

## 5. Documentation: no exclusion

- [RECOVER TABLE](https://docs.pingcap.com/tidb/v8.5/sql-statement-recover-table) and
  [FLASHBACK TABLE](https://docs.pingcap.com/tidb/v8.5/sql-statement-flashback-table) (v8.5)
  restrict only the GC window, repeated flashback of the same table ID, name conflicts and
  temporary tables. Neither page mentions concurrent DDL or partitioned tables, or warns about
  them. TiDB ran every statement without error. The sequence is within documented use.

## 6. Known issue and fix status

- [pingcap/tidb#68222](https://github.com/pingcap/tidb/issues/68222) (closed 2026-05-13,
  type/bug, severity/moderate): same mechanism, RECOVER TABLE reads metadata at the queued drop
  job's `StartTS` instead of `RealStartTS`. Its example yields an extra *public* column (drop
  column job queued, not running). It does not mention non-public column states or a crash.
- Fix: [pingcap/tidb#68229](https://github.com/pingcap/tidb/pull/68229) "ddl: use real start ts
  for recover table snapshot" (`ddl.GetRecoverTableSnapshotTS`: use `RealStartTS`, fall back to
  `StartTS`), master only. Master now has `GetRecoverSnapshotTS` (`pkg/ddl/ddl.go`). No
  cherry-pick PR exists. `release-8.5` and tag `v8.5.8` still call `getTable(job.StartTS, …)` and
  `GetSnapshotMeta(job.StartTS)` in `pkg/executor/ddl.go`. **So v8.5.8, the latest stable, is
  still affected.**
- [pingcap/tidb#69495](https://github.com/pingcap/tidb/issues/69495) (closed as a dup of
  #68222): same ordering seen in a TiCDC integration run.
- Neither issue reports the panic or the cluster-wide crash loop. The partitioned-table
  `Cols()` nil-hole consequence appears to be new information worth reporting upstream (and a
  case for the backport). Even with #68229, `Cols()` panicking on an offset gap and
  `onRecoverTable` accepting non-public columns are defence-in-depth gaps.

## 7. Reproduction (expected deterministic, not run here)

On a single TiDB v8.5.2 (or v8.5.8), two sessions:

```sql
CREATE TABLE t (id BIGINT PRIMARY KEY, a INT, b VARCHAR(64), c BIGINT) PARTITION BY HASH(id) PARTITIONS 4;
ALTER TABLE t ADD COLUMN x INT;
-- session 1: ALTER TABLE t DROP COLUMN x;   -- held after its first step (write only),
--   e.g. failpoint or a long MDL-holding txn on t in a third session
-- session 2: DROP TABLE t;                  -- queued while the drop column is in write only
-- release; both jobs finish
FLASHBACK TABLE t;                           -- or RECOVER TABLE t
ALTER TABLE t ADD COLUMN y INT DEFAULT 9;    -- every tidb-server panics at schema load once y is public
```

A metadata lock held by an open transaction on `t` (a third session) is enough to keep
DROP COLUMN between write only and delete only without failpoints. #68229's regression test
uses DDL failpoints for the same ordering.

## Residual uncertainty

- I did not read the restored table info directly. I tried twice to probe the live run at vtime 397.6 with
  `snouty runs exec` in the driver container, to fetch `http://linkedin-tidb-tidb2:10080/schema/ddl/t3`
  (the status API's table info JSON, with column states and offsets). Both attempts timed out
  (`command timed out after 2m` and `after 5m`), even for a bare `echo`, so I have no direct read. The inference rests on: the ordering in the
  logs, `x0_8` getting offset 5 on a table with four public columns, the code paths cited, and
  the panic firing at exactly the version where `x0_8` becomes public.
- Column ID 7 implies an earlier column ID 6 (likely a MODIFY COLUMN `a` before 380, which
  allocates a new column ID). History before 380 was not fetched. That doesn't matter here:
  versions up to 239 loaded fine, so the table was consistent before job 213.
- What would change the verdict: evidence that the restored `ddl.t3` info has `x0_84` public, or
  no `x0_84` at all (the hole would then need another cause). Or evidence that a fault corrupted
  the snapshot read or the job ordering. Neither appears in the logs.
