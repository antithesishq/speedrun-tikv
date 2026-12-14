# revoked-access-denied — evidence

Catalog: [property-catalog.md](../property-catalog.md#revoked-access-denied) ·
[Guarantee 1](../guarantees.md#guarantee-1) · analysis:
[privilege path](../sut-analysis.md#privilege-path).

Code at tidb v8.5.8 `8b857efa20363d50a8fa2ea7dd9809a85a61b115`
([permalink base](https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/)).

## Code paths

- `pkg/executor/revoke.go:63-130` — `RevokeExec.Next`: internal txn updates `mysql.*` grant tables,
  commits, then `NotifyUpdatePrivilege(users)`.
- `pkg/executor/simple.go:2310-2490` — `executeDropUser`, notifies at `:2490`. Other notifiers:
  `grant.go:277`, `simple.go:438,461,775,1311,2090,2167,2292,2655`.
- `pkg/domain/domain.go:3033-3060` — `notifyUpdatePrivilege`: etcd put to `/tidb/privilege`
  (`:3046`, via `pkg/ddl/util/util.go:343` `PutKVToEtcd`, 5 tries × 2 s timeout + 30 ms,
  `util.go:54,56`); on failure **log only** (`:3047-3049`); then synchronous local reload
  `privReloadEvent` (`:3059`, `:2025-2030`) whose error is returned.
- `pkg/domain/domain.go:1958-2021` — `LoadPrivilegeLoop`: etcd watch (`:1973`), own-ServerID events
  skipped (`:1905-1907`), 5 ms batching (`:1926-1953`), reload (`:2015`), **reload failure log
  only** (`:2017-2019`), periodic full reload every 10 min when etcd is configured (`:1971-1975`,
  `:2005`), re-watch on closed channel (`:1993-2001`).
- `pkg/privilege/privileges/cache.go:2313-2375` — `Handle`: atomic pointer to an immutable
  `MySQLPrivilege`; `UpdateAll` (`:2329`) replaces it wholesale; `Update(userList)` (`:2347`)
  merges with CAS. Per-user update only when `tidb_accelerate_user_creation_update = ON`
  (default OFF, `pkg/sessionctx/variable/tidb_vars.go:1691`).
- `pkg/privilege/privileges/privileges.go:144-199` — `RequestVerification` checks the current
  cache on every statement; `:611` `ConnectionVerification` at login.
- `pkg/planner/optimize.go:540`, `pkg/planner/core/optimizer.go:130`,
  `pkg/planner/core/plan_cache.go:339` — where statements are checked (including cached plans).
- etcd = PD's embedded etcd: `pkg/domain/domain.go:1395-1401`,
  `pkg/store/driver/tikv_driver.go:276`.

## Designed propagation delay (decides the check window)

- **Issuing server:** none. It reloads its own cache before `REVOKE` returns.
- **Other servers:** asynchronous. Normal delay = etcd watch delivery + 5 ms batching + one full
  reload of the privilege tables from TiKV (sub-second on a healthy cluster; longer under CPU
  starvation). **No designed bound under failure** other than the 10-minute periodic reload:
  - etcd put fails (issuing TiDB partitioned from PD): logged, `REVOKE` still returns OK;
  - receiving server's reload fails (TiKV regions unavailable): logged, not retried until the next
    event or timer;
  - watch stream broken: re-watch from "now", missed events not replayed.
- **Check window chosen:** 0 s on the issuing server, **10 s** on other servers (covers watch
  delivery and a reload under a loaded 1-vCPU guest with margin). Violations past 10 s are reported;
  the evidence of whether the notification was lost (TiDB log "notify update privilege failed" /
  "load privilege failed") goes with them, so the review can tell "lost notification, 10-minute
  fallback" from anything else.

## Failure scenario

A service account is revoked (`REVOKE SELECT ON db.t FROM 'svc'@'%'` returns OK on tidb-1). A
later `SELECT * FROM db.t` by `svc` through HAProxy lands on tidb-2 and returns rows. Or a
dropped user logs in to tidb-3 and reads data.

## Client semantics the checker must respect

- Judge only statements that **start** after the ack (record a monotonic send time); a statement
  in flight when the revoke committed may legitimately pass.
- An unknown-outcome `REVOKE` (lost connection) is neither revoked nor granted: skip checking that
  user until a later acknowledged change settles it.
- Use **table-level** privileges (column-level privileges exist only from v8.5.6, so v8.5.2 can't
  run them). TiDB applies revokes to existing sessions at their next statement (not MySQL's
  "global privileges on next connection" behaviour: [tidb#39356](https://github.com/pingcap/tidb/issues/39356)); checking on both existing and new connections is valid.
- Know which server served each statement (`SELECT @@hostname` in the same connection, or connect
  to each TiDB directly besides HAProxy).
- Expected refusals: error 1142 (command denied), 1044 (db access denied), 1045 / login failure
  for a dropped user. Other errors (timeouts, region unavailable) are not grants: inconclusive.
- Users must not get the privilege through another path (roles, `%` vs host-specific accounts,
  database-level grants); the model must track all of a user's grants.

## Observations expensive to rediscover

- `tidb_accelerate_user_creation_update` changes the reload from full to per-user + CAS merge.
- In v8.5.2 the notify put has **no deadline** (`context.Background()`), so a `REVOKE` during a PD
  partition can block rather than succeed; both versions log-and-continue on failure.
- `FLUSH PRIVILEGES` and the 10-minute timer both do full reloads; a check that runs long enough
  will see stale servers heal on their own, which can hide a lost notification if the window is
  too long.

## The check (as implemented)

Model: `antithesis/driver/tidb_driver/privcheck.py` (`PrivModel`). Rules:
`antithesis/driver/tidb_driver/rules_sec.py` (every privilege-changing statement goes through
`_admin`, which asks the session `SELECT @@hostname` and then brackets the statement with
`ctx.priv.begin` / `end`; `sec_access` judges). Built on the existing security rules; no new
user-management path.

- **Facts.** One per direct privilege `(user, level, priv)` (levels `*.*`, `secdb.*`,
  `secdb.data`; privs SELECT/INSERT/UPDATE/DELETE/CREATE/DROP), per role privilege
  `(role, level, priv)`, per user-role edge, and per account (`exists`). Adds: GRANT, GRANT
  role, CREATE USER, RENAME USER (new name). Removes: REVOKE, REVOKE role, DROP USER (all the
  user's facts), DROP ROLE (the role's privileges and every edge to it), RENAME USER (old name).
- **Absent = certain.** A fact is absent only after an acknowledged removal with no add of the
  same fact still in flight and none finished after the removal was sent (concurrent order is
  unknown). An add with an unknown outcome (lost connection, timeout, or any error other than
  1064/1133/1396/1410/3523, which TiDB raises before touching the grant tables; a GRANT can
  commit and then fail on the etcd notification) blocks "absent" until a removal sent at least
  **120 s** later (`UNKNOWN_SETTLE_S`: TiDB backs a statement off for 40-80 s under faults) is
  acknowledged. A failed or unknown removal never makes anything absent.
- **Must refuse** a statement needing privilege P by user U when: every direct level of P is
  absent; for every role, the U-role edge or all of that role's grants of P are absent; at
  least one of those absences came from an acknowledged revocation (REVOKE, REVOKE role, DROP
  USER, DROP ROLE, RENAME); and the session **logged in after** each removal had reached its
  server: 0 s after the ack on the server that ran it, 10 s after on any other server, 10 s if
  either server is unknown (the check server comes from `SELECT @@hostname` in the session; a
  login refused through HAProxy has no server). Refused = any access-denied class (1044, 1045,
  1142, 1143, 1227, 1370, 3118, 1290, 8121), at login or at the statement. Any other error
  (timeout, region unavailable, lost connection) is inconclusive and not judged.
- **Dropped user's new login.** A fresh login, with the last password the model knows, by a
  user whose acknowledged `DROP USER` (not re-created or renamed-to since) had reached the server
  must be refused.
- **Statements:** SELECT drawn from column reads (`SELECT v ... WHERE id = 1`, `SELECT COUNT(v)`,
  `SELECT SUM(v) ... WHERE id > 0`) or, with probability `sec.select_no_columns` (0.2), from
  column-less reads (`SELECT COUNT(*) FROM secdb.data`, `SELECT 1 FROM secdb.data LIMIT 1`),
  judged under their own message (see the finding below); `INSERT ... ON DUPLICATE KEY UPDATE`,
  `UPDATE ... WHERE id = 1`, `DELETE ... WHERE id = n`, `CREATE TABLE IF NOT EXISTS
  secdb.tmp_n`, `DROP TABLE IF EXISTS secdb.tmp_n`. Each needs its privilege whatever the data
  (TiDB's planner adds the privilege to `visitInfo` before execution, also for `IF [NOT]
  EXISTS`, `pkg/planner/core/planbuilder.go` DropTableStmt).
- **Roles: modelled, not excluded.** TiDB re-filters a session's active roles against the
  current cache on every statement (`FindAllUserEffectiveRoles`, `cache.go:385`), so a revoked
  role edge closes the path like a revoked direct grant.
- **Steering:** focus knob `probabilities.sec.probe_revoked` (default 0.3): `sec_access` draws
  its (user, privilege) from the pairs the model holds as revoked.
- **Op log:** every `sec_access` line in `driver-ops.jsonl` carries `server`, `new_session`,
  `g1_must_refuse`, `g1_revoked_now` and `g1_latest` (the latest revocation relied on);
  privilege changes carry `server`.

| Message | Type | Role |
|---|---|---|
| a statement needing a revoked privilege was refused | Always | check |
| a SELECT that reads no column, needing a revoked privilege, was refused | Always | check (column-less SELECT forms only) |
| a dropped user's new login was refused | Always | check |
| a revoked privilege was checked on a different TiDB server within 10 s of the REVOKE | Sometimes | lead-up (new session on another server, inside the window: the propagation race) |
| a statement was denied on a server other than the one that ran the REVOKE | Sometimes | lead-up (existing; now uses the servers resolved by `@@hostname`) |
| a login was refused for a dropped or locked user | Sometimes | lead-up (existing) |

Every details object carries `{"guarantee": "guarantee-1", "property": "revoked-access-denied"}`;
the first `Always` adds `user`, `privilege`, `object`, `revoke_server`, `check_server`,
`seconds_since_revoke` (statement send - revoke ack), `login_seconds_after_revoke`,
`revoke_kind`, `revoke_statement`, `statement`, `result`, `code`, `error`, `target`,
`fresh_session`, `set_role`, `revocations` (every removal relied on, latest first); the login
`Always` adds `drop_server`, `check_server`, `seconds_since_drop`, `drop_statement`, `result`.

**Scope decisions.**
- **Existing sessions are not judged.** TiDB checks every statement against the current cache,
  so a revoke also applies to sessions open before it (Client semantics above), but the check
  follows the guarantee's "new session" reading: only sessions whose login was sent after the
  revocation (plus window) are judged. Pooled sessions opened late enough are judged. Extending
  to older sessions is a possible later step.
- **ACCOUNT LOCK** is tracked (existing `UserState`) but not asserted: the guarantee names REVOKE
  and DROP USER. A refused login by a locked account counts as refused.
- **`REVOKE ALL PRIVILEGES, GRANT OPTION FROM u`** removes only global (`*.*`) privileges in
  TiDB: the parser builds a global-level `RevokeStmt` (`pkg/parser/parser.y`, RevokeRoleStmt;
  `isRevokeAllGrant`), while MySQL's second REVOKE syntax removes privileges at every level. The
  model follows TiDB's behaviour (only global facts removed), so this difference is not flagged
  by the check; it is recorded as a question below.
- **No lead-up for "revoke checked while a TiDB server could not reach PD".** The client cannot
  see a TiDB-PD partition (TiDB keeps serving from its cache, and the etcd put failure is only
  logged), so it is skipped. Detecting it needs the TiDB log line "notify update privilege
  failed" (log forwarding) or a SUT-side assertion at `domain.go:3047`.

## Finding from the local loop: column-less SELECT bypasses the SELECT privilege (v8.5.8)

Local run 1 (`logs/local-runs/20261211T231640Z`, no faults): the check failed 62 times, all on
`SELECT COUNT(*) FROM secdb.data`, allowed for users whose SELECT had been revoked (and never
re-granted), on every server, minutes after the revoke, while `SHOW GRANTS` showed no SELECT.
Reproduced by hand on the same v8.5.8 build with a user `g` that has **no privileges at all**:

| Statement as `g` | Result |
|---|---|
| `SELECT COUNT(*) FROM secdb.data` | `3` (allowed) |
| `SELECT Count(*) FROM secdb.data` | `3` (allowed) |
| `select count(*) from secdb.data` | ERROR 1142 (denied) |
| `SELECT 1 FROM secdb.data LIMIT 1` | `1` (allowed) |
| `SELECT COUNT(v) FROM secdb.data`, `SELECT v ... WHERE id = 1` | ERROR 1143 (denied) |

Cause (read, not yet confirmed by a fix): with column-level privileges (v8.5.6+), the planner
checks SELECT per column read and no longer adds the table-level SELECT check that v8.5.2 has in
`buildDataSource` (`src/tidb@prefix` `logical_plan_builder.go:4398`). The fallback for `COUNT(*)`,
`collectPrivsForCount` (`pkg/planner/core/expression_rewriter.go:1517`), runs only when
`v.F == ast.AggFuncCount` (`"count"`), a case-sensitive comparison, so `COUNT(*)` written in upper
or mixed case gets no SELECT check; `SELECT 1 FROM t` reads no column and gets none either. Effect:
any authenticated user can learn the row count of any table, and whether rows exist, without SELECT.
It is not a propagation failure: it is deterministic and holds for never-granted SELECT too.
Decision: keep it in Guarantee 1 (a revoked SELECT is not enforced), but under its own message so
the main check stays able to catch propagation bugs; the main check's SELECT forms read a column.


- *Is the lost-notification case a bug?* Matters for how a violation is presented. If PingCAP says
  design: it's a documentation gap with a security impact ("immediately" vs up to 10 min). If bug:
  a finding. The check flags it either way.
- *Stale whole-cache overwrite on the issuing server* (local `UpdateAll` racing the loop's
  `UpdateAll` started from an older snapshot): a lead; would show as a violation on the issuing
  server with no window. Needs concurrent privilege changes from two servers in the workload.
  The workload has them (privilege changes go to a drawn server or through HAProxy).
- *REVOKE ALL PRIVILEGES, GRANT OPTION is global-only in TiDB* (see "Scope decisions"): an
  operator following MySQL's documentation to cut off a user completely leaves db- and
  table-level grants in place. Out of this check's scope (it is a semantics difference, not a
  propagation failure); worth raising with the customer as a documentation/compatibility gap.
- *Unknown-outcome horizon (120 s):* chosen from the 40-80 s statement backoff; a GRANT that
  stays blocked longer (e.g. a v8.5.2 notify put with no deadline happens after commit, so it
  does not matter) and commits after a later REVOKE would be a false positive. Revisit if a
  violation's `revocations` show an unknown add of the same fact within a few minutes.

## Investigation Log

- **2026-12-11, propagation mechanism and window.** Examined `domain.go` notify/watch/reload,
  `cache.go` Handle, `revoke.go`, `simple.go` DROP USER, `ddl/util/util.go` etcd helpers at v8.5.8
  and `src/tidb@prefix` (v8.5.2). Found: etcd-watch propagation, log-only failure handling on both
  sender and receiver, 10-minute periodic fallback, no per-session caching. Not found: any retry of
  a failed notification or any wait for other servers before returning success. Conclusion: a short
  asynchronous delay is designed; window 10 s for other servers, 0 s for the issuer.
- Docs checked: [privilege-management](https://docs.pingcap.com/tidb/stable/privilege-management)
  ("will take effect immediately"),
  [REVOKE](https://docs.pingcap.com/tidb/stable/sql-statement-revoke-privileges) (immediately on the
  current connection). Neither mentions other servers.

- **2026-12-11, check defined.** Read `revoke.go` (REVOKE ALL → global level only via
  `parser.y`/`yy_parser.go:390`), `cache.go:385` (active roles re-filtered per statement),
  `planbuilder.go` DropTableStmt (privilege checked even with IF EXISTS), `errno/errcode.go`
  (8121 privilege check fail, 3118 locked, 1410/1133/1396 refusals before the grant tables).
  Implemented the model and check above; see "The check (as implemented)".
- **2026-12-11, local loop (no faults).** Run 1 `logs/local-runs/20261211T231640Z`: main check
  failed on `SELECT COUNT(*)` (the finding above); fixed the forms. Run 2
  `20261211T233649Z`: 133 judged statements denied + 266 refused logins, 0 allowed on the main
  check; the column-less check fails (3 allowed, the finding); both Guarantee 1 lead-ups and the
  dropped-login check met. Run 3 `20261211T234657Z`: deliberately broke the model (ok GRANTs
  ignored); the main check and the dropped-login check failed (35 judged statements allowed),
  then the change was reverted. `snouty validate` passed.

## Known closed issues

- None found specific to cross-server privilege propagation in this pass (not searched exhaustively).
