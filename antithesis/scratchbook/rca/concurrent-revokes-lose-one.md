# Two concurrent table-level REVOKEs: the internal transaction's automatic retry writes back a stale privilege set

- **Finding name:** `concurrent-revokes-lose-one`
- **Guarantee:** [Guarantee 1](../../../speedrun-report.md#guarantee-1): "a revoked privilege is refused to new sessions"
- **Version:** TiDB v8.5.2, `f43a1332` (f43a13324440f92209e2a9f04c0bbe9cf763978d)
- **Summary in the report:** [the finding](../../../speedrun-report.md#concurrent-revokes-lose-one)
- **The proposed fix:** [concurrent-revokes-lose-one.patch](../../fixes/concurrent-revokes-lose-one.patch) ([Fix](#fix))
- **Evidence:** the failing runs [`48e9ba2f`](https://honey-whale.antithesis.com/run?run_id=48e9ba2fb7504b820a525feb9cf4ae14-68-0) and [`ccff66bf`](https://honey-whale.antithesis.com/run?run_id=ccff66bf55afa85bcdde621647a5236f-68-0) at the moments below, and the local reproduction [repro/concurrent-revokes-tally.py](../repro/concurrent-revokes-tally.py)

**Where it failed.** Two failing timelines, one in each of two runs on v8.5.2: `48e9ba2f`
(`48e9ba2fb7504b820a525feb9cf4ae14-68-0`) and `ccff66bf` (`ccff66bf55afa85bcdde621647a5236f-68-0`).
There are no logs-explorer links (no session ID was recorded for these runs); open each moment,
given by its input hash and vtime, from the run page.

| Timeline | Servers involved | Failure | Moment |
|---|---|---|---|
| [Timeline A](#timeline-a) | REVOKE UPDATE on tidb1 races REVOKE DROP on tidb3; check on tidb1 | "a statement needing a revoked privilege was refused", at vtime 82.15 | [`48e9ba2f`](https://honey-whale.antithesis.com/run?run_id=48e9ba2fb7504b820a525feb9cf4ae14-68-0), input hash `-7393683573862585258`, vtime 82.15 |
| [Timeline B](#timeline-b) | REVOKE SELECT and GRANT DROP both on tidb3; check on tidb1 | the same check, at vtime 123.0 | [`ccff66bf`](https://honey-whale.antithesis.com/run?run_id=ccff66bf55afa85bcdde621647a5236f-68-0), input hash `-501937723327988407`, vtime 123.0 |

## Symptom

```text
82.15335  [driver]  {"op":"sec_access","user":"wl_u2","target":"haproxy","server":"tidb1",
                     "new_session":true,"g1_must_refuse":true,"priv":"UPDATE",
                     "statement":"UPDATE secdb.data SET v = v + 1 WHERE id = 1",
                     "outcome":"allowed","code":0, …}
82.15269  [driver]  FAIL Always "a statement needing a revoked privilege was refused"
                    details: revocations = [
                      REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'wl_u2'@'%'  (tidb3, acked 65.09),
                      REVOKE UPDATE ON secdb.data FROM 'wl_u2'@'%'          (tidb1, acked 64.40),
                      REVOKE UPDATE ON secdb.* FROM 'wl_u2'@'%'             (tidb1, acked 59.40) ]
```

The user `wl_u2` had its UPDATE privilege removed at every level: the database grant, the
table grant on `secdb.data`, and the global grant. Every one of those REVOKEs returned OK. About
17 s later a brand-new session of `wl_u2` on tidb1 (the same server that ran the table-level
REVOKE) updated `secdb.data` successfully.

This is not a stale cache. TiDB itself reports, in `SHOW GRANTS`, that `wl_u2` still holds
`UPDATE ON secdb.data`: the privilege was put back in the grant table (`mysql.tables_priv`) by
another, concurrent REVOKE.

## How the tests got there

In [Timeline A](#timeline-a):

| vtime | What happened | Rule or check |
|---|---|---|
| 62.19–63.52 | `wl_u2` is granted SELECT, UPDATE and DROP on `secdb.data` (row in `mysql.tables_priv` = `Select,Update,Drop`) | [`sec_grant`](../../../speedrun-tests.md#sec_grant) |
| 64.587 | tidb1 starts `REVOKE UPDATE ON secdb.data FROM 'wl_u2'@'%'` | [`sec_revoke`](../../../speedrun-tests.md#sec_revoke) |
| 64.594 | 7 ms later, tidb3 starts `REVOKE DROP ON secdb.data FROM 'wl_u2'@'%'` on the same row | [`sec_revoke`](../../../speedrun-tests.md#sec_revoke) |
| 64.609 | tidb3's commit hits a write conflict with tidb1's committed REVOKE on `mysql.tables_priv`; tidb3 retries its internal transaction automatically | TiDB |
| 64.613 | The retry replays the UPDATE computed before the conflict: `Table_priv='Select,Update'` | TiDB |
| 64.638 / 64.699 | Both REVOKEs return OK to the client | [`sec_revoke`](../../../speedrun-tests.md#sec_revoke) |
| 65.47 | `REVOKE SELECT ON secdb.data` (tidb3) leaves the row as `Update` | [`sec_revoke`](../../../speedrun-tests.md#sec_revoke) |
| 65.09, 66.18–66.34 | `REVOKE ALL PRIVILEGES, GRANT OPTION FROM wl_u2` (global level only) on tidb3 and tidb1 | [`sec_revoke`](../../../speedrun-tests.md#sec_revoke) |
| 66.00 | `SHOW GRANTS FOR wl_u2` returns `GRANT UPDATE ON secdb.data` | [`sec_show_grants`](../../../speedrun-tests.md#sec_show_grants) |
| 79.43 | `GRANT SELECT ON secdb.data … WITH GRANT OPTION` (tidb3) | [`sec_grant`](../../../speedrun-tests.md#sec_grant) |
| 81.88 | `SHOW GRANTS` returns `GRANT SELECT,UPDATE ON secdb.data … WITH GRANT OPTION` | [`sec_show_grants`](../../../speedrun-tests.md#sec_show_grants) |
| 81.92–82.15 | New `wl_u2` session through HAProxy lands on tidb1; the UPDATE is allowed; the check fails | [`sec_access`](../../../speedrun-tests.md#sec_access) |

No fault is needed for the mechanism: it is two healthy TiDB servers running administrative
statements on the same grant row at the same time.

## What the logs show

<a id="timeline-a"></a>
### Timeline A: REVOKE UPDATE (tidb1) and REVOKE DROP (tidb3) on the same table grant

At the failing check: run
`48e9ba2fb7504b820a525feb9cf4ae14-68-0`, input_hash `-7393683573862585258`; the vtimes below are
on that timeline (`snouty runs logs 48e9ba2fb7504b820a525feb9cf4ae14-68-0 --begin-vtime 40 -7393683573862585258 83`).

```text
62.19  driver  {"op":"sec_grant","level":"table","priv":"SELECT","outcome":"ok","user":"wl_u2"}
62.25  driver  {"op":"sec_grant","level":"table","priv":"UPDATE","outcome":"ok","user":"wl_u2"}
62.29  driver  {"op":"sec_grant","level":"table","priv":"DROP","outcome":"ok","user":"wl_u2"}
63.52  driver  {"op":"sec_grant","level":"table","priv":"UPDATE","outcome":"ok","user":"wl_u2"}

64.587 tidb1   ["CRUCIAL OPERATION"] [conn=2392850520] [sql="REVOKE UPDATE ON secdb.data FROM 'wl_u2'@'%'"]
64.594 tidb3   ["CRUCIAL OPERATION"] [conn=3909091466] [sql="REVOKE DROP ON secdb.data FROM 'wl_u2'@'%'"]
64.609 tidb3   [WARN] [session.go:808] [sql] [label=internal]
               [error="[kv:9007]Write conflict, txnStartTS=471081619205652500,
                conflictStartTS=471081619205652490, conflictCommitTS=471081619205652504,
                key={tableID=12, tableName=mysql.tables_priv, handle=60001}, …
                reason=Optimistic [try again later]"]
64.611 tidb3   [WARN] [session.go:1096] [retrying] [retryCnt=0] [queryNum=0] [sql=begin]
64.613 tidb3   [WARN] [session.go:1096] [retrying] [retryCnt=0] [queryNum=1]
               [sql="UPDATE `mysql`.`Tables_priv` SET Table_priv='Select,Update',
                Column_priv='Select,Update', Grantor='root@%' WHERE User='wl_u2' AND Host='%'
                AND DB='secdb' AND Table_name='data'"]
64.618 tidb3   [WARN] [session.go:1096] [retrying] [retryCnt=0] [queryNum=2] [sql=commit]
64.619 tidb3   [WARN] [session.go:1119] ["transaction association"]
               ["retrying txnStartTS"=471081619218759681] ["original txnStartTS"=471081619205652500]
64.638 driver  {"op":"sec_revoke","level":"table","priv":"UPDATE","outcome":"ok","server":"tidb1","t":64.404}
64.699 driver  {"op":"sec_revoke","level":"table","priv":"DROP","outcome":"ok","server":"tidb3","t":64.465}

65.699 driver  {"op":"sec_revoke","level":"table","priv":"SELECT","outcome":"ok","server":"tidb3"}
66.227 driver  {"op":"sec_show_grants","user":"wl_u2","grants":["GRANT USAGE ON *.* TO 'wl_u2'@'%'",
               "GRANT USAGE ON `secdb`.* TO 'wl_u2'@'%' WITH GRANT OPTION",
               "GRANT UPDATE ON `secdb`.`data` TO 'wl_u2'@'%'"]}
82.112 driver  {"op":"sec_show_grants","user":"wl_u2","grants":[…,
               "GRANT SELECT,UPDATE ON `secdb`.`data` TO 'wl_u2'@'%' WITH GRANT OPTION"]}
82.153 driver  {"op":"sec_access","server":"tidb1","new_session":true,"priv":"UPDATE",
               "statement":"UPDATE secdb.data SET v = v + 1 WHERE id = 1","outcome":"allowed"}
```

What this shows:
- **The two REVOKEs overlapped on one row.** Both target the single `mysql.tables_priv` row for
  (`wl_u2`, `%`, `secdb`, `data`) (handle 60001), starting 7 ms apart on different servers (64.587,
  64.594).
- **tidb1 committed first** (`conflictStartTS …490`, `conflictCommitTS …504` is tidb1's REVOKE
  UPDATE), writing `Select,Drop`. tidb3's transaction had started at `…500`, before tidb1's commit,
  so it had read `Select,Update,Drop` and computed `Select,Update` (minus DROP).
- **TiDB did not report the conflict; it retried.** The log calls the internal transaction
  "Optimistic", and tidb3 replays it at 64.611–64.618 under a new start timestamp. The replay
  contains only the `UPDATE` with the already-computed literal `Table_priv='Select,Update'`; the
  `SELECT` that produced that value is not re-run. The retry commits and overwrites tidb1's
  result: UPDATE is back.
- **Both clients got OK.** Each REVOKE was acknowledged (64.638, 64.699), so nothing tells the
  administrator that tidb1's REVOKE UPDATE was undone.
- **It is in storage, not in a cache.** `SHOW GRANTS` (66.227, 82.112) reads the grant tables
  through the privilege cache after reload and lists `UPDATE ON secdb.data`; every later reload
  (including `FLUSH PRIVILEGES` or the 10-minute timer) would load the same row. The UPDATE at
  82.15 is allowed because the stored grant says it should be.
- **The global REVOKE ALL does not help.** In TiDB, `REVOKE ALL PRIVILEGES, GRANT OPTION FROM u`
  only clears global privileges, so the table-level UPDATE survives it.

In run `48e9ba2f` the retry was seen once, on this timeline; no search was made over the other
timelines.

<a id="timeline-b"></a>
### Timeline B: a GRANT racing a REVOKE, both on tidb3

At the failing check: run `ccff66bf55afa85bcdde621647a5236f-68-0`, input_hash `-501937723327988407`, vtime 123.0. tidb3 ran `REVOKE SELECT ON secdb.data FROM wl_u0` (vtime 65.09; the driver saw it acknowledged at driver time 65.416), and 124 ms later `GRANT DROP ON secdb.data TO wl_u0`, sent through HAProxy, also ran on tidb3 (vtime 65.21). tidb3 logged, at vtime 65.64:

```
[WARN] [session.go:1096] [retrying] [schemaVersion=87] [retryCnt=0] [queryNum=1] [sql="UPDATE `mysql`.`Tables_priv` SET Table_priv='Select,Update,Drop', Column_priv='Select,Update', Grantor='root@%' WHERE User='wl_u0' AND Host='%' AND ...
```

The retried write carries `Select` back. At vtime 123.0, 57 s after the REVOKE, `SELECT COUNT(*) FROM secdb.data` as wl_u0 on tidb1 succeeded. So on v8.5.2 a concurrent GRANT can undo a REVOKE as well, not only a second REVOKE. A later branch of the same history failed the same check again at vtime 132.29. (The local GRANT-vs-REVOKE test, 200 trials, lost no REVOKE on v8.5.2 or on v8.5.8, so it did not hit this ordering; Antithesis did.)

## Root cause

Table-level and column-level GRANT/REVOKE rewrite the whole privilege set of a grant row. They
read the current set (`SELECT Table_priv …`), add or remove one privilege in Go, then write the
result back as a literal (`UPDATE … SET Table_priv='Select,Update'`). This runs in an internal
transaction that TiDB starts as optimistic. When two such statements touch the same row at once,
the second to commit gets a write conflict, and TiDB's automatic transaction retry kicks in. The
retry re-executes only the write statements it recorded, with the literal values computed from the
first attempt's stale read, so the retry succeeds and silently discards the other statement's
change. One of two concurrent GRANT/REVOKEs on the same table grant is lost, while both report OK.

Precisely, at the tested commit:

- `src/tidb@prefix/pkg/executor/revoke.go:92` — `RevokeExec.Next` opens the internal transaction
  with a plain `"begin"`. The system session runs it as optimistic (the conflict log says
  `reason=Optimistic`; `src/tidb@prefix/pkg/session/session.go:3978` defaults the mode to
  optimistic). `GrantExec.Next` does the same at `src/tidb@prefix/pkg/executor/grant.go:152`.
- `src/tidb@prefix/pkg/executor/revoke.go:347-378` — `composeTablePrivUpdateForRevoke` reads the
  current set with `getTablePriv` (`:350`) and formats the new set as a constant into the UPDATE
  (`:377`). `revokeTablePriv` executes it at `revoke.go:285`. The grant side does the same in
  `composeTablePrivUpdateForGrant`, `src/tidb@prefix/pkg/executor/grant.go:636-660`; column grants
  in `grant.go:665-682` and `revoke.go:381-398`.
- `src/tidb@prefix/pkg/executor/grant.go:720-743` — `getTablePriv` is a plain snapshot `SELECT`
  (no `FOR UPDATE`), so the transaction neither locks nor re-reads the row.
- `src/tidb@prefix/pkg/sessiontxn/isolation/optimistic.go:59-92` — `isOptimisticTxnRetryable`:
  "The internal transaction could always retry" (`:80-83`), so `TxnCtx.CouldRetry` is true.
- `src/tidb@prefix/pkg/session/tidb.go:237-241` — `finishStmt` records only non-read-only
  statements in the retry history, so the `SELECT` from `getTablePriv` is not replayed.
- `src/tidb@prefix/pkg/session/session.go:800-814` — `doCommitWithRetry` sees a retryable write
  conflict in a non-pessimistic transaction and calls `retry`; `session.go:1044-1120` replays the
  history (the `[retrying]` lines at `session.go:1096`) and commits. The only guard against
  replaying a read-modify-write, `TxnCtx.ForUpdate` (`session.go:1063-1066`), is set only by
  `SELECT … FOR UPDATE` (`src/tidb@prefix/pkg/executor/select.go:355`), which these reads do not use.

The issuing server's own privilege cache and the etcd notification work as designed here: each
server reloads what is in `mysql.tables_priv`, and that is the wrong value.

Global and database-level REVOKE (`revoke.go:212-262`) are not affected in the same way: they
write `<priv>_priv='N'` per column, so a replay of the same UPDATE is still correct.

## Fix

**The patch:** [concurrent-revokes-lose-one.patch](../../fixes/concurrent-revokes-lose-one.patch)

Make the read-modify-write of a grant row atomic:

1. `GrantExec.Next` and `RevokeExec.Next` open their internal transaction with
   `begin pessimistic` instead of `begin` (`grant.go:152`, `revoke.go:92`).
2. `getTablePriv` and `getColumnPriv` read the row with `SELECT … FOR UPDATE`
   (`grant.go:722`, `grant.go:749`).

In a pessimistic transaction, `SELECT … FOR UPDATE` locks the row and reads its latest committed
version, so the second of two concurrent statements waits for the first to commit and then
computes its new set from the first one's result. Pessimistic transactions are never auto-retried
(`session.go:807`), so a stale literal can no longer be replayed. The lock is taken on the same
row the following UPDATE/DELETE writes, so it adds no new lock order between rows. If something
still ran the transaction optimistically, `FOR UPDATE` sets `TxnCtx.ForUpdate`, and `retry`
refuses to replay (`session.go:1063-1066`): the statement would fail with an error instead of
silently losing an update. This covers every path the root cause names: table and column level,
GRANT and REVOKE, since all of them read through `getTablePriv` / `getColumnPriv` inside these
two transactions.

The patch applies with `git apply` to a checkout at `f43a1332` and `go build ./pkg/executor/`
succeeds. A regression test would run two sessions that each `REVOKE` a different privilege on
the same table grant, with the first one's commit forced between the second one's read and its
commit (e.g. with the existing `preCommitHook`-style failpoint), and assert that `SHOW GRANTS`
shows both privileges removed.

**How it was checked:** locally, outside Antithesis (no faults needed): [repro/concurrent-revokes-tally.py](../repro/concurrent-revokes-tally.py) against one `tidb-server --store=unistore`. Each trial grants `SELECT, UPDATE, DROP ON d.t` to a fresh user, then runs `REVOKE UPDATE` and `REVOKE DROP` on that table from two connections at the same moment, and reads `SHOW GRANTS`.

| Build | Both REVOKEs acknowledged | A revoked privilege came back |
|---|---|---|
| v8.5.2 (`f43a1332`), as LinkedIn runs it | 200/200 | **82/200** |
| v8.5.2 + [the patch](../../fixes/concurrent-revokes-lose-one.patch) | 200/200 | **0/200** |
| v8.5.8 (`8b857efa`) | 200/200 | 0/200 |

Result: verified locally. Unpatched v8.5.2 lost a REVOKE in 82 of 200 trials; patched v8.5.2 lost none in 200, with both REVOKEs succeeding in all 200; v8.5.8 lost none in 200. Not run in Antithesis (budget); the patch targets LinkedIn's version, and the current version is not affected by this race between two REVOKEs (whether a GRANT racing a REVOKE can still lose one on v8.5.8 is open).

## Comparison with upstream

- **Upstream status:** not filed as a bug that we could find. The 8.5 branch stopped losing REVOKEs as a side effect of the column-privilege work in v8.5.6: commit `ecc761a56d` ("executor: adapt the GRANT and REVOKE for column privilege", #61678 backported as #66534) rewrote the table-level REVOKE to remove privileges with an expression evaluated inside the `UPDATE` (`src/tidb/pkg/executor/revoke.go:349` at v8.5.8), so a retried write recomputes from the current row instead of writing back a stale literal. Versions v8.5.0–v8.5.5 are affected.
- **Verdict: partial.** Same mechanism (stale literal privilege set replayed by the internal optimistic retry). Different fix: upstream made the write retry-safe (in-SQL expression); our patch serializes the statements (pessimistic internal transaction plus `SELECT … FOR UPDATE`). Both stop the lost REVOKE; our patch also covers the GRANT path, which in v8.5.8 still writes a computed literal (`grant.go:692/704`). A GRANT-vs-REVOKE race was tried locally (200 trials each) and lost no REVOKE on either v8.5.8 or v8.5.2, yet Antithesis saw it on v8.5.2 ([Timeline B](#timeline-b)), so the local test can't tell the versions apart and the remaining risk on v8.5.8 is unconfirmed.
- **Suggested upstream issue (not filed):** "Concurrent table-level REVOKEs on v8.5.0–v8.5.5 can silently restore a revoked privilege (internal optimistic retry replays a stale Table_priv)". Body: two REVOKEs on the same user/table from two sessions both return OK; one change is lost in `mysql.tables_priv`; repro script attached; fixed incidentally by #66534 in v8.5.6, worth a note in the v8.5.x release notes and a regression test.
