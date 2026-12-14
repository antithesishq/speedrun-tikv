# A TiDB server misses a DROP USER notification and keeps its old privilege cache

- **Finding name:** `dropped-user-keeps-access-on-other-server`
- **Guarantee:** [Guarantee 1](../../../speedrun-report.md#guarantee-1) (revoked access is denied: property `revoked-access-denied`)
- **Version:** TiDB v8.5.8, [`8b857efa`](https://github.com/pingcap/tidb/commit/8b857efa20363d50a8fa2ea7dd9809a85a61b115)
- **Summary in the report:** [the finding](../../../speedrun-report.md#dropped-user-keeps-access-on-other-server)
- **The proposed fix:** [dropped-user-keeps-access-on-other-server.patch](../../fixes/dropped-user-keeps-access-on-other-server.patch) ([Fix](#fix))
- **Evidence:** the failing runs [`165b47f0`](https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0) and [`589e9af3`](https://honey-whale.antithesis.com/run?run_id=589e9af31f2a55dc0cae852685c18c10-68-0), at the moments below

**Where it failed.** Two failing timelines, in two runs ([`165b47f0`](https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0) and
[`589e9af3`](https://honey-whale.antithesis.com/run?run_id=589e9af31f2a55dc0cae852685c18c10-68-0)). There are no logs-explorer links (no session ID was recorded for these
runs); open each moment, given by its input hash and vtime, from the run page.

| Timeline | Receiving server, what it went through | Failure | Moment |
|---|---|---|---|
| [Timeline A](#timeline-a) | tidb2, no restart; network clogs and partitions between the TiDB servers and PD from 38 s on | "a dropped user's new login was refused" failed at vtime 69.44, 31.2 s after `DROP USER` on tidb1 | input hash `3482786993800702956`, vtime 69.44 |
| [Timeline B](#timeline-b) | tidb3, killed at 380.4 and restarted; the `DROP USER` ran while it was starting up | "a dropped user's new login was refused" failed at vtime 418.88, 30.6 s after `DROP USER` on tidb1 | input hash `2432710045194018991`, vtime 418.88 |

## Symptom

Timeline A (run `165b47f00f7333a97561b9e322673510-68-0`, input_hash 3482786993800702956):

```text
69.43805  [driver] FAIL Always "a dropped user's new login was refused"
69.43860  [driver] {"user":"wl_u2","target":"haproxy","server":"tidb2","op":"sec_access","outcome":"allowed",
                    "new_session":true,"statement":"SELECT SUM(v) FROM secdb.data WHERE id > 0",
                    "g1_latest":{"kind":"drop_user","server":"tidb1","since":37.995,
                                 "stmt":"DROP USER IF EXISTS 'wl_u2'@'%'"}, "since_change":31.21, …}
```

Timeline B (run `589e9af31f2a55dc0cae852685c18c10-68-0`, input_hash 2432710045194018991):

```text
418.8848  [driver] FAIL Always "a dropped user's new login was refused"
418.8851  [driver] {"user":"wl_u2","target":"haproxy","server":"tidb3","op":"sec_access","outcome":"denied",
                    "code":1142,"error":"CREATE command denied to user 'wl_u2'@'%' for table 'tmp_15'",
                    "new_session":true,"last_change":"drop","since_change":30.75, …}
```

In both, a client logged in as `wl_u2` through HAProxy about 28 to 31 s after `DROP USER 'wl_u2'` had
returned OK on tidb1, and the TiDB server it reached accepted the login. In A the session read
data. In B the statement itself was refused for lack of the `CREATE` privilege, but the login
was accepted: tidb3 still had `wl_u2` as an account.

## How the tests got there

In [Timeline A](#timeline-a):

| vtime | What happened | Rule or check |
|---|---|---|
| 36.45 | `CREATE USER wl_u2`, `GRANT SELECT ON secdb.data TO wl_u2` on tidb1 | [`sec_*` setup](../../../speedrun-tests.md#sec_access) |
| 38.14–40.4 | network clogs on almost every node, PD and TiDB included | fault injector |
| 38.17 | `DROP USER IF EXISTS 'wl_u2'@'%'` on tidb1, acknowledged at 38.23 | [`sec_drop_user`](../../../speedrun-tests.md#sec_drop_user) |
| 40.15–61.6 | asymmetric network partitions (8.3 s each, at 40.15, 44.98, 51.46, 53.29), clogs at 49.6, 53.0, 60.2, 66.3; tidb1 throttled | fault injector |
| 41.4–68.8 | tidb2 cannot get timestamps from PD or reach PD's etcd (TSO, member, etcd-client errors) | TiDB (tidb2) |
| 64.24 | new login as `wl_u2` sent through HAProxy; handshakes reach tidb2 at 66.33 / 68.93 | [`sec_access`](../../../speedrun-tests.md#sec_access) |
| 66.88 | tidb2 throttled (3.3 s) | fault injector |
| 69.44 | login accepted, `SELECT SUM(v)` served by tidb2 → check fails | [`sec_access`](../../../speedrun-tests.md#sec_access) |

In [Timeline B](#timeline-b):

| vtime | What happened | Rule or check |
|---|---|---|
| 375.3 | PD1 killed (restarted at 377.7) | fault injector |
| 380.2–380.4 | tidb3 killed | fault injector |
| 382.4–382.7 | tidb3 restarts ("Welcome to TiDB") | TiDB (tidb3) |
| 386.56 | tidb3's domain starts (DDL, schema loop) | TiDB (tidb3) |
| 387.66 | `DROP USER IF EXISTS 'wl_u2'@'%'` on tidb1, acknowledged at 388.13 | [`sec_drop_user`](../../../speedrun-tests.md#sec_drop_user) |
| 388.25 | tidb3 throttled (5.5 s) | fault injector |
| 388.27–388.70 | `GRANT CREATE … TO wl_u4`, `CREATE ROLE wl_r2` on tidb1 (the last privilege changes before the failure) | [`sec_grant`, `sec_role`](../../../speedrun-tests.md#sec_access) |
| 389.80 | tidb3's privilege loop starts: initial load done, etcd watch opened | TiDB (tidb3) |
| 418.65–418.88 | new login as `wl_u2` lands on tidb3 and is accepted → check fails | [`sec_access`](../../../speedrun-tests.md#sec_access) |

## What the logs show

<a id="timeline-a"></a>
### Timeline A: tidb2 cut off from PD while the notification was sent

At the failing check: run `165b47f00f7333a97561b9e322673510-68-0`, input_hash `3482786993800702956`, vtime 69.44.

```text
38.14022  [fault_injector]  FAULT network/clog Stopped max=2.3s nodes=…pd1,pd2,pd3,tidb1,tidb2,tidb3,…
38.16743  [tidb1]  [session.go:4328] ["CRUCIAL OPERATION"] [sql="DROP USER IF EXISTS 'wl_u2'@'%'"]
38.23004  [driver] {"user":"wl_u2","op":"sec_drop_user","outcome":"ok","server":"tidb1"}
38.24364  [driver] {"user":"wl_u0", "server":"tidb2", "code":1045, …}   # tidb2 had applied the 37.56 RENAME USER
40.14644  [fault_injector]  FAULT network/partition Stopped asymmetric max=8.3s
41.46077  [tidb2]  [watcher.go:63] ["[pd] the deadline is reached"] [source=tso]
43.54467  [tidb2]  etcd-client "retrying of unary invoker failed" target=…pd1:2379
                   error="keepalive ping failed to receive ACK within timeout"
48.26562  [tidb2]  [txn.go:691] ["wait tso failed"] [error="create TSO stream failed, retry timeout"]
57.26780  [tidb2]  [txn.go:691] ["wait tso failed"] …
63.54862  [tidb2]  etcd-client … error="stream terminated by RST_STREAM with error code: CANCEL"
66.26939  [tidb2]  etcd-client … error="etcdserver: leader changed"
68.80463  [tidb2]  etcd-client … error="etcdserver: requested lease not found"
68.79863  [tidb2]  [pd.go:260] ["get timestamp too slow"] ["cost time"=1.89s]   # TSO back
69.43805  [driver] FAIL Always "a dropped user's new login was refused"
```

What this shows:
- **The notification was sent.** tidb1 logged no "notify update privilege failed"
  (`src/tidb/pkg/domain/domain.go:3046-3049`) for the `DROP USER`, and it
  returned OK at 38.23.
- **tidb2 never reloaded or failed to reload.** Between 38.17 and 69.45 tidb2 logged no
  "load privilege failed" and no "load privilege loop watch channel closed". A reload that had
  started would have failed on the TSO errors at 41–57 s and been logged
  (`src/tidb/pkg/domain/domain.go:2015-2019`). So the watch most likely never
  delivered the event to tidb2's privilege loop (inferred: a successful reload logs nothing).
- **tidb2 was cut off from PD for most of the 31 s.** Its etcd client and TSO client fail from
  41.4 to 68.8; the etcd cluster lost and changed leader (66.27). The privilege watch is opened
  without `WithRequireLeader` (`src/tidb/pkg/domain/domain.go:1973`), so a watch
  stream on a member that is cut off from the leader stays open and delivers nothing.
- **tidb2 kept accepting logins from its cache** and served the query as soon as it had a
  timestamp again (68.8 → 69.44). The 10-minute periodic reload is the only other way it would
  catch up. This timeline ends at 69.45, so when tidb2 caught up is not visible.
- Across run `165b47f0`, a search for privilege-loop log lines found "load privilege failed" on
  all three servers in many timelines (PD timeouts, `[privilege:8049]` partial loads) and
  "notify update privilege failed" on tidb1 and tidb2: under these faults both the notification
  and the reload regularly fail, and the loop only logs it.

<a id="timeline-b"></a>
### Timeline B: tidb3 restarted, loaded privileges, then started watching

At the failing check: run `589e9af31f2a55dc0cae852685c18c10-68-0`, input_hash `2432710045194018991`, vtime 418.88.

```text
380.4350  [containers_meta]  container kill linkedin-tidb-tidb3
382.3841  [tidb3]  supervise[tidb-server]: starting (start #1)
382.7023  [tidb3]  [printer.go:52] ["Welcome to TiDB."] ["Release Version"=v8.5.8]
383.0187  [tidb3]  [tidb.go:98] ["new domain"]
384.4419  [tidb3]  [domain.go:3256] [acquireServerID] [serverID=828]
386.5596  [tidb3]  [ddl.go:876] ["start DDL"]
387.6586  [tidb1]  [session.go:4328] ["CRUCIAL OPERATION"] [sql="DROP USER IF EXISTS 'wl_u2'@'%'"]
388.1325  [driver] {"user":"wl_u2","op":"sec_drop_user","outcome":"ok","server":"tidb1"}
388.2486  [fault_injector]  FAULT node/throttle max=5.5s nodes=linkedin-tidb-tidb3
388.2748  [tidb1]  ["CRUCIAL OPERATION"] ["secure text"="GRANT CREATE ON secdb.data TO 'wl_u4'@'%'"]
388.6806  [tidb1]  ["CRUCIAL OPERATION"] ["secure text"="create user wl_r2@%"]
389.8038  [tidb3]  [wait_group_wrapper.go:133] ["background process started"] [process=loadPrivilegeInLoop]
   … no privilege statement anywhere, no privilege log line on tidb3, until …
418.8848  [driver] FAIL Always "a dropped user's new login was refused"   (server tidb3)
```

What this shows:
- **The `DROP USER` (387.66–388.13) happened while tidb3 was inside `LoadPrivilegeLoop`.**
  The loop first does a full load (`src/tidb/pkg/domain/domain.go:1966`) and only
  then opens the etcd watch (`src/tidb/pkg/domain/domain.go:1973`); the
  "background process started" line at 389.80 is logged after both. The logs place the `DROP
  USER` inside this load-then-watch window; that the initial load missed it is inferred. tidb3 was throttled from
  388.25, which stretched the load.
- **tidb3 still had `wl_u2` 30 s later**: it accepted the login and refused only the statement.
  The only privilege load tidb3 did in this window is that initial one (there were no privilege
  changes after 388.70 to trigger another, and none failed), so its snapshot predates the `DROP
  USER` commit (inferred from the code path; the load itself logs nothing).
- **The notification was written before the watch existed.** A watch opened "from now" does not
  replay it, so tidb3 had nothing to react to; it would catch up only at the next privilege change
  anywhere in the cluster or the 10-minute timer.

## Root cause

TiDB servers learn about privilege changes made on another server only from a notification:
the server that ran `DROP USER` / `REVOKE` writes the key `/tidb/privilege` in PD's etcd, and
every other server watches that key and reloads its privilege cache when it changes. Nothing
else checks that a server's cache is current, so any notification a server does not receive
leaves its cache stale until the next privilege change or a 10-minute timer, and the server keeps
authenticating users from it. Two ways of losing the notification appear here.

1. **Load, then watch (Timeline B: the logs place the DROP inside the load-then-watch window; that the initial load missed it is inferred).**
   LoadPrivilegeLoop (`src/tidb/pkg/domain/domain.go:1958`) (called at startup from
   `src/tidb/pkg/session/session.go:3716`) does the initial full load
   (`src/tidb/pkg/domain/domain.go:1966`,
   `src/tidb/pkg/privilege/privileges/cache.go:2329`) and only afterwards calls
   `etcdClient.Watch(do.ctx, privilegeKey)` with no start revision
   (`src/tidb/pkg/domain/domain.go:1973`). A change committed after the load's
   snapshot whose notification is written before the watch is registered is in neither. The same
   hole exists when the watch channel closes: the loop re-watches "from now" and goes back to
   waiting, without reloading (`src/tidb/pkg/domain/domain.go:1993-2001`).
2. **A watch that silently stops delivering (Timeline A, inferred from code + absence of
   log lines).** The watch is opened without `clientv3.WithRequireLeader`
   (`src/tidb/pkg/domain/domain.go:1973`); when the etcd member serving it is
   cut off from the leader, etcd keeps the stream open and delivers nothing, and the loop cannot
   tell. In addition, a reload that fails is only logged
   (`src/tidb/pkg/domain/domain.go:2015-2019`) and is not retried until the next
   event or the timer (`src/tidb/pkg/domain/domain.go:2005`), and a failed
   notification is only logged by the sender
   (`src/tidb/pkg/domain/domain.go:3046-3049`) while the statement still returns
   OK. Timeline A shows no reload and no reload failure on tidb2 for 31 s while tidb2 could not
   reach PD, which fits an undelivered event; which of these paths applied cannot be told from
   the logs because a successful watch delivery and a successful reload log nothing.

## Fix

**The patch:** [dropped-user-keeps-access-on-other-server.patch](../../fixes/dropped-user-keeps-access-on-other-server.patch)
(one file, `pkg/domain/domain.go`; applies to `8b857efa` with `git apply`; `go build ./pkg/domain/` passes)

- **Watch first, then load, from a known revision.** A new `watchPrivilege()` reads the key's
  current etcd revision (linearizable `Get`) and opens the watch at `revision + 1`;
  `LoadPrivilegeLoop` calls it *before* the initial `UpdateAll`. Because a privilege change
  commits to TiKV before its notification is written, a notification at or below that revision
  belongs to a change the load (which starts afterwards) already sees, and anything later is
  delivered by the watch. This closes Timeline B.
- **Re-watch with a full reload.** When the watch channel closes, the loop re-opens it through
  `watchPrivilege()` and does a full reload instead of only waiting.
- **Require a leader.** The watch context uses `clientv3.WithRequireLeader`, so a watch served by
  a member cut off from the etcd leader is cancelled; the cancel response already triggers a
  full reload (an event-less response decodes as "reload all"), and the closed channel is
  re-opened as above.
- **Retry failed reloads.** After a failed reload the loop waits 1 s instead of 10 minutes
  before a full reload, so a notification that arrived while TiKV/PD was unreachable is not lost.

What it does not do: a server that cannot reach PD at all still cannot learn about a change
until it can; the patch makes it catch up as soon as it can (Timeline A), it does not make it
refuse logins while it is cut off. A bound on staleness while partitioned (for example refusing
logins after the watch has been unhealthy for N seconds) would be a larger design change.

**How it was checked:** not verified. The patch applies to `8b857efa` and compiles (`go build ./pkg/domain/`); no test was run, and it was not run in Antithesis (budget). Result: not run.

## Comparison with upstream

- **Already known upstream:** not found in PingCAP's docs or code; issue trackers were not searched. TiDB's user documentation says privilege changes "take effect immediately" and does not describe propagation to other TiDB servers; only a contributor guide describes the notification as asynchronous, with a periodic full reload as the backstop.
- **Latest `master` (reading check only, not built):** `LoadPrivilegeLoop` still opens the etcd watch on the privilege key with no start revision and no `WithRequireLeader`, and on a closed channel re-opens it "from now" without a full reload, so the re-watch gap and the cut-off-member case (Timeline A's candidate mechanisms) look unchanged. On `master` the watch is opened at the top of `LoadPrivilegeLoop`; whether the initial privilege load now happens after it (which would close Timeline B's startup race) was not established by reading.
- **Verdict:** no upstream fix to compare with. In Timeline B the logs place the DROP inside the load-then-watch window, and that the initial load missed it is inferred; Timeline A's mechanism is inferred.
- **Suggested upstream issue (not filed):** "A TiDB server can keep accepting a dropped user for minutes after DROP USER on another server (privilege watch opened after the initial load / re-watch from now / failed reload not retried)". Body: DROP USER acknowledged on one server; another server that restarted, or lost its etcd connection, around that moment kept the old privilege cache and accepted the dropped user's new logins about 28 to 31 s later, until the 10-minute full reload; docs say changes take effect immediately.
