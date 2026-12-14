# acked-commits-survive — evidence

Catalog: [property-catalog.md](../property-catalog.md#acked-commits-survive) ·
[Guarantee 2](../guarantees.md#guarantee-2) · analysis:
[commit path](../sut-analysis.md#commit-path).

Code at tikv `a1fdd6a59bb9c8a282c15677e1894501a52425cf`, tidb
`8b857efa20363d50a8fa2ea7dd9809a85a61b115`, client-go
`c3b50791b9fb02f3a880508867d804a37da98e01` (TiDB's pin).

## Code paths

- TiDB commit: `tidb: pkg/session/session.go:500` `doCommit`, `:781` `doCommitWithRetry`
  (no retry for pessimistic, `:818`).
- client-go 2PC: `txnkv/transaction/2pc.go:1687` `execute`; 1PC `:1567`; async commit `:1536`,
  ack after prewrite `:1990`, background secondary commit `:1999-2010`; classic `commitTxn`
  `:2017`; undetermined handling `commit.go:109-115`, `prewrite.go:274-280`.
- TiKV: `src/storage/txn/scheduler.rs:1733,1840` (write → Raft, callback on apply);
  `components/raftstore/src/store/fsm/peer.rs:5957`, `peer.rs:4658` (propose);
  `components/raftstore/src/store/async_io/write.rs:866-936` (raft-engine write with `sync = true`;
  panic on error); `components/raft_log_engine/src/engine.rs:662-671`;
  `components/raftstore/src/store/fsm/apply.rs:581-610` (apply to RocksDB).
- TSO: `pd: pkg/tso/tso.go:176` `SyncTimestamp`, `:331` `UpdateTimestamp`.

## Failure scenario

A client gets `OK` for `COMMIT` (or an autocommit `INSERT`/`UPDATE`); after a TiKV crash, a
leader change or a PD failover, a later read through any TiDB returns the old value or no row.

## Client semantics the checker must respect

- Acked = `OK` on COMMIT/autocommit statement. Error = maybe-committed (by design "not committed",
  but don't rely on it). Lost connection during COMMIT = unknown (TiDB closes the connection on
  `ErrResultUndetermined`, `tidb: pkg/server/conn.go:1194`).
- Async-commit acks before secondaries are committed; a read right after the ack may need lock
  resolution and can be slow, but must return the acked value.
- Reads during faults may fail or time out (≈40 s backoff for reads); that's inconclusive, not a
  loss.
- Use unique values per write so each read is attributable; blind client retries after unknown
  outcomes must use a new value.
- Order by the driver's own sequence, not wall clock.

## Observations expensive to rediscover

- With 5 replicas a write needs 3 fsyncs; killing 2 of a region's 5 stores keeps it writable;
  3 makes it unavailable, not lossy.
- Raft-log durability is the raft-engine fsync on the `store-writer` thread; RocksDB WAL on apply
  is not synced on every write (the Raft log is replayed on restart).
- Any I/O error from raft-engine or the kv write batch panics TiKV; whether an error ever surfaces
  on NFS depends on mount options (`hard` blocks, `soft` errors).
- `tidb_enable_async_commit`/`tidb_enable_1pc` are ON only on fresh TiKV-backed bootstraps
  (`sysvar.go:3735-3761`); the harness should confirm with `SHOW GLOBAL VARIABLES`.
- Varying transaction size (single-key, multi-region) exercises 1PC, async commit and classic 2PC.

## The check (as implemented)

**Write history** (`antithesis/driver/tidb_driver/kvhist.py`, `KvHistory`, on the model as
`m.hist`). Every write to `kv.kv` is an event: kv_write (upsert / REPLACE / UPDATE, single key or
multi-row batch, autocommit or explicit), kv_delete (value: absent), savepoint_txn (only the write
before the savepoint; the rolled-back one never gets an event), long transactions (hot keys,
acked at their COMMIT) and prepared_stmt's `EXECUTE` of an UPDATE. Values come from the model's
`next_value` counter, so each value names one write (already true before this pass; no generator
change needed). Each event has the model sequence number taken just before it was sent and, once
its outcome arrived, `ok` (with a sequence number taken after the acknowledgement) or `maybe`
(lost connection, timeout or any error: allowed both ways). An UPDATE that matched no row (rowcount
0, values are unique so a matched row always changes) and the statements of an autocommit UPDATE
loop after the one that failed provably had no effect and are dropped; earlier statements of
that loop were their own committed transactions and count as acked (the previous model treated
the whole loop as failed, which would have been a false positive). Every key starts as an acked
"absent".

**What a read may return.** A read that started at sequence `rs` and ended at `re` may return the
value (or absence) of any event sent before `re`, unless a write acknowledged before `rs`
- was sent after that event was acknowledged (TSO gives it a later commit timestamp;
  `tidb_guarantee_linearizability` defaults to ON, `tidb: pkg/sessionctx/variable/tidb_vars.go:1493`,
  and no rule changes it), or
- was sent more than `MAYBE_GRACE_S` = 1800 s after a `maybe` event was sent.

So: the last acknowledged value(s) not overwritten, or any later write (acked, unknown, in
flight). Concurrent acked writes to one key are both allowed. Ordering is the model's sequence
counter; the monotonic clock is used only for the grace period.

**Deviation from the brief, on purpose:** the brief defines "later" as sent after the last acked
write. An unknown-outcome write sent *before* the last acked one can still legitimately become
the latest value: a statement the driver gave up on can reach TiDB late (TCP retransmits for up to
~15 min) and then take its start/for-update timestamp after the acked write committed. Excluding
it would flag correct behaviour. Such writes stay possible for 1800 s; after that, they are
excluded too.

**(1) Quiescent check** (`antithesis/driver/tidb_driver/durability.py`, `DurabilityCheck`,
registered in `main.py` as the hegel invariant `durability_check` with `pause_faults=True`;
paced by focus knob `cooldowns.durability_check`, default 240 s). Invariants run on hegel's
main thread between rounds, so no rule is in flight then. From the fault pause it reads the
whole table (`BEGIN; SELECT @@tidb_current_ts; SELECT k, v FROM kv.kv; COMMIT`, fresh
connection, `tidb_read_staleness = 0`, leader reads, 15 s client timeout) through
`linkedin-tidb-tidb1..3:4000` and `linkedin-tidb-haproxy:4000`, round-robin, retrying failed
servers ~1/s until 300 s after the pause; a server that never serves is skipped and named
(`skipped` in the op log's `durability_check` end record). Each served read is judged for every
key the history has seen and every row returned. One `Always` per served read.

**(2) During normal operation** (`kv_read`, point and batch gets only): the read is its own
autocommit statement on a pooled session; `tidb_read_staleness` is now reset to 0 with the
replica-read mode, because bank_audit's staleness style can leave it set on a pooled session if
its statement fails. Follower / leader-and-follower reads stay in (ReadIndex keeps them
linearizable). Index, range and aggregate shapes aren't judged.

| Message | Type | Role | File |
|---|---|---|---|
| every acknowledged write reads back at its last acknowledged value or a later one | Always | check | durability.py |
| a read that started after a write was acknowledged returned that write or a later one | Always | check | rules_data.py (`kv_read`) |
| durability check read back keys after a TiKV node had been restarted | Sometimes | lead-up (a store's PD `status.start_ts` changed since the previous check, and at least one server was read) | durability.py |
| durability check ran while a TiKV store was not Up | Sometimes | lead-up (PD `state_name` != `Up` at the start, and at least one server was read) | durability.py |
| a kv write had an unknown outcome | Sometimes | lead-up (existing, details now carry the guarantee) | rules_data.py |
| a point get returned the key's last acknowledged value | Sometimes | lead-up (existing, details now carry the guarantee) | rules_data.py |

Every details object carries `{"guarantee": "guarantee-2", "property": "acked-commits-survive"}`.
The `Always` details add `server`, `read_ts` (quiescent check), `violations` and
`first_violations`, each with `key`, `got` (null = no row), `expected.last_acknowledged`,
`expected.allowed_later` (truncated), `history_tail` (last 8 events: value, rule, target, status,
send/ack seq), `read_start_seq`, `read_end_seq`; the quiescent one also has `stores_at_start`,
`attempts`, `elapsed_s`, `skipped_so_far`. Op log: `durability_check` (start/end),
`durability_read` (per attempt), `kv_read.violations`.

## Questions

- The 1800 s grace for unknown-outcome writes (see "Deviation from the brief") is our choice from
  TCP retransmission limits plus TiDB's commit backoff; a shorter one would catch more
  resurrected old values but risks false positives. Decided here, not by a human.
- None else open. (Whether the harness restarts crashed TiKV is a topology decision; durability is
  checked after restarts either way.)

## Investigation Log

- **2026-12-11.** Followed COMMIT from `session.go` through client-go to TiKV scheduler, raftstore,
  async-io writer, raft-engine and apply; confirmed acknowledgement waits for majority persist and
  leader apply; confirmed undetermined → connection close. Read defaults for async commit/1PC.

- **2026-12-12 (define).** Implemented the write history, the in-operation check in `kv_read` and
  the quiescent `durability_check` (see "The check"). Audited every writer of `kv.kv` (kv_write,
  kv_delete, savepoint_txn, long_txn_begin/finish, prepared_stmt; split_table/analyze/restore and
  DDL rules don't change its rows). Found and fixed two model gaps that would have been false
  positives: an autocommit multi-key UPDATE loop whose later statement failed left the earlier,
  committed statements unrecorded; prepared_stmt's UPDATE and kv_write's UPDATE of a key the old
  model held as absent were untracked. Also found that bank_audit can leave
  `tidb_read_staleness` set on a pooled session when its statement fails, so `kv_read` now
  resets it. Confirmed `tidb_guarantee_linearizability` defaults to ON (`tidb_vars.go:1493`), and
  that hegel 0.5.7 runs invariants on the main thread between rounds (`stateful.py`), so no rule
  is in flight during the quiescent check.
- **2026-12-12 (define, local loop 1, `logs/local-runs/20261212T000429Z`, profile
  `local/focus/durability-fast.json`: `durability_check` cooldown 30 s).** 5 quiescent checks in
  12 min, each served by tidb1..3 and HAProxy on the first attempt (0.1 s), 0 violations through
  check 4; 125 judged point/batch gets, 0 violations; 665 acked kv writes, 2 unknown, 30
  conflicts. Killed `tikv-server` in tikv3 (supervise.sh restarted it 15 s later): check 2 saw its
  PD `start_ts` change, read every key back with 0 violations, and hit "durability check read back
  keys after a TiKV node had been restarted". Deliberate break: overwrote every non-hot row behind
  the model's back (`UPDATE kv.kv SET v = -1 - k WHERE k < 1000000`, simulating lost writes): check
  5 failed on all four servers (628 violations; details show key, got, last acknowledged,
  allowed later values, history tail, read_ts) and 12 of the following 24 judged gets failed;
  the break lives only in that local stack's data, nothing to restore in code. (A first attempt
  on 3 keys was overwritten by the workload within seconds, and a full-table attempt hit a lock
  wait timeout on the long transactions' hot keys.) Unmet and expected without faults: "durability
  check ran while a TiKV store was not Up" (needs a store without heartbeat > 20 s at a check).

## Known closed issues

- tikv#20348 (open): leader OOM when raft log persistence falls behind with apply-before-persist
  enabled — https://github.com/tikv/tikv/issues/20348 (from [system-brief.md](../system-brief.md)).
