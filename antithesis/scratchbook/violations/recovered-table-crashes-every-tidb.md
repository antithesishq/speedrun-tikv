# Violation: recovered-table-crashes-every-tidb

**Guarantee broken:** [Guarantee 4](../guarantees.md#guarantee-4) — once faults stop, a transaction
through HAProxy commits within 300 s. Failed at vtime 729.75: 299 attempts, all `2013 Lost
connection`; all six TiKV stores `Up`; all three TiDB servers crash-looping.

**Run:** known-bug-7 `4be6b542ff257aeb3b72c0f4b136f702-68-8` (v8.5.2 prefix build, TiKV data local,
backup export on kernel NFS soft/softerr). Moment: input_hash `4551410266669750032`, vtime 729.8.
Logs: [kb7-timeline-380-431.txt.gz](../logs/kb7-timeline-380-431.txt.gz) (cause),
[kb7-timeline-729.txt.gz](../logs/kb7-timeline-729.txt.gz) (400–729, the failed check).
Unrelated to NFS or backup: the crash is in schema loading of a partitioned table.

## Timeline (vtime; all DDL on table `ddl.t3`, table ID 159, partitioned, physical IDs 160–163)

| vtime | event |
|---|---|
| 380.13 | `DROP TABLE ddl.t3` (job 203) |
| 381.8–382.4 | `RECOVER TABLE ddl.t3` (job 204) — succeeds |
| 383.82 | `ALTER TABLE ddl.t3 DROP COLUMN x0_84` submitted (job 206, running) |
| 384.12 | `DROP TABLE ddl.t3` submitted (job 207) while job 206 is still running |
| 386.28 | job 206 (drop column) finishes |
| 387.94 | job 207 (drop table) finishes |
| 395.45–397.27 | `FLASHBACK TABLE ddl.t3` (job 213, recover table) — succeeds |
| 397.44 | `ALTER TABLE ddl.t3 ADD COLUMN x0_8 INT DEFAULT 9` (job 214); column offset 5, id 7 |
| 398.0–399.5 | job 214 goes delete only → write only → write reorganization; schema versions 237–239 load fine |
| 399.85 / 399.85 / 400.07 | tidb1 / tidb2 / tidb3: `panic in the recoverable goroutine` in `loadSchemaInLoop`: nil pointer in `expression.ColumnInfos2ColumnsAndNames` (expression.go:1076) ← `tables.newPartitionExpr` (partition.go:308) ← `newPartitionedTable` ← `TableFromMeta` ← `infoschema` builder. Schema loading stops on every server. |
| 414.86–415.09 | all three tidb-server processes exit with status 1 (schema can no longer be refreshed) |
| 429.9 onward | every restart (21+ by 716) panics in the same stack during `Domain.Init` → `loadInfoSchema` → `InitWithDBInfos`, exit status 2. SQL is unavailable for the rest of the history (~300 s of vtime). |
| 729.75 | the Guarantee 4 recovery check fails |

## Why it matters

- A sequence of ordinary DDL from two concurrent sessions (drop, recover, drop column racing a drop table,
  flashback, add column) leaves persisted schema metadata that panics **every** TiDB server, on
  every start. This is a cluster-wide outage that a restart doesn't fix. Recovery would need manual
  repair of the metadata or of the DDL job.
- No fault is needed in the causal chain as far as the logs show (to be confirmed by review).

## Open questions for review

- Is the DROP TABLE (job 207), submitted while DROP COLUMN (job 206) was still running, what
  stored a stale or inconsistent table info that FLASHBACK later restored?
- Which column does the partition expression reference, and why is its info nil after ADD COLUMN?
- Is this a known TiDB issue, fixed after v8.5.2 (and in v8.5.8)?
- Did any fault (clock skip, partition, pause) touch the DDL owner (tidb2) during jobs 203–214?
