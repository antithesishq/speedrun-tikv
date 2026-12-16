# Violation: TiKV stuck on its NFS data mount, cluster never recovers

Guarantee 4 (must-have, availability), property [`recovers-after-faults`](../properties/recovers-after-faults.md):
once faults stop, a transaction through HAProxy commits within 300 s. The window is 10× PingCAP's
documented RTO of ≤ 30 s ([property file](../properties/recovers-after-faults.md#documented-and-coded-recovery-behaviour)).

Version: TiDB v8.5.2 (TiKV `a150e456`, TiDB `f43a1332`, PD `4cd009c4`), config
[`config-prefix-kernelnfs/`](../../config-prefix-kernelnfs/): TiKV data dirs and the backup export on
the **Linux kernel NFS client** (nfs4, `vers=4.1,hard`) served by NFS-Ganesha (tmpfs export).
Launched with `custom.nfs.enable=true`. Launch script: [launch-known-bug-5.sh](../logs/launch-known-bug-5.sh).

Run notes: [known-bug-5b-nfs-hang.md](../runs/known-bug-5b-nfs-hang.md).

**Scope note:** PingCAP supports only ext4/XFS for TiKV data and advises against NFS
([system brief](../system-brief.md), item 4). LinkedIn says its own NFS bug is on the backup path,
not the data path ([inputs.md](../inputs.md)). This finding is a separate one.

## Occurrence 1

Run `98cb6a8bae36f8b981e417107442e49d-68-8`, input_hash `2264231029359804155`, vtime 635.92.
"transaction commits within 300 s after faults stop" failed. Branches of the same history:
`-6594212122064886864`, `4876667374567262386`. The run had 50 passing recovery checks and this one
failing history. Logs: [kb5b-timeline-636.txt.gz](../logs/kb5b-timeline-636.txt.gz).

| vtime | source | event |
|---|---|---|
| 7.1 | tikv1–6 | mount `/export/tikvN` at `/data` and `/export/backup` at `/mnt/backup` (kernel nfs4 4.1 hard) |
| 34.3 | driver | log backup started to `local:///mnt/backup/log/1` |
| 35.9 | driver | recovery check 1 passes (all 6 stores Up); faults start |
| 42.1–70 | fault | repeated asymmetric partitions including `linkedin-tidb-nfs` (latency 1.4–2.0 s, jams, stops, up to 3.3 s); NFS server `node/pause` 3.0 s at 59.0, `node/throttle` 3.9 s at 64.2 |
| 43.8 | tikv2, tikv5 | thread `store-writer-0` in D state: `fdatasync` → `nfs_file_fsync` → `folio_wait_writeback` on `/data` ([exec-threads-43.txt](../logs/exec-threads-43.txt)) |
| 43.95 | tikv5 | Antithesis stops the node (SIGTERM): `supervise[tikv-server]: received stop signal`. No `stopped` line follows. Container ends with error "given PID did not die within timeout" (exit 137) |
| 44.33 | tikv2 | last log line; container exits at ~49 (exit -1), no stop-signal line |
| 139.0, 241.1 | tikv6, tikv4 | the same: stop signal, never `stopped`, exit 137 |
| 208–232 | kernel | `nfs: server linkedin-tidb-nfs not responding, still trying` … `nfs: server linkedin-tidb-nfs OK`; `NFS: linkedin-tidb-nfs: lost 4 locks` (208, 291) |
| 335.6 | driver | faults stop; recovery check 2 starts. PD: tikv2, tikv4, tikv5, tikv6 `Down`; only tikv1, tikv3 `Up` |
| 335–636 | driver | 299 attempts; every one fails (2013 lost connection) |
| 635.92 | driver | **FAIL** Always "transaction commits within 300 s after faults stop" |

With 5 replicas, 4 of 6 stores down leaves most regions without a majority.

## Probes at the failing moment (`snouty runs exec`)

- Host ([exec-host-636.txt](../logs/exec-host-636.txt)): tikv2/4/5/6 containers exited, not
  restarted, none OOM-killed; 17 GB of 20 GB free.
- `podman start linkedin-tidb-tikv5` ([exec-start-tikv5.txt](../logs/exec-start-tikv5.txt)): the
  container starts but its `mount.nfs4` stays in D state, wchan `rpc_wait_bit_killable`.
- Inside tikv5 ([exec-net-tikv5.txt](../logs/exec-net-tikv5.txt)): TCP to `linkedin-tidb-nfs:2049`
  connects; the mount is blocked in `nfs4_call_sync_sequence` → `_nfs4_proc_access` waiting for an
  RPC reply. tikv1 and tikv3 keep using the same server normally.

## Contrast within the run

In other histories TiKV was stopped 50+ times, logged `stopped`, remounted and restarted (49
restarts found by `snouty runs search`). The difference in this history is a TiKV stuck in NFS I/O
at the moment it is stopped.

## Not known yet

- Whether the never-answered NFSv4.1 RPC after the network recovered is the kernel client's or
  NFS-Ganesha's doing.
- Whether TiKV v8.5.8 (which has `raftstore.disk-hang-timeout`, [property file](../properties/recovers-after-faults.md)) behaves differently.
- No local reproduction yet.
