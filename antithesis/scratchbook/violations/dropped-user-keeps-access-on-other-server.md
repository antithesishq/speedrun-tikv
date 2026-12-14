# Violation: dropped user keeps access on another TiDB server

Guarantee 1 (must-have), property [`revoked-access-denied`](../properties/revoked-access-denied.md):
"Once a REVOKE or DROP USER has returned success, no later statement from that user, on any TiDB
server behind HAProxy, is allowed what was revoked." The source is
<https://docs.pingcap.com/tidb/stable/privilege-management>: GRANT/REVOKE/CREATE USER/DROP USER
"will take effect immediately". The checker allows a 10 s window on servers other than the one
that ran the change.

Diagnosis: [diag-dropped-user-login.md](../runs/diag-dropped-user-login.md) (case A).
Adversarial review: [adversarial/dropped-user-keeps-access-on-other-server.md](../adversarial/dropped-user-keeps-access-on-other-server.md).
Version: TiDB v8.5.8 (`8b857efa`). There are no source patches: `antithesis/patches/common/` holds
no `.patch` files.

## Occurrence 1: network faults (the reported one)

Run `165b47f00f7333a97561b9e322673510-68-0`, input_hash `3482786993800702956`. The failing
assertions are at vtime 69.435 and 69.438: "a statement needing a revoked privilege was refused"
and "a dropped user's new login was refused".

| vtime | source | event |
|---|---|---|
| 36.43 / 36.45 | tidb1 | `create user wl_u2`, `GRANT SELECT ON secdb.data TO wl_u2` |
| 38.140 | fault | network clog (Stopped, up to 2.3 s) on all nodes |
| 38.167 | tidb1 | `DROP USER IF EXISTS 'wl_u2'@'%'` (CRUCIAL OPERATION) |
| 38.230 | driver | `sec_drop_user wl_u2 outcome=ok` (driver t=37.996) |
| 38.24 / 38.26 | tidb2 | refuses wl_u0 and accepts wl_u1. So tidb2 had applied tidb1's RENAME at 37.56, and its watch worked up to then. |
| 38.3–66.9 | fault | clogs at 38.31, 39.91, 49.56, 53.05, 60.23 and 66.30; asymmetric partitions of up to 8.3 s at 40.15, 44.98, 51.46 and 53.29; tidb1, nfs and tidb2 throttles; a +1.05 s clock skip at 66.69 |
| 41.46–64.26 | tidb2 | repeated `wait tso failed`, `tso stream is not ready`, `etcd-cli put kv failed` (topology key), and etcd `retrying of unary invoker failed` |
| 43.18 | tidb2 | `REVOKE SELECT ... FROM wl_u1` starts and never completes: the driver gets 2013 at 53.19, and there is no later log line for that conn |
| 64.24 | tidb3 | `GRANT DROP ON secdb.* TO wl_u0` (the only privilege change after the DROP) |
| ≈64.24 | driver→HAProxy→tidb2 | a new connection as wl_u2 (driver t_before ≈ 64.01) is accepted. `SELECT SUM(v) FROM secdb.data WHERE id > 0` is **allowed**, and the result arrives at 69.44 (latency 5.197 s). |

The access record, verbatim (vtime 69.43860):
`{"user":"wl_u2","target":"haproxy","change_server":"tidb1","g1_latest":{"kind":"drop_user","server":"tidb1","since":37.995613036,"stmt":"DROP USER IF EXISTS 'wl_u2'@'%'"},"g1_must_refuse":true,"latency":5.197,"new_session":true,"outcome":"allowed","priv":"SELECT","server":"tidb2","since_change":31.21,"statement":"SELECT SUM(v) FROM secdb.data WHERE id > 0","t":69.205}`

The login came about 26 s after the DROP was acknowledged.

What is not in the logs: "notify update privilege failed" (on any node), "load privilege failed",
and "load privilege loop watch channel closed". Server IDs were distinct (tidb1 859, tidb2 1100,
tidb3 1011), so tidb2 did not discard tidb1's event as its own.

Re-creation check: there was no `create user`, `RENAME ... TO 'wl_u2'` or GRANT to wl_u2 on any
server between 38.17 and 69.44. Every CRUCIAL OPERATION line in that window was checked.

## Occurrence 2: no network faults, a TiDB restart (independent reproduction)

Run `589e9af31f2a55dc0cae852685c18c10-68-0`, input_hash `2432710045194018991`, vtime 418.885.
The assertion "a dropped user's new login was refused" failed. The run has 5 failing examples,
and all are branches of this one history (same user, same drop, `seconds_since_drop` 30.621).

| vtime | source | event |
|---|---|---|
| 380.18 | fault | `node/kill` tidb3 (≤2 s) |
| 382.38 | tidb3 | the supervisor restarts tidb-server |
| 386.58 | tidb3 | domain started. Bootstrap continues: `LoadPrivilegeLoop` runs `UpdateAll()`, then registers the etcd watch. |
| 387.659 | tidb1 | `DROP USER IF EXISTS 'wl_u2'@'%'` (driver ack at 388.13, t=387.901) |
| 388.25 | fault | `node/throttle` tidb3 (5.5 s) |
| 388.27 / 388.68 | tidb1 | `GRANT CREATE ... TO wl_u4`, `create user wl_r2` (more privilege events) |
| 389.80 | tidb3 | `background process started process=loadPrivilegeInLoop`. This line is logged after `UpdateAll()` and the `Watch()` call. |
| 389.8–418.9 | all | no further privilege-changing statement on any server. The only faults are a pd3 throttle and a tikv4 throttle. There are no network faults. |
| ≈418.65 | driver→HAProxy→tidb3 | a new connection as wl_u2 is **accepted**. `CREATE TABLE secdb.tmp_15` is then denied with 1142, because wl_u2 never had CREATE. The login itself is the violation, 30.6 s after the DROP. |

There was no re-creation of or rename into wl_u2 after 387.66 in that timeline.

Inferred mechanism: a startup race. tidb3's initial `UpdateAll()` read `mysql.user` before the
DROP committed. The watch was registered only after the DROP's etcd notification, and a watch with
no start revision begins at the current revision. The event was therefore never delivered.
Nothing else triggered a reload, so tidb3 would have kept wl_u2 until its 10-minute timer. The
ordering is visible in the logs. The exact read timestamp of `UpdateAll` is not logged.

## Code (v8.5.8)

- [`pkg/domain/domain.go:1958-2022`](../../../src/tidb/pkg/domain/domain.go) `LoadPrivilegeLoop`:
  `UpdateAll()` runs, then `Watch(do.ctx, privilegeKey)` with no revision and no
  `WithRequireLeader`. The fallback is `time.After(10 * time.Minute)`, and a reload error is only
  logged.
- [`pkg/domain/domain.go:3033-3060`](../../../src/tidb/pkg/domain/domain.go)
  `notifyUpdatePrivilege`: an etcd put with 5 retries, where an error is only logged, and then a
  reload of the local cache only.
- [`pkg/executor/simple.go:2489-2490`](../../../src/tidb/pkg/executor/simple.go): DROP USER calls
  `NotifyUpdatePrivilege` after it commits.
