# Adversarial review: `concurrent-revokes-lose-one`

**Verdict: stands.** I was asked to defend TiDB. I found no explanation in the harness,
configuration, faults or checker, and nothing in TiDB's documentation that permits this behaviour.

- Evidence summary: [../violations/concurrent-revokes-lose-one.md](../violations/concurrent-revokes-lose-one.md)
- RCA: [../rca/concurrent-revokes-lose-one.md](../rca/concurrent-revokes-lose-one.md)
- Diagnosis: [../runs/diag-dropped-user-login.md](../runs/diag-dropped-user-login.md) (case B)

## 1. Harness intervention: none
- `antithesis/patches/common/` holds only `.gitkeep`, so no source patch is applied to TiDB.
  `antithesis/tidb/Dockerfile` adds only the Antithesis Go SDK and `-toolexec` coverage
  instrumentation, which does not touch privilege or transaction-retry logic.
- The local reproduction does not use the Antithesis harness at all (see 5).

## 2. Configuration and tuning: defaults
- `antithesis/config-prefix/tidb.toml` sets only `performance.max-procs = 2` and `log.level`.
- The driver's `SET GLOBAL` statements (`setup.py:113-114`, `rules_ops.py:458`) change only
  memory limits and `tidb_gc_life_time`. Nothing in the harness sets `tidb_retry_limit`,
  `tidb_disable_txn_auto_retry` or `tidb_txn_mode`.
- Defaults at f43a1332 are `DefTiDBDisableTxnAutoRetry = true` and `DefTiDBRetryLimit = 10`
  (`pkg/sessionctx/variable/tidb_vars.go:1295-1296`). Even with user retry disabled, the retry
  still happens: `isOptimisticTxnRetryable` returns true for any `InRestrictedSQL` (internal)
  transaction (`pkg/sessiontxn/isolation/optimistic.go:80-83`). An operator has no setting that
  turns it off.

## 3. Faults: not needed
- In the KB2 timeline, the conflict, retry and lost write all happen within 30 ms (64.587–64.619)
  between two healthy servers. The trigger is a write conflict on a `mysql.tables_priv` row.
- The local reproduction runs one standalone `tidb-server --store=unistore` with no faults, no
  TiKV, no PD and no HAProxy.

## 4. The checker and TiDB's documented semantics
- **The checker is conservative.** `privcheck.py` judges a fact only when the model is sure the
  privilege is absent. That requires an acknowledged removal sent after every add that could have
  landed, with no add in flight. It also judges only new sessions, and only after the 10 s
  cross-server window.
- **The timelines satisfy these conditions.** In KB2, the last `GRANT UPDATE` was acknowledged
  at 63.52 and the `REVOKE UPDATE` was sent at 64.40. In KB3, the racing statement was
  `GRANT DROP`, which does not re-grant SELECT.
- **The check does not rely on timing alone.** `SHOW GRANTS` itself reports the revoked
  privilege, so the stored grant row is wrong. This is not a stale cache or a checker-ordering
  issue.
- **The docs give no caveat on concurrency.** Neither the privilege-management page nor the
  GRANT page says concurrent GRANT/REVOKE is unsupported, unsafe or last-writer-wins. Both say
  privilege statements "take effect immediately". MySQL 8.0 makes ACL statements atomic.
- **The docs contradict the behaviour.** TiDB's optimistic-transaction page says: "By default,
  TiDB will not retry transactions because this might lead to lost updates". Since v8.0 it says
  "automatic retries of optimistic transactions are no longer supported". So TiDB documents
  automatic retry as a lost-update hazard and says it is off. The internal GRANT/REVOKE
  transaction retries anyway and loses an update, which is exactly the hazard the docs describe.
- **Last-writer-wins would not excuse this either.** Both statements returned OK, and the final
  state matches neither serial order: the REVOKE that committed first is erased. Any serial
  order of REVOKE UPDATE and REVOKE DROP removes both privileges.

## 5. Reproduction: re-run, reproduced
I ran `concurrent-revokes-tally.py 100` against `linkedin-tidb-tidb:f43a1332` (unistore,
standalone) on 2026-12-12:
- In all 100 trials, both REVOKEs returned OK.
- **In 39/100 trials, a revoked privilege remained.** For example, trial 3 ended with
  `GRANT SELECT,UPDATE ON d.t` after both `REVOKE UPDATE` and `REVOKE DROP` returned OK.
- The server log has 117 `[retrying]` lines, for example:
  `[retrying] ... UPDATE mysql.Tables_priv SET Table_priv='Select,Update' ... WHERE User='r3'`.

The RCA reports 82/200, so this rate is consistent. I checked the script's match condition
against the printed grants, and the hits are real. The container was removed afterwards.

## Remaining caveats (none of them weaken the verdict)
- Only one KB2 timeline and one KB3 timeline were examined. No search was made for other
  occurrences.
- The GRANT-vs-REVOKE variant was not reproduced locally (200 trials). It rests on the KB3 log,
  where the retry line at vtime 65.64 is present in
  [../logs/kb3-timeline-123.txt](../logs/kb3-timeline-123.txt) (line 44096).
- Fixed on v8.5.6+ for REVOKE+REVOKE only incidentally (ecc761a56d). This is a LinkedIn-version
  bug, not a current-release bug.
