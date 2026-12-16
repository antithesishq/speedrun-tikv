# known-bug-5b: TiKV stuck on the kernel NFS client, cluster never recovers (v8.5.2)

Run `98cb6a8bae36f8b981e417107442e49d-68-8` (v8.5.2, kernel NFS client nfs4 vers=4.1 hard, full fault set). Failing check: Guarantee 4, "transaction commits within 300 s after faults stop", input hash `2264231029359804155`, vtime 635.92. Logs: [kb5b-timeline-636.txt.gz](../logs/kb5b-timeline-636.txt.gz).

## What happened

| vtime | event |
|---|---|
| 7.1 | all six TiKV mount their data dirs from the NFS server (kernel nfs4 4.1, hard) |
| 35.9 | recovery check 1 passes; faults start |
| 42–70 | repeated asymmetric network partitions that include the NFS server; NFS server paused (59) and throttled (64) |
| 43.9 | Antithesis stops tikv5 (SIGTERM). TiKV never logs "stopped"; the container ends with "given PID did not die within timeout" (exit 137) |
| 44.3 | tikv2 stops logging; Antithesis kills its container at 45.08; no `died` event; container cleanup at 140.3 (exit -1) |
| 139.0, 241.1 | the same for tikv6 and tikv4 |
| 208–232 | kernel: "nfs: server linkedin-tidb-nfs not responding, still trying" then "OK"; "lost 4 locks" (208, 291) |
| 335.6 | faults stop; recovery check 2 starts. PD shows tikv2, tikv4, tikv5, tikv6 Down (last heartbeat ~vtime 19); only tikv1 and tikv3 Up |
| 335–636 | 299 attempts, none commits (connections lost) |
| 635.9 | FAIL Always "transaction commits within 300 s after faults stop" |

With 5 replicas, 4 of 6 stores down leaves most regions without a majority.

## Probes at the failing moment (snouty runs exec)

- Host ([exec-host-636.txt](../logs/exec-host-636.txt)): tikv2, tikv4, tikv5, tikv6 containers exited and never restarted; none OOM-killed; 17 GB free.
- Starting tikv5 by hand ([exec-start-tikv5.txt](../logs/exec-start-tikv5.txt)): the container runs, but its `mount.nfs4` sits in D state, wchan `rpc_wait_bit_killable`.
- Inside tikv5 ([exec-net-tikv5.txt](../logs/exec-net-tikv5.txt)): TCP to the NFS server's port 2049 succeeds, yet the mount is blocked in `nfs4_call_sync_sequence` → `_nfs4_proc_access`, waiting on an RPC the server never answers. tikv1 and tikv3 still use the same server normally.

## Reading

- TiKV processes blocked in uninterruptible NFS calls on a hard mount: they can't be stopped or killed, so the node can't be restarted, and a fresh mount from the same node also hangs after the network has recovered.
- At first sight this looked like LinkedIn's first description (threads stuck, no recovery after NFS came back). The review below shows the non-recovery came from the test setup.
- Not yet known: whether the stuck NFSv4.1 session is the kernel client's or the NFS server's (NFS-Ganesha here, not LinkedIn's NFS server) doing; whether it needs node termination, or a network fault alone is enough; and what TiKV itself could do (it has no I/O timeout on a hard mount).

## Across the run (snouty runs search, while the run was in progress)

- Failed recovery checks: one history (moments `2264231029359804155`, `-6594212122064886864`, `4876667374567262386`, all recovery check 2 at vtime 635.92). Passed recovery checks: 50.
- In other histories TiKV was stopped many times, shut down cleanly ("stopped", 50 hits), remounted NFS and restarted (49 hits after boot). So stopping a TiKV is not enough on its own: the hang needs a TiKV that is stuck in NFS I/O when it is stopped.

## Update: which mount the stuck threads were on

At vtime 43.8 ([exec-threads-43.txt](../logs/exec-threads-43.txt)) the stuck thread in tikv2 and tikv5 is `store-writer-0`, blocked in `fdatasync` → `nfs_file_fsync` → `folio_wait_writeback` on the NFS **data** mount. The backup mount (`/mnt/backup/log/1`, log backup) was open but not what was stuck. LinkedIn has since said their bug is on the **backup** path (TiKV writing backups to NFS, holding memory after the backup is cancelled), so this hang is a different one: TiKV data on NFS, which PingCAP does not support. Run cancelled to rebuild the harness for the backup path.

## Verdict after review: caused by the test setup, not counted

The [adversarial review](../adversarial/nfs-data-stall-wedges-tikv.md) found that the cluster did
not recover because the test platform never restarted the four stopped TiKV containers: a stop
sent to a process inside an uninterruptible NFS call (`hard` mount) never completes, and nothing
then restarts the container. A real node failure would also discard the node's kernel and its NFS
client state, which this stop keeps. tikv1 was in the same `fdatasync` stall at vtime 43.8 but was
not stopped, and it came out of the stall by itself and kept serving. The failure was reclassified
as a false positive, with no root-cause analysis. LinkedIn has since placed its bug on the backup
path, not the data path. The later backup-path runs excluded TiKV from node termination.
