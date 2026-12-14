# A SELECT that reads no column skips the SELECT privilege check

- **Finding name:** `count-star-skips-select-check`
- **Guarantee:** [Guarantee 1](../../../speedrun-report.md#guarantee-1): a user whose SELECT privilege was revoked (or who never had it) cannot read the table
- **Version:** TiDB v8.5.8, [`8b857efa`](https://github.com/pingcap/tidb/commit/8b857efa20363d50a8fa2ea7dd9809a85a61b115)
- **Summary in the report:** [the finding](../../../speedrun-report.md#count-star-skips-select-check)
- **The proposed fix:** [count-star-skips-select-check.patch](../../fixes/count-star-skips-select-check.patch) ([Fix](#fix))
- **Evidence:** the failing runs [`165b47f0`](https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0) (92 failures) and [`589e9af3`](https://honey-whale.antithesis.com/run?run_id=589e9af31f2a55dc0cae852685c18c10-68-0) (243 failures, first at input hash `3673689727939855109`, vtime 36.99), at the moments below; a manual reproduction on an idle server ([Symptom](#symptom))

**Where it failed.** The check "a SELECT that reads no column, needing a revoked privilege, was
refused" failed 92 times in run `165b47f0` (`165b47f00f7333a97561b9e322673510-68-0`), from vtime
37.8 s on: 51 times on `SELECT COUNT(*) FROM secdb.data` and 41 times on
`SELECT 1 FROM secdb.data LIMIT 1`. Every one of the 92 was the statement returning rows. The
statements of the same check that were refused (70) were refused at login (the user had been
dropped), never at the statement. The eight failures below were sampled across the run; they cover
all three TiDB servers, direct and HAProxy connections, revocation by REVOKE, DROP USER and RENAME
USER, and both statement forms. There are no logs-explorer links (no session ID was recorded for
these runs); open each moment, given by its input hash and vtime, from the
[run page](https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0).

| Timeline | Statement, user, server | How SELECT was removed | Failure | Log |
|---|---|---|---|---|
| [Timeline A](#timeline-a) | `SELECT COUNT(*)`, `wl_u0`, tidb3 (direct) | `REVOKE SELECT` on tidb2, 26.4 s earlier | allowed, at vtime 65.83 | run `165b47f0…-68-0`, moment `8270997072091128878` @ 65.826 |
| [Timeline B](#timeline-b) | `SELECT 1 … LIMIT 1`, `wl_u0`, tidb2 (HAProxy) | `REVOKE SELECT` on tidb2 (same server), 49.4 s earlier | allowed, at vtime 94.99 | run `165b47f0…-68-0`, moment `-6219379471869860696` @ 94.988 |
| Timeline C | `SELECT COUNT(*)`, `wl_u3`, tidb1 (HAProxy) | `DROP USER` on tidb2, 17.9 s earlier | allowed, at vtime 74.81 | run `165b47f0…-68-0`, moment `-6467806701139530163` @ 74.814 |
| Timeline D | `SELECT COUNT(*)`, `wl_u0`, tidb3 (HAProxy) | `RENAME USER` on tidb3, 24.5 s earlier | allowed, at vtime 120.81 | run `165b47f0…-68-0`, moment `6604586283693959040` @ 120.81 |
| Timeline E | `SELECT 1 … LIMIT 1`, `wl_u0`, tidb1 (HAProxy) | `REVOKE SELECT` on tidb3, 45.1 s earlier | allowed, at vtime 88.46 | run `165b47f0…-68-0`, moment `1692403607193039016` @ 88.46 |
| Timeline F | `SELECT COUNT(*)`, `wl_u2`, tidb1 (direct) | `DROP USER` on tidb3, 34.1 s earlier | allowed, at vtime 71.70 | run `165b47f0…-68-0`, moment `-4733689040894475633` @ 71.70 |
| Timeline G | `SELECT 1 … LIMIT 1`, `wl_u2`, tidb2 (HAProxy) | `DROP USER` on tidb1, 12.6 s earlier | allowed, at vtime 105.41 | run `165b47f0…-68-0`, moment `8928235191546194272` @ 105.41 |
| Timeline H | `SELECT COUNT(*)`, `wl_u0`, tidb2 (HAProxy) | `REVOKE SELECT` on tidb2 (same server), 24.2 s earlier | allowed, at vtime 104.02 | run `165b47f0…-68-0`, moment `-880428254242978884` @ 104.02 |

## Symptom

The workload's checker logged, for Timeline A:

```text
65.82632  [driver] FAIL Always "a SELECT that reads no column, needing a revoked privilege, was refused"
65.82766  [driver] {"user":"wl_u0","target":"tidb3","code":0,"error":"",
                    "g1_latest":{"kind":"revoke","server":"tidb2","since":39.1755,
                                 "stmt":"REVOKE SELECT ON secdb.data FROM 'wl_u0'@'%'"},
                    "g1_must_refuse":true,"g1_revoked_now":true,"new_session":true,
                    "op":"sec_access","outcome":"allowed","priv":"SELECT","server":"tidb3",
                    "statement":"SELECT COUNT(*) FROM secdb.data","t":65.594}
```

User `wl_u0` lost SELECT on `secdb.data` 26 seconds earlier (the REVOKE was acknowledged, and the
same server refused a column read by the same user milliseconds before). It then opened a new
session and ran `SELECT COUNT(*) FROM secdb.data`. TiDB returned the row count instead of
`ERROR 1142 (42000): SELECT command denied`.

It is not a delay in spreading the revocation to the other servers. The same thing happens on
the server that ran the REVOKE, minutes later, and with a user that never had any privilege. A
manual reproduction on the same v8.5.8 build, as a user `g` with no privileges at all:

| Statement as `g` | Result |
|---|---|
| `SELECT COUNT(*) FROM secdb.data` | `3` (allowed) |
| `SELECT Count(*) FROM secdb.data` | `3` (allowed) |
| `select count(*) from secdb.data` | ERROR 1142 (denied) |
| `SELECT 1 FROM secdb.data LIMIT 1` | `1` (allowed) |
| `SELECT COUNT(v) FROM secdb.data`, `SELECT v ... WHERE id = 1` | ERROR 1143 (denied) |

So any authenticated user can learn the row count of any table, and test whether a table holds
rows matching a condition only if it uses no column (`SELECT 1 FROM t LIMIT 1`). The outcome of
`COUNT(*)` depends on how the client spells the function name.

## How the tests got there

In [Timeline A](#timeline-a):

| vtime | What happened | Rule or check |
|---|---|---|
| 36.41 | `GRANT SELECT ON secdb.data TO 'wl_u0'@'%'` (tidb1) | `sec_grant` |
| 38.79 | `REVOKE SELECT ON secdb.data FROM 'wl_u0'@'%'` on tidb2, acknowledged | `sec_revoke` |
| 39.94 | `REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'wl_u0'@'%'` on tidb2 | `sec_revoke` |
| 40.01–40.66 | `wl_u0` is refused `SELECT COUNT(v)`, `SELECT SUM(v) … WHERE id > 0`, `SELECT v … WHERE id = 1` with ERROR 1143 on tidb1, tidb2, tidb3 | `sec_access` |
| 65.59 | New session of `wl_u0` on tidb3: `SELECT v FROM secdb.data WHERE id = 1` → ERROR 1143 | `sec_access` |
| 65.59 | Same user, tidb3: `SELECT COUNT(*) FROM secdb.data` → rows returned | `sec_access`, check "a SELECT that reads no column, needing a revoked privilege, was refused" |

Faults (network partitions, node throttling) were active in the run, but they played no part: the
statement fails the same way on an idle cluster (the local run without faults showed it 62 times).

## What the logs show

<a id="timeline-a"></a>
### Timeline A: `COUNT(*)` on tidb3, after a REVOKE on tidb2

Run `165b47f00f7333a97561b9e322673510-68-0`, moment input_hash `8270997072091128878`, vtime
65.826, at the failing check.

```text
38.79318  [tidb2]  ["CRUCIAL OPERATION"] [sql="REVOKE SELECT ON secdb.data FROM 'wl_u0'@'%'"] [user=root@%]
38.80005  [driver] {"user":"wl_u0","op":"sec_revoke","outcome":"ok","priv":"SELECT","server":"tidb2","t":38.566}
…
40.01372  [tidb2]  ["compile SQL failed"] [error="[planner:1143]SELECT command denied to user 'wl_u0'@'%'
                   for column 'v' in table 'data'"] [SQL="SELECT COUNT(v) FROM secdb.data"]
40.09844  [tidb1]  ["compile SQL failed"] [error="[planner:1143]SELECT command denied … for column 'v'
                   in table 'data'"] [SQL="SELECT COUNT(v) FROM secdb.data"]
…
65.80571  [tidb3]  ["compile SQL failed"] [error="[planner:1143]SELECT command denied to user 'wl_u0'@'%'
                   for column 'id' in table 'data'"] [SQL="SELECT v FROM secdb.data WHERE id = 1"]
65.82632  [driver] FAIL Always "a SELECT that reads no column, needing a revoked privilege, was refused"
65.82766  [driver] {"user":"wl_u0","target":"tidb3","code":0,"outcome":"allowed","server":"tidb3",
                    "new_session":true,"since_change":25.69,
                    "statement":"SELECT COUNT(*) FROM secdb.data","t":65.594}
```

What this shows:
- **tidb3 knew about the revocation.** At 65.806 it refused `wl_u0` a column read with ERROR 1143,
  20 ms before it accepted `SELECT COUNT(*)` from the same user. The privilege cache was current;
  the statement was simply never checked.
- **No error was logged for the `COUNT(*)`.** Refused statements leave a "compile SQL failed" line
  at the planner; the `COUNT(*)` left none, because the planner asked for no privilege at all.

<a id="timeline-b"></a>
### Timeline B: `SELECT 1 … LIMIT 1` on the server that ran the REVOKE

Run `165b47f00f7333a97561b9e322673510-68-0`, moment input_hash `-6219379471869860696`, vtime
94.988, at the failing check.

```text
38.79318  [tidb2]  ["CRUCIAL OPERATION"] [sql="REVOKE SELECT ON secdb.data FROM 'wl_u0'@'%'"] [user=root@%]
38.80005  [driver] {"user":"wl_u0","target":"tidb2","op":"sec_revoke","outcome":"ok","priv":"SELECT",
                    "server":"tidb2","t":38.566}
…
82.04182  [tidb2]  ["compile SQL failed"] [error="[planner:1143]SELECT command denied to user 'wl_u0'@'%'
                   for column 'id' in table 'data'"] [SQL="SELECT SUM(v) FROM secdb.data WHERE id > 0"]
83.38777  [tidb2]  ["compile SQL failed"] [error="[planner:1143]SELECT command denied … for column 'id'
                   in table 'data'"] [SQL="DELETE FROM secdb.data WHERE id = 32"]
…
94.98766  [driver] FAIL Always "a SELECT that reads no column, needing a revoked privilege, was refused"
94.98788  [driver] {"user":"wl_u0","target":"haproxy","code":0,"outcome":"allowed","server":"tidb2",
                    "new_session":true,"since_change":42.07,
                    "statement":"SELECT 1 FROM secdb.data LIMIT 1","t":94.754}
```

What this shows:
- **No propagation is involved.** The REVOKE ran on tidb2, which reloads its own cache before
  acknowledging; 56 seconds later the same server accepted `SELECT 1 FROM secdb.data LIMIT 1`
  while refusing every statement from that user that named a column.

Across the run, a search over all events of this check found 92 failures (51 `COUNT(*)`, 41
`SELECT 1 … LIMIT 1`) and no statement of these two forms refused by TiDB at the statement; the
70 passes were all refused logins of dropped users. Over the same period, the column-reading
forms (`SELECT v`, `SELECT COUNT(v)`, `SELECT SUM(v)`) were refused 78 times at the statement.
(7 failures of the main check on `SELECT SUM(v) … WHERE id > 0`, all one statement at vtime ~69.4
in branches of one history, by a dropped user on another server, are a different matter and are
not explained by this finding.)

## Root cause

TiDB decides which privileges a SELECT needs while it plans the query. Since column-level
privileges arrived (v8.5.6), the planner no longer asks for "SELECT on the table" when it opens a
table; it asks for SELECT on each column the query references. A query that references no column
of the table therefore asks for nothing, and the check passes for anyone who can log in. There is
one special case meant to cover `COUNT(*)`, but it compares the function name case-sensitively
against `"count"`, while the parser keeps the name as the user typed it. So only the lowercase
spelling is checked.

Precisely, at the tested commit:

1. **Privileges come only from `visitInfo`.** The planner collects `visitInfo` entries
   ([`src/tidb/pkg/planner/core/planbuilder.go:84-99`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/planbuilder.go#L84));
   `CheckPrivilege` verifies exactly those and nothing else
   ([`src/tidb/pkg/planner/core/optimizer.go:130-155`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/optimizer.go#L130)).
   An empty list means "allowed".
2. **Opening a table adds no SELECT requirement.** `buildDataSource`
   ([`src/tidb/pkg/planner/core/logical_plan_builder.go:5072`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/logical_plan_builder.go#L5072))
   and `buildSelect`, which builds the FROM clause at
   [`logical_plan_builder.go:4428`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/logical_plan_builder.go#L4428), append no
   `visitInfo` for the table.
3. **Column references add column-level requirements.** Each resolved column is pre-collected by
   `precollectColNames`
   ([`src/tidb/pkg/planner/core/expression_rewriter.go:2856-2876`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L2856))
   and turned into `(SELECT, db, table, column)` entries by `appendColNamesToVisitInfo`
   ([`expression_rewriter.go:2817-2852`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L2817),
   flushed at [`:303-307`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L303)). That is why
   `SELECT v …`, `COUNT(v)`, `SUM(v) … WHERE id > 0` and `DELETE … WHERE id = n` are refused with
   ERROR 1143 (column access denied).
4. **The `COUNT(*)` special case is case-sensitive.** `collectPrivsForCount`
   ([`expression_rewriter.go:2510-2540`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L2510))
   adds `(SELECT, db, table, "*")`, where column `"*"` means "the table, or any one of its
   columns" ([`src/tidb/pkg/privilege/privileges/cache.go:1429-1433`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/privilege/privileges/cache.go#L1429),
   [`cache.go:1620`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/privilege/privileges/cache.go#L1620)), with ERROR 1142 (table
   access denied). It is called only when `v.F == ast.AggFuncCount`
   ([`expression_rewriter.go:1517`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/planner/core/expression_rewriter.go#L1517)), and
   `ast.AggFuncCount` is `"count"`
   ([`src/tidb/pkg/parser/ast/functions.go:762`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/parser/ast/functions.go#L762)). The
   parser builds `COUNT(*)` as `AggregateFuncExpr{F: $1, Args: [1]}`
   ([`src/tidb/pkg/parser/parser.y:8559-8566`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/parser/parser.y#L8559)) where `$1` is the
   identifier exactly as written (`v.ident = lit`,
   [`src/tidb/pkg/parser/lexer.go:246`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/parser/lexer.go#L246); the keyword table is
   case-insensitive, [`src/tidb/pkg/parser/misc.go:943`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/parser/misc.go#L943)). The
   name is lowercased only later, when the aggregate is built for execution
   ([`src/tidb/pkg/expression/aggregation/base_func.go:45`](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/pkg/expression/aggregation/base_func.go#L45)),
   so every spelling executes the same, but only `count` is checked.

Every row of the table:

| Statement | `visitInfo` produced | Result |
|---|---|---|
| `SELECT COUNT(*) FROM secdb.data` | none (`"COUNT" != "count"`, and `*` becomes the constant `1`, no column) | allowed |
| `SELECT Count(*) FROM secdb.data` | none (same) | allowed |
| `select count(*) from secdb.data` | `(SELECT, secdb, data, "*")` from `collectPrivsForCount` | ERROR 1142 |
| `SELECT 1 FROM secdb.data LIMIT 1` | none (no column, no `count`) | allowed |
| `SELECT COUNT(v) …`, `SELECT v … WHERE id = 1` | `(SELECT, secdb, data, v)` (and `id`) from the column references | ERROR 1143 |

The same gap lets through `COUNT(*) OVER ()` (a window function, not an `AggregateFuncExpr`) and
`EXISTS (SELECT 1 FROM t)`.

## Fix

**The patch:** [count-star-skips-select-check.patch](../../fixes/count-star-skips-select-check.patch)

Two changes in the planner, plus a regression test:

1. **Every table read by a SELECT requires "SELECT on the table or on any of its columns".** The
   body of `collectPrivsForCount` becomes a `PlanBuilder` method, `appendAnyColumnSelectPriv(names)`,
   and `buildSelect` calls it on the output names of its FROM clause once the query block is
   built (after the column-level entries, so a query that names a forbidden column still reports
   ERROR 1143 first, as before). For each base table (or view, by its own name) it adds
   `(SELECT, db, table, "*")` with ERROR 1142 (ERROR 1356 inside a view definition, matching the
   column checks).
   This is MySQL's rule: reading rows needs some SELECT privilege on the table, and a
   column-level grant on any one column is enough. It does not weaken or change column-level
   checks: a user who reads column `v` still needs SELECT on `v`, which already implies the `"*"`
   requirement. Only SELECT query blocks are affected (including subqueries, `INSERT … SELECT`,
   `CREATE TABLE … SELECT`), not the target tables of UPDATE or DELETE, which MySQL does not
   require SELECT on unless a column is read.
2. **`COUNT` is matched case-insensitively** (`strings.EqualFold(v.F, ast.AggFuncCount)`), so the
   existing `COUNT(*)` rule also applies to `COUNT`/`Count`. It is now redundant with change 1 for
   plain queries, but keeps the rule correct wherever it is reached.

The test (`TestSelectWithoutColumnNeedsSelectPrivilege` in
`pkg/privilege/privileges/privileges_test.go`) checks that a user with no privilege is refused
`COUNT(*)`, `Count(*)`, `count(*)`, `COUNT(1)`, `SELECT 1 … LIMIT 1`, `COUNT(*) OVER ()` and
`EXISTS (SELECT 1 …)`; that a single column grant `SELECT(v)` allows all of them but not reading
`id`; and that after `GRANT SELECT` then `REVOKE SELECT` on the table they are refused again.

**How it was checked:** not run in Antithesis (an upstream fix exists); checked locally. The patch applies to v8.5.8 (`git apply --check`) and
`go build ./pkg/planner/core/` succeeds. With Go 1.25.12, `go test -tags=intest
./pkg/privilege/privileges/` passes on the patched tree (the whole package, including the
existing column-privilege, view, role, temporary-table, plan-cache and EXPLAIN/TRACE tests), and
the new test fails on the unpatched tree (`SELECT COUNT(*) FROM test.nc`: "An error is expected
but got nil"). Other packages' tests (planner, executor, integration tests) were not run.
Result: partial, local only: the patch builds, the privilege package tests pass, and the new
regression test fails without the patch and passes with it.

## Comparison with upstream

- **Already known upstream:** yes. [pingcap/tidb#71495](https://github.com/pingcap/tidb/issues/71495), fixed on the `release-8.5` branch by [pingcap/tidb#71490](https://github.com/pingcap/tidb/pull/71490) ("planner: fix SELECT privilege bypass for constant-only table reads", commit `f6bed7b2d1`, 2026-10-02). **No tagged release contains it yet:** v8.5.8, the latest release, still has the bug, and so do v8.5.6 and v8.5.7. It came in with the v8.5.6 backport of column-level privileges (`d3f35a3d5b`, from #61741 via #66536). v8.5.2, LinkedIn's version, is not affected.
- **Latest `master`:** not affected (its `buildDataSource` adds a table-level SELECT requirement for every table read; reading check only).
- **Verdict: same.** The upstream fix adds, in `buildDataSource`, a `(SELECT, db, table, "*")` requirement for every table read inside a SELECT (table-level SELECT, or SELECT on any column), with the view-invalid error inside views. Our patch adds the same `"*"` requirement from `buildSelect` over the FROM clause's output, with the same view handling, and also makes the `COUNT` name match case-insensitive. Same mechanism, equivalent fix; upstream places it one level lower (per data source), which also covers table reads that don't come through a SELECT's FROM output.
- **Suggested note for LinkedIn:** don't upgrade to v8.5.6–v8.5.8 without the fix from #71490 (wait for the next 8.5 patch release that includes it).
