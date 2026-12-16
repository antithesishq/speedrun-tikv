# Adversarial review: nfs-data-stall-wedges-tikv

Brief: defend TiDB/TiKV v8.5.2. Explain the violation as a harness, configuration, fault-scope,
checker or documentation artifact if possible.
Evidence: [violations/nfs-data-stall-wedges-tikv.md](../violations/nfs-data-stall-wedges-tikv.md).
Run notes: [runs/known-bug-5b-nfs-hang.md](../runs/known-bug-5b-nfs-hang.md). Timeline:
[logs/kb5b-timeline-636.txt.gz](../logs/kb5b-timeline-636.txt.gz).

**Verdict: harness-caused.** The four missing stores did not stay down because TiKV failed to
recover. They stayed down because the platform's node-termination fault never brought their
containers back. All six TiKVs had the same NFS stall: at vtime 43.8–44.0 `store-writer-0` was in
D state in `fdatasync` on tikv1 as well as on tikv2 and tikv5. The two TiKVs the platform did not
stop (tikv1, tikv3) came out of the stall by themselves and were still heartbeating at 636. The
four it stopped while they were inside NFS I/O never exited in time, the stop fault never finished,
and nothing ever restarted the containers. Losing 4 of 6 stores at 5 replicas means no majority
for most regions. PingCAP does not promise availability in that case, and the harness itself
caused it.

## 1. Harness intervention: yes, between the fault and the symptom

- **The platform's stop-then-restart is what failed.** In this same history the platform
  terminated nodes and restarted them on schedule: tidb3 (`node/stop` died 80.8 → `container
  start` 82.8), pd3 (`node/kill` 173.6 → start 175.6), pd1 (267.1 → 269.1), and tidb2 (311.3 →
  312.9). For the four TiKVs:

  | node | stop signal / kill | container died | restarted |
  |---|---|---|---|
  | tikv5 | SIGTERM 43.95 | 270.8, exit 137 ("given PID did not die within timeout") | never |
  | tikv2 | `container kill` 45.08 | no `died` event; `cleanup` 140.3, exit −1 | never |
  | tikv6 | SIGTERM 139.0 | 174.4, exit 137 | never |
  | tikv4 | SIGTERM 241.1 | about 336, exit 137 | never |

  None of these stops ever logs a `FAULT node/stop` or `node/kill` line. In this log that line
  appears only when a termination fault completes; see tidb3, where it comes 14 s after the
  signal. The platform appears to drop the restart step when a stop does not complete.
  **tidb1** had the same fate (`container kill` 206.6, `cleanup` 211.8, exit −1, never
  restarted). tidb1 is not a TiKV and has only the kernel NFS backup mount, so the non-restart is
  not specific to TiKV.
- **`supervise.sh` cannot cover this.** It restarts a process that exits inside a running
  container. Here the container itself exited, and nothing restarts containers. The property file
  had already warned about this exact gap ("Faults stopped must include restarting containers that
  exited … otherwise a missing TiKV that holds 3 of 5 copies of a region looks like
  non-recovery"). Its "Questions" answer covered process exits only.
- **"Node termination" here is a container stop on a kernel that is never rebooted.** All
  containers share one guest kernel. A SIGKILL'd TiKV whose thread waits in `folio_wait_writeback`
  (uninterruptible, not killable) cannot die until the NFS client finishes or fails that
  writeback. A real node termination (power loss, VM crash, reboot) throws away the kernel, its
  dirty pages and its NFS client state. A rebooted host mounts afresh with a new boot verifier.
  The harness models node loss with a stop that keeps the old kernel's NFS state alive, so the
  "dead" node is stuck between alive and dead in a way real hardware cannot be.
- **The harness ties the NFS mount to the container's lifetime.**
  [`tikv-node/entrypoint.sh`](../../tikv-node/entrypoint.sh) mounts `/data` and `/mnt/backup` with
  `mount -t nfs4` on every container start, in the container's own network namespace, with the
  same hostname (`linkedin-tidb-tikvN`). The NFSv4 client owner string comes from that hostname.
  A TiUP + systemd deployment mounts NFS once per host (fstab), and a TiKV restart does not
  remount. The probe's hand-started tikv5 hung in `mount.nfs4`, not in TiKV. The likely cause is a
  new client using the same owner identity as a previous instance whose state the server or kernel
  has not let go of. Two other data points fit this: restarted containers in this history took
  unusually long to mount (tidb3 start 82.8 → backup mounted 150.6, about 68 s, which is close to
  a 60 s NFSv4 lease; tidb2 312.9 → 336.1). Production would not hit this, because it does not
  remount per process restart.
- **The NFS server is NFS-Ganesha (VFS FSAL) on tmpfs, with `Graceless = true`**
  ([`nfs-server/ganesha.conf`](../../nfs-server/ganesha.conf)). It is not LinkedIn's NFS server
  and not kernel nfsd. Its session, slot and lease handling after short pauses and asymmetric
  partitions is not production NFS behaviour. One example: an RPC issued during the 42–45
  partitions went unanswered until the client's major timeout at 222, which is 42 s plus 180 s
  (`timeo=600` × `retrans=2`). That was long after the network was restored at 75.

## 2. Configuration and tuning: unsupported placement, but the defaults are not the trigger

- **TiKV data on NFS is not a supported configuration.** PingCAP supports only ext4 and XFS for
  TiKV data, and its forum advises against NFS (ask.pingcap.com t/7550, t/7726;
  [system-brief.md](../system-brief.md) item 4). The violation file says so in its scope note.
  LinkedIn has since placed its own bug on the backup path, not the data path.
- **Mount options are the Linux TCP defaults** (`hard`, `timeo=600`, `retrans=2`, `vers=4.1`). A
  hard mount blocking I/O while the server is unreachable is documented `nfs(5)` behaviour. It is
  what puts `store-writer` into D state, and it is what makes the process impossible to kill until
  the I/O resolves. A `soft` mount would return `EIO`, and TiKV panics on a raft-engine write error
  (`write.rs:932`). The process would then exit, and `supervise.sh` would restart it. That trades
  this hang for crash loops. Neither choice is a TiKV default.
- **[`pd.toml`](../../config-prefix-kernelnfs/pd.toml) shortens `max-store-down-time` to 60 s**
  (default 30 min). This makes the stores show as `Down` sooner but changes nothing else: with 4
  of 6 stores gone, re-replication has no quorum to copy from.
- **The [`tikv.toml`](../../config-prefix-kernelnfs/tikv.toml) tuning** (`store-io-pool-size = 1`,
  small pools, 700 MiB memory) makes a single stuck fsync freeze all of a store's raft writes. It
  plays no part in whether a stopped container comes back.

## 3. Faults beyond the promise: yes

- **What PingCAP promises:** "automatic failover when a **minority** of replicas fail", with RTO
  ≤ 30 s ([TiDB Architecture](https://docs.pingcap.com/tidb/stable/tidb-architecture)). At 5
  replicas on 6 stores, any 3 down stores already leave some regions without a majority. At the
  end of the window 4 stores were down, which is a majority failure for nearly every region.
  [property file](../properties/recovers-after-faults.md): "three down may not be [available], by
  design."
- **What Guarantee 4 says** ([guarantees.md](../guarantees.md#guarantee-4)): "Once failures stop
  …". From the system's point of view the failures never stopped. Four node terminations were
  never undone, so at 335.6 four servers were still dead. The guarantee does not promise
  availability with a majority of stores terminated, and neither does anything PingCAP writes.
- **Stopping a node while it is in uninterruptible I/O on a network filesystem.** In production
  this is a host whose processes cannot be killed. The standard remedy is to reboot the host,
  which is what a real node termination amounts to. Here the platform did neither.
- **Other faults in the window:** six clock skips on all nodes (up to +1.49 s), NFS server paused
  three times (59, 300, 328) and throttled, and repeated asymmetric partitions that include the NFS
  server. Each is short, and each is within what the guarantee covers. They are what started the
  writeback stall, which TiKV survived wherever it was not stopped.

## 4. Checker: the check behaved as designed

The failure follows from [harness intervention](#1-harness-intervention-yes-between-the-fault-and-the-symptom) and [faults beyond the promise](#3-faults-beyond-the-promise-yes).

- `RecoveryCheck` ([`recovery.py`](../../driver/tidb_driver/recovery.py)) starts its window when
  hegel pauses faults. It deliberately does not wait for servers to come back ("a cluster that
  cannot commit through HAProxy because a server stayed down fails the check"). That rule assumes
  the platform restarts what it terminated. Here it did not, so the check is really measuring the
  platform's restart.
- **The 2013 "lost connection" errors come later in the chain.** tidb2 and tidb3 crash-loop from
  336 to 622 (exit status 1 about every 60 s). They cannot bootstrap without a TiKV majority, and
  HAProxy drops the client. PD was also unstable for part of the window: pd3 exits with "raft
  proposal dropped" from 196, pd1 with an etcd `context deadline exceeded` at 309, and PD returned
  "server not started" at 335.6. PD did answer at 635.9 with tikv1 and tikv3 `Up`. Nothing points
  to a TiDB or PD defect that would block a commit if the four stores were back.
- **Can the check fire on documented behaviour?** Yes. Whenever the platform leaves 3 or more
  TiKV containers down after the pause, the check fails on Raft's documented majority
  requirement, whatever the cause. PD's 30-minute (here 60 s) `max-store-down-time` is not the
  issue: with no quorum, replicas cannot be rebuilt in any window.

## 5. Reproduction: one history, no second mechanism

| Run | Timeline (moments) | Stores down at end | Restarted by platform | Faults |
|---|---|---|---|---|
| `98cb6a8bae36f8b981e417107442e49d-68-8` | one history: `2264231029359804155`, `-6594212122064886864`, `4876667374567262386` (same vtime 635.92, branches) | tikv2, tikv4, tikv5, tikv6 | none of the 4 (nor tidb1) | partitions incl. NFS, NFS pause/throttle, clock skips, node termination of TiKVs mid-fsync |

- 50 other recovery checks in the run passed. In other histories TiKV was stopped about 50 times,
  logged `stopped`, remounted and restarted. Stopping a TiKV is harmless unless the stop lands
  while it is inside a hard NFS I/O.
- **Evidence that is missing, and cannot be collected now that the run is cancelled:**
  - A history with the NFS stall and no node termination. This would show whether TiKV itself ever
    stays wedged after NFS returns, which is LinkedIn's actual claim. In this history, tikv1 and
    tikv3 show it does not.
  - Whether `podman stop` or the platform tore down the stopped containers' network while their
    processes were still in D state. That would make the writeback impossible to finish.
    tikv5's stop took 227 s, and tikv2 was `cleanup`'d with no `died` event.
  - Ganesha's own log around the hand-started tikv5 mount at 666. This would tell whether it
    rejected or ignored an `EXCHANGE_ID` or `CREATE_SESSION` from a client owner it still held.
    It would also show whether the "lost 4 locks" at 208 and 291 (4 = TiKV's lock files) were
    server-side lease expiry.
  - A local reproduction: a kernel-NFS hard mount with TiKV inside a container, a partition during
    fsync, then `docker stop`, then `docker start`.

## Where the stuck behaviour lives

| Stage | Where it lives | TiKV's responsibility? |
|---|---|---|
| `store-writer` blocks in `fdatasync` during NFS faults | Linux NFS client, hard-mount semantics | Only in that v8.5.2 has no disk-hang detection. It resolved without intervention on tikv1 and tikv3. |
| SIGTERM → TiKV graceful shutdown waits on the stuck writer; SIGKILL cannot reap a thread in `folio_wait_writeback` | Kernel (uninterruptible writeback wait) | The graceful-shutdown wait is TiKV's. The inability to kill the process is not, and no TiKV code could avoid it. |
| Writeback for stopped containers stays stuck for 35–227 s after the network returned at 75 | Kernel NFS client and NFS-Ganesha (lost RPC, 180 s major timeout, lease or lock loss), possibly the container network teardown | No |
| Containers that died late are never restarted | Antithesis platform's node-termination fault | No |
| A fresh `mount.nfs4` from the restarted tikv5 hangs in ACCESS | Kernel NFS client (same owner identity per hostname, shared kernel) and/or Ganesha | No. TiKV is not running yet. |
| Cluster unavailable with 4 of 6 stores down at 5 replicas | Raft majority, by design | No |

TiKV's share is at most a hardening gap. TiKV's shutdown and fsync paths have no bound when
storage hangs. v8.5.8's `raftstore.disk-hang-timeout` makes TiKV panic after 1 minute, but a
thread in uninterruptible writeback still pins the process, so it would not have changed this
outcome. This gap is a hardening request against an unsupported storage configuration. It does
not break a documented promise.

## Residual uncertainty

- The exact reason writeback for the stopped containers took minutes to finish, and the reason the
  restarted tikv5's mount never got an answer, are unproven. The candidates are client-ID
  collision, lease or lock loss in Ganesha, and network teardown by the platform. All of them are
  outside TiKV, but which one it is has not been shown.
- With a production NFS server (NetApp, kernel nfsd) instead of Ganesha on tmpfs, the stall
  windows might be shorter. They would not be zero, because on a hard mount the process still
  cannot be killed while the server is unreachable.
- If LinkedIn's own incident had no node restarts and the cluster still stayed down after NFS came
  back, this run does not reproduce it. It neither confirms nor refutes it. Every running TiKV here
  recovered.

## Verdict

**harness-caused.** The cluster did not recover because the Antithesis node-termination fault
stopped four TiKVs (and tidb1) while they were in uninterruptible NFS writeback on a shared,
never-rebooted guest kernel, and then never restarted those containers. 4 of 6 stores down at 5
replicas is a majority failure, which PingCAP does not promise to survive. TiKVs that saw the
identical NFS stall but were not stopped recovered without intervention. The remaining stuck
pieces belong to the Linux NFS client and NFS-Ganesha (the late writeback, the hanging remount),
not to TiKV code. That remount only happens because the harness remounts NFS on every container
start, which a TiUP/systemd deployment does not do. The finding should not be reported as a
TiKV v8.5.2 recovery bug. At most it is an NFS-stack and harness observation, and it is a reason
to make the harness restart exited containers (or to exclude TiKV from node termination while
data is on hard NFS) before hunting LinkedIn's symptom again.
