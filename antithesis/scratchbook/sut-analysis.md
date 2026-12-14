---
sut_path: [src/tidb, src/tikv, src/pd]
commit:
  tidb: 8b857efa20363d50a8fa2ea7dd9809a85a61b115   # v8.5.8
  tikv: a1fdd6a59bb9c8a282c15677e1894501a52425cf   # v8.5.8
  pd: 4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7     # v8.5.8
  client-go: c3b50791b9fb02f3a880508867d804a37da98e01  # TiDB's go.mod pin, read from GitHub (not cloned)
updated: 2026-12-11
external_references:
  - https://docs.pingcap.com/tidb/stable/privilege-management
  - https://docs.pingcap.com/tidb/stable/sql-statement-revoke-privileges
  - https://docs.pingcap.com/tidb/stable/overview
  - https://docs.pingcap.com/tidb/stable/tidb-architecture
  - https://docs.pingcap.com/tidb/stable/transaction-isolation-levels
  - https://docs.pingcap.com/tidb/stable/pessimistic-transaction
  - https://docs.pingcap.com/tidb/stable/system-variables
  - https://docs.pingcap.com/tidb/stable/tikv-configuration-file
  - https://docs.pingcap.com/tidb/stable/pd-configuration-file
  - https://docs.pingcap.com/tidb/stable/br-storages
  - https://github.com/pingcap/tidb/issues/39356
  - https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/br/tests/config/tikv.toml
---

# SUT analysis: TiDB / TiKV / PD v8.5 for LinkedIn

Scope: only the components and paths that [Guarantee 1](guarantees.md#guarantee-1) (revoked access
denied), [Guarantee 2](guarantees.md#guarantee-2) (acknowledged commits survive),
[Guarantee 3](guarantees.md#guarantee-3) (snapshot isolation holds) and
[Guarantee 4](guarantees.md#guarantee-4) (recovers after faults) touch. Inputs:
[inputs.md](inputs.md), [system-brief.md](system-brief.md), [sut-choice.md](sut-choice.md).

**Code references.** `file:line` is at the v8.5.8 `commit` above, written `<repo>: <path>:<line>`.
Permalink bases: [tidb][tidb], [tikv][tikv], [pd][pd], [client-go][cg] (append the path and
`#L<line>`). Where v8.5.2 (`src/<repo>@prefix`) differs on a path that matters, it is said so.

## Components

| Process | What it does here | Production deployment | Talks to |
|---|---|---|---|
| HAProxy | TCP load balancer over the TiDB servers | 1 in front of 2–3 TiDB (LinkedIn) | client ⇄ TiDB: MySQL protocol over TCP |
| `tidb-server` ×3 | SQL layer: parses, plans, checks privileges against an in-memory cache, runs transactions as the Percolator coordinator (via the embedded `tikv/client-go`) | stateless, any number | PD: gRPC (TSO, region lookups) and PD's embedded **etcd** (privilege-change notifications, schema versions, DDL owner); TiKV: gRPC (`kvrpcpb`) |
| `pd-server` ×3 | Timestamp oracle (TSO), region/store metadata, scheduling (leader/replica moves, splits/merges, slow-store eviction), embedded etcd | 3, Raft-replicated via etcd | TiDB, TiKV: gRPC; peers: etcd Raft |
| `tikv-server` ×6 | Transactional KV store: MVCC + Percolator actions in the storage scheduler, Multi-Raft replication (raftstore v1), RocksDB for data (`storage.data-dir/db`), raft-engine for Raft logs (`raft-engine.dir`) | ≥5 for 5 replicas (PD `replication.max-replicas = 5`) | TiDB: gRPC; peers: Raft messages over gRPC; PD: store/region heartbeats |

Not in scope: TiCDC (deferred by the user), TiFlash.

## Data paths

<a id="commit-path"></a>
### SQL write and commit (Guarantees 2 and 3)

Defaults that decide which path runs (new install on TiKV, v8.5):
- `tidb_txn_mode = pessimistic` (`tidb: pkg/sessionctx/variable/tidb_vars.go:1432`).
- `tidb_enable_async_commit = ON`, `tidb_enable_1pc = ON`, `tidb_txn_assertion_level = FAST`,
  `tidb_pessimistic_txn_fair_locking = ON` on a fresh TiKV-backed bootstrap; the compiled defaults
  are OFF, and `GlobalSystemVariableInitialValue` flips them for `store == "tikv"`
  (`tidb: pkg/sessionctx/variable/sysvar.go:3735-3761`). Upgraded clusters keep whatever they had.
- `tidb_guarantee_linearizability = ON` (`tidb_vars.go:1493`): async-commit/1PC transactions fetch
  a fresh TSO for `min_commit_ts` (`client-go: txnkv/transaction/2pc.go:1776-1789`).

Path:
1. **Statement execution, pessimistic locks.** DML in a pessimistic txn acquires locks on TiKV at
   `for_update_ts` (`tikv: src/storage/txn/actions/acquire_pessimistic_lock.rs:44`); a newer
   committed write raises `WriteConflict{PessimisticRetry}` (`:184-190`), which TiDB absorbs by
   retrying the *statement* with a new `for_update_ts`. DML and `SELECT … FOR UPDATE` read the
   latest committed data (current read); plain `SELECT` reads the `start_ts` snapshot.
2. **COMMIT** → `tidb: pkg/session/session.go:500` (`doCommit`) → `doCommitWithRetry` (`:781`;
   pessimistic txns are never auto-retried, `:818`) → client-go `twoPhaseCommitter.execute`
   (`client-go: txnkv/transaction/2pc.go:1687`).
3. **1PC** if all mutations fall in one region batch (`checkOnePC`, `2pc.go:1567`): a single
   prewrite RPC commits; TiKV picks the commit ts.
4. **Async commit** if the key count/size is under `tikv-client.async-commit.keys-limit` /
   `total-key-size-limit` (`checkAsyncCommit`, `2pc.go:1536`): the txn is **reported committed once
   every prewrite succeeded** (`2pc.go:1990`); secondaries are committed in the background
   (`2pc.go:1999-2010`). Readers that meet an async-commit lock resolve it with
   `CheckSecondaryLocks`. TiKV computes `min_commit_ts` from its `max_ts`
   (`tikv: src/storage/txn/actions/prewrite.rs:929` `async_commit_timestamps`; `max_ts` is bumped
   by every read, `tikv: components/concurrency_manager/src/lib.rs:222`,
   `src/storage/mod.rs:3440`).
5. **Classic 2PC** otherwise: prewrite all (`prewrite.rs:37`, conflict check
   `check_for_newer_version` `:563`), get `commit_ts` from PD, commit the primary
   (`tikv: src/storage/txn/actions/commit.rs:48`) — that is the commit point — then the
   secondaries. `commitTxn` `2pc.go:2017`.
6. **TiKV storage scheduler** (`sched-worker-pool`, `tikv: src/storage/txn/sched_pool.rs:207`)
   runs the action against a snapshot and hands the write to Raft:
   `src/storage/txn/scheduler.rs:1733` `handle_async_write` → `engine.async_write` (`:1840`) →
   `src/server/raftkv/mod.rs:503` → raftstore router.
7. **Raft propose** on the region leader (`tikv: components/raftstore/src/store/fsm/peer.rs:5957`,
   `peer.rs:4658` `propose_normal`), ready handling on the `raftstore` pool
   (`peer.rs:2859` `handle_raft_ready_append`).
8. **Persist (fsync)**: with `raftstore.store-io-pool-size = 1` (default,
   `components/raftstore/src/store/config.rs:605`) Raft entries are written by a dedicated
   `store-writer-N` thread: `components/raftstore/src/store/async_io/write.rs:866` `write_to_db`
   → `raft_engine.consume_and_shrink(…, sync = true)` (`:927`) → raft-engine
   `write(&mut batch, sync)` (`components/raft_log_engine/src/engine.rs:662-671`). Any write or
   fsync error **panics** the process (`write.rs:932-936`). Messages to followers are sent from
   the writer thread after the local persist (`write.rs:977+`).
9. **Commit + apply**: once a majority has persisted, the entry is committed; the `apply` pool
   (`components/raftstore/src/store/fsm/apply.rs:1149` `handle_raft_committed_entries`) writes to
   RocksDB (`apply.rs:581` `write_to_db`; WAL synced only when `sync_log_hint`, `:582,602`; the
   Raft log is the durable record). The scheduler's callback fires **on apply**
   (`scheduler.rs:1840` `on_applied`), so TiDB sees success only after a majority fsync and a
   local apply on the leader.

**Durability point:** the acknowledgement depends on a majority (3 of 5) having fsynced the Raft
entry; PD's `max-replicas = 5` makes a 2-copy loss survivable by design.

### Timestamps from PD (Guarantees 2 and 3)

- TSO lives on the PD leader: `pd: pkg/tso/tso.go:331` `UpdateTimestamp` (every 50 ms,
  `server/config/config.go:232`) and `:407` `getTS`. A window of
  `tso-save-interval` = leader lease (5 s, `config.go:178,230`) is persisted to etcd ahead of use.
- On PD leader change, `SyncTimestamp` (`tso.go:176`) loads the last saved upper bound and starts
  above it (`UpdateTimestampGuard`, `:221-228`), so TSO must stay monotonic across failover and
  backward clock jumps.
- TiDB batches TSO requests through `tikv/pd/client`; `TsoMaxBackoff = 15000` ms
  (`client-go: txnkv/transaction/2pc.go:1619`), ×2 with the default backoff weight.

### Reads (Guarantee 3)

- Point get / batch get / coprocessor go to the region leader. Leaders serve reads locally inside
  their lease (`raftstore.raft-store-max-leader-lease = 9s`, `config.rs:593`;
  `components/raftstore/src/store/worker/read.rs:1002` `try_local_leader_read`, lease check
  `:1016`). The lease uses the monotonic raw clock, not wall time.
- An MVCC read at `start_ts` that meets a lock with `lock.ts ≤ start_ts` returns `KeyIsLocked`
  (`components/txn_types/src/lock.rs:363` `check_ts_conflict_si`) and the client resolves the lock
  (rollback or commit, by asking the primary) before retrying.

<a id="privilege-path"></a>
### Privilege change and propagation (Guarantee 1)

1. `REVOKE` executes in an internal transaction on the TiDB server that received it
   (`tidb: pkg/executor/revoke.go:63-126`), commits it (2PC as [above](#commit-path)), then calls
   `NotifyUpdatePrivilege(users)` (`revoke.go:130`). `DROP USER` does the same
   (`pkg/executor/simple.go:2310`, notify at `:2490`); also GRANT, CREATE/ALTER USER, roles.
2. `notifyUpdatePrivilege` (`pkg/domain/domain.go:3033-3060`):
   - **puts** a JSON `PrivilegeEvent{ServerID, UserList}` to etcd key `/tidb/privilege`
     (`:3008`, `:3046`) in **PD's embedded etcd** (`etcdClient` built from the PD addresses,
     `domain.go:1395-1401`, `pkg/store/driver/tikv_driver.go:276`). `PutKVToEtcd` tries 5 times with
     a 2 s timeout and 30 ms pause (`pkg/ddl/util/util.go:54,56,343-368`): ≈10 s worst case.
   - **If the put fails, the error is only logged** (`domain.go:3047-3049`); the statement still
     succeeds.
   - Then it **reloads the local cache synchronously** (`domain.go:3059` → `privReloadEvent`
     `:2025-2030`): full reload (`Handle.UpdateAll`, `pkg/privilege/privileges/cache.go:2329`) by
     default, per-user `Update` (`cache.go:2347`) only when
     `tidb_accelerate_user_creation_update = ON` (default OFF, `tidb_vars.go:1691`). An error here
     *is* returned to the client.
3. **Every other tidb-server** runs `loadPrivilegeInLoop` (`domain.go:1958-2021`): it watches
   `/tidb/privilege` (`:1973`); on an event it decodes it, **skips events from its own
   ServerID** (`:1905-1907`), batches further events for 5 ms (`:1926-1953`), and reloads
   (`:2015`). **If the reload fails (e.g. TiKV unavailable), it is only logged** (`:2017-2019`)
   and not retried until the next event or the timer.
4. **Periodic fallback:** with etcd configured, a full reload every **10 minutes**
   (`domain.go:1971-1975`, `:2005`). If the watch channel closes, it re-watches (`:1993-2001`);
   events missed while not watching are not replayed.
5. **Enforcement:** every statement checks the *current* cache snapshot
   (`pkg/privilege/privileges/privileges.go:144` `RequestVerification`, `p.Handle.Get()` `:199`);
   planner `CheckPrivilege` (`pkg/planner/core/optimizer.go:130`, called at
   `pkg/planner/optimize.go:540`; prepared/plan-cache path `pkg/planner/core/plan_cache.go:339`).
   New logins check `ConnectionVerification` (`privileges.go:611`). Nothing is cached per
   session, so a revoke applies to existing sessions at their next statement once the server's
   cache is updated. `DROP USER` does not kill existing connections (no kill in
   `executeDropUser`); their next statement finds no user record and is refused.

**Is a propagation delay designed?** Yes: propagation to *other* servers is asynchronous and
best-effort. In normal operation the delay is the etcd watch delivery plus one full reload of the
privilege tables (milliseconds to about a second). There is **no bound under failure** other than
the 10-minute periodic reload: a failed etcd put (PD/etcd partitioned from the issuing server) or a
failed reload on the receiving server (TiKV unavailable) leaves that server's cache stale while
`REVOKE` has already returned success. The issuing server itself has no designed delay (synchronous
reload before success). The docs say "take effect immediately"
([privilege-management][doc-priv]) and scope "immediately" to the current connection in the
MySQL-compatibility note of [REVOKE][doc-revoke] ([tidb#39356][tidb-39356]).

**v8.5.2 differs** (`src/tidb@prefix/pkg/domain/domain.go:2831-2851`, `:1840-1891`): the put is a
single `etcdClient.Put(context.Background(), …)` with no deadline (blocks while etcd is
unreachable, then logs), the event carries no payload, every server (including the issuer's own
loop) does a full `Update()` on each event, and failures are logged the same way; same 10-minute
timer.

### TiDB when TiKV regions are unavailable (Guarantees 2 and 4)

- Every KV RPC goes through `RegionRequestSender` with a `Backoffer`. Budgets (max total sleep,
  ms) at `tidb_backoff_weight = 2` (`client-go: kv/variables.go:71`, applied
  `config/retry/backoff.go:108`): prewrite 40 000×2, commit 40 000×2
  (`txnkv/transaction/2pc.go:90-92`), async-commit secondaries 41 000 (`:958`), pessimistic lock
  20 000×2 (`:1271`), get / batch-get 20 000×2 (`txnkv/txnsnapshot/snapshot.go:183,698`),
  coprocessor 20 000×2 (`tidb: pkg/store/copr/coprocessor.go:73`), TSO 15 000×2.
- Per-RPC timeout for prewrite/commit is `ReadTimeoutShort = 30 s`
  (`client-go: internal/client/client.go:87`; `txnkv/transaction/prewrite.go:300`, `commit.go:108`).
- Backoff kinds (`config/retry/config.go:122-140`): `tikvRPC` 100→2000 ms, `regionMiss` /
  `regionScheduling` 2→500 ms, `tikvServerBusy` 2→10 s, `pdRPC` 500→3000 ms, `txnLock` 100→3000 ms.
- On a send failure `onSendFail` (`internal/locate/region_request.go:1599`) closes the
  connection on gRPC cancel, marks the store, invalidates the region cache entry and retries other
  peers or reloads from PD. Store liveness probe timeout 1 s (`config/client.go:47`,
  `internal/locate/store_cache.go:589`); region cache TTL 600 s
  (`internal/locate/region_cache.go:142`); gRPC keepalive 10 s / timeout 3 s (`config/client.go:156-157`).
- So a single statement can block for **tens of seconds up to ~80 s+** before failing, and a
  stalled-but-alive TiKV holding leaders costs each request a 30 s RPC timeout before retrying.

<a id="io-path"></a>
### I/O path and the threads that block on slow storage (Guarantee 4)

| Thread / pool (name) | Default size | Blocking I/O it does | Code |
|---|---|---|---|
| `store-writer-N` (async-io) | `raftstore.store-io-pool-size` = 1 | raft-engine append + **fsync** for every Raft ready; kv write with sync for some admin cmds | `async_io/write.rs:866-936` |
| `raftstore` (store batch system) | `raftstore.store-pool-size` = 2 | none on the hot path when async-io is on; reads raft log via `raftlog-fetch-worker` on cache miss; waits for writer progress | `components/batch-system/src/config.rs:30`, `fsm/store.rs:1753` |
| `apply` | `raftstore.apply-pool-size` = 2 | RocksDB writes (memtable, WAL); stalls on RocksDB write stall / flow control | `fsm/apply.rs:581-610` |
| RocksDB background (flush / compaction) | `rocksdb.max-background-jobs` | SST writes and fsync in `storage.data-dir/db` | RocksDB |
| raft-engine purge (`purge-worker`) | 1 | rewrite / delete raft-engine files | `fsm/store.rs:1711` |
| `unified-read-pool` | `readpool.unified.max-thread-count` (≥4, CPU×0.8) | reads SST blocks missing from block cache | `src/config/mod.rs:2350-2360` |
| `sched-worker-pool` | `storage.scheduler-worker-pool-size` | snapshot reads for txn actions; writes are async to Raft; refuses new writes (`SchedTooBusy`) past `scheduler-pending-write-threshold` 100 MB | `src/storage/txn/sched_pool.rs:207`, `scheduler.rs:369,524` |
| `grpc-server-N` | `server.grpc-concurrency` | none directly; queues | `src/server/config.rs:326` |
| `pd-worker` | 1 | store/region heartbeats from memory; runs the latency inspection that feeds the slow score | `components/server/src/server.rs:604`, `worker/pd.rs:2415` |
| `fail-fast-check` + probe thread (**v8.5.8 only**) | 1 + 1 | writes + `sync_all` a probe file in the raft and kv dirs every 1 s | `fsm/store.rs:1746`, `components/raftstore/src/store/fail_fast.rs:30,173-230` |
| backup (`bkwkr`) | `backup.num-threads` (CPU×0.5, 1–8) | BR full-backup SST writes to the external storage | `components/backup/src/endpoint.rs:930` |
| log backup (`backup-stream` tokio runtime) | workers `log-backup.num-threads/2`, **blocking pool up to 8× workers** | temp files in `log-backup.temp-path`, uploads to external storage; `local://` uses `tokio::fs` (blocking-thread pool) with `sync_all` | `components/backup-stream/src/endpoint.rs:162,1376-1386`, `components/external_storage/src/local.rs:73-128` |

**Disk-health detection:**
- *Slow score* (`components/health_controller/src/slow_score.rs:117`): `pd-worker` sends a
  `LatencyInspect` through raftstore → store-writer → apply every `raftstore.inspect-interval`
  (100 ms, `config.rs:639`); timeouts raise the score toward 100, recovery takes minutes. The score
  is reported in the store heartbeat.
- *PD evict-slow-store scheduler* (default on, `pd: pkg/schedule/config/config.go:620-626`)
  evicts leaders from a store whose slow score reaches 100
  (`pkg/schedule/schedulers/evict_slow_store.go:41,819`) **only if exactly one store is slow**
  ("Do nothing if there is more than one slow store", `:811`). Correlated slowness across stores
  (e.g. all TiKV data dirs on one NFS server) disables eviction.
- *Fail-fast on disk hang* (**present in v8.5.8, absent in v8.5.2**; upstream
  [tikv#19613][tikv-19613]): `raftstore.disk-hang-timeout` (default 1 min, min 30 s, `0s`
  disables; `config.rs:115,549,879`) makes TiKV panic when a probe write+fsync is stuck that long
  and no real raft append / kv sync succeeded in the window (`fail_fast.rs:173-230`).
- *PD store state:* a store with no heartbeat for 20 s is `Disconnected`, 10 min `Unhealthy`
  (`pd: pkg/core/store.go:628-629`), `Down` after `schedule.max-store-down-time` (30 min,
  `pkg/schedule/config/config.go:79`), after which its replicas are rebuilt elsewhere. A TiKV whose
  disk is stuck but whose `pd-worker` still heartbeats stays `Up`.
- *Disk full:* TiKV reserves `storage.reserve-space` (5 GB, or 5 % of capacity if larger; a
  placeholder file of 1/5 of it in `data-dir`) and rejects writes as it approaches it
  (`components/server/src/common.rs:200-233`, `src/storage/config.rs:53,138`).

<a id="nfs-plug-in"></a>
### Where NFS would plug in

- **TiKV data on NFS:** `storage.data-dir` (RocksDB under `<data-dir>/db`, snapshots `snap/`,
  imports, the space placeholder file) and `raft-engine.dir` (default `<data-dir>/raft-engine`).
  Both mounted from one NFS export means every Raft fsync (`store-writer`) and every RocksDB write
  and SST read depend on the NFS server; a separate `raft-engine.dir` mount puts the two disks
  on different mount points, which also turns on the separate raft-disk reserve
  (`common.rs:242-251`) and the second fail-fast probe.
- **Backups on NFS:** BR full backup `br backup full --storage local:///mnt/nfs/br/...` and log
  backup (PITR) `br log start --storage local:///mnt/nfs/pitr/...`; `local://` must be the same
  path mounted on every TiKV (and the BR host) ([br-storages][doc-br]). Log backup also writes
  temp files under `log-backup.temp-path` (default under `data-dir`).
- `raft-engine` on NFS has been reported failing at startup with `fallocate` errors
  (ask.pingcap.com t/7726, [system-brief.md](system-brief.md)); mount options decide whether the
  kernel ever returns an error (`hard` blocks forever, `soft` returns `EIO` → TiKV panics,
  `write.rs:932`).

## Claimed guarantees

The system claims (quoted; tested, not assumed):
- "Executing privilege management statements such as `GRANT`, `REVOKE`, `CREATE USER`, `DROP USER`
  will take effect immediately." — [Privilege Management][doc-priv]. "after the `REVOKE` statement
  is executed successfully, the execution result takes effect immediately on the current
  connection" — [REVOKE][doc-revoke].
- "A transaction can only be committed when data has been successfully written into the majority
  of replicas." and "ensuring system RTO ≦ 30 seconds and RPO = 0" — [TiDB Introduction][doc-overview].
- "TiDB implements Snapshot Isolation (SI) consistency"; "Transactions of the Repeatable Read
  isolation level cannot concurrently update a same row." — [Transaction Isolation Levels][doc-iso].
- "Supports high availability with automatic failover when a minority of replicas fail;
  transparent to applications." — [TiDB Architecture][doc-arch].

## Where bugs hide

- **Privilege notification lost under PD/etcd partition**: `REVOKE` succeeds, the etcd put fails
  and is logged, other servers keep granting until the 10-minute reload — and that persists after
  the partition heals ([privilege path](#privilege-path)).
- **Privilege reload failure on the receiver** during TiKV unavailability: watch event consumed,
  reload fails, cache stale until the next event or 10 min.
- **Lead: stale overwrite on the issuing server.** The local synchronous reload in
  `notifyUpdatePrivilege` and the background loop's `UpdateAll` (triggered by another server's
  event) both `Store` a whole new cache (`cache.go:2329-2343`); if the loop's load read a snapshot
  from before the revoke committed and stores after the local reload, the issuing server's cache
  reverts to pre-revoke state. Needs concurrent privilege changes on two servers. Not observed.
- **Commit point vs acknowledgement:** async commit acknowledges after prewrite, before any
  commit record exists; correctness then depends on lock resolution (`CheckSecondaryLocks`),
  `max_ts` on the new leader after leader changes, and TSO monotonicity.
- **Leader change and lease:** a partitioned old leader serves local reads until its 9 s lease
  ends; a new leader must not commit with `min_commit_ts` below a read already served.
- **Region split/merge during 2PC** (`regionMiss`, `EpochNotMatch` retries) and lock resolution on
  merged regions.
- **TSO across PD leader change and clock jumps** (`SyncTimestamp` guard).
- **Slow but not dead disk:** fsync stalls on one or all stores; the store keeps heartbeating, so
  PD keeps it `Up`; the slow score triggers eviction only if exactly one store is slow; requests
  pile up in scheduler, read pool and gRPC queues; TiDB retries add load ([I/O path](#io-path)).
- **Recovery after the disk returns:** queued work, write stall / flow control, apply backlog,
  log-backup blocking threads (up to 8× workers) and backoff storms can outlast the fault.
- **Health checks that lie:** HAProxy TCP checks see a live TiDB port even when every commit
  blocks on TiKV.
- **Partial partitions:** TiKV reachable from PD but not from peers (or vice versa); TiDB reaching
  PD but not etcd watch streams.

## Client semantics

- **Protocol:** MySQL wire protocol through HAProxy (TCP). HAProxy adds its own `timeout client` /
  `timeout server` (unknown at LinkedIn); a HAProxy-side close looks like a lost connection.
- **COMMIT returns OK:** committed (for async commit, logically committed; secondaries may still
  be locked, readers resolve them).
- **COMMIT (or an autocommit DML) returns an error:** by design TiDB returned the error because the
  transaction is known not committed: classic 2PC cleans up when not committed and not
  undetermined (`client-go: 2pc.go:1712-1718`); errors seen include write conflict (9007),
  deadlock (1213), `TxnLockNotFound`, region unavailable (9005), TiKV server timeout (9002), PD
  timeout (9001), schema changed (8028). **The checker should still treat an error on COMMIT as
  "maybe committed"** for Guarantee 2: it costs nothing (acked-only check) and avoids depending on
  that claim.
- **Undetermined:** if the RPC that commits the primary (classic 2PC, `commit.go:109-115`) or any
  prewrite RPC of an async-commit/1PC txn (`prewrite.go:274-280`) loses its response, client-go
  returns `ErrResultUndetermined`, and **TiDB closes the client connection without sending an
  error** (`tidb: pkg/server/conn.go:1194-1197`, mapped at `pkg/store/driver/error/error.go:191`).
  The client sees "lost connection during query" (MySQL client error 2013). **Lost connection
  during COMMIT = unknown outcome**, now or later (async-commit locks may be resolved either way).
- **Retries:** TiDB never auto-retries pessimistic transactions at commit (`session.go:818`);
  `tidb_disable_txn_auto_retry = ON` (`tidb_vars.go:1404`). Statement-level retry inside a
  pessimistic txn on write conflict is transparent. The client must retry a failed transaction
  itself; a blind retry after an unknown outcome may double-apply (use unique values / idempotent
  operations).
- **Isolation as seen by a client:** `REPEATABLE-READ` = SI for plain `SELECT` (snapshot at the
  first read, `start_ts`); `UPDATE`/`DELETE`/`SELECT … FOR UPDATE` in pessimistic mode read the
  latest committed version (current read) ([pessimistic transactions][doc-pess]). A transfer
  that checks a balance must read it with `FOR UPDATE` (or use a conditional `UPDATE`) for the
  "never negative" check to be valid.
- **Timeouts:** a statement may block up to the backoff budgets above (≈40–80 s) before an error;
  driver timeouts shorter than that produce unknown outcomes, not failures.
- **Privileges:** a statement is checked against the receiving server's cache at execution; the
  same user on another server may see a different cache for the propagation delay above. Which
  server served a statement is not visible through HAProxy unless the driver asks
  (`SELECT @@hostname` or connects to each TiDB directly).

[tidb]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/
[tikv]: https://github.com/tikv/tikv/blob/a1fdd6a59bb9c8a282c15677e1894501a52425cf/
[pd]: https://github.com/tikv/pd/blob/4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7/
[cg]: https://github.com/tikv/client-go/blob/c3b50791b9fb02f3a880508867d804a37da98e01/
[doc-priv]: https://docs.pingcap.com/tidb/stable/privilege-management
[doc-revoke]: https://docs.pingcap.com/tidb/stable/sql-statement-revoke-privileges
[doc-overview]: https://docs.pingcap.com/tidb/stable/overview
[doc-arch]: https://docs.pingcap.com/tidb/stable/tidb-architecture
[doc-iso]: https://docs.pingcap.com/tidb/stable/transaction-isolation-levels
[doc-pess]: https://docs.pingcap.com/tidb/stable/pessimistic-transaction
[doc-br]: https://docs.pingcap.com/tidb/stable/br-storages
[tidb-39356]: https://github.com/pingcap/tidb/issues/39356
[tikv-19613]: https://github.com/tikv/tikv/pull/19613
