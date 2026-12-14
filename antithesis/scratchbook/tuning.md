# Tuning for testing (initial)

Class-level settings for 13 SUT containers (1 HAProxy, 3 TiDB, 3 PD, 6 TiKV) plus an NFS server
and the driver inside one simulated machine (default 10 GB RAM, disk 5 GB, slow single-vCPU-class
guests). Rule: tune for a class of behaviour, never one bug (speedrun workload guidance, "Tune the system for testing");
**apply identically to v8.5.2 and v8.5.8**; every key below exists in both. Paths:
[sut-analysis.md](sut-analysis.md).

Doc sources: TiKV [config file][tikv-cfg], PD [config file][pd-cfg], TiDB [config file][tidb-cfg]
and [system variables][sysvars]. "Project test value" = the value PingCAP's own BR integration
tests use ([br/tests/config/tikv.toml][br-tikv]).

## Memory budget (≈10 GB)

TiKV 6 × ~700 MiB ≈ 4.2 GB · TiDB 3 × ~800 MiB ≈ 2.4 GB · PD 3 × ~300 MiB ≈ 0.9 GB · HAProxy, NFS
server, driver, kernel page cache ≈ 2 GB headroom. An earlier internal TiDB hunt found the default
memory sizing freezes the guest and ran TiKV with a ~100 MB cache.

## TiKV

| Setting | Value | Production default | Behaviour class it makes frequent / why | Source |
|---|---|---|---|---|
| `memory-usage-limit` | `700MiB` | 75 % of system memory | memory pressure paths (entry-cache eviction, flow control) inside the guest's budget | our choice; [tikv-cfg] |
| `storage.block-cache.capacity` | `128MiB` | 45 % of memory | reads go to SST files (disk read path through the unified read pool) instead of RAM | our choice (internal hunt used 100 MB); [tikv-cfg] |
| `rocksdb.defaultcf.write-buffer-size` / `writecf` / `lockcf` | `16MiB` / `16MiB` / `8MiB` | 128 / 128 / 32 MiB | frequent memtable flushes and compactions (RocksDB background writes) | our choice; [tikv-cfg] |
| `rocksdb.max-total-wal-size` | `64MiB` | 4 GiB | WAL rotation and forced flushes | our choice; [tikv-cfg] |
| `rocksdb.max-background-jobs` | `2` | CPU-based (≥ 4) | thread count fits a small guest | our choice; [tikv-cfg] |
| `raft-engine.memory-limit` | `64MiB` | ~15 % of memory | raft-engine rewrites/purges of in-memory index | our choice; [tikv-cfg] |
| `raft-engine.target-file-size` | `8MiB` | 128 MiB | raft-engine file rotation and recycling | our choice; [tikv-cfg] |
| `raft-engine.purge-threshold` | `256MiB` | 10 GiB | raft-engine purge (log GC on disk) within test time and disk | our choice; [tikv-cfg] |
| `raftstore.raft-log-gc-threshold` / `raft-log-gc-count-limit` | `50` (default) / `1000` | 50 / ~73 000 | Raft log compaction → followers that fall behind need snapshots | our choice; [tikv-cfg] |
| `coprocessor.region-split-size` / `region-max-size` | `1MiB` / `1536KiB` | 256 MiB / 384 MiB | region splits at test-scale data | our choice; TiKV's own split tests use KB sizes (`tests/integrations/raftstore/test_split_region.rs:539-545` at [tikv]) |
| `coprocessor.region-split-keys` / `region-max-keys` | `60` / `100` | 2 560 000 / 3 840 000 | splits by key count with small rows; multi-region transactions (1PC vs async commit vs 2PC) | project test value ([br-tikv]) |
| `raftstore.split-region-check-tick-interval` | `2s` | 10 s | split checks run soon after writes | our choice (TiKV split tests use 100 ms); [tikv-cfg] |
| `raftstore.pd-heartbeat-tick-interval` | `1s` | 60 s | PD sees region sizes / leaders quickly → merges, balancing, scheduling during the run | project test value ([br-tikv]) |
| `storage.reserve-space` | `100MiB` | 5 GiB (or 5 % if larger) | default would exceed the 5 GB shared disk and put every store into disk-full; keep the disk-full path reachable but not permanent | project tests use `1KB` ([br-tikv]); internal hunt used 100 MB |
| `raftstore.capacity` | `640MiB` | disk size | PD space-based scoring and low-space states at test scale on a shared disk | project tests set it ([br-tikv]); value our choice |
| `server.grpc-concurrency` | `2` | CPU-based (≥ 1–5) | fits small guest | our choice; [tikv-cfg] |
| `readpool.unified.max-thread-count` / `min-thread-count` | `2` / `1` | max(4, CPU×0.8) | fits small guest; read-pool queueing visible | our choice; [tikv-cfg] |
| `raftstore.store-pool-size` / `apply-pool-size` | `1` / `1` | 2 / 2 | fits small guest; same pools and code paths, fewer threads | our choice; [tikv-cfg] |
| `raftstore.store-io-pool-size` | `1` (default, kept) | 1 | keeps the production async-io writer path | default |
| `storage.scheduler-worker-pool-size` | `2` | 4 (8 if ≥16 CPUs) | fits small guest | our choice; [tikv-cfg] |
| `backup.num-threads` / `log-backup.num-threads` | `1` / `2` | CPU×0.5 (1–8) / CPU×0.5 (2–12) | fits small guest (log backup's minimum is 2) | our choice; [tikv-cfg] |
| `log-backup.max-flush-interval` | `50s` | 3 min | log-backup flush and checkpoint advance happen often (if backup is enabled) | project test value ([br-tikv]) |
| Raft timing (`raft-base-tick-interval`, `raft-election-timeout-ticks`, `raft-store-max-leader-lease`) | defaults (1 s, 10, 9 s) | same | **kept**: they define the documented recovery time Guarantee 4 measures against, and are already on the timescale of injected faults | default |
| `raftstore.disk-hang-timeout` | not set | 1 min (v8.5.8 only) | **kept at default**: key absent in v8.5.2; must stay identical across versions | default |

## PD

| Setting | Value | Production default | Behaviour class / why | Source |
|---|---|---|---|---|
| `replication.max-replicas` | `5` | 3 | LinkedIn's topology (not tuning) | [inputs.md](inputs.md) |
| `schedule.max-store-down-time` | `60s` | 30 min | a dead store is declared `Down` and its replicas rebuilt on the spare 6th store within a fault period (replica repair, snapshots) | our choice; [pd-cfg] |
| `schedule.split-merge-interval` | `30s` | 1 h | merges allowed soon after splits | our choice; [pd-cfg] |
| `schedule.max-merge-region-size` / `max-merge-region-keys` | `1` (MiB) / `50` | 54 MiB / 540 000 | small regions merge back (must stay below split thresholds above) | our choice; [pd-cfg] |
| `schedule.leader-schedule-limit` / `region-schedule-limit` | defaults (4 / 2048) | same | already high relative to test scale | default |
| PD `GOMAXPROCS` (env) | `2` | all host CPUs | fits small guest | our choice |
| `lease`, `tso-update-physical-interval` | defaults (5 s, 50 ms) | same | **kept**: PD failover timing is part of Guarantee 4's recovery | default |

## TiDB

| Setting | Value | Production default | Behaviour class / why | Source |
|---|---|---|---|---|
| `performance.max-procs` | `2` | all CPUs | fits small guest | our choice; [tidb-cfg] |
| `tidb_server_memory_limit` (sysvar) | `768MiB` | 80 % of memory | server-level memory control reachable in the guest | our choice; [sysvars] |
| `tidb_mem_quota_query` (sysvar) | `256MiB` | 1 GiB | per-query quota reachable | our choice; [sysvars] |
| `tidb_gc_life_time` / `tidb_gc_run_interval` | defaults (10 m / 10 m) | same | minimum allowed is 10 m; GC runs within long timelines | default |
| `tidb_enable_async_commit`, `tidb_enable_1pc`, `tidb_txn_mode` | defaults (ON, ON, pessimistic on fresh TiKV bootstrap) | same | **kept**: production commit paths; the harness checks them with `SHOW GLOBAL VARIABLES` | default |
| `tidb_accelerate_user_creation_update` | default (OFF) | OFF | **kept**: full privilege reload is LinkedIn's likely setting | default |

## Not tuned on purpose

- Client-go timeouts and backoff budgets: they are the client behaviour LinkedIn's services see.
- Anything specific to the NFS path (mount options, `raft-engine` recycling): set by the topology,
  not here.

[tikv]: https://github.com/tikv/tikv/blob/a1fdd6a59bb9c8a282c15677e1894501a52425cf/
[tikv-cfg]: https://docs.pingcap.com/tidb/stable/tikv-configuration-file
[pd-cfg]: https://docs.pingcap.com/tidb/stable/pd-configuration-file
[tidb-cfg]: https://docs.pingcap.com/tidb/stable/tidb-configuration-file
[sysvars]: https://docs.pingcap.com/tidb/stable/system-variables
[br-tikv]: https://github.com/pingcap/tidb/blob/8b857efa20363d50a8fa2ea7dd9809a85a61b115/br/tests/config/tikv.toml
