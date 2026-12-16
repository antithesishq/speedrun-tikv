# System Brief: TiDB (self-hosted at LinkedIn)

**Target:** TiDB v8.5.2 stack — https://github.com/pingcap/tidb · https://github.com/tikv/tikv · https://github.com/tikv/pd · https://github.com/pingcap/ticdc · https://www.pingcap.com
**Researched:** 2026-12-11 · **Code access:** public (Apache-2.0); file trees listed, no source read
**Purpose:** fast orientation on an unfamiliar system for an Antithesis SE.

## 1. What it is, in plain terms

TiDB is a database that applications connect to exactly as they would connect to MySQL (same
network protocol, mostly the same SQL), but which spreads its data over many machines and keeps
several copies of every piece. The problem it solves for whoever runs it: a single MySQL server
runs out of room or becomes a single point of failure, and splitting the data by hand across many
MySQL servers pushes that complexity into every application. TiDB hides it: you add machines, it
rebalances, and if a machine dies the copies on other machines take over.

A request travels like this. The client connects through a load balancer (HAProxy at LinkedIn) to
any one of several identical **TiDB SQL servers**. That server parses and plans the query, asks a
small coordinating cluster (**PD**) for a timestamp and for which machines hold the rows it needs,
then sends reads and writes to the **TiKV storage nodes** that hold them. Each slice of data is kept
on several TiKV nodes (five, in LinkedIn's case), and a write is only acknowledged once a majority
of those copies have it on disk. Transactions spanning several slices use a two-step commit
coordinated by the SQL server. Optionally, **TiCDC** reads every committed change and streams it
to Kafka.

Project facts: TiDB and PD are Go, TiKV is Rust (built on the RocksDB storage library); all started
2015–2016 by PingCAP, TiKV is a CNCF graduated project. Releases ship together under one version
number. v8.5 is the current long-term-support line: v8.5.8 shipped 2026-08-27, so LinkedIn's v8.5.2
is six patch releases behind. Very actively developed (all four repos pushed in the last day).

**LinkedIn's use (public sources):** at PingCAP's HTAP Summit 2023, LinkedIn principal staff
engineer Kamlakar Singh presented "How LinkedIn Evaluated a Distributed SQL Database"; the 2024
summit page says LinkedIn intends to run TiDB "as a managed service offering at a very large
scale". The topology in this brief (HAProxy, 2–3 TiDB, 5+ TiKV at 5 replicas, 3 PD, 1–2 TiCDC)
comes from the customer's own message (inputs.md), not from public material. The customer reports
TiKV data directories on NFS and a hang that did not clear when NFS recovered.

**Why this matters for testing.** TiDB sits directly in the path of every write and makes
transactional promises (an acknowledged commit survives; concurrent transactions see consistent
snapshots). The dangerous bugs are quiet: a commit acknowledged then lost after a leader change,
a read that sees half a transaction, a backup that restores to something subtly different. The
loud bugs are availability ones — a node whose disk stalls but which stays "alive" and keeps
leadership, freezing every slice it leads — which is the shape of the customer's NFS report.

## 2. Components and how they fit together

```mermaid
flowchart LR
  C[Application clients] --> HA[HAProxy]
  subgraph SQL["SQL layer (stateless)"]
    T1[TiDB 1]; T2[TiDB 2]; T3[TiDB 3]
  end
  HA --> T1 & T2 & T3
  subgraph CTRL["Placement Driver cluster"]
    P1[PD 1]; P2[PD 2]; P3[PD 3]
  end
  T1 & T2 & T3 -. timestamps, region locations .-> CTRL
  subgraph STORE["TiKV storage (each region on 5 stores)"]
    K1[TiKV 1]; K2[TiKV 2]; K3[TiKV 3]; K4[TiKV 4]; K5[TiKV 5]; K6[TiKV 6]
  end
  T1 & T2 & T3 --> STORE
  STORE -. heartbeats, scheduling orders .-> CTRL
  K1 <==> K2 <==> K3 <==> K4 <==> K5 <==> K6
  STORE --- NFS[(NFS-mounted data dirs<br/>per customer report)]
  STORE ==> CDC[TiCDC x1-2] ==> KF[Kafka]
  STORE ==> BK[(BR / log-backup target:<br/>S3 or NFS)]
```

*Shape from the customer's message plus PingCAP's architecture docs; not observed running. Solid
arrows are client request paths; dotted arrows are control and bookkeeping (timestamps, location
lookups, heartbeats, scheduling); thick arrows are data replication or export (Raft copies between
stores, change streams, backups). The NFS and backup-target edges are inferred from the customer's
remarks ("TiKV data directories" on NFS; NFS "one of several options, including S3").*

| Component | What it is |
|---|---|
| **HAProxy** | **Role:** TCP load balancer that spreads client connections across TiDB servers.<br>**Note:** version and health-check settings unknown; a TiDB server that is alive but stuck may keep receiving connections. |
| **TiDB server** | **Role:** stateless SQL front end: parses, plans, runs transactions, talks to PD and TiKV.<br>**Note:** owns the user/privilege system, the two-step commit, and schema changes (one TiDB at a time is elected *DDL owner*). |
| **PD (Placement Driver)** | **Role:** 3-node coordinating cluster (embedded etcd) that hands out globally ordered timestamps and decides which TiKV nodes hold which slices.<br>**Note:** timestamps must never go backward across PD leader changes; it also decides when a store is "down" and moves its copies elsewhere. |
| **TiKV** | **Role:** storage node. Holds data in RocksDB and its replication log in *raft-engine*; replicates each slice to peers.<br>**Note:** the component the NFS hang concerns. Its thread pools (raftstore, apply, gRPC, unified read pool, async I/O writers, backup-stream) block if the disk stops answering. |
| **TiCDC** | **Role:** reads committed changes from TiKV and publishes them to Kafka in commit order.<br>**Note:** deferred by the customer; risks are duplicate or missing change events across restarts. |
| **BR / log backup** | **Role:** full snapshot backup (BR) plus continuous change-log backup for point-in-time restore (*PITR*). TiKV nodes write backup files directly to the target (S3, GCS, Azure, or a local/NFS path mounted on every node).<br>**Note:** each TiKV writes its own share, so with NFS every TiKV depends on the NFS server for backups too. |

Vocabulary:

- **Region** — a contiguous slice of the key space (default about 96–256 MB) that is the unit of
  replication and movement; a cluster has thousands to millions.
- **Store** — one TiKV process and its disk; PD tracks stores and declares one *down* after a timeout.
- **Raft / leader / peer** — the agreement protocol each Region uses: one copy (the *leader*) takes
  writes and needs a majority of copies (*peers*) to confirm before acknowledging.
- **TSO** — the timestamp oracle in PD; every transaction gets a start and commit timestamp from it,
  which is how TiDB orders transactions without a global lock.
- **Percolator / 2PC** — the two-step commit: first *prewrite* (lock every row), then *commit* (mark
  the primary row committed, the rest follow). A crash between the two leaves locks that others must
  resolve.
- **raft-engine** — TiKV's purpose-built log store for Raft entries, separate from RocksDB, which
  holds the actual data.
- **Write stall / flow control** — TiKV deliberately slowing or blocking writes when RocksDB falls
  behind on background compaction; it protects the disk but looks like a hang from outside.
- **Slow-store eviction** — PD moving leadership away from a store whose disk is measured as slow
  (`evict-slow-store-scheduler`).

## 3. Where the hard problems are

1. **Acknowledged writes lost or reordered across leader changes and disk faults.** A slow or
   flapping disk causes leaders to move; any window where an old leader still serves reads or a
   write is acknowledged before it is durable breaks the core promise. TiKV tests:
   `tests/failpoints/cases/test_transfer_leader.rs`, `test_local_read.rs`, `test_stale_read.rs`,
   `test_async_io.rs`, `test_early_apply.rs`. Open tikv#20348 reports leader OOM when "raft log
   persistence falls behind with apply-before-persist enabled".
2. **Transaction isolation under failure.** Half-resolved locks after a crash between prewrite and
   commit, or timestamps going backward after a PD leader change, give clients inconsistent
   snapshots without any error. Tests: `test_transaction.rs`, `test_lock_wait_queue.rs`,
   `test_storage.rs`; PD `tests/integrations`.
3. **Backup and point-in-time restore fidelity.** A restore that "succeeds" but differs from the
   source is silent until someone needs it. Public reports: tikv#12538 "Data inconsistency after br
   log restore" (closed); tidb#46363 "br log start success, but actually unable to write" — the
   reproduction uses an NFS path (`/data1/nfs/pitr-backup/...`); tikv#19238 "Log Backup may get
   stuck" permanently, pause/stop stop working, caused by an async lock held across a wait that
   stalls the runtime "when thread resources are constrained" — reported on v8.5.3, fixed
   2026-01-05, so v8.5.2 should carry it. BR's own suite: `br/tests/br_pitr*`,
   `br_tikv_outage{,2,3}`, `br_file_corruption`, `br_restore_checkpoint`.
4. **Disk stall turns a node into a "zombie" that holds leadership (the customer's NFS symptom).**
   When the disk stops answering, TiKV threads block inside the kernel, the process stays alive and
   keeps heartbeating, so leaders are not moved, and requests queue and retry onto the same stuck
   threads. Public matches: tikv#19626 "fail fast on EBS disk hang to avoid zombie leaders" (merged
   2026-06, after v8.5.2); tikv#18916 "Failure lasts for 10 mins when one TiKV node has disk I/O
   hang" (open); tikv#17363 QPS to zero during one TiKV's I/O hang (closed 2024-11); tikv#12259 QPS
   at zero for minutes *after* recovery, apply pool saturated (open since 2022); tikv#18274 tracking
   issue for slow-disk latency spikes. Persisting after storage recovers is the distinguishing part
   of the customer's report and matches tikv#12259 and tikv#19238 in shape. PingCAP's position:
   only XFS and ext4 are supported for production; forum answers advise against NFS
   (ask.pingcap.com/t/7550, t/7726 shows raft-engine failing on NFS with `fallocate` errors).
   Tests: `test_disk_full.rs`, `test_async_io.rs`, `components/health_controller`,
   `components/file_system` (I/O rate limiting and inspection).
5. **Security surface.** MySQL-style users, privileges and roles (`pkg/privilege`), optional
   *Security Enhanced Mode* restricting even root, TLS between clients and TiDB and separately
   between all components (TiDB, TiKV, PD, TiCDC, BR) with an optional allowed certificate-name list
   (`components/security`), and encryption at rest (`components/encryption`). Risks are a
   privilege check skipped on some statement path, or a component accepting unauthenticated
   internal gRPC when TLS is misconfigured; whether LinkedIn enables component TLS is unknown.
   Tests: `tests/cncheckcert`, `test_encryption.rs`, `br_crypter*`, `br_encryption`.
6. **Membership and rebalancing operations.** Region split/merge, store removal, unsafe recovery
   and replica-count changes are the riskiest administrative paths: `test_merge.rs`,
   `test_split_region.rs`, `test_conf_change.rs`, `test_unsafe_recovery.rs`, `test_stale_peer.rs`.

**How the project tests itself today**

- Failpoints: named fault-injection hooks compiled into TiKV and TiDB (`tests/failpoints/cases/`,
  50+ files) that tests switch on to force errors at exact points.
- In-process multi-node clusters for TiKV (`components/test_raftstore`, `test_raftstore-v2`,
  `test_pd`) and a mock-storage mode for TiDB (`pkg/testkit`), so many tests need no real cluster.
- Real-cluster suites: TiDB `tests/realtikvtest`, `tests/clusterintegrationtest`; BR's ~90
  end-to-end scenario directories under `br/tests/`; PD `tests/compatibility`.
- PingCAP publicly reports running Jepsen and its own chaos platform (Chaos Mesh) against TiDB.

## 4. How it might be tested

**Environment.** Containers for HAProxy, 3 TiDB, 3 PD, 6 TiKV (PD `max-replicas = 5`), all from
the official v8.5.2 images; TiCDC and Kafka can be left out. TiKV data directories (and, for the
backup hypothesis, the BR/log-backup target) on an NFS export served by a separate Linux NFS server
container, so the network fault injector can delay, partition, or blackhole NFS traffic
independently of database traffic. TiKV needs memory tuning to fit (inputs.md links an earlier
internal note). Smallest useful shrink: 1 TiDB, 1 PD, 3 TiKV at 3 replicas.

**What to check.**
- Every transaction acknowledged as committed is readable afterwards, from every TiDB server.
- Bank-style transfers between accounts: the total never changes, under any fault.
- Per-key counters and append-only lists only grow, and no reader ever sees a later value then an
  earlier one (ties to timestamps from PD never going backward).
- After an NFS fault ends, the cluster serves reads and writes again within a bound (the customer's
  core complaint is that it does not); TiKV thread counts return to baseline.
- A log-backup checkpoint keeps advancing while the cluster is healthy; a PITR restore to time T
  contains exactly the transactions committed at or before T.
- A user without a privilege never reads or changes the object; revoked privileges take effect on
  every TiDB server.

**What to do to it.** Delay, stall and partition NFS (seconds to minutes), then heal; kill and
restart TiKV, PD leader, TiDB DDL owner; partition a TiKV from PD but not from peers; rolling
restart; add and remove a TiKV store; start, pause, resume and stop log backup while faults run;
full backup then restore into a fresh cluster; online schema changes (add index) during traffic;
user/role grant and revoke during traffic.

**Any system-specific oracle.** The v8.5 line itself: run the same workload against v8.5.2 and the
latest v8.5.x (or master, which carries tikv#19626 and #19238) and compare post-recovery behaviour.
For data checks, a single-node MySQL running the same serial transaction history is a reference for
final state; a restored backup can be compared row-by-row against the source cluster at the same
timestamp (TiDB supports reading "as of" a timestamp).

## Open questions

- NFS version, mount options (hard/soft, timeo, retrans), and whether raft-engine and RocksDB both
  sit on NFS or only one; this decides which TiKV threads block and whether the kernel ever returns
  an error to TiKV (item 4 of [Where the hard problems are](#3-where-the-hard-problems-are)).
- Whether backups (BR, log backup) target NFS, S3, or both in LinkedIn's deployment (item 3 of [Where the hard problems are](#3-where-the-hard-problems-are)).
- Which TiKV storage engine generation is in use (raftstore v1 vs `raftstore-v2` "partitioned
  raft-kv"); earlier LinkedIn work used TiKV raw KV v2 per inputs.md.
- Whether component TLS, Security Enhanced Mode, encryption at rest, and roles are enabled; the
  authentication plugins in use (item 5 of [Where the hard problems are](#3-where-the-hard-problems-are)).
- HAProxy version and health-check configuration.
- Whether LinkedIn carries local patches over v8.5.2.
- Scale of the real deployment (region count, data size), which affects recovery times.
- No public LinkedIn engineering write-up on TiDB internals was found; the HTAP Summit talks are
  video only and were not watched.
- Other systems not briefed: Venice (derived-data platform), Espresso, Kafka (LinkedIn fork) and
  its tooling, Couchbase/MySQL usage, the TiKV raw-KV "Caspian" storage work.
- **OSS components seen in use by the customer** (for the next phase): TiDB, TiKV, PD, TiCDC, BR /
  log backup (PITR), RocksDB and raft-engine (inside TiKV), etcd (inside PD), HAProxy, Apache Kafka
  (TiCDC sink; LinkedIn also maintains `linkedin/kafka`, `li-apache-kafka-clients`, Burrow,
  Cruise Control UI, kafka-monitor), Linux NFS server, S3 (backup target), MySQL
  (`linkedin/QueryAnalyzerAgent`), Venice (`linkedin/venice`).

## Sources and assumptions

- `antithesis/scratchbook/inputs.md` — topology, version, NFS symptom, severity order; customer's
  own description, relayed second-hand.
- GitHub: `gh repo view` / `gh release list` for the four repos (versions, languages, dates);
  `git clone --filter=blob:none --no-checkout` of tikv, tidb, pd for directory and test-file names
  only. No source file was opened; nothing was built or run.
- GitHub issues (titles and first paragraphs only): tikv#19626, #18916, #17363, #12259, #18274,
  #19238, #20348, #12538, #16941; tidb#46363; pd#10843 (filed by the LinkedIn contact). Fix
  versions inferred from close dates, not from release notes.
- docs.pingcap.com: hardware/software requirements (XFS/ext4 only), backup storages page (lists
  NFS as a supported backup target). Security features described from PingCAP's documented feature
  set, not verified per-version.
- ask.pingcap.com threads 7550 and 7726 (TiKV on NFS failing at startup).
- pingcap.com HTAP Summit 2023/2024 pages (LinkedIn evaluation and managed-service intent); vendor
  framing, not LinkedIn's own words.
- `gh repo list linkedin` filtered for database/Kafka names. Antithesis-tooling sweep run over
  tikv, tidb, pd manifests and LinkedIn's public org.

## Update 2026-12-16

LinkedIn later clarified the NFS issue ([inputs.md](inputs.md), "Customer detail on the NFS bug"):
it is on the backup path, where TiKV writes backups to an NFS mount, not the TiKV data
directories. The NFS-mounted data directories above, and item 4's reading of the symptom, reflect
what was known on 2026-12-11.
