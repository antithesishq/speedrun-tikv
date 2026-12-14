# recovers-after-faults — evidence

Catalog: [property-catalog.md](../property-catalog.md#recovers-after-faults) ·
[Guarantee 4](../guarantees.md#guarantee-4) · analysis:
[I/O path](../sut-analysis.md#io-path), [NFS plug-in points](../sut-analysis.md#nfs-plug-in).

## Documented and coded recovery behaviour

| Mechanism | Value (default) | Source |
|---|---|---|
| Documented RTO | ≤ 30 s, RPO = 0 | [TiDB Introduction](https://docs.pingcap.com/tidb/stable/overview) |
| TiKV Raft election | `raft-base-tick-interval` 1 s × `raft-election-timeout-ticks` 10 = 10 s (randomised up to 2×); heartbeat 2 ticks; prevote on | `tikv: components/raftstore/src/store/config.rs:527-532` |
| TiKV leader lease | `raft-store-max-leader-lease` 9 s | `config.rs:593` |
| PD leader lease / failover | `lease` 5 s; etcd election 3 s; TSO window saved 5 s ahead | `pd: server/config/config.go:178,198-200,230` |
| PD store states | `Disconnected` after 20 s without heartbeat, `Unhealthy` 10 min, `Down` after `schedule.max-store-down-time` 30 min → replicas rebuilt | `pd: pkg/core/store.go:628-629`, `pkg/schedule/config/config.go:79` |
| Slow-store eviction | evict leaders when slow score = 100 and exactly one store is slow | `pd: pkg/schedule/schedulers/evict_slow_store.go:41,811,819` |
| Disk-hang fail-fast (v8.5.8 only) | `raftstore.disk-hang-timeout` 1 min → TiKV panics | `tikv: components/raftstore/src/store/fail_fast.rs:173-230`, `config.rs:549` |
| TiDB per-RPC timeout | 30 s (`ReadTimeoutShort`) | `client-go: internal/client/client.go:87` |
| TiDB backoff budgets | prewrite / commit 40 s ×2, reads 20 s ×2, TSO 15 s ×2, async secondaries 41 s | `client-go: txnkv/transaction/2pc.go:90-92,958,1619`; `kv/variables.go:71` |
| Store liveness probe / region cache TTL | 1 s / 600 s | `client-go: config/client.go:47`, `internal/locate/region_cache.go:142` |

**Window: 300 s** from faults stopping. It is 10× the documented RTO and leaves room for one
election (≤ 20 s), PD failover (~5–10 s), a 30 s RPC timeout plus an 80 s commit backoff on a
stale route, and reconnects through HAProxy. A window shorter than ~120 s would risk false
positives from TiDB's own backoff alone.

## Code paths

See [I/O path](../sut-analysis.md#io-path): `store-writer` raft-engine fsync
(`async_io/write.rs:866-936`), apply (`fsm/apply.rs:581`), scheduler (`scheduler.rs:369,524`
`SchedTooBusy`), unified read pool, backup-stream runtime (`backup-stream/src/endpoint.rs:162,1376-1386`),
slow score (`health_controller/src/slow_score.rs:117`), PD eviction.

## Failure scenario

After faults stop (NFS reachable again, partitions healed, crashed nodes restarted), the probe
transaction through HAProxy keeps failing or hanging for more than 300 s: TiDB returns timeouts /
`TiKV server timeout` / region unavailable, or the statement never returns.

## Client semantics the checker must respect

- Each attempt: new or validated connection, short-ish timeout per attempt (e.g. 30–60 s), ~1 s
  pause between attempts; a timed-out attempt is a failure for liveness purposes but may still
  commit later (use a unique value per attempt).
- HAProxy may route to a TiDB whose own connections to TiKV/PD are still backing off; retries
  through HAProxy spread across TiDB servers.
- "Faults stopped" must include restarting containers that exited (TiKV panics on an I/O error,
  and in v8.5.8 on a disk hang by design); otherwise a missing TiKV that holds 3 of 5 copies of a
  region looks like non-recovery. Production runs TiKV under a supervisor (tiup/systemd).
- Two TiKV down out of six leaves every region with ≥3 of 5 copies: available; three down may
  not be, by design.

## Observations expensive to rediscover

- If all TiKV data dirs share one NFS server, a stall makes every store slow at once; PD's
  evict-slow-store does nothing when more than one store is slow, so no leader moves away.
- A stalled store keeps heartbeating from `pd-worker` (memory only), so PD keeps it `Up`.
- The log-backup runtime allows up to 8× its worker count in blocking threads for `local://`
  file I/O; BR backup uses its own `bkwkr` pool.
- `raftstore.disk-hang-timeout` is not a v8.5.2 key; leave it at default in both versions.

## The check (as implemented)

`antithesis/driver/tidb_driver/recovery.py`, class `RecoveryCheck`, registered in `main.py` as the
hegel invariant `recovery_check` with `pause_faults=True` (the plugin's quiescent check:
a sampled invariant, ~1% of rounds; hegel pauses Antithesis faults just before each run and
resumes them after). Paced by the focus knob `cooldowns.recovery_check` (default 180 s from the
end of one check to the next); it keeps running for the life of the timeline, so one lands near
the end of a long run.

- **Window start:** the monotonic clock read as the invariant's first act, i.e. the moment
  faults were paused, not when retrying starts (PD store lookup at the start counts against it).
- **Probe:** a fresh PyMySQL connection to `linkedin-tidb-haproxy:4000` per attempt; `BEGIN`,
  `INSERT` a row with a never-reused id into `probe.recovery` (own database, created in setup,
  touched by no rule), `SELECT` it back, `COMMIT`. 10 s client-side connect/read/write timeout
  per statement, 1 s pause between attempts; stops at the first acknowledged COMMIT or once
  300 s have passed since faults stopped.
- **Unknown outcomes:** a timeout or lost connection is "not committed yet". Such an attempt may
  or may not have committed; with a fresh id per attempt nothing depends on which.
- **Not conditional on every server being back:** the window starts when faults stop; a cluster
  that cannot commit through HAProxy because a server stayed down fails the check.
- **Diagnosis only:** PD `/pd/api/v1/stores` per-store state (state, last heartbeat, uptime,
  leader/region counts, slow score) at start and end, in the `Always` details and in
  `driver-ops.jsonl` (`op: recovery_check`, phases start/end; `op: recovery_probe` per attempt).

| Message | Type | Role |
|---|---|---|
| transaction commits within 300 s after faults stop | Always | check |
| recovery check needed more than one attempt | Sometimes | lead-up |
| recovery check started while a TiKV node was unreachable or busy | Sometimes | lead-up (first attempt failed with 9001-9006/9010/1105 or a timeout/lost connection, or PD showed a store not `Up` at the start) |

Every details object carries `{"guarantee": "guarantee-4", "property": "recovers-after-faults"}`;
the `Always` adds `elapsed_s`, `attempts`, `last_error`, `first_error`, `stores_at_start`,
`stores_at_end`.

## Questions

- Whether the harness restarts exited TiKV processes (see catalog Open Questions). Answered
  for process exits: `config/supervise.sh` restarts tikv/tidb/pd 15 s after any exit (TiUP
  systemd stand-in), well inside the 300 s window; supervise.sh is the container's main process, so a TiKV panic
  doesn't exit the container. A server still down at the end of the window fails the check,
  as speedrun's availability rule requires.
- Whether "storage that stalled coming back" is fully covered by hegel's fault pause: pausing
  stops new NFS network faults/pauses/throttles; the check assumes an in-progress NFS-server
  pause also ends with the fault pause (Antithesis semantics). Not checkable locally; the
  per-store PD state in the details shows what was still down.
- NFS mount options (`hard`/`soft`, `timeo`, `retrans`) are unknown at LinkedIn; they decide
  whether stalls become blocked threads or I/O errors (panics).

## Investigation Log

- **2026-12-11.** Collected recovery timings from TiKV raftstore config, PD config/store states,
  PD evict-slow-store scheduler, client-go backoff and timeouts; mapped the threads that block on
  storage; checked v8.5.2 (`src/tikv@prefix`) for the same defaults (election ticks, lease,
  store-io-pool-size, log-backup blocking pool unchanged; no fail-fast module).
- **2026-12-11 (define).** Implemented the quiescent check (see "The check"). Confirmed in
  hegeltest 0.5.7 (`hegel/stateful.py` `_apply_invariant`) that `pause_faults` pauses before and
  unpauses after each invariant run, even when it raises; invariants also run on the initial
  state. Chose a sampled invariant plus a time cooldown, the plugin's recommended form for a
  quiescent Liveness check in a hegel driver, over an `eventually_` test command (that would
  end the timeline and run outside the driver's model).
- **2026-12-11 (define, local loop 1, `logs/local-runs/20261211T224552Z`).** With
  `cooldowns.recovery_check` = 30 s (local profile `local/focus/recovery-fast.json`) the
  invariant was sampled 6 times in 16 min (sampling, not the cooldown, set the pace: ~1 per
  2-3 min locally; rounds stall while HAProxy is paused, so no sample landed during a pause);
  4 checks ran, each committed on the first attempt (~0.05 s). Manual probe with HAProxy
  `docker pause`d 25 s: 3 attempts, each cut off client-side at 10 s (2013 timed out), commit
  at 24.7 s; Always true and both lead-ups true. Deliberate break (window monkeypatched to
  25 s, HAProxy paused 45 s): Always false with elapsed 33.1 s, attempts 3, last_error 2013 and
  PD store states in the details. The only Always failure in `unmet.txt` is that break.
- **Lead-up precision.** "recovery check started while a TiKV node was unreachable or busy"
  counts a client-side timeout as TiKV-side (as specified), so a stuck HAProxy or TiDB also
  satisfies it; `first_error` and `stores_at_start` in its details tell them apart.

## Known closed issues

- **The customer-reported issue (the known bug, from [inputs.md](../inputs.md)):** on v8.5.2 with
  TiKV data directories on NFS, after a network blip or latency to the NFS server, TiKV threads
  kept being spawned and got stuck, whatever sent the work retried and sent more, and the cluster
  became unresponsive; **NFS coming back did not restore service.** No logs or tickets. Possible
  related upstream items: tikv#19626 / PR [tikv#19613](https://github.com/tikv/tikv/pull/19613)
  "fail fast on disk hang" (in v8.5.8, not v8.5.2), [tikv#18916](https://github.com/tikv/tikv/issues/18916)
  (10-min failure on one node's I/O hang), [tikv#17363](https://github.com/tikv/tikv/issues/17363),
  [tikv#12259](https://github.com/tikv/tikv/issues/12259) (QPS zero after recovery, apply pool
  saturated), [tikv#19238](https://github.com/tikv/tikv/issues/19238) (log backup stuck, fixed
  2026-01, after v8.5.2), [tikv#16941](https://github.com/tikv/tikv/issues/16941). PingCAP
  advises against NFS: https://ask.pingcap.com/t/tikv-cannot-start-normally/7550.
