# Adversarial review: `count-star-skips-select-check`

The reviewer's job was to defend TiDB: to explain the failure as something the test setup
caused (patches, build, configuration, faults, or a checker that demands more than TiDB promises).
Nothing does.

**Verdict: stands.**

- Violation write-up: [../violations/count-star-skips-select-check.md](../violations/count-star-skips-select-check.md)
- Root-cause analysis: [../rca/count-star-skips-select-check.md](../rca/count-star-skips-select-check.md)

**The finding.** On TiDB v8.5.8 (`8b857efa`), a user with no SELECT privilege on a table can run
`SELECT COUNT(*)`, `SELECT Count(*)`, `SELECT COUNT(1)`, `SELECT 1 FROM t` and
`SELECT EXISTS(SELECT 1 FROM t)` against it and get results. Lowercase `count(*)` and any statement
that reads a column are refused. v8.5.2 refuses all of them.

## 1. Did the harness change TiDB?

No.

- **Patches:** `antithesis/patches/common/` holds only an empty `.gitkeep`. The Dockerfile's
  patch loop (`antithesis/tidb/Dockerfile`, `PATCH_SET=common`) therefore applies nothing. No
  patch touches the planner or the privilege code.
- **Build:** the image is built from the upstream commit `8b857efa`. The only change to it is
  the Antithesis Go SDK being added to `go.mod` and the build using `-toolexec=antithesis-go-toolexec`,
  which adds coverage callbacks. That cannot change how function names are compared.
- **The decisive check:** the official PingCAP release image `pingcap/tidb:v8.5.8`, pulled from
  Docker Hub and not built by us, behaves the same way. Its `tidb_version()` reports
  `Git Commit Hash: 8b857efa…`. It was run with no config file, on unistore, against the repro
  script. As user `u` (`GRANT USAGE` only) and as user `v` (SELECT granted, then revoked), it
  returned:

  | Statement | Result on the official v8.5.8 image |
  |---|---|
  | `SELECT COUNT(*) FROM d.t` | `3`, **allowed** |
  | `SELECT Count(*) FROM d.t` | `3`, **allowed** |
  | `SELECT COUNT(1) FROM d.t` | `3`, **allowed** |
  | `SELECT 1 FROM d.t` | three rows, **allowed** |
  | `SELECT EXISTS(SELECT 1 FROM d.t)` | `1`, **allowed** |
  | `SELECT count(*) FROM d.t` | ERROR 1142, denied |
  | `SELECT a FROM d.t`, `... WHERE secret='y'` | ERROR 1143, denied |

  Our instrumented `linkedin-tidb-tidb:8b857efa` image gave exactly the same table. Our
  instrumented `linkedin-tidb-tidb:f43a1332` image (v8.5.2) refused every statement with
  ERROR 1142.
- **Entrypoint:** `antithesis/tidb-node/entrypoint.sh` starts `tidb-server` with store, PD
  addresses, ports, advertise address and `--config /config/tidb.toml`. It passes no flag about
  security or grants. The compose services pass no extra arguments.

## 2. Is a configuration setting causing it?

No.

- `antithesis/config/tidb.toml` sets only `performance.max-procs = 2` and `log.level = "info"`.
  There is no `skip-grant-table`, no `[security]` section, and no setting that touches
  privileges.
- The local reproductions above ran with **no config file at all**, so they used TiDB's
  defaults. The behaviour is the default behaviour of v8.5.8.

## 3. Does it need faults?

No.

- It reproduces on a single standalone `tidb-server --store=unistore`, idle, with no network,
  no TiKV, no PD and no faults.
- In the Antithesis run it is not a propagation delay. In Timeline B of the root-cause
  analysis, the REVOKE and the allowed `SELECT 1 … LIMIT 1` ran on the same server (tidb2),
  56 s apart. That server refused the same user's column reads in between. A user that never
  had any privilege (`u` locally) gets the same result.

## 4. Is the checker asking for more than TiDB promises?

No.

- **What the checker requires.** `sec_access` (`antithesis/driver/tidb_driver/rules_sec.py`)
  judges a no-column SELECT only when `privcheck.judge_priv` says SELECT is gone at every level
  (global `*.*`, db `secdb.*`, table `secdb.data`) and through every role, at least one removal
  was an acknowledged REVOKE, DROP USER or RENAME USER, and the session logged in after the
  removal reached its server (0 s on the same server, 10 s on any other). Inconclusive errors
  are not judged.
- **No column grant could explain it.** The workload never grants column-level privileges.
  `LEVELS = ["global", "db", "table"]` in `model.py`, and no rule issues `GRANT SELECT(col)`.
  A column grant would make `COUNT(*)` legal, but none exists. The same session's column reads
  were refused with ERROR 1143 milliseconds earlier, which confirms the user held no SELECT.
- **MySQL's documented semantics.** The MySQL 8.0 reference manual, *Privileges Provided*,
  says SELECT "enables rows to be selected from tables in a database. `SELECT` statements
  require the `SELECT` privilege only if they actually access tables. Some `SELECT` statements
  do not access tables and can be executed without permission for any database", and gives
  `SELECT 1+1` as the example
  (https://dev.mysql.com/doc/refman/8.0/en/privileges-provided.html). `SELECT COUNT(*) FROM t`
  and `SELECT 1 FROM t` both access table `t`. The exemption covers only statements with no
  table. TiDB's own code encodes the rule for `COUNT(*)`: `collectPrivsForCount` asks for
  `(SELECT, db, table, "*")`, meaning SELECT on the table or on any one of its columns. But it
  applies the rule only to the lowercase spelling `count`.
- **TiDB's documented semantics.** TiDB's *Privilege Management* page
  (https://docs.pingcap.com/tidb/stable/privilege-management) says that GRANT, REVOKE,
  CREATE USER and DROP USER "will take effect immediately", and calls column-level privileges
  (from v8.5.6) "MySQL-compatible". Nowhere does it say that a query that reads no column needs
  no privilege.
- **TiDB's own inconsistency.** `count(*)` is refused but `COUNT(*)` is allowed. The same
  statement gets a different authorization result depending on how the function name is
  capitalized. No documented semantics could intend that.
- **Upstream agrees it is a bug.** pingcap/tidb#71495, fixed on `release-8.5` by PR #71490
  ("planner: fix SELECT privilege bypass for constant-only table reads"). No tagged release
  contains the fix yet (see the root-cause analysis).

## 5. Does it reproduce?

Yes: across many timelines, in two runs, and locally, always by the same mechanism.

- **Run `165b47f00f7333a97561b9e322673510-68-0` (iterate-2):** the check failed 92 times and
  passed 70 times. The first failure was at vtime ~37.8. The failures were 51 `COUNT(*)` and
  41 `SELECT 1 … LIMIT 1`. They covered all three TiDB servers, direct and HAProxy connections,
  and removal by REVOKE, DROP USER and RENAME USER. All 70 passes were logins refused for
  dropped users. TiDB never refused one of these statements at the statement itself.
- **Run `589e9af31f2a55dc0cae852685c18c10-68-0` (iterate-3, a later driver):** the same check
  failed 243 times and passed 218 times. The first failing example was input_hash
  `3673689727939855109` at vtime 36.99, about 0.03 s after the driver logged acknowledged
  `REVOKE SELECT ON secdb.data` statements (tidb1, tidb2) at vtime 36.96.
- **Locally:** the repro script gives identical results on our instrumented v8.5.8 image and on
  the official `pingcap/tidb:v8.5.8` image. The v8.5.2 image refuses every statement.
- **Mechanism:** every case is a SELECT that references no column of the table. The
  root-cause analysis traces this to the v8.5.6 column-privilege backport: `buildDataSource`
  adds no table-level requirement, and the `COUNT` special case compares the function name
  case-sensitively.

## Things the reviewer could not check

- The v8.5.2 control run (`ccff66bf…`) was not queried. That query was outside this review's
  allowed scope. The local v8.5.2 control (every statement refused) stands in for it.
- The run-level searches for the exact statement mix in run `589e9af3` returned no driver
  records through `output_text` matching. Its count (243 failures) comes from
  `snouty runs properties`, and its first example from `snouty runs property` and `logs`.

**Verdict: stands.** TiDB v8.5.8 does this with no patches, no configuration and no faults,
built by PingCAP itself, and it contradicts MySQL's documented rule that a SELECT which accesses
a table needs SELECT on it.
