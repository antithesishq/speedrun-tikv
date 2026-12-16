# cancelled-backup-releases-tikv — evidence

Catalog: [Guarantee 4](../guarantees.md#guarantee-4) (the cluster recovers after faults), backup
path · sibling: [recovers-after-faults](recovers-after-faults.md) · customer detail:
[inputs.md](../inputs.md) ("Customer detail on the NFS bug").

## Property

Once faults stop and every backup still running has been cancelled:

1. each TiKV's backup work ends and the memory its backup threads hold returns to its calm
   level within **300 s** — full backup (`bkwkr`, `backup-io`) and log backup (`backup-stream`);
2. the operator can still drive log backup with br (`br log status`, then pause/resume) within
   **300 s**;
3. a new full backup to the NFS export completes within **600 s**.

## Why it matters to LinkedIn

LinkedIn's words: "The bug was on the backup path where TiKV writes to an NFS mount and hangs
when NFS servers don't respond, holding memory despite the backup tasks being cancelled on the
TiDB side." They run v8.5.2, back up with BR to an NFS mount, and cancel backups from TiDB. If a
cancelled backup leaves TiKV threads blocked on NFS holding SST buffers, every retried backup adds
more (each request spawns new workers and save tasks), memory grows on every TiKV, and backups
never work again until TiKV is restarted. The data path doesn't need to be involved: TiKV data is
on local disk in this topology (`config-backupnfs/`, `config-prefix-backupnfs/`).

## Code paths (v8.5.2, `src/tikv@prefix`)

- `components/backup/src/service.rs:85-135`: the gRPC backup stream; when the client goes away
  (TiDB's BACKUP killed, or br interrupted) the sink errors and the task's `cancel` flag is set.
- `components/backup/src/endpoint.rs:929-1065` `spawn_backup_worker`: `bkwkr` workers check
  `cancel` only between ranges (`:988`); a worker blocked sending to the saver never sees it.
  Files go through `async_channel::bounded(1)` (`:1153`) to `save_backup_file_worker`
  (`:223`) on the `backup-io` runtime, which holds the in-memory SST (`InMemBackupFiles`) until
  `storage.write` returns.
- `components/external_storage/src/local.rs:73-128`: `local://` writes go through `tokio::fs`
  (blocking-pool threads of `backup-io`): create, write, `sync_all`, rename, fsync the directory.
  On a hard NFS mount these block in the kernel (`rpc_wait_bit_killable`) while the server is
  unresponsive; nothing in TiKV times them out.
- `components/backup/src/metrics.rs`: no gauge of in-flight tasks or buffered bytes; only
  histograms/counters and `tikv_backup_softlimit` / `tikv_backup_thread_pool_size` (static).
- Log backup: `components/backup-stream/src/tempfiles.rs` buffers data for the next flush up to
  `log-backup.temp-file-memory-quota` (min(memory/16, 512 MiB)), gauge
  `tikv_log_backup_temp_file_memory_usage`; `tikv_log_backup_heap_memory` counts events loaded by
  initial scans (`event_loader.rs:425`).

## How it is measured

All from each TiKV's status port, `http://<tikv>:20180/metrics` (what an operator's Grafana
reads); nothing patched into TiKV.

| Signal | Metric | Use |
|---|---|---|
| held | Σ `tikv_allocator_thread_allocation{type="alloc"}` − Σ `{type="dealloc"}` over thread names `bkwkr*` and `backup-io` | **asserted.** jemalloc per-thread counters. An SST built on `bkwkr` and freed on `backup-io` after its write nets to zero, so the sum is the backup data the two pools still hold. It also drifts when these threads free memory other threads allocated (locally downward, ~20 MiB over 28 backups), so it is compared with a fresh **pre-backup reference**, not the setup baseline. |
| log_mem | `tikv_log_backup_temp_file_memory_usage` + `tikv_log_backup_heap_memory` | **asserted.** Log backup's own memory gauges: data buffered for the next flush (bounded by `log-backup.temp-file-memory-quota`, 512 MiB here) and events loaded by initial scans. A flush empties the buffer; a flush stuck on NFS doesn't. (Per-thread counters don't work for log backup: events built on raftstore/apply threads are freed on backup-stream threads, so the net goes negative, e.g. −140 MB on tikv2.) |
| backup_io series | number of `tikv_thread_cpu_seconds_total{name="backup_io",tid=…}` series | diagnosis only. Blocking threads that ran file I/O exit after 10 s idle; one stuck in an NFS syscall stays. But TiKV refreshes its thread list every 15 s to 10 min (`tikv_util/src/metrics/threads_linux.rs` `TidRetriever`, interval doubles while unchanged), so series of exited threads linger: locally 3-5 series were still listed 45 s after `/proc` showed only the 2 runtime workers. Asserting on it would fail falsely. |
| diagnosis only | `tikv_threads_state{state="D"}`, `process_resident_memory_bytes`, whether the status port answered | D-state threads flicker with local-disk fsyncs too. RSS moves by ±100 MiB on a calm TiKV (block cache, compaction), far above a stuck backup file. A TiKV stuck in NFS I/O still answers on its status port; a stopped container doesn't (`status_port_answered_at_{start,end}`). |

**References:** the setup baseline (all six TiKVs, after log backup starts, before the first full
backup, no faults yet) and the pre-backup reference: `full_backup` samples every TiKV just
before it starts a backup, and the first sample since the previous check becomes the reference
for the next check. A TiKV whose alloc counter is below its reference restarted since (counters
start from zero) and is compared with its setup baseline.

**Released** = for two scrapes in a row (2 s apart) every TiKV answers and `held ≤ reference +
1 MiB`; and every TiKV's `log_mem` has been `≤ setup baseline + 32 MiB` at least once since
faults stopped.

- 1 MiB: measured on v8.5.2 (`logs/local-backupnfs/prefix-hang-sdk.jsonl`): after calm backups
  every TiKV ended 1.2-19 MiB *below* its reference (block-cache churn on the backup threads);
  with the NFS server paused mid-backup every TiKV held 2.8-4.4 MiB *above* it (one stuck SST
  plus buffers each; regions are at most 1.5 MiB here). Against the setup baseline instead, two
  stuck TiKVs read −16 MiB, which is why the reference is per batch of backups.
- 32 MiB: with flushes at most 50 s apart (`log-backup.max-flush-interval`), the buffer right after
  a flush holds under a minute of this workload's writes (0 at every local scrape); a stuck flush
  grows toward the 512 MiB quota.

## The check (as implemented)

`antithesis/driver/tidb_driver/backup_release.py`, class `BackupReleaseCheck`, registered in
`main.py` as the hegel invariant `backup_release_check` with `pause_faults=True` (same pattern as
`recovery_check`). Paced by `cooldowns.backup_release_check` (default 600 s, `backup-nfs` profile
240 s) and runs only if a full backup started since the previous check. While it runs,
`full_backup` starts no backup and `log_backup` runs no br command.

1. Window start: the monotonic clock as the invariant's first act (faults just paused).
2. Every full backup the driver still has running is cancelled as the operator would (KILL QUERY
   on its TiDB server / SIGINT to br), recorded as `backup_cancel` with `by: check`.
3. On a second thread: `br log status`, then pause+resume (or resume+pause if paused), each
   retried until it succeeds or 300 s from window start.
4. Scrape all six TiKVs every 2 s until released or 300 s.
5. New full backup: `BACKUP DATABASE bkdb, bkbulk TO 'local:///mnt/backup/full/check-<n>/<attempt>'`
   through HAProxy (SUT's kernel NFS mount, not the driver's fuse mount), retried every 5 s until
   it succeeds or 600 s from window start; deleted afterwards.

| Message | Type | Role |
|---|---|---|
| TiKV backup work ends and its memory is released within 300 s after faults stop | Always | check |
| br log status and pause/resume complete within 300 s after faults stop | Always | check |
| a new full backup to the NFS export completes within 600 s after faults stop | Always | check |
| the backup release check ran after a cancelled backup | Sometimes | lead-up |
| backup release check found TiKV backup work still in progress after faults stopped | Sometimes | lead-up (also true when idle blocking threads haven't exited yet, ≤ 10 s after a backup) |
| a SQL BACKUP was cancelled mid-flight with KILL | Sometimes | lead-up (`rules_ops.py`) |
| a br backup was cancelled mid-flight with SIGINT | Sometimes | lead-up (`rules_ops.py`) |
| TiKV backup threads were working when a backup was cancelled | Sometimes | lead-up: Σalloc of backup threads grew between the backup's start and the cancel |
| TiKV backup memory rose during a backup | Sometimes | lead-up: held > pre-backup sample + 1 MiB on some TiKV right after a cancel |

Not asserted, because the driver can't know it: whether a backup was in flight on TiKV while the
NFS server was paused or slowed (Antithesis doesn't tell the workload when it faults).

Every details object carries `{"guarantee": "guarantee-4", "property":
"cancelled-backup-releases-tikv"}`; the release Always adds per-TiKV baseline, reference, samples and
excess at start and end, `log_mem_never_low`, `status_port_answered_at_{start,end}`, the cancellations
since the last check and those the check made.

### Workload that feeds it (`rules_ops.full_backup`, focus `backup-nfs`)

- 128 MiB of incompressible rows in `bkbulk.blobs` (`sizes.bulk_mib`), loaded in setup before log
  backup starts (else log backup carries it: 1.7 GiB of log files for one 128 MiB load in an
  early try); every full backup includes it. Locally: ~75 s to load, ~4.5 s to back up.
- `backup.cancel` (0.5 in the profile): after a drawn delay (1, 2, 3, 5, 8, 13, 20 or 30 s)
  `KILL QUERY` / `KILL TIDB <connection id>` from a second session on the same TiDB server, or
  SIGINT to br (kill -9 after 60 s). Cancelled and failed backups are deleted; three completed
  ones are kept.
- Export budget (2 GiB tmpfs, now only backups): 3 kept × ~130 MiB + one in flight + the check's
  backup ≈ 650 MiB, plus log backup.

## Bounds

- 300 s release: the recovery check's window. A hard mount (`timeo=600`, `retrans=2`) resends a
  lost RPC within about a minute of the server answering; a cancelled worker stops at its next
  range; idle blocking threads exit after 10 s; TiKV's supervisor restarts it 15 s after an exit.
  Locally a calm release took 4.7-9.3 s.
- 600 s new backup: 300 s release + 300 s for a backup that takes ~5-14 s locally.

## What would break it

- TiKV threads stuck in NFS writes after the server answers again (the customer's hang): extra
  `backup_io` threads and held bytes stay → release Always fails; the new backup hangs → backup
  Always fails.
- A cancel that doesn't reach TiKV (gRPC stream kept open) and workers that keep writing.
- Log backup flushes stuck on NFS (buffer grows) or br log commands that never return.
- A TiKV that cannot be restarted (status port silent) also fails the release Always; the
  details say which.

## Local validation

All on the local docker host (kernel 6.12, kernel NFS client), driver `linkedin-tidb-driver:f58929886f7c`
unless noted (retagged `ed988cd54d2e` after a FOCUS.md-only edit: same image layers, `logs/same-workload-backupnfs.txt` PASS 4), focus profile = `backup-nfs.json` with faster cooldowns (`backup_release_check` 60 s,
`full_backup` 15 s, `backup.cancel` 0.6). Locally "faults paused" is a no-op, so the NFS server
was paused by hand (`docker pause linkedin-tidb-nfs`) to stand in for an unresponsive server.

- **Topology:** `/data` on the container's overlay disk; `/mnt/backup` kernel `nfs4 vers=4.1,hard,
  timeo=600,retrans=2` on all tikv and tidb (driver: fuse-nfs).
- **Calm (v8.5.2):** every check released in 2.4-9.3 s, br log status/pause/resume ok in ~2 s, new
  backup in 7-14 s; cancellations recorded via both paths (`KILL QUERY`, `KILL TIDB`, SIGINT).
- **Real hang (v8.5.2, `logs/local-backupnfs/prefix-hang-*`, `nfs-pause-mid-backup.sh`):** NFS
  paused once a TiKV's backup-thread alloc counter grew ≥ 4 MiB (TiKV writing SSTs), kept paused
  through the next check: **Always false** after 300.5 s, every TiKV 2.8-4.4 MiB above reference,
  1 extra `backup_io` series and 2-3 threads in D state each. The KILLed SQL BACKUP didn't return
  until NFS came back (TiDB's own NFS write is also stuck). After unpause held fell ~20 MiB per
  TiKV.
- **Calm (v8.5.8, `config-backupnfs`, `logs/local-backupnfs/current-calm-*`):** released in
  2.4 s, br log ok, new backup in 6.7 s. Same metric names as v8.5.2 (`bkwkr-v`, `backup-io`);
  `tikv_log_backup_temp_file_memory_usage` was not exported at the time (registered lazily), so
  log_mem there was `heap_memory` only.
- **Deliberate break (final revision, v8.5.8, `logs/local-backupnfs/current-break-*`):**
  `RELEASE_WINDOW_S = 1.0` in a copy of the module bind-mounted over it: Always "TiKV backup work
  ends ..." **false** (elapsed 2.6 s, nothing above reference: two clean scrapes need ≥ 2 s), br
  log Always false too. Reverted by recreating the driver without the mount; the repository file
  was never changed (`RELEASE_WINDOW_S = 300.0`).
- **snouty validate:** `config-prefix-backupnfs` and `config-backupnfs` pass
  (`logs/validate-prefix-backupnfs.txt.gz`, `logs/validate-backupnfs.txt.gz`; 15 kernel nfs4 mounts,
  TiKV data local); default `config-prefix` still passes with the new driver
  (`logs/validate-prefix-f58929886f7c.txt`). Same workload: `logs/same-workload-backupnfs.txt`.

## Investigation Log

- **2026-12-14 (design).** Read v8.5.2 `components/backup` (service, endpoint, writer, metrics),
  `external_storage/local.rs`, `backup-stream` metrics/tempfiles, `tikv_util` thread and allocator
  collectors. Backup metrics have no in-flight gauge; chose jemalloc per-thread alloc/dealloc for
  `bkwkr`+`backup-io`, and log backup's own memory gauges.
- **2026-12-14 (manual repro of the mechanism).** 128 MiB backup, NFS paused 2.5 s in, KILL QUERY:
  tikv5 held +2.0 MiB with a `backup-io` thread in D (`rpc_wait_bit_killable`); released when NFS
  came back. Paused 1.5 s in: TiDB itself blocked writing backup metadata, TiKV never started.
- **Harness fixes found by the local loop.** (1) RANDOM_BYTES() is folded to one value per
  statement (backup of "128 MiB" was 35 MB): bulk rows are generated in the driver. (2) Bulk load
  after log backup start made 1.7 GiB of log files: load moved before log start. (3) The check
  waited for the workload's stuck `br log` command before its first scrape: moved into the log
  thread. (4) Log task state now read from `br log status` (NORMAL/PAUSE/ERROR; "task not found"
  = stopped), not the driver's model; full status output kept (error lines pushed the status line
  out of the 600-char tail). (5) `backup_io` thread-series count dropped as an asserted signal
  (stale for up to 10 min); (6) held compared with a per-batch pre-backup reference, allowance
  1 MiB.
- **Deliberate break (v8.5.2, `logs/local-backupnfs/prefix-break-rev1-*`, driver rev before
  fixes 4-6):** `RELEASE_WINDOW_S = 1.0` bind-mounted over the module: Always "TiKV backup work
  ends ..." **false** (elapsed 2.6 s > 1 s; two clean scrapes need ≥ 2 s), and the br log Always
  false too (window exhausted). Reverted (driver recreated without the mount). The final revision
  was broken the same way on v8.5.8: see below.
- **Observation, not asserted:** after a 2-minute NFS pause, log backup on three stores went to
  ERROR ("I/O Error: Input/output error (os error 5)", logged at the moment the server came back)
  and the global checkpoint stopped advancing; the workload's `br log start` through the driver's
  fuse mount timed out meanwhile.
