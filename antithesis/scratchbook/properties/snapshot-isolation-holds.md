# snapshot-isolation-holds — evidence

Catalog: [property-catalog.md](../property-catalog.md#snapshot-isolation-holds) ·
[Guarantee 3](../guarantees.md#guarantee-3) · analysis:
[commit path](../sut-analysis.md#commit-path), [client semantics](../sut-analysis.md#client-semantics).

## Code paths

- Pessimistic lock / current read: `tikv: src/storage/txn/actions/acquire_pessimistic_lock.rs:44`,
  `WriteConflict{PessimisticRetry}` `:184-190` (TiDB retries the statement with a new
  `for_update_ts`).
- Prewrite conflict check: `tikv: src/storage/txn/actions/prewrite.rs:37`,
  `check_for_newer_version` `:563`; async-commit `min_commit_ts` from `max_ts` `:929`.
- `max_ts` bumped by reads: `tikv: src/storage/mod.rs:3440` `prepare_snap_ctx`,
  `components/concurrency_manager/src/lib.rs:222`.
- Snapshot read lock check: `tikv: components/txn_types/src/lock.rs:363` `check_ts_conflict_si`.
- Commit: `tikv: src/storage/txn/actions/commit.rs:48`.
- Leader lease local reads: `tikv: components/raftstore/src/store/worker/read.rs:1002,1016`;
  `raft-store-max-leader-lease = 9s` (`components/raftstore/src/store/config.rs:593`).
- TSO monotonicity across PD failover: `pd: pkg/tso/tso.go:176-245`.
- Linearizability for async commit/1PC: `client-go: txnkv/transaction/2pc.go:1776-1789`
  (`tidb_guarantee_linearizability = ON`).

## Failure scenario

A read-only transaction sums all accounts and gets a total different from the initial one (it saw
half of a transfer, or a transfer applied twice), or two concurrent transfers both debit the same
account from the same balance and one debit is lost.

## Client semantics the checker must respect

- Plain `SELECT` in a txn reads the `start_ts` snapshot; DML and `SELECT … FOR UPDATE` read the
  latest committed version (pessimistic current read). The "never negative" check is valid only
  if the transfer reads with `FOR UPDATE` or uses a conditional `UPDATE … WHERE balance >= x` and
  checks affected rows.
- Transfers with unknown outcome keep the total unchanged whether or not they applied: the sum
  check needs no model of which ones landed.
- Write conflicts (9007), deadlocks (1213) and lock-wait timeouts (1205) are normal; they abort the
  transaction (definite failure) or the statement.
- `start_ts` is taken at the first read for `BEGIN` / `START TRANSACTION`; `START TRANSACTION WITH
  CONSISTENT SNAPSHOT` takes it immediately.
- Don't use stale reads / follower reads unless as a separate, labelled variant.

## Observations expensive to rediscover

- Async commit and 1PC change the commit timestamp source (TiKV `max_ts` rather than PD); varying
  the number of accounts per transfer (same region vs different regions) toggles 1PC vs async
  commit vs classic 2PC.
- Small region sizes ([tuning.md](../tuning.md)) are needed for transfers to span regions and for
  splits/merges to happen during transactions.
- GC (`tidb_gc_life_time`, min 10 min) bounds how long a snapshot stays readable; long read-only
  transactions past it get "GC life time is shorter than transaction duration" — not a violation.

## The check (as implemented)

All in `antithesis/driver/tidb_driver/rules_data.py` (driver only; no SUT patch).

- **Money is conserved by construction.** The only writer of `bank.accounts` after setup is
  `bank_transfer`, which moves `amount` from `src` to `dst` with relative updates
  (`balance = balance ± amount`) in one transaction. Nothing deposits or withdraws; restore only
  touches `bkdb`; full backups only read `bank`. So every consistent snapshot sums to
  `accounts × 1000` (`m.bank_total`), whatever a transfer with an unknown COMMIT outcome did.
- **Every transfer checks its source balance in the transaction**: pessimistic
  `SELECT … FOR UPDATE` (or `NOWAIT`), a conditional `UPDATE … WHERE balance >= amount` with
  affected rows = 1, or an optimistic plain `SELECT` whose write-write conflict on `src` is
  caught at COMMIT (TiDB optimistic auto-retry is off by default, `tidb_disable_txn_auto_retry`,
  `tidb: pkg/sessionctx/variable/tidb_vars.go:1404`;
  this config does not change it). READ-COMMITTED applies only to pessimistic transactions
  (`tidb: pkg/sessionctx/variable/session.go:2695`) and still locks with `FOR UPDATE`. So no committed state has a negative balance.
- `Always` **"every audit snapshot sums to the bank's total"** (`bank_audit`): every audit style
  (plain `BEGIN` at REPEATABLE-READ, `START TRANSACTION WITH CONSISTENT SNAPSHOT`,
  `AS OF TIMESTAMP` statement, `START TRANSACTION READ ONLY AS OF TIMESTAMP`,
  `tidb_read_staleness`; replica read leader / follower / leader-and-follower /
  closest-replicas) reads `SELECT id, balance … ORDER BY id`; the ids must be exactly
  `0..accounts-1` and the sum `m.bank_total`. A stale snapshot that is empty is accepted (it
  predates setup's single `INSERT`); a partial one is not. An audit that errors is inconclusive.
  The audit sets `transaction_isolation = 'REPEATABLE-READ'` and `tidb_read_staleness = 0` on its
  session first (pooled sessions may carry a transfer's READ-COMMITTED).
- `Always` **"no account balance is negative in an audit snapshot"** on every successful audit.
- `Always` **"a transaction re-read accounts in its snapshot and saw the same balances"**: a
  transactional audit (`audit.reread`, 0.5) re-reads one of the three hottest accounts with a
  point get and all accounts with a second scan, in the same snapshot (no non-repeatable read).
- `Always` **"a transfer re-read its source account after the debit and saw its read minus the
  amount"**: a non-conditional transfer (`bank.readback`, 0.5) reads `src` again after its debit
  (read-your-writes: own write over the snapshot / locked row).
- Details: audit style, replica mode, target, server (`@@hostname`), `read_ts`
  (`@@tidb_current_ts`, transactional styles only), per-account balances, sum, expected,
  transfers in flight, whether an unknown-outcome transfer is pending.
- Lead-ups (`Sometimes`): "an audit read its snapshot while transfers were in flight", "an audit
  ran while a transfer with an unknown outcome was pending" (an audit within 30 s of a transfer
  whose COMMIT lost its connection), "a pessimistic transfer committed", "an optimistic transfer
  committed", "a transfer was refused for insufficient funds", "a transfer's COMMIT lost its
  connection (unknown outcome)".
- Lost updates: two transfers debiting `src` from the same read, both committing, leave one
  debit lost and the total too high, so the sum check catches them; the read-back check
  catches a transfer whose own debit is not applied to what it read.

## Questions

- Decided without a human: an empty stale-read snapshot is accepted as "before setup" (no
  bound on how long after setup it can happen). A stale read that wrongly returned no rows
  would therefore pass; a tighter check would bound it by setup time.

## Investigation Log

- **2026-12-11.** Read TiKV MVCC actions (prewrite, pessimistic lock, commit, lock conflict) and
  the client-go async-commit path; confirmed isolation semantics in the docs
  ([isolation levels](https://docs.pingcap.com/tidb/stable/transaction-isolation-levels),
  [pessimistic](https://docs.pingcap.com/tidb/stable/pessimistic-transaction)).

- **2026-12-12.** Defined the check in the driver (`bank_audit`, `bank_transfer`); confirmed
  optimistic auto-retry off by default and RC pessimistic-only in TiDB source; checked no other
  rule writes `bank.accounts` (restore touches `bkdb` only). Local loop: see the speedrun log.

## Known closed issues

- None recorded in this pass.
