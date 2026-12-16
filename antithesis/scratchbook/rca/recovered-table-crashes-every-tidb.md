# A recovered table crashes every TiDB server

- **Finding name:** `recovered-table-crashes-every-tidb`
- **Guarantee:** Guarantee 4: "once faults stop, a transaction through HAProxy commits within 300 s"
- **Version:** TiDB v8.5.2
- **The proposed fix:** [recovered-table-crashes-every-tidb.patch](../../fixes/recovered-table-crashes-every-tidb.patch) ([Fix](#fix))

**Where it failed.** One failing timeline, in run
[`4be6b542`](https://honey-whale.antithesis.com/run?run_id=4be6b542ff257aeb3b72c0f4b136f702-68-8).
A second, separate branch of the same run hit the same panic on all three TiDB servers at vtime 347.33
(see [What the logs show](#across-the-run)).

| Timeline | What sets it apart | Failure | Log |
|---|---|---|---|
| [Timeline A](#timeline-a) | `FLASHBACK TABLE ddl.t3`, then `ADD COLUMN`; no faults in the chain | Recovery check 2 (Guarantee 4) failed at vtime 729.75 | [log][a] (input_hash `4551410266669750032`, vtime 729.75) |

## Symptom

```text
729.7460  driver  recovery check 2: committed=False after 300.2 s, 299 attempt(s); last error
                  {'class': 'lost', 'code': 2013, 'error': "(2013, 'Lost connection to MySQL server during query')", 'at_s': 299.2}
```

For 300 seconds after the faults stopped, no transaction could commit. All six TiKV stores were `Up`.
The reason is that none of the three TiDB servers stayed up long enough to serve SQL. Each one
panicked while it loaded the table metadata, exited, was restarted, and panicked again in the same place.

## How the tests got there

All DDL is on table `ddl.t3` (table ID 159). It is partitioned (four partitions, physical IDs 160–163)
and has columns `id, a, b, c` plus one extra column `x0_84`.

In [Timeline A](#timeline-a):

| vtime | What happened | Rule or check |
|---|---|---|
| 380.13–382.47 | `DROP TABLE ddl.t3`, then `RECOVER TABLE ddl.t3`: both succeed (not part of the cause, but this is how `t3` came back the first time) | `ddl_drop_table`, `ddl_recover` |
| 383.82 | `ALTER TABLE ddl.t3 DROP COLUMN x0_84` starts (job 206). It moves `x0_84` to state *write only* and to the last position (schema version 224). | `ddl_column` |
| 384.12 | `DROP TABLE ddl.t3` is submitted (job 207) while job 206 is still running. The job's start timestamp is taken now, at schema version 224. | `ddl_drop_table` |
| 386.28 | Job 206 finishes: `x0_84` is gone. | |
| 386.63–387.94 | Job 207 runs and drops the table. | |
| 395.45–397.27 | `FLASHBACK TABLE ddl.t3` (job 213) recovers the table. It copies the table metadata from the snapshot at job 207's start timestamp, which still holds `x0_84` in state *write only*. | `ddl_recover` |
| 397.44–399.5 | `ALTER TABLE ddl.t3 ADD COLUMN x0_8 INT DEFAULT 9` (job 214). The new column gets position 5, behind the stale `x0_84` at position 4. | `ddl_column` |
| 399.85–400.07 | Job 214 makes `x0_8` public. Every TiDB server panics while it loads the new schema version. | |
| 414.86–415.09 | All three `tidb-server` processes exit: they can no longer refresh the schema. | |
| 429.9–716.7 | Every restart panics during startup in the same function (tidb3 reached start #21 by vtime 716.5). | |
| 729.75 | Recovery check 2 fails. | Guarantee 4 check |

No fault plays a part. The chain is ordinary DDL from the workload.

## What the logs show

<a id="timeline-a"></a>
### Timeline A: drop column racing drop table, then flashback and add column

[The run's page][a]; open input_hash `4551410266669750032` at vtime 729.75, the failing check.

```text
383.8159  tidb2  ["CRUCIAL OPERATION"] [schemaVersion=223] [sql="ALTER TABLE ddl.t3 DROP COLUMN x0_84"]
384.0555  tidb2  ["mdl gets lock, update self version to owner"] [jobID=206] [version=224]
384.1249  tidb3  ["CRUCIAL OPERATION"] [conn=2432696744] [schemaVersion=224] [sql="DROP TABLE ddl.t3"]
384.1280  tidb3  ["DDL job submitted"] [job="ID:207, Type:drop table, State:queueing, … TableID:159, …
                 start time: 2026-12-15 14:09:54.121 +0000 UTC …"] [query="DROP TABLE ddl.t3"]
384.3608  tidb2  ["run DDL job"] [jobID=206] [job="ID:206, Type:drop column, State:running, SchemaState:write only, …"]
386.2840  tidb2  ["finish DDL job"] [jobID=206] [job="ID:206, Type:drop column, State:synced, SchemaState:none, …"]
386.6258  tidb2  ["run DDL job"] [jobID=207] [job="ID:207, Type:drop table, State:queueing, …"]
387.5149  tidb2  ["insert into delete-range table"] [jobID=207] [tableIDs="[160,161,162,163]"] [comment="drop table: partition table IDs"]
395.4478  tidb2  ["DDL job submitted"] [job="ID:213, Type:recover table, …"] [query="FLASHBACK TABLE ddl.t3"]
397.2711  tidb2  ["finish DDL job"] [jobID=213] [job="ID:213, Type:recover table, State:synced, SchemaState:public, …"]
398.0113  tidb2  ["run add column job"] [job="ID:214, Type:add column, …"]
                 [columnInfo="{\"id\":7,\"name\":{\"O\":\"x0_8\",…},\"offset\":5, … \"state\":0, …}"]
399.5017  tidb2  ["run DDL job"] [jobID=214] [job="ID:214, Type:add column, State:running, SchemaState:write reorganization, …"]
399.8464  tidb1  [ERROR] ["panic in the recoverable goroutine"] [label=domain] [funcInfo=loadSchemaInLoop]
                 [r="runtime error: invalid memory address or nil pointer dereference"]
                 [stack="… expression.ColumnInfos2ColumnsAndNames pkg/expression/expression.go:1076
                 … tables.newPartitionExpr pkg/table/tables/partition.go:308
                 … tables.newPartitionedTable pkg/table/tables/partition.go:118
                 … tables.TableFromMeta pkg/table/tables/tables.go:228
                 … infoschema.applyCreateTable … (*Builder).ApplyDiff … (*Domain).loadSchemaInLoop …"]
399.8514  tidb2  [ERROR] ["panic in the recoverable goroutine"] … (same stack)
400.0686  tidb3  [ERROR] ["panic in the recoverable goroutine"] … (same stack)
414.8627  tidb1  supervise[tidb-server]: exited with status 1 (start #1); restarting in 15 s
414.8668  tidb2  supervise[tidb-server]: exited with status 1 (start #1); restarting in 15 s
415.0853  tidb3  supervise[tidb-server]: exited with status 1 (start #1); restarting in 15 s
429.9878  tidb1  panic: runtime error: invalid memory address or nil pointer dereference
429.9879  tidb1  github.com/pingcap/tidb/pkg/expression.ColumnInfos2ColumnsAndNames(…)
429.9880  tidb1  github.com/pingcap/tidb/pkg/table/tables.newPartitionExpr(…)
429.9881  tidb1  github.com/pingcap/tidb/pkg/infoschema.(*Builder).InitWithDBInfos(…)
429.9882  tidb1  github.com/pingcap/tidb/pkg/domain.(*Domain).Init(…)
429.9882  tidb1  github.com/pingcap/tidb/pkg/session.BootstrapSession(…)
429.9923  tidb1  supervise[tidb-server]: exited with status 2 (start #2); restarting in 15 s
716.5116  tidb3  supervise[tidb-server]: exited with status 2 (start #21); restarting in 15 s
729.7460  driver recovery check 2: committed=False after 300.2 s, 299 attempt(s); last error … 2013 …
```

What this shows:
- **The drop table was submitted in the middle of a drop column.** At 384.12 the `DROP TABLE` was
  submitted at schema version 224. That is the version where `x0_84` was in state *write only*
  (the drop column job took the table to that state at 383.82; its next step ran at 384.36). The
  drop table job waited in the queue and only ran at 386.63, after the drop column had finished.
- **The flashback brought back the table as it was at 384.12, not as it was when it was dropped.**
  `FLASHBACK TABLE` (395.45–397.27) reads the table metadata at the drop job's start timestamp. In
  that snapshot `x0_84` still exists, in state *write only*, at the last position (position 4).
  Nothing will ever finish dropping it.
- **The next ADD COLUMN made a hole in the column positions.** At 398.01 the new column `x0_8` was
  given position 5, because the table metadata held 5 columns (`id, a, b, c` and the stale
  `x0_84`). On a table with only `id, a, b, c` it would have been given position 4: position 5
  is the direct sign that the stale column was in the recovered metadata. When it became public (just after 399.50), the public columns sat at positions
  0, 1, 2, 3 and 5. Position 4 belonged to a column that is not public.
- **That hole is a nil pointer when the partitioned table is built.** All three servers panicked
  within 0.25 s of each other (399.85–400.07), in `ColumnInfos2ColumnsAndNames`, called from
  `newPartitionExpr`. The schema loader stopped, and the servers exited at 414.9–415.1.
- **The bad metadata is persistent, so restarts do not help.** From 429.9 on, every start panics in
  the same function during `Domain.Init` (startup schema load), and exits with status 2. The log
  shows start #21 at 716.5. SQL stayed down until the check failed at 729.75.

<a id="across-the-run"></a>
### Across the run

- `runs search … 'contains({output_text: "ColumnInfos2ColumnsAndNames"})' --count` returns
  **315** events in the whole run (first panics plus the stack lines of every crash on restart).
- A search for the first `loadSchemaInLoop` panic with `newPartitionExpr` in each branch
  (using `fold`) found **two** separate branches: the one behind Timeline A (first panic at
  vtime 399.85, input_hash `429734556881886754`, an ancestor of Timeline A), and another branch
  (input_hash `-7851429331765433291`) where tidb1, tidb2 and tidb3 all panicked with the same
  stack at vtime 347.33, followed by restart crashes at 377.6 and 392.8 in its descendants.
  So the problem was reached twice, independently, in one run. The DDL sequence of that second
  branch was not read.

## Root cause

In plain words: `FLASHBACK TABLE` and `RECOVER TABLE` do not restore the table as it was when it was
dropped. They restore it as it was when the `DROP TABLE` statement was *submitted*. If another
schema change on the same table (here, `DROP COLUMN`) was still running at that moment, the
recovered table keeps that change half-done, forever: here, a column that is "being dropped" but
will never finish being dropped. The next `ADD COLUMN` then places the new column after the
leftover one. Once the new column is public, the list of public columns has a gap. The code that
builds a partitioned table from its metadata assumes there is no gap, reads a nil entry and
crashes. Every TiDB server reads the same metadata, at every schema refresh and at every start, so
all of them crash and keep crashing.

Precisely (paths under `src/tidb`, TiDB v8.5.2):

1. **The drop job's start timestamp is taken at submission.** `pkg/ddl/job_submitter.go:321` and
   `:381` set `job.StartTS` to the submit transaction's start TS. Job 207 got its start TS at
   schema version 224, while job 206 had `x0_84` in *write only*.
2. **Drop column parks the column at the end, in a non-public state.**
   `pkg/ddl/column.go:160-164` (`onDropColumn`, public → write only) sets `colInfo.State =
   StateWriteOnly` and calls `tblInfo.MoveColumnInfo(colInfo.Offset, len(tblInfo.Columns)-1)`.
3. **Recover reads the table at the drop job's start TS.** `FLASHBACK TABLE` →
   `pkg/executor/ddl.go:569` (`executeFlashbackTable`) → `getRecoverTableByTableName`
   (`:495`) → `GetDropOrTruncateTableInfoFromJobs` (`:486-491`, `dom.GetSnapshotMeta(startTS)`,
   `snapMeta.GetTable`) → `pkg/ddl/ddl.go:1209` `getTable(job.StartTS, …)`. `RECOVER TABLE BY JOB`
   (`getRecoverTableByJobID`, `pkg/executor/ddl.go:465`) and `FLASHBACK DATABASE` use the same kind
   of snapshot.
4. **The recover job writes that table info back as-is.** `pkg/ddl/table.go:264-292`
   (`recoverTable`) clones `recoverInfo.TableInfo`, sets only `State = StatePublic`, and calls
   `CreateTableAndSetAutoID` (`:288`). `onRecoverTable` writes it again at `:250`. Nothing removes the
   non-public column `x0_84`. No job will ever move it further, because job 206 is finished.
5. **ADD COLUMN puts the new column after the stale one, and keeps it there.**
   `pkg/ddl/column.go:56-67` (`InitAndAddColumnToTable`) gives the new column
   `Offset = len(tblInfo.Columns)` = 5. With no `FIRST`/`AFTER`, `LocateOffsetToMove`
   (`pkg/ddl/column.go:443-446`) returns the current offset, so `pkg/ddl/add_column.go:123-128`
   makes `x0_8` public at offset 5. The public columns are now at offsets 0-3 and 5.
6. **The gap becomes a nil column.** `pkg/meta/model/table.go:300-313` (`TableInfo.Cols`) allocates
   `len(t.Columns)` slots, fills only public columns at their offsets and returns
   `publicColumns[0:maxOffset+1]`. Slot 4 is nil.
7. **The crash.** `pkg/table/tables/partition.go:308` (`newPartitionExpr`, called from
   `newPartitionedTable` at `:118`, from `TableFromMeta`, `pkg/table/tables/tables.go:228`) passes
   `tblInfo.Cols()` to `ColumnInfos2ColumnsAndNames`, which reads `col.Name` at
   `pkg/expression/expression.go:1076` for the nil entry: nil pointer dereference. In the schema
   loop this kills schema loading (the server then exits when its schema lease runs out); at startup
   (`Domain.Init` → `InitWithDBInfos`) it panics the process before it serves SQL.

The table being partitioned is what turns the bad metadata into a crash at schema load time. A
non-partitioned table with the same gap would load, but `Cols()` would still contain a nil entry
for any code that reads it.

## Fix

**The patch:** [recovered-table-crashes-every-tidb.patch](../../fixes/recovered-table-crashes-every-tidb.patch)

When a recover job writes the table back (`recoverTable` in `pkg/ddl/table.go`, which is shared by
`RECOVER TABLE`, `FLASHBACK TABLE` and `FLASHBACK DATABASE`), it first calls a new function,
`removeNonPublicSchemaObjects`. That function:
- removes every column and index whose state is not public;
- removes any index that refers to a removed column;
- renumbers the remaining columns to offsets 0..n-1 and updates the index column offsets to match.

This is safe because a non-public column in the snapshot is always one of two things. Either it is
being dropped (removing it completes the drop, which is what had happened before the table was
actually dropped), or it is being added or changed (removing it rolls that change back, since the
change never finished). Rows are decoded by column ID, so stored data that still holds a value for a
removed column is simply ignored. With no non-public columns left, a later `ADD COLUMN` is
appended right after the last public column, and the public offsets stay contiguous. The
recovered table is the same table the user saw when they dropped it.

The patch also adds a unit test, `TestRemoveNonPublicSchemaObjects` in
`pkg/ddl/recover_table_info_test.go`, that builds the table info seen here (a write-only column at the
end, plus a write-only column and index in the middle), checks the result, and checks that
`Cols()` has no nil entry after an `ADD COLUMN`.

Limits of the fix:
- It prevents new bad metadata. It does not repair a cluster that already has it. For that, the
  operator must fix the stored table info (for example, remove the stale column from the table's
  metadata) with TiDB down.
- A partition change (for example `REORGANIZE PARTITION`) that was running when `DROP TABLE` was
  submitted could leave a similar half-done state in the snapshot (`Partition.DDLState`,
  `AddingDefinitions`). The patch does not handle that case.
- A deeper alternative would be to read the snapshot at the moment the drop job actually ran, not at
  its submit time. That changes which data and auto-ID values the recover uses, so it is a larger
  change.

**How it was checked:** `git apply --check` succeeds on the v8.5.2 source, `go build ./pkg/ddl/`
succeeds, and `go test ./pkg/ddl/ -run TestRemoveNonPublicSchemaObjects` passes. Not run: an
Antithesis run with the patch. The SQL reproduction below was later run on a real cluster
(see [How the fix was checked](#how-the-fix-was-checked)).

## Reproduction

On one cluster (a single TiDB server is enough), with the metadata lock on (the default,
`tidb_enable_metadata_lock = ON`) and the GC life time longer than the test (default 10 min):

| Step | Session | Statement |
|---|---|---|
| 1 | S1 | `CREATE TABLE test.t (id BIGINT PRIMARY KEY, a INT, b VARCHAR(64), c BIGINT, x INT) PARTITION BY HASH (id) PARTITIONS 4;` |
| 2 | S1 | `INSERT INTO test.t VALUES (1, 1, 'a', 1, 1), (2, 2, 'b', 2, 2);` |
| 3 | S3 | `BEGIN; SELECT * FROM test.t;` (keep the transaction open) |
| 4 | S1 | `ALTER TABLE test.t DROP COLUMN x;` (blocks: the job moves `x` to *write only*, then waits for S3's transaction) |
| 5 | S2 | after 1–2 s: `DROP TABLE test.t;` (queued behind the drop column job; its start timestamp sees `x` in *write only*) |
| 6 | S3 | `COMMIT;` (the drop column finishes, then the drop table runs; S1 and S2 return) |
| 7 | S1 | `FLASHBACK TABLE test.t;` (or `RECOVER TABLE test.t;`) |
| 8 | S1 | `ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9;` |

Expected on v8.5.2: when step 8 makes `y` public, every TiDB server logs `panic in the recoverable
goroutine` in `loadSchemaInLoop` with `ColumnInfos2ColumnsAndNames` / `newPartitionExpr` in the
stack, and soon exits; every restart panics in `Domain.Init`. Before step 8, `ADMIN SHOW DDL JOBS`
shows the recover succeeded, and `SHOW CREATE TABLE test.t` hides `x` (it is not public), but the
stored table info still has it. Why: step 3 holds the metadata lock on the old schema version, so
step 4's job commits `x` as *write only* and stops there; step 5 takes its start timestamp in that
window; step 7 restores the table info from that timestamp; step 8 then appends `y` behind the stale
`x`, which leaves a gap in the public column offsets. With the patch, step 7 removes `x` from the
recovered table, `y` gets offset 4, and nothing panics.

[a]: https://honey-whale.antithesis.com/run?run_id=4be6b542ff257aeb3b72c0f4b136f702-68-8

## Comparison

Added after the blinded analysis above was written and hashed (`violations[].blind_hash` in the
state file).

- **Same mechanism as the independent adversarial review.** The
  [adversarial review](../adversarial/recovered-table-crashes-every-tidb.md), done separately and
  not shown to the root-cause analysis, reached the same chain: the DROP TABLE job's start
  timestamp is taken when it is queued, FLASHBACK TABLE reads the table info at that timestamp,
  the half-dropped column `x0_84` comes back in *write only*, and the next ADD COLUMN leaves a nil
  slot in `Cols()` that `newPartitionExpr` dereferences.
- **Already known upstream, in part.** The review found pingcap/tidb#68222 ("recover table may
  restore stale table metadata after queued drop table"), which describes the same stale snapshot
  but reports only an extra stale public column, not a non-public column or a crash.
  pingcap/tidb#69495 was closed as its duplicate.
- **Upstream fix is different and not on 8.5.** pingcap/tidb#68229 ("ddl: use real start ts for
  recover table snapshot") fixes the cause: it reads the table info at the time the drop actually
  ran. Per the review it is merged to master only; `release-8.5` and tag `v8.5.8` still use
  `job.StartTS`, so v8.5.8 (latest stable) is still affected. Our patch instead cleans the
  restored table info (drops non-public columns and indexes, renumbers offsets). The two are
  complementary: the upstream fix stops the stale snapshot; ours also protects against any other
  path that would restore a non-public schema object. Neither repairs a cluster whose stored
  metadata is already bad.
- **Verdict:** `partial`. Same root cause; a different, narrower fix.
- **What is new for upstream:** on a partitioned table, the stale snapshot does not just leave an
  extra column; it crashes every TiDB server on schema load and on every restart.
- **Suggested upstream issue** (not filed): "Recovered partitioned table with a half-dropped
  column panics every TiDB in newPartitionExpr (v8.5.2, v8.5.8)". FLASHBACK/RECOVER TABLE after a
  DROP TABLE queued during DROP COLUMN restores the column in *write only*. The next ADD COLUMN
  leaves a nil slot in `TableInfo.Cols()`, and every TiDB panics loading the schema and on every
  restart. Please backport #68229 to release-8.5.
- **Caveat:** the blinding is procedural. The model may have seen the upstream issue in training
  data.

## How the fix was checked

Locally, not in Antithesis (fix-verify in a run: not run, budget). Details and raw logs:
[repro/recovered-table-crashes-every-tidb.md](../repro/recovered-table-crashes-every-tidb.md),
script [repro/recovered-table-crashes-every-tidb.py](../repro/recovered-table-crashes-every-tidb.py).

| Build | Partitioned table | Non-partitioned table |
|---|---|---|
| v8.5.2 | **reproduced** (2/2 FLASHBACK, 1/1 RECOVER): all three TiDB servers panic on ADD COLUMN and on every restart | no crash; table broken: INSERT and (v8.5.2) SHOW CREATE TABLE fail with a nil pointer; `UPDATE … SET y=7` reports success with 0 rows changed and the value is not written |
| v8.5.8 | no crash: ADD COLUMN is cancelled (`ERROR 8214`); the half-dropped column stays forever and no column can be added | same broken table, same silent no-op UPDATE |
| v8.5.2 + patch | **fixed**: no half-dropped column after recover, ADD COLUMN gets offset 4, no panic; INSERT/UPDATE/ADMIN CHECK TABLE correct | fixed |
