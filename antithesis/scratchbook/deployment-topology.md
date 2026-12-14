---
sut_path: src/tikv, src/tidb, src/pd
commit: tikv a1fdd6a59bb9c8a282c15677e1894501a52425cf, tidb 8b857efa20363d50a8fa2ea7dd9809a85a61b115, pd 4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7
updated: 2026-12-11
external_references:
  - https://docs.pingcap.com/tidb/stable/overview
  - https://docs.pingcap.com/tidb/stable/backup-and-restore-storages
---

# Deployment topology

**LinkedIn's topology, not speedrun's ~4-container target.** The user relayed LinkedIn's deployment ([inputs.md](inputs.md)) and asked for it: 1 HAProxy, 3 TiDB, 3 PD, 6 TiKV with 5 copies of every region. That is 13 SUT containers, plus an NFS server and the driver. TiCDC is deferred.

| Container (`container_name` = hostname) | Image | Runs | Fault role | Replicas |
|---|---|---|---|---|
| `linkedin-tidb-haproxy` | `haproxy:2.8` (official, LTS) | HAProxy, TCP mode, port 4000, `balance leastconn`, `option mysql-check` health checks on the 3 TiDB servers | SUT for network faults; **no node faults** (one HAProxy; LinkedIn didn't describe an HA pair) | 1 |
| `linkedin-tidb-tidb1..3` | `antithesis/tidb/Dockerfile`, pinned ref | `tidb-server` (+ `br` binary for operator actions) | SUT | 3 |
| `linkedin-tidb-pd1..3` | `antithesis/pd/Dockerfile` | `pd-server` (embedded etcd, TSO) | SUT | 3 |
| `linkedin-tidb-tikv1..6` | `antithesis/tikv/Dockerfile` | `fuse-nfs` mount, then `tikv-server` with `storage.data-dir` (RocksDB + raft-engine) on the NFS mount | SUT | 6 |
| `linkedin-tidb-nfs` | `antithesis/nfs-server/` (NFS-Ganesha, VFS FSAL, from the probe) | NFSv3/v4 server; exports `/export/tikv<k>` (one directory per TiKV) and `/export/backup` (log backup / BR target, mounted by every TiKV and by the TiDB servers that run `br`) | SUT-side dependency: network faults, **node pause and throttle; no termination** (its export is tmpfs, so a restart would wipe every TiKV's data at once, which no NFS filer does) | 1 |
| `linkedin-tidb-driver` | `antithesis/driver/` | hegel driver: SQL through HAProxy and directly to each TiDB server (Guarantee 1 needs per-server checks); operator actions | Driver: excluded from all faults | 1 |

## NFS: how storage is wired

- **Why NFS:** LinkedIn's known issue happened with TiKV data on NFS ([positive-control.md](positive-control.md)). PD's analysis also matters here: its slow-store eviction only acts when exactly one store is slow, so one shared NFS server is LinkedIn's realistic, and worst, case.
- **Client:** the guest kernel has no NFS client ([fault-needs.md](fault-needs.md)), so each TiKV container mounts its export with `fuse-nfs` (libnfs, NFSv3) before starting `tikv-server`. Like a `hard` mount, I/O blocks while the server is unreachable and resumes when it's back. Needs `cap_add: SYS_ADMIN`, `devices: /dev/fuse`, `security_opt: apparmor:unconfined, seccomp:unconfined` (probe-verified).
- **Server storage:** `/export` is a tmpfs in the NFS container: Ganesha's VFS backend can't export overlayfs (no file handles). Sized to fit the miniaturised data set. The server needs `cap_add: DAC_READ_SEARCH, SYS_RESOURCE, SYS_ADMIN` and `security_opt: seccomp:unconfined, apparmor:unconfined` (the default seccomp profile in Antithesis blocks `open_by_handle_at`); verified in [the probe runs](runs/setup-0-2-nfs-probe.md).
- **Log backup:** started once at setup as an operator action (`br log start --storage local:///mnt/backup/log`), so TiKV's log-backup threads write to NFS throughout the run, the secondary hypothesis for the known issue (tikv#19238).

## Process supervision

LinkedIn deploys with TiUP, which runs each server under systemd with `Restart=always`. The SUT containers' entrypoints do the same: if `tikv-server`, `tidb-server` or `pd-server` exits (a panic on an I/O error, or v8.5.8's 1-minute disk-hang fail-fast), it is restarted after 15 s, and each exit is logged. This is configuration that mirrors production, not a change to the SUT. Without it, v8.5.8 would fail Guarantee 4 by design whenever its fail-fast fires. No compose `restart:` policy is used.

## Availability after one failure

- **TiKV:** 5 replicas per region on 6 stores (PD `max-replicas = 5`); a region keeps its quorum with 2 copies lost, and the 6th store lets PD re-replicate after one store is lost.
- **PD:** 3-member Raft group; survives 1 loss.
- **TiDB:** stateless; HAProxy health-checks it and routes around a dead server.
- **NFS server:** a single point of failure by LinkedIn's design. Guarantee 4 starts its window only when faults stop, so an NFS stall during faults is fair game, and recovery after it is exactly what's checked.

## Disk faults

None at first: TiKV data isn't on `antithesis-disk` mounts, since it lives on NFS. Storage trouble comes from network faults on the TiKV↔NFS links and from pausing or throttling the NFS server. `launchers.disk_mounts` = [].

## Simulated machine

`custom.memory=20` (disk 10 GB). Budget: 6 TiKV × 700 MiB `memory-usage-limit`, 3 TiDB × 768 MiB, 3 PD × ~200 MiB, NFS tmpfs ≤ 2 GiB, plus HAProxy and the driver: about 9.5 GB, over the 10 GB default even after miniaturising ([tuning.md](tuning.md)).

## SDKs and instrumentation

Coverage instrumentation on `tikv-server` (Rust), `tidb-server` and `pd-server` (Go). Driver: Python hegel with the Antithesis Python SDK. HAProxy and Ganesha are not instrumented.
