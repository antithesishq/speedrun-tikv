# Local reproduction: recovered table crashes every TiDB

RCA: `../rca/recovered-table-crashes-every-tidb.md`. Patch: `../../fixes/recovered-table-crashes-every-tidb.patch`.
Run 2026-12-15 on the local compose clusters (3 PD, 6 TiKV, 3 TiDB).

## Result

| Version | Partitioned table, FLASHBACK | Partitioned table, RECOVER | Non-partitioned table |
|---|---|---|---|
| v8.5.2 (`f43a1332`) | **Reproduced** (2/2 attempts): all 3 TiDB servers panic when `y` becomes public, then panic again on every restart (crash loop) | **Reproduced** (1/1), identical | No crash. The table is broken: `SHOW CREATE TABLE`, `INSERT` fail with a nil-pointer error; `UPDATE` of the new column silently changes nothing |
| v8.5.8 (`8b857efa`) | **Partly**: no crash. `ADD COLUMN` is rolled back (`ERROR 8214 Cancelled DDL job`) after the DDL owner's worker panics and recovers; the table can never get a new column | not run | No crash. `INSERT` fails with nil pointer; `UPDATE` of the new column silently changes nothing |
| v8.5.2 + patch | **Not reproduced**: `x` is removed on recover, `y` gets offset 4, no panic on any server | **Not reproduced** | **Not reproduced**: INSERT/UPDATE/SHOW CREATE correct |

The proposed script worked as written. Waiting for `ADMIN SHOW DDL JOBS` to show the drop column job in
`write only` (0.25 s after it is issued) and then 1.5 s more before `DROP TABLE` was enough every time.

## Script

`recovered-table-crashes-every-tidb.py` (this directory). Python + pymysql, run from the driver image
against `linkedin-tidb-tidb1:4000`; all three sessions go to the same server.
`--mode flashback|recover`, `--nonpartitioned`. In SQL:

```sql
-- S1
CREATE TABLE test.t (id BIGINT PRIMARY KEY, a INT, b VARCHAR(64), c BIGINT, x INT)
  PARTITION BY HASH(id) PARTITIONS 4;
INSERT INTO test.t VALUES (1, 1, 'a', 1, 1), (2, 2, 'b', 2, 2);
-- S3 (keep open)
BEGIN; SELECT * FROM test.t;
-- S1 (blocks)
ALTER TABLE test.t DROP COLUMN x;
-- poll ADMIN SHOW DDL JOBS until the drop column job's SCHEMA_STATE = 'write only', wait 1.5 s
-- S2 (blocks, queued behind the drop column)
DROP TABLE test.t;
-- 2 s later, S3
COMMIT;            -- both DDLs return within ~2 s
-- S1
FLASHBACK TABLE test.t;          -- or RECOVER TABLE test.t
ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9;
```

The script also reads the stored table info from the status API (`http://<tidb>:10080/schema/test/t`)
to show the non-public column (state codes: 5 = public, 2 = write only), and then probes all
three servers with `SELECT * FROM test.t` every 5 s for 60 s.

How the clusters were run: first runs with `docker compose -f config-prefix-backupnfs/docker-compose.yaml up -d`
(the driver runs setup and idles). The host disk dropped to <200 MB free during the session (shared
host), so later runs (`v8.5.2-clean-*`, all `patched-*`) started only nfs, pd1-3, tikv1-6, tidb1-3
(no driver setup, which writes 128 MiB of bulk data and starts a log backup) and ran the script from
a one-off container `linkedin-tidb-repro` on the driver image. The result does not depend on this:
v8.5.2 reproduced both with setup running concurrently and without. The first v8.5.8 run also
overlapped setup (`logs/during-setup-v8.5.8-*`); it was repeated after setup completed with the same result.

## v8.5.2 (unpatched): reproduced

Timeline (`logs/v8.5.2-flashback-partitioned.out`; `v8.5.2-clean-flashback-partitioned.out` and
`v8.5.2-recover-partitioned.out` are the same to within 1 s):

```
[   0.74s] S1: ALTER TABLE test.t DROP COLUMN x (background)
[   1.01s] drop column job 162 is in 'write only'
[   2.53s] stored columns now: [('id',0,5,1), ('a',1,5,2), ('b',2,5,3), ('c',3,5,4), ('x',4,2,5)]
[   2.53s] S2: DROP TABLE test.t (background)
    162 | test | t | drop column | write only | ... | running
    163 | test | t | drop table  | public     | ... | queueing
[   4.55s] S3: COMMIT
[   5.85s] S1: 'ALTER TABLE test.t DROP COLUMN x' returned ok after 5.07s
[   6.59s] S2: 'DROP TABLE test.t' returned ok after 4.04s
[   7.15s] FLASHBACK TABLE test.t ok after 0.55s
SHOW CREATE TABLE test.t:   (x hidden)
CREATE TABLE `t` (`id` bigint NOT NULL, `a` int DEFAULT NULL, `b` varchar(64) DEFAULT NULL,
  `c` bigint DEFAULT NULL, PRIMARY KEY (`id`) /*T![clustered_index] CLUSTERED */) ...
PARTITION BY HASH (`id`) PARTITIONS 4
[   7.16s] stored columns via :10080/schema/test/t: [..., ('c',3,5,4), ('x',4,2,5)]   <- x still there, write only
[   7.16s] S1: ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9
[  22.62s] ADD COLUMN failed after 15.46s: (2013, 'Lost connection to MySQL server during query')
[  27.69s] probe 0..11 (60 s): all three servers 'Can't connect ... Connection refused'
```

Server side (all three servers, same millisecond, ~0.3 s after the ADD COLUMN job started; the job
went delete only -> write only -> write reorganization -> public):

```
[18:06:58.366] [INFO] [domain.go:1102] ["loadSchemaInLoop exited."]
[18:06:58.367] [ERROR] [misc.go:115] ["panic in the recoverable goroutine"] [label=domain] [funcInfo=loadSchemaInLoop]
  [r="runtime error: invalid memory address or nil pointer dereference"] [stack="...
  github.com/pingcap/tidb/pkg/expression.ColumnInfos2ColumnsAndNames  pkg/expression/expression.go:1076
  github.com/pingcap/tidb/pkg/table/tables.newPartitionExpr           pkg/table/tables/partition.go:308
  github.com/pingcap/tidb/pkg/table/tables.newPartitionedTable        pkg/table/tables/partition.go:118
  github.com/pingcap/tidb/pkg/table/tables.TableFromMeta              pkg/table/tables/tables.go:228
  github.com/pingcap/tidb/pkg/infoschema.tableFromMeta                pkg/infoschema/builder.go:914
  github.com/pingcap/tidb/pkg/infoschema.applyCreateTable             pkg/infoschema/builder.go:691
  ... (*Builder).ApplyDiff -> (*Domain).tryLoadSchemaDiffs -> loadInfoSchema -> Reload -> loadSchemaInLoop"]
supervise[tidb-server]: exited with status 1 (start #1); restarting in 15 s
```

Every restart (start #2, #3, ...; every ~16 s on every server) dies during bootstrap:

```
panic: runtime error: invalid memory address or nil pointer dereference
[signal SIGSEGV: segmentation violation code=0x1 addr=0x10 pc=0x37d16cf]
goroutine 1 [running]:
github.com/pingcap/tidb/pkg/expression.ColumnInfos2ColumnsAndNames(...)   pkg/expression/expression.go:1076
github.com/pingcap/tidb/pkg/table/tables.newPartitionExpr(...)            pkg/table/tables/partition.go:308
github.com/pingcap/tidb/pkg/table/tables.newPartitionedTable(...)         pkg/table/tables/partition.go:118
github.com/pingcap/tidb/pkg/table/tables.TableFromMeta(...)               pkg/table/tables/tables.go:228
github.com/pingcap/tidb/pkg/infoschema.(*Builder).createSchemaTablesForDB pkg/infoschema/builder.go:943
github.com/pingcap/tidb/pkg/infoschema.(*Builder).InitWithDBInfos         pkg/infoschema/builder.go:894
github.com/pingcap/tidb/pkg/domain.(*Domain).loadInfoSchema               pkg/domain/domain.go:400
github.com/pingcap/tidb/pkg/domain.(*Domain).Reload                       pkg/domain/domain.go:780
github.com/pingcap/tidb/pkg/domain.(*Domain).Init                         pkg/domain/domain.go:1454
github.com/pingcap/tidb/pkg/session.(*domainMap).Get.func1                pkg/session/tidb.go:97
...
supervise[tidb-server]: exited with status 2 (start #2); restarting in 15 s
```

In the 60 s probe window each server crashed 3-4 times (`grep -c 'panic: runtime' logs/v8.5.2-*-tidb*.log`).
The cluster does not come back by itself: the bad table info is in the stored schema, and nothing
SQL can reach it because no TiDB server can start.

**RECOVER TABLE** behaves exactly like FLASHBACK TABLE (`logs/v8.5.2-recover-*`): same stored
`('x', 4, 2, 5)` after recover, same loadSchemaInLoop panic on all three servers, same crash loop.

### Non-partitioned table on v8.5.2 (one attempt): no crash, but broken

`logs/v8.5.2-flashback-nonpartitioned.out`, `logs/v8.5.2-nonpartitioned-followup*.out`.
`ADD COLUMN y` succeeds and `SELECT *` shows `y = 9`, but the stored info is
`[..., ('c',3,5,4), ('x',4,2,5), ('y',5,5,6)]`, so `Cols()` has a nil hole at offset 4:

| Statement | Result |
|---|---|
| `SELECT * FROM test.t` | correct (`id,a,b,c,y`) |
| `SHOW CREATE TABLE test.t` | `ERROR 1105: runtime error: invalid memory address or nil pointer dereference` |
| `SHOW COLUMNS` | correct |
| `information_schema.columns` | lists the hidden `x` (ordinal 5) and `y` (6) |
| `INSERT INTO test.t (id,a,b,c,y) VALUES ...` | `ERROR 1105` nil pointer; the connection is then dropped ("connection running loop panic" in `buildInsert` -> `TableInfo2SchemaAndNames` -> `ColumnInfos2ColumnsAndNames` expression.go:1076) |
| `INSERT INTO test.t VALUES (4,4,'d',4,4)` | `ERROR 1105` nil pointer |
| `UPDATE test.t SET y = 7 WHERE id = 1` | **`Rows matched: 1  Changed: 0`, no error, y stays 9 (silent lost write)** |
| `UPDATE test.t SET a = 6 WHERE id = 1` | works |
| `DELETE`, `ADMIN CHECK TABLE` | work |
| `ALTER TABLE ... ADD COLUMN z`, `DROP COLUMN y` | work; the next added column inherits the same problem (`UPDATE ... SET z = 5` also matched 1, changed 0) |

(`ALTER TABLE ... ADD INDEX` failed with `no enough space in /tmp/tidb/tmp_ddl-4000`: the host
disk was full at that moment; not related.)

## v8.5.8 (unpatched): the crash is prevented, the bad table is not

`logs/v8.5.8-flashback-partitioned.out` (after setup completed) and `logs/during-setup-v8.5.8-*`
(first attempt, same result). The drop/recover part is identical: after FLASHBACK the stored info
still has `('x', 4, 2, 5)`. Then:

```
[   6.95s] S1: ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9
[   7.99s] ADD COLUMN failed after 1.04s: (8214, 'Cancelled DDL job')
[  13.06s] probe 0..11: all three servers ok ((1, 1, 'a', 1), (2, 2, 'b', 2))
```

Only the DDL owner logs a panic, recovered in the DDL worker, while it validates the new table info
before writing it:

```
[ERROR] [misc.go:117] ["panic in the recoverable goroutine"] [label=ddl-worker] [funcInfo="worker 13, tp general runOneJobStep"]
  [r="runtime error: invalid memory address or nil pointer dereference"] [stack="...
  github.com/pingcap/tidb/pkg/expression.ColumnInfos2ColumnsAndNames  pkg/expression/expression.go:1076
  github.com/pingcap/tidb/pkg/table/tables.newPartitionExpr           pkg/table/tables/partition.go:308
  github.com/pingcap/tidb/pkg/table/tables.newPartitionedTable        pkg/table/tables/partition.go:118
  github.com/pingcap/tidb/pkg/table/tables.TableFromMeta              pkg/table/tables/tables.go:227
  github.com/pingcap/tidb/pkg/ddl.checkTableInfoValid                 pkg/ddl/create_table.go:681
  github.com/pingcap/tidb/pkg/ddl.updateVersionAndTableInfoWithCheck  pkg/ddl/table.go:1309
  github.com/pingcap/tidb/pkg/ddl.(*worker).onAddColumn               pkg/ddl/add_column.go:130
  ..."]
ADMIN SHOW DDL JOBS:  168 | test | t | add column | none | ... | rollback done
```

So v8.5.8 guards the schema load (checkTableInfoValid in `onAddColumn` catches the bad info before it
is committed), but the root cause is still there: the recovered table keeps the write-only `x`
forever, `information_schema.columns` lists it, and every `ADD COLUMN` on the table fails
(`logs/during-setup-v8.5.8-partitioned-followup.out`: a second `ADD COLUMN y2` also gets 8214).
INSERT/UPDATE of the existing columns work.

Non-partitioned on v8.5.8 (`logs/v8.5.8-flashback-nonpartitioned.out`, `v8.5.8-nonpartitioned-followup.out`):
the guard does not apply (`TableFromMeta` on a non-partitioned table does not touch the hole), so
`ADD COLUMN y` succeeds with `y` at offset 5 behind `x` at 4; `SHOW CREATE TABLE` works on v8.5.8, but
`INSERT ... VALUES (3,3,'c',3,3)` fails with `ERROR 1105 ... nil pointer dereference` and
`UPDATE test.t SET y=7 WHERE id=1` silently leaves `y = 9`.

## v8.5.2 + patch: fixed

Image: `linkedin-tidb-tidb:f43a1332-rcafix` (tidb-server + br, v8.5.2 + `fixes/recovered-table-crashes-every-tidb.patch`,
Antithesis-instrumented as the other images) and `linkedin-tidb-tidb-node:f43a1332-rcafix` on top;
config `antithesis/config-prefix-rcafix/` (copy of `config-prefix-backupnfs/` with only the tidb1-3
image tag and `SUT_SHORT` build arg changed). Build log: `logs/build-rcafix.log`
(`applying /patches/rcafix/recovered-table-crashes-every-tidb.patch`, `Release Version: v8.5.2`,
`Git Commit Hash: f43a1332...`).

Build note: the patch set is `antithesis/patches/rcafix/` (a copy of the fix, selected with
`--build-arg PATCH_SET=rcafix`, the harness's existing patch mechanism). The build used
`config-prefix-rcafix/tidb-ramdisk.Dockerfile`, which is `tidb/Dockerfile` with the clone, Go
module cache, Go build cache and TMPDIR on tmpfs mounts in a single RUN step: the host disk had
1-3 GB free, and the plain `tidb/Dockerfile` build was stopped before it filled it. Same ref,
toolchain (golang:1.24.13-bookworm), patch application, flags and instrumentation check. Build
time ~5 min.

```
docker build -f antithesis/config-prefix-rcafix/tidb-ramdisk.Dockerfile antithesis/ \
  --build-arg SUT_REF=f43a13324440f92209e2a9f04c0bbe9cf763978d \
  --build-arg TOOLCHAIN_IMAGE=golang:1.24.13-bookworm --build-arg PATCH_SET=rcafix \
  -t linkedin-tidb-tidb:f43a1332-rcafix
docker build -f antithesis/tidb-node/Dockerfile antithesis/tidb-node \
  --build-arg SUT_SHORT=f43a1332-rcafix --build-arg SUT_REF=f43a13324440f92209e2a9f04c0bbe9cf763978d \
  -t linkedin-tidb-tidb-node:f43a1332-rcafix
```

Result (`logs/patched-v8.5.2-flashback-partitioned.out`): same timing up to the recover, then

```
[   6.98s] FLASHBACK TABLE test.t ok after 0.54s
[   6.99s] stored columns via :10080/schema/test/t: [('id',0,5,1), ('a',1,5,2), ('b',2,5,3), ('c',3,5,4)]   <- x removed
[   7.52s] ADD COLUMN ok after 0.54s
[  12.63s .. 68.31s] probe 0..11: all three servers ok ((1, 1, 'a', 1, 9), (2, 2, 'b', 2, 9))
stored columns final: [('id',0,5,1), ('a',1,5,2), ('b',2,5,3), ('c',3,5,4), ('y',4,5,6)]
ADMIN SHOW DDL JOBS: add column synced / recover table synced / drop table synced / drop column synced / create table synced
tidb1/2/3 panic lines: 0
```

Follow-up on the patched cluster: `INSERT` (1 row), `UPDATE test.t SET y=7` (matched 1, changed 1),
`ADMIN CHECK TABLE` ok, `information_schema.columns` = id, a, b, c, y. `RECOVER TABLE`
(`patched-v8.5.2-recover-partitioned.out`) and the non-partitioned table
(`patched-v8.5.2-flashback-nonpartitioned.out`, `patched-v8.5.2-nonpartitioned-followup.out`:
INSERT, UPDATE, SHOW CREATE TABLE all correct) also have no panic and no stale column.
The data of the dropped column is not exposed or lost: rows read back as before.

## Logs

`logs/`: `<version>-<case>.out` is the script output; `<version>-<case>-tidbN.log` is
`docker logs` of each TiDB container (supervisor restarts included); `*-followup*.out` are the extra
statements above; `build-rcafix.log` is the patched image build.
