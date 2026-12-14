# Adversarial review: dropped-user-keeps-access-on-other-server

Brief: defend TiDB. Explain the violation as a harness, configuration, fault-scope, checker or
documentation artifact if possible.
Evidence: [violations/dropped-user-keeps-access-on-other-server.md](../violations/dropped-user-keeps-access-on-other-server.md).
Diagnosis: [runs/diag-dropped-user-login.md](../runs/diag-dropped-user-login.md) (case A).

**Verdict: stands.** It is a documentation-vs-behaviour gap. Propagation to other servers is
best-effort by design, and the user docs promise "take effect immediately" with no caveat. A
second, independent occurrence happened with no network faults at all, after a TiDB restart, so
the defence that "the faults were beyond the promise" does not hold for the mechanism.

## 1. Harness intervention: none found

- `antithesis/patches/common/` contains no `.patch` files, so the TiDB binary is unpatched
  v8.5.8 (`8b857efa`). The Antithesis Go instrumentation only adds coverage hooks
  ([`tidb/Dockerfile`](../../tidb/Dockerfile)).
- [`tidb-node/entrypoint.sh`](../../tidb-node/entrypoint.sh) starts tidb-server with the standard
  flags (`--path` to the 3 PDs, `--config`). Nothing in it touches privileges, etcd or the
  privilege tables.
- The driver changes privileges only through SQL (GRANT/REVOKE/DROP/RENAME/CREATE USER). It never
  edits `mysql.*` directly, which is the one case the docs exclude from "immediately".
- HAProxy only routes TCP. The checker records which server it reached (`server_of`), and in both
  occurrences that server is a different one from the server that ran the DROP.

## 2. Configuration and tuning: defaults, and none of it matters

- [`config/tidb.toml`](../../config/tidb.toml) sets only `performance.max-procs = 2` and
  `log.level`. Nothing touches the privilege loop, the etcd client, or leases.
- The 10-minute fallback (`domain.go:1971`) and the etcd put budget (5 × `KeyOpDefaultTimeout`)
  are hard-coded and not configurable. The etcd client keepalive comes from TiKV-client defaults,
  which are not overridden.
- `tidb_accelerate_user_creation_update` is at its default, OFF. That is the safer setting: every
  received event triggers a full `UpdateAll`. With it ON, a reload would cover only the listed
  users.
- `lostConnectionToPDTimeout` (6 h default) governs only server-ID handling and does not apply
  here.
- A default deployment would behave the same way. The harness's 1–2 vCPU guests slow reloads, but
  the observed gaps (about 28 to 31 s, and 30.6 s) are lost notifications, not slow reloads.

## 3. Faults beyond the promise? Not a defence

- **Occurrence 1** (network clogs and asymmetric partitions, each ≤ 8.3 s, through about 66 s):
  tidb2 lost TSO and etcd for long stretches. One could argue that tidb2 "could not know".
  However, tidb2 kept **authenticating** wl_u2 from its cache. Once TSO came back (about 64.3) it
  **served a read from TiKV**: the SELECT completed at 69.44 against a cluster where the DROP had
  been committed for 31 s. It fails open. The faults are temporary, ordinary network faults inside
  TiDB's high-availability claims. No node was lost, no storage was corrupted, and no clock moved
  beyond about 1 s.
- **Occurrence 2** (run `589e9af31f2a55dc0cae852685c18c10-68-0`) had **no network fault** in the
  window. The faults were a 2 s kill of tidb3 at 380.18 (restarted by the supervisor), followed by
  CPU throttles. The DROP landed while tidb3 was bootstrapping. `LoadPrivilegeLoop` runs
  `UpdateAll()` first and only then `Watch(privilegeKey)`, with no start revision, so an event
  put between the two is never delivered. tidb3 accepted wl_u2's login 30.6 s later. A process
  restart is routine operations, not a fault beyond any promise.
- **What TiDB documents**:
  - The [privilege-management](https://docs.pingcap.com/tidb/stable/privilege-management) page
    says GRANT/REVOKE/CREATE USER/DROP USER "will take effect immediately". It mentions no other
    servers, no delay, no etcd and no PD, and the only exception it gives is direct edits to
    `mysql.*` tables.
  - The FLUSH PRIVILEGES pages describe the local cache only.
  - The only text that admits the gap is the contributor-facing **TiDB Dev Guide** (privilege
    chapter, mirrored at <https://zz-jason.gitbook.io/tidb-dev-guide/src/understand-tidb/privilege>).
    It says the notification "is sent asynchronously", that "the asynchronous notifications do not
    guarantee delivery", that a client going through a load balancer may reach a stale instance,
    and that TiDB rebuilds the cache "every 5-10 minutes".
  - So the behaviour is designed, but it is documented only for contributors, not users.
  - Nothing found documents behaviour of a TiDB server cut off from PD as it relates to
    privileges.

## 4. Checker: sound, and the margin is large

- **Login time.** For a new session, the login time is taken when the handshake is sent
  (`wl_login_sent ≥ t_before`). `new_session` is true in both cases, so no pooled pre-DROP
  connection was reused.
- **Re-creation.** wl_u2 was not re-created. Every CRUCIAL OPERATION after each DROP was checked,
  and there was no `create user`, `RENAME ... TO wl_u2` or GRANT to wl_u2. The DROP is an
  acknowledged `ok` in both cases, not an unknown outcome.
- **The 10 s window is generous.** On a healthy cluster delivery takes well under a second. The
  violations are 2.6× and 3× the window, so any window shorter than the 10-minute fallback would
  still flag them.
- **The issuing-server rule (0 s)** does not apply here: tidb1 ran the DROP, and the checks were
  on tidb2 and tidb3.
- **Case C in the diag (wl_u4)** was correctly excluded, because there the user had been
  re-created. That shows the model tracks re-creation.

## 5. Reproduction

| Run | Timeline | Server that missed it | Gap | Faults in window |
|---|---|---|---|---|
| `165b47f0…-68-0` | `3482786993800702956` | tidb2 | about 28 to 31 s (handshakes at 66.33 and 68.93, failure 31.2 s after the DROP), then allowed a SELECT | clogs and partitions, etcd/TSO loss |
| `589e9af3…-68-0` | `2432710045194018991` (+4 sibling branches) | tidb3 | 30.6 s login | tidb3 kill/restart before, throttles only |

These are two distinct triggers of the same design property: a missed notification with no
catch-up except the 10-minute timer.

## Residual uncertainty

- **Occurrence 1:** the logs cannot tell whether the watch event was never delivered or tidb2's
  reload hung in TSO/TiKV retries. Either way the staleness is unbounded under faults.
- **Occurrence 2:** the startup-race explanation is inferred from log ordering. The `UpdateAll`
  read timestamp is not logged.
- Neither point changes the verdict.

## Verdict

**stands.** This is a documentation-vs-behaviour gap with security impact. A dropped user can
still log in and read data through another TiDB server for up to about 10 minutes after
`DROP USER` returns success. This happens under ordinary network faults, and also with no network
fault after a TiDB restart. It is designed (best-effort and asynchronous), but the user
documentation promises immediate effect and does not mention it. The startup race (watch
registered after the initial load, starting from the current revision) is arguably a plain bug
even under the designed model.
