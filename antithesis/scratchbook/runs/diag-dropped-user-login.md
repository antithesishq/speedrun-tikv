# Diagnosis: dropped user logs in / revoked UPDATE still works (Guarantee 1)

Three reported failures of `revoked-access-denied` ([property](../properties/revoked-access-denied.md)).
They turned out to have three different explanations.

| Case | Run / moment | Version | Verdict |
|---|---|---|---|
| A. Dropped `wl_u2` logs in on tidb2 26 s after `DROP USER` on tidb1 | `165b47f00f7333a97561b9e322673510-68-0`, input_hash `3482786993800702956`, vtime 69.435 / 69.438 | v8.5.8 | **DESIGNED-LIMITATION** (propagation is best-effort with no bound under faults; the docs say "immediately") |
| B. Revoked table-level UPDATE still works for `wl_u2` 17.8 s later, on the server that ran the REVOKE | `48e9ba2fb7504b820a525feb9cf4ae14-68-0`, input_hash `-7393683573862585258`, vtime 82.15 | v8.5.2 | **REAL-BUG**: a lost update in `mysql.tables_priv`. Concurrent table-level GRANT/REVOKE plus the internal transaction's automatic retry bring back a revoked privilege. |
| C. Dropped `wl_u4`, `SELECT COUNT(*)` on tidb2 10.9 s later | run 68-0 (v8.5.8), input_hash `3933286512317773466`, vtime 59.31 | v8.5.8 | Not a propagation failure. `wl_u4` was re-created (acked) before the check, so the login was legitimate. The failing assertion is the separate column-less `COUNT(*)` check, which is the known finding in the property file. |

Overall verdict: **REAL-BUG** (case B). Case A is a designed limitation that the docs contradict.
Case C is the known `COUNT(*)` finding. Neither A nor C is a false positive in the model, and the
model needs no change.

---

## Case B: revoked privilege comes back (REAL-BUG, v8.5.2)

### Timeline (vtime; server statement log `CRUCIAL OPERATION` + driver op log)

| vtime | server | statement | outcome |
|---|---|---|---|
| 62.19 | tidb3 | `GRANT UPDATE ON secdb.data TO wl_u2` | ok |
| 62.22 | tidb1 | `GRANT DROP ON secdb.data TO wl_u2` | ok |
| 63.44 | tidb1 | `GRANT UPDATE ON secdb.data TO wl_u2` | ok |
| **64.587** | **tidb1** | **`REVOKE UPDATE ON secdb.data FROM wl_u2`** | **ok** (driver ack 64.64) |
| **64.594** | **tidb3** | **`REVOKE DROP ON secdb.data FROM wl_u2`** (concurrent, same `tables_priv` row) | ok (ack 64.70) |
| 64.609 | tidb3 | `[kv:9007]Write conflict ... tableName=mysql.tables_priv ... reason=Optimistic` (internal txn) | |
| 64.611–64.619 | tidb3 | `[retrying] ... sql="UPDATE mysql.Tables_priv SET Table_priv='Select,Update', Column_priv='Select,Update' ... User='wl_u2' ... Table_name='data'"` then `commit` | retry commits |
| 65.26 | tidb3 | `REVOKE ALL PRIVILEGES, GRANT OPTION FROM wl_u2` (global level only in TiDB) | ok |
| 65.56 | tidb3 | `REVOKE SELECT ON secdb.data FROM wl_u2` | ok |
| 66.23 | (HAProxy) | `SHOW GRANTS FOR wl_u2` → `GRANT UPDATE ON secdb.data TO 'wl_u2'@'%'` | UPDATE is back |
| 79.64 | tidb3 | `GRANT SELECT ON secdb.data TO wl_u2 WITH GRANT OPTION` | ok |
| 82.11 | (HAProxy) | `SHOW GRANTS` → `GRANT SELECT,UPDATE ON secdb.data ... WITH GRANT OPTION` | UPDATE still in storage |
| 82.15 | tidb1 | fresh session, `SET ROLE`, `UPDATE secdb.data SET v = v + 1 WHERE id = 1` | **allowed** → assertion fails |

The tidb3 retry lines (vtime 64.6086–64.6190) are the key evidence. tidb3's REVOKE DROP read
`Table_priv='Select,Update,Drop'` before tidb1's REVOKE UPDATE committed. It then built the
literal `'Select,Update'`, got a write conflict, and replayed that literal in a retry. The retry
overwrote tidb1's committed REVOKE UPDATE.

### Code path (v8.5.2, [`src/tidb@prefix`](../../../src/tidb@prefix))

1. A table-level REVOKE reads the current set with a plain snapshot `SELECT` and writes back an
   absolute value: [`revoke.go:279`](../../../src/tidb@prefix/pkg/executor/revoke.go) calls
   `composeTablePrivUpdateForRevoke` (`revoke.go:347`). That function reads at `:350` (`getTablePriv`,
   [`grant.go:720`](../../../src/tidb@prefix/pkg/executor/grant.go), a plain SELECT) and writes
   `Table_priv=%?, Column_priv=%?` at `:377`.
   A table-level GRANT does the same: [`grant.go:636-660`](../../../src/tidb@prefix/pkg/executor/grant.go).
2. The GRANT/REVOKE runs in an internal (restricted) session transaction, which is optimistic. On a
   write conflict, `doCommitWithRetry` retries it
   ([`session.go:807-816`](../../../src/tidb@prefix/pkg/session/session.go), `retry` at `:1044`).
   `isOptimisticTxnRetryable` says "The internal transaction could always retry"
   ([`sessiontxn/isolation/optimistic.go:80-82`](../../../src/tidb@prefix/pkg/sessiontxn/isolation/optimistic.go)).
3. The retry replays the recorded statements, including the `UPDATE` whose value was computed from
   the stale read. It does not recompute the value, so the result is a lost update. The REVOKE that
   lost was acked to its client as success.

The privilege cache is not involved: `SHOW GRANTS` and the check both reflect what is stored.
There was also no role. No `GRANT <role> TO wl_u2` succeeded on this timeline (the one attempt
failed with 3523), and both `SHOW GRANTS` outputs list the direct table-level UPDATE and no role.
The model's role tracking is not the cause.

### v8.5.2 vs v8.5.8

- **v8.5.2 (LinkedIn's version):** both table-level REVOKE and table-level GRANT are
  read-compute-write, so any two concurrent table-level changes to the same user/table can lose
  one. That includes REVOKE vs REVOKE, as here.
- **v8.5.8:** REVOKE now uses an in-SQL expression,
  `SET Table_priv = TRIM(BOTH ',' FROM REPLACE(...))`
  ([`src/tidb/pkg/executor/revoke.go:349`](../../../src/tidb/pkg/executor/revoke.go)), which is
  safe when replayed. Table-level **GRANT is still read-compute-write**:
  [`grant.go:692`](../../../src/tidb/pkg/executor/grant.go) reads the set and `:704` writes a
  literal. The same retry rule is at
  [`optimistic.go:95-98`](../../../src/tidb/pkg/sessiontxn/isolation/optimistic.go). So in v8.5.8
  a GRANT X that runs at the same time as a REVOKE Y on the same row can still write Y back. This
  is the same mechanism with a narrower trigger. It has not yet been seen on v8.5.8 in a run.
- DB-level and global REVOKE/GRANT write per-column `'Y'/'N'` and are not affected.

The cause is shown directly by the server's own retry log line, so it is confirmed rather than
inferred. A minimal reproduction would be two sessions on different TiDB servers running
`REVOKE A ON db.t` and `REVOKE B ON db.t` (v8.5.2), or `GRANT A` and `REVOKE B` (v8.5.8), on the
same user at the same moment, then `SHOW GRANTS`.

---

## Case A: dropped user logs in on another server (DESIGNED-LIMITATION, v8.5.8)

### Every operation touching wl_u2 (and renames) on input_hash 3482786993800702956, vtime 0–69.5

| vtime | server | statement | outcome |
|---|---|---|---|
| 36.43 | tidb1 | `CREATE USER wl_u2` (setup) | ok |
| 36.45 | tidb1 | `GRANT SELECT ON secdb.data TO wl_u2` | ok |
| 37.56 | tidb1 | `RENAME USER wl_u0 TO wl_u1` (not wl_u2) | ok |
| 38.167 | tidb1 | `DROP USER IF EXISTS 'wl_u2'@'%'` | ok (driver ack logged 38.230, driver t=37.996) |
| 38.17–69.4 | all | no CREATE USER / RENAME into wl_u2 / GRANT to wl_u2 on any server, acked or not; no sec_* op for wl_u2 with unknown outcome | |
| 69.435 | tidb2 (via HAProxy) | fresh login as wl_u2 + `SELECT SUM(v) FROM secdb.data WHERE id > 0` | **allowed**, 26.0 s after the DROP |

wl_u2 was not re-created, so this is **not a false positive**. TiDB's `CREATE USER` logs as
`"secure text"="create user {...}"`, and all such lines after 38.17 were checked.

### Faults and server logs (vtime 37–69.5)

- The network faults start right at the DROP. At 38.14 a clog (all nodes incl. tidb1, tidb2,
  pd1-3) begins, followed by clogs at 38.31 and 39.91 and asymmetric partitions at 40.15, 44.98,
  51.46 and 53.29 (8.3 s each). Further clogs, tidb1/nfs throttles, a +1.05 s clock skip at 66.69
  and a tidb2 throttle at 66.88 follow. tidb2 was not paused or killed.
- The PD etcd leader (pd1) loses its followers from 40.9 (pd3) and 41.9 (pd2) onward. From 43.5 all
  TiDBs log etcd keepalive timeouts and failed etcd puts.
- **tidb1 does not log "notify update privilege failed".** The DROP was acked within 63 ms, and
  the etcd put has a 2 s × 5 retry budget, so the put succeeded. Under v8.5.8 a failed put would
  still ack the DROP ([`domain.go:3046-3049`](../../../src/tidb/pkg/domain/domain.go)).
- **tidb2 does not log "load privilege failed" or "watch channel closed".** It does log TSO
  deadline (41.46), "refresh topology in loop failed" (54.29) and "system time jump backward"
  (67.05).
- Before the faults, tidb2 did apply tidb1's earlier RENAME (37.56). At 38.23 it refused wl_u0 and
  accepted wl_u1. So the watch worked until about 38.1, and the DROP notification (≈38.2) is the
  first one tidb2 failed to apply.

### Mechanism (v8.5.8, [`src/tidb`](../../../src/tidb))

- `DROP USER` commits, then calls `NotifyUpdatePrivilege`
  ([`executor/simple.go:2489-2490`](../../../src/tidb/pkg/executor/simple.go)). That function puts
  `/tidb/privilege` in PD's etcd, logs and ignores any failure, and reloads only the local cache
  ([`domain.go:3033-3060`](../../../src/tidb/pkg/domain/domain.go)).
- Other servers learn of the change only through `LoadPrivilegeLoop`
  ([`domain.go:1958-2022`](../../../src/tidb/pkg/domain/domain.go)). It runs an etcd `Watch`
  without `WithRequireLeader` (`:1973`); a reload failure is logged and dropped with no retry
  (`:2015-2019`); and the only fallback is a full reload every **10 minutes** (`:1971`).
  A failed reload would have been logged, and none was. The remaining explanations are:
  (a) the watch did not deliver the event. Without `WithRequireLeader`, a watch on a PD member that
  is cut off from the leader or lagging stalls without any message, and partitions repeated
  through 53 s.
  (b) the reload was still blocked in TiKV retries (tidb2 shows region errors and backoff).
  The logs cannot tell (a) from (b). Both are inside the designed behaviour: no bound on staleness
  while faults last, apart from the 10-minute timer.
- v8.5.2 is the same in substance and slightly weaker: `Put(context.Background(), ...)` with no
  deadline and an error that is only logged; a watch on `context.Background()`; the same 10-minute
  fallback ([`src/tidb@prefix/pkg/domain/domain.go:1840-1893, 2831-2851`](../../../src/tidb@prefix/pkg/domain/domain.go)).

### Docs

[Privilege management](https://docs.pingcap.com/tidb/stable/privilege-management) says changes
made with GRANT/REVOKE/DROP USER "take effect immediately". The
[REVOKE](https://docs.pingcap.com/tidb/stable/sql-statement-revoke-privileges) page says the same
for the current connection. Neither mentions other TiDB servers or a propagation delay (checked
for the property on 2026-12-11). So the behaviour is designed (asynchronous and best-effort), but
the documentation does not describe it. In practice a dropped account can keep logging in on
another server for up to 10 minutes after `DROP USER` returns success, if that server misses the
notification during a network fault. This is worth raising with LinkedIn as a documentation gap
with security impact. Ask PingCAP whether they consider an unbounded window under faults a bug.

---

## Case C: wl_u4 (known COUNT(*) finding, legitimate login)

- 48.37 tidb3 `DROP USER IF EXISTS wl_u4` (ok)
- 52.48 tidb3 `CREATE USER wl_u4` (ok)
- 58.02 `RENAME wl_u4 → wl_u5`
- 58.57 tidb2 `CREATE USER wl_u4` (ok, driver ack at 58.59)
- 59.31 the login on tidb2 is legitimate. `SELECT COUNT(*) FROM secdb.data` is allowed without
  SELECT, which fails only "a SELECT that reads no column, needing a revoked privilege, was
  refused". That is the deterministic `COUNT(*)` gap already recorded in the property file. The
  dropped-login check did not fire here, and the model is correct.

## Proposed model fix

None. The model was right in all three cases. The only related scope note is already in the
property file: `REVOKE ALL PRIVILEGES, GRANT OPTION` is global-only in TiDB, and the model treats
it that way (case B's `revocations` list it as the global fact only). The property file's open
question "Stale whole-cache overwrite" should be extended with case B's confirmed lost-update
mechanism, which affects storage rather than the cache.
