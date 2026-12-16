# How the tests work: LinkedIn's TiDB stack under Antithesis

This document explains the test workload behind the [report](speedrun-report.md): what a test
run does, what the driver remembers, and every action and check it makes, with links to the code
in [antithesis/driver/](antithesis/driver/). The driver is Python, built on hegel (Antithesis's
property-based test library), and talks to TiDB over the MySQL protocol.

It describes driver `ed988cd54d2e`. The backup release check
([`backup_release_check`](#backup_release_check)) and the cancellation of full backups
([`full_backup`](#full_backup)) exist only in that driver, which ran in the backup-path runs; the
earlier runs used driver `f66ab9d4e0b2` and earlier.

## How a test run goes

1. **Startup, with no random choices.** The driver ([`main`](antithesis/driver/tidb_driver/main.py#L97),
   [`run_setup`](antithesis/driver/tidb_driver/setup.py#L269)) waits for PD, for all six TiKV
   stores, and for each of the three TiDB servers to answer SQL. It then runs the admin setup as
   root: schemas and tables (bank accounts, the key-value table, the `secdb` table that privilege
   tests target, the backup-and-restore database, the tables schema changes run on), the
   workload users and their first grants, the login HAProxy's health check uses, and the memory
   limits (`SET GLOBAL`). It loads incompressible bulk data into `bkbulk.blobs`
   ([`load_bulk`](antithesis/driver/tidb_driver/setup.py#L192); 1 MiB by default, 128 MiB in the
   backup-path profile), which every full backup includes, so a backup runs long enough for an
   operator to cancel it mid-flight. It waits for HAProxy to route, waits for the `br` backup
   tool, and starts one log backup (point-in-time recovery) task writing to the NFS backup
   export, as an operator of a production cluster would. Last, it scrapes every TiKV's metrics
   for the calm baseline of its backup memory, before any full backup
   ([`wait_baseline`](antithesis/driver/tidb_driver/backup_release.py#L140)), which the backup
   release check compares against. Then it reports that setup is done (`setup_complete`) and
   waits until Antithesis starts the test proper.
2. **Rules under faults.** The driver runs 48 actions (rules) at random, several at once (6
   worker threads by default, 12 in the focused profile), while Antithesis injects faults:
   network partitions and delays, paused and slowed containers, killed and restarted servers,
   clock jumps. hegel picks which rule runs next, weighted by the rule's weight, and turns random
   subsets of rules off for stretches of a run (swarm testing). The first rule run is marked by
   the `Reachable` assertion "the workload starts" ([main.py line 93](antithesis/driver/tidb_driver/main.py#L93)).
   A rule that raises a Python error is logged and the workload goes on
   ([`_guarded`](antithesis/driver/tidb_driver/main.py#L49)). Many rules check a guarantee as
   they go: [`sec_access`](#sec_access) (Guarantee 1), [`kv_read`](#kv_read) (Guarantee 2),
   [`bank_transfer`](#bank_transfer) and [`bank_audit`](#bank_audit) (Guarantee 3).
3. **Checks with faults paused.** Between rounds hegel samples three invariants that pause every
   fault first and wait for the system to recover (quiescent checks):
   [`recovery_check`](#recovery_check) (Guarantee 4: a transaction commits through HAProxy within
   300 s of faults stopping), [`durability_check`](#durability_check) (Guarantee 2: every
   acknowledged write reads back through every server) and
   [`backup_release_check`](#backup_release_check) (Guarantee 4, backup path: once running
   backups are cancelled, TiKV's backup work ends and its memory is released, br can still
   control log backup, and a new full backup completes). Each is paced by a cooldown, so it runs
   again and again for as long as the timeline lasts; the backup release check runs only if a
   full backup started since the last one.

The rules are registered in a loop over four tables ([`build_machine`](antithesis/driver/tidb_driver/main.py#L65)),
so each rule's entry below links to its function.

## The model

The driver keeps a record of what it attempted and what TiDB confirmed, in its own memory
([`model.py`](antithesis/driver/tidb_driver/model.py)). The driver is never faulted, so the
record survives every fault. Order comes from a sequence counter taken before each request is
sent and after its answer arrives, never from wall-clock time. Every outcome is also written as
one JSON line to `driver-ops.jsonl` in the run's output.

- **Unknown outcomes.** A lost connection, a timeout, or an error that doesn't prove the
  statement had no effect leaves the outcome unknown: the write may have landed, now or later.
  Every check allows both possibilities for an unknown outcome, and never judges a fact that
  depends on one.
- **Guarantee 1, privileges** ([`privcheck.py`](antithesis/driver/tidb_driver/privcheck.py)):
  for each workload user and role, one fact per privilege at each level (global `*.*`, database
  `secdb.*`, table `secdb.data`), per role a user holds, and whether the account exists. A fact
  counts as absent only when an acknowledged removal (REVOKE, DROP USER, RENAME USER, DROP ROLE)
  came after every add that might have landed. Each removal records which TiDB server ran it.
  A statement is judged only if its session logged in after the removal had reached its server:
  at once on the server that ran it, 10 s later on any other
  ([`WINDOW_OTHER_S`](antithesis/driver/tidb_driver/privcheck.py#L51)). TiDB tells other servers
  about privilege changes asynchronously, and 10 s covers that delay with a wide margin.
- **Guarantee 2, the key-value table** ([`kvhist.py`](antithesis/driver/tidb_driver/kvhist.py)):
  every write and delete to `kv.kv` is an event, with a value unique to that write, so any value
  read names one write. A read may return the last write acknowledged before it started, or any
  write sent after that (acknowledged, unknown or still in flight). A write with an unknown
  outcome stays possible for 30 minutes
  ([`MAYBE_GRACE_S`](antithesis/driver/tidb_driver/kvhist.py#L33)), since TiDB can commit it late.
- **Guarantee 3, the bank** ([`model.py`](antithesis/driver/tidb_driver/model.py#L71)): 10
  accounts of 1,000 each. Every transfer checks the source balance inside its transaction, so
  every consistent snapshot sums to 10,000 and no balance is negative, whatever the transfers
  with unknown outcomes did.
- **Contention by design.** Transfers often pick among the three hottest accounts; long
  transactions hold locks on a hot key range that writers also touch; 6 users and 3 roles share
  one table, `secdb.data`, so GRANTs, REVOKEs and access checks on different servers overlap on
  the same grant rows.
- **Backups** ([`model.py`](antithesis/driver/tidb_driver/model.py#L71)): the completed full
  backups (the last three are kept), every full backup still running and how to cancel it, every
  cancellation sent, the number of full backups started, and each TiKV's backup-memory baseline
  (from setup) and pre-backup reference (sampled just before the first full backup since the
  last backup release check).
- **Randomness** comes only from hegel, through the test case each rule receives. Nothing is
  drawn before the test starts, so Antithesis can branch a timeline at any moment and replay it.

The weights, probabilities, sizes and cooldowns can be changed without changing code, through a
JSON profile ([FOCUS.md](antithesis/driver/FOCUS.md)). The runs on driver `f66ab9d4e0b2` and
earlier used the defaults except one run on v8.5.2, which used the focused profile
[`round1-nfs-reads.json`](antithesis/config/focus/round1-nfs-reads.json) (more reads, follower
reads, 12 workers, the recovery check every 60 s) to look for LinkedIn's NFS hang. The
backup-path runs (driver `ed988cd54d2e`) used the backup-path profile
[`backup-nfs.json`](antithesis/config/focus/backup-nfs.json): 128 MiB of bulk data, full backups
at weight 4 with a 20 s cooldown and cancelled half the time, log backup at weight 1, and the
backup release check every 240 s.

## Clients

There are no separate client containers. A MySQL client keeps nothing but a session, so the
driver speaks the protocol itself ([`db.py`](antithesis/driver/tidb_driver/db.py)): each
statement goes through HAProxy, or (probability 0.35) straight to one TiDB server. Because the
driver is never faulted, faults land on the path between it and the servers: HAProxy, the TiDB
servers, PD, TiKV and the NFS server.

## Which rules and checks test each guarantee

| Guarantee | Actions that lead there | Checks |
|---|---|---|
| [Guarantee 1](speedrun-report.md#guarantee-1) (revoked access is denied) | [`sec_create_user`](#sec_create_user), [`sec_drop_user`](#sec_drop_user), [`sec_alter_user`](#sec_alter_user), [`sec_rename_user`](#sec_rename_user), [`sec_grant`](#sec_grant), [`sec_revoke`](#sec_revoke), [`sec_role`](#sec_role), [`sec_show_grants`](#sec_show_grants), [`sec_flush`](#sec_flush), [`tidb_restart`](#tidb_restart) | [`sec_access`](#sec_access) |
| [Guarantee 2](speedrun-report.md#guarantee-2) (acknowledged commits survive) | [`kv_write`](#kv_write), [`kv_delete`](#kv_delete), [`savepoint_txn`](#savepoint_txn), [`long_txn_begin`](#long_txn_begin), [`long_txn_finish`](#long_txn_finish), [`prepared_stmt`](#prepared_stmt) | [`kv_read`](#kv_read), [`durability_check`](#durability_check) |
| [Guarantee 3](speedrun-report.md#guarantee-3) (snapshot isolation holds) | [`bank_transfer`](#bank_transfer) | [`bank_transfer`](#bank_transfer) (re-read after debit), [`bank_audit`](#bank_audit) |
| [Guarantee 4](speedrun-report.md#guarantee-4) (the cluster recovers after faults) | every rule, as load; the operator rules below change the cluster under it; [`full_backup`](#full_backup) (backups to the NFS export, some cancelled mid-flight) and [`log_backup`](#log_backup) for the backup path | [`recovery_check`](#recovery_check), [`backup_release_check`](#backup_release_check) |
| Load and operator actions, no guarantee of their own | [`large_txn`](#large_txn), [`autoid_insert`](#autoid_insert), [`sequence_next`](#sequence_next), [`fk_ops`](#fk_ops), [`ttl_insert`](#ttl_insert), [`bkdb_write`](#bkdb_write), [`ddl_create_table`](#ddl_create_table), [`ddl_drop_table`](#ddl_drop_table), [`ddl_recover`](#ddl_recover), [`ddl_index`](#ddl_index), [`ddl_column`](#ddl_column), [`ddl_partition`](#ddl_partition), [`ddl_misc`](#ddl_misc), [`ddl_dml`](#ddl_dml), [`ddl_admin`](#ddl_admin), [`analyze`](#analyze), [`split_table`](#split_table), [`log_backup`](#log_backup), [`restore_backup`](#restore_backup), [`pd_scheduler`](#pd_scheduler), [`pd_config`](#pd_config), [`pd_operator`](#pd_operator), [`pd_leader`](#pd_leader), [`tikv_config`](#tikv_config), [`gc_lifetime`](#gc_lifetime), [`kill_session`](#kill_session), [`cluster_status`](#cluster_status) | their own `Sometimes` assertions, which show the situation was reached |

# Every rule and invariant

Each entry gives the rule's kind, its code, its default weight (and its weight in the focused
profile or the backup-path profile, where that differs), the guarantees it checks, its doc comment, and every assertion in
it. A `Sometimes` or `Reachable` assertion marks a situation the tests must reach at least once;
an `Always` assertion must hold every time. "—" in the Guarantee column means the assertion
labels a situation and checks no guarantee.

## Data rules

<a id="bank_transfer"></a>
### `bank_transfer`

- **Kind:** rule · **Code:** [`rules_data.py` line 40](antithesis/driver/tidb_driver/rules_data.py#L40) · **Weight:** 10 · **Checks:** [Guarantee 3](speedrun-report.md#guarantee-3)

A client moves money between two accounts in one transaction, and records the outcome.

Draws the target (HAProxy or one TiDB server), pessimistic or optimistic mode, isolation level, the commit path (async commit and 1PC on or off for the session), how the balance is checked (SELECT ... FOR UPDATE, FOR UPDATE NOWAIT, or a conditional UPDATE), the two accounts (often among the three hottest, so transfers contend) and an amount that may exceed the balance. A lost connection during COMMIT is an unknown outcome: the transfer may or may not have happened.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a transfer re-read its source account after the debit and saw its read minus the amount | `Always` | [Guarantee 3](speedrun-report.md#guarantee-3) | [113](antithesis/driver/tidb_driver/rules_data.py#L113) |
| a pessimistic transfer committed | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [158](antithesis/driver/tidb_driver/rules_data.py#L158) |
| an optimistic transfer committed | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [160](antithesis/driver/tidb_driver/rules_data.py#L160) |
| an optimistic transfer failed at COMMIT with a write conflict | `Sometimes` | — | [163](antithesis/driver/tidb_driver/rules_data.py#L163) |
| a transfer failed with a deadlock or lock wait timeout | `Sometimes` | — | [164](antithesis/driver/tidb_driver/rules_data.py#L164) |
| a SELECT FOR UPDATE NOWAIT found the account locked | `Sometimes` | — | [166](antithesis/driver/tidb_driver/rules_data.py#L166) |
| a transfer was refused for insufficient funds | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [167](antithesis/driver/tidb_driver/rules_data.py#L167) |
| a transfer's COMMIT lost its connection (unknown outcome) | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [168](antithesis/driver/tidb_driver/rules_data.py#L168) |
| a transfer committed with async commit and 1PC off (classic 2PC) | `Sometimes` | — | [171](antithesis/driver/tidb_driver/rules_data.py#L171) |

<a id="bank_audit"></a>
### `bank_audit`

- **Kind:** rule · **Code:** [`rules_data.py` line 174](antithesis/driver/tidb_driver/rules_data.py#L174) · **Weight:** 4 (focused profile: 10) · **Checks:** [Guarantee 3](speedrun-report.md#guarantee-3)

An auditor reads every balance in one snapshot, checks the sum and the signs, and records the result (Guarantee 3: snapshot isolation).

Draws the target and the read style: a plain REPEATABLE-READ transaction, START TRANSACTION WITH CONSISTENT SNAPSHOT, a stale read (AS OF TIMESTAMP a few seconds ago on a statement or a read-only transaction, or tidb_read_staleness), and the replica-read mode (leader, follower, leader-and-follower, closest-replicas). A transactional audit sometimes (`audit.reread`) re-reads one account with a point get and all accounts with a scan, in the same snapshot.

Every transfer moves money between accounts and checks the source balance in its transaction (SELECT ... FOR UPDATE, a conditional UPDATE, or an optimistic read whose conflict is caught at COMMIT), so every snapshot sums to accounts * initial balance and no balance is negative, whatever the transfers with unknown outcomes did. A stale snapshot from before setup inserted the accounts (one INSERT) is empty. An audit that errors is inconclusive.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| every audit snapshot sums to the bank's total | `Always` | [Guarantee 3](speedrun-report.md#guarantee-3) | [270](antithesis/driver/tidb_driver/rules_data.py#L270) |
| no account balance is negative in an audit snapshot | `Always` | [Guarantee 3](speedrun-report.md#guarantee-3) | [272](antithesis/driver/tidb_driver/rules_data.py#L272) |
| a transaction re-read accounts in its snapshot and saw the same balances | `Always` | [Guarantee 3](speedrun-report.md#guarantee-3) | [277](antithesis/driver/tidb_driver/rules_data.py#L277) |
| an audit read its snapshot while transfers were in flight | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [281](antithesis/driver/tidb_driver/rules_data.py#L281) |
| an audit ran while a transfer with an unknown outcome was pending | `Sometimes` | [Guarantee 3](speedrun-report.md#guarantee-3) | [284](antithesis/driver/tidb_driver/rules_data.py#L284) |
| a stale read (AS OF TIMESTAMP) returned the accounts | `Sometimes` | — | [286](antithesis/driver/tidb_driver/rules_data.py#L286) |
| a follower read returned the accounts | `Sometimes` | — | [287](antithesis/driver/tidb_driver/rules_data.py#L287) |
| a stale read was refused | `Sometimes` | — | [288](antithesis/driver/tidb_driver/rules_data.py#L288) |

<a id="kv_write"></a>
### `kv_write`

- **Kind:** rule · **Code:** [`rules_data.py` line 305](antithesis/driver/tidb_driver/rules_data.py#L305) · **Weight:** 8 (focused profile: 10) · **Checks:** [Guarantee 2](speedrun-report.md#guarantee-2)

A service writes unique values to one or more keys and records each write.

Draws the target, the statement (INSERT ... ON DUPLICATE KEY UPDATE, REPLACE, or UPDATE), single-key or a multi-row batch spread over several regions, autocommit or an explicit transaction, and the payload size. Each value comes from a counter, so any later read is attributable to one write. The write is recorded as in flight before it is sent; an acknowledged write becomes the key's acknowledged value, and a lost connection leaves it unknown (it may still land).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a multi-row write spanning several regions was acknowledged | `Sometimes` | — | [397](antithesis/driver/tidb_driver/rules_data.py#L397) |
| a write with a large payload was acknowledged | `Sometimes` | — | [398](antithesis/driver/tidb_driver/rules_data.py#L398) |
| a kv write had an unknown outcome | `Sometimes` | [Guarantee 2](speedrun-report.md#guarantee-2) | [399](antithesis/driver/tidb_driver/rules_data.py#L399) |
| a kv write overlapped another write in flight | `Sometimes` | — | [401](antithesis/driver/tidb_driver/rules_data.py#L401) |

<a id="kv_read"></a>
### `kv_read`

- **Kind:** rule · **Code:** [`rules_data.py` line 404](antithesis/driver/tidb_driver/rules_data.py#L404) · **Weight:** 6 (focused profile: 16) · **Checks:** [Guarantee 2](speedrun-report.md#guarantee-2)

A service reads keys: point get, batch get, secondary-index lookup, range scan or a pushed-down aggregate, and records what it saw.

Draws the target, the read shape, the keys, the replica-read mode and sometimes a stale read. Each statement is its own autocommit transaction, started after the read was marked in the model (`tidb_read_staleness` is reset first, since pooled sessions are shared). A point or batch get is judged against Guarantee 2's write history (`kvhist.py`): each key must read as a write not overwritten before the read started, i.e. the value of the last write acknowledged before the read or of a write sent after it (acknowledged, unknown or in flight); a key whose last acknowledged write was a delete may be absent. Other shapes only label situations.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a read that started after a write was acknowledged returned that write or a later one | `Always` | [Guarantee 2](speedrun-report.md#guarantee-2) | [473](antithesis/driver/tidb_driver/rules_data.py#L473) |
| a read returned a value whose write had an unknown outcome | `Sometimes` | — | [478](antithesis/driver/tidb_driver/rules_data.py#L478) |
| a point get returned the key's last acknowledged value | `Sometimes` | [Guarantee 2](speedrun-report.md#guarantee-2) | [480](antithesis/driver/tidb_driver/rules_data.py#L480) |
| a secondary-index lookup found a row | `Sometimes` | — | [482](antithesis/driver/tidb_driver/rules_data.py#L482) |
| a range scan returned rows from several regions | `Sometimes` (greater than) | — | [484](antithesis/driver/tidb_driver/rules_data.py#L484) |

<a id="kv_delete"></a>
### `kv_delete`

- **Kind:** rule · **Code:** [`rules_data.py` line 487](antithesis/driver/tidb_driver/rules_data.py#L487) · **Weight:** 1.5 · **Checks:** no guarantee (its assertions label situations reached)

A service deletes one key and records it as absent once acknowledged.

The delete is an event in Guarantee 2's write history (value: absent); an error or lost connection leaves it possible.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a delete removed an existing row | `Sometimes` | — | [512](antithesis/driver/tidb_driver/rules_data.py#L512) |

<a id="large_txn"></a>
### `large_txn`

- **Kind:** rule · **Code:** [`rules_data.py` line 515](antithesis/driver/tidb_driver/rules_data.py#L515) · **Weight:** 1 (focused profile: 2) · **Checks:** no guarantee (its assertions label situations reached)

A batch job writes hundreds of rows in one transaction (past async commit's 256-key limit, over many regions, so it takes the classic two-phase commit path), then trims old batches so the table stays small.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a large transaction (over 256 keys) committed | `Sometimes` | — | [551](antithesis/driver/tidb_driver/rules_data.py#L551) |
| a large transaction failed | `Sometimes` | — | [553](antithesis/driver/tidb_driver/rules_data.py#L553) |

<a id="savepoint_txn"></a>
### `savepoint_txn`

- **Kind:** rule · **Code:** [`rules_data.py` line 560](antithesis/driver/tidb_driver/rules_data.py#L560) · **Weight:** 1 · **Checks:** no guarantee (its assertions label situations reached)

A service uses a savepoint: writes a key, sets a savepoint, writes another, rolls back to the savepoint, and commits (only the first write survives).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a transaction rolled back to a savepoint and committed | `Sometimes` | — | [600](antithesis/driver/tidb_driver/rules_data.py#L600) |

<a id="long_txn_begin"></a>
### `long_txn_begin`

- **Kind:** rule · **Code:** [`rules_data.py` line 603](antithesis/driver/tidb_driver/rules_data.py#L603) · **Weight:** 0.7 · **Checks:** no guarantee (its assertions label situations reached)

A slow client opens a pessimistic transaction, locks a few keys of the hot range and keeps it open across later rules (long_txn_finish ends it). Other writers to those keys wait, time out or resolve its locks.

At most two are open at a time; one open longer than 90 s is ended here first.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a long transaction holds locks across rules | `Reachable` | — | [642](antithesis/driver/tidb_driver/rules_data.py#L642) |

<a id="long_txn_finish"></a>
### `long_txn_finish`

- **Kind:** rule · **Code:** [`rules_data.py` line 685](antithesis/driver/tidb_driver/rules_data.py#L685) · **Weight:** 0.7 · **Checks:** no guarantee (its assertions label situations reached)

The slow client ends one of its open transactions: COMMIT (usually) or ROLLBACK.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a long transaction committed after being open over 20 s | `Sometimes` (greater than) | — | [671](antithesis/driver/tidb_driver/rules_data.py#L671) |
| a long transaction could not be ended cleanly | `Sometimes` | — | [673](antithesis/driver/tidb_driver/rules_data.py#L673) |

<a id="prepared_stmt"></a>
### `prepared_stmt`

- **Kind:** rule · **Code:** [`rules_data.py` line 701](antithesis/driver/tidb_driver/rules_data.py#L701) · **Weight:** 2 · **Checks:** no guarantee (its assertions label situations reached)

A service uses server-side prepared statements (PREPARE / EXECUTE / DEALLOCATE), read and write, so the plan cache is used.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| an EXECUTE was served from the plan cache | `Sometimes` | — | [747](antithesis/driver/tidb_driver/rules_data.py#L747) |

<a id="autoid_insert"></a>
### `autoid_insert`

- **Kind:** rule · **Code:** [`rules_data.py` line 750](antithesis/driver/tidb_driver/rules_data.py#L750) · **Weight:** 2 · **Checks:** no guarantee (its assertions label situations reached)

A service inserts rows with AUTO_INCREMENT or AUTO_RANDOM ids through a drawn server, and records the ids each server hands out (each TiDB server caches its own id range).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a server handed out an AUTO_INCREMENT id lower than one another server already had | `Sometimes` | — | [779](antithesis/driver/tidb_driver/rules_data.py#L779) |

<a id="sequence_next"></a>
### `sequence_next`

- **Kind:** rule · **Code:** [`rules_data.py` line 783](antithesis/driver/tidb_driver/rules_data.py#L783) · **Weight:** 0.5 · **Checks:** no guarantee (its assertions label situations reached)

A service takes the next value of a SEQUENCE through a drawn server.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| NEXTVAL returned a value | `Reachable` | — | [794](antithesis/driver/tidb_driver/rules_data.py#L794) |

<a id="fk_ops"></a>
### `fk_ops`

- **Kind:** rule · **Code:** [`rules_data.py` line 800](antithesis/driver/tidb_driver/rules_data.py#L800) · **Weight:** 0.7 · **Checks:** no guarantee (its assertions label situations reached)

A service writes parent and child rows linked by a foreign key with ON DELETE CASCADE: insert a parent, insert a child (sometimes of a missing parent), or delete a parent.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a child insert was refused by the foreign key | `Sometimes` | — | [827](antithesis/driver/tidb_driver/rules_data.py#L827) |
| deleting a parent cascaded to its children | `Sometimes` | — | [828](antithesis/driver/tidb_driver/rules_data.py#L828) |

<a id="ttl_insert"></a>
### `ttl_insert`

- **Kind:** rule · **Code:** [`rules_data.py` line 831](antithesis/driver/tidb_driver/rules_data.py#L831) · **Weight:** 0.5 · **Checks:** no guarantee (its assertions label situations reached)

A service inserts events into a TTL table (rows expire one minute after created_at; a background TTL job deletes them every minute) and counts what is left.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| the TTL job had deleted expired rows | `Sometimes` | — | [853](antithesis/driver/tidb_driver/rules_data.py#L853) |

<a id="bkdb_write"></a>
### `bkdb_write`

- **Kind:** rule · **Code:** [`rules_data.py` line 856](antithesis/driver/tidb_driver/rules_data.py#L856) · **Weight:** 1 · **Checks:** no guarantee (its assertions label situations reached)

A service writes to the bkdb database, the one operators back up and restore, so each backup captures different contents.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a write to bkdb was refused while it was being restored | `Sometimes` | — | [877](antithesis/driver/tidb_driver/rules_data.py#L877) |

## Security rules (Guarantee 1)

<a id="sec_create_user"></a>
### `sec_create_user`

- **Kind:** rule · **Code:** [`rules_sec.py` line 70](antithesis/driver/tidb_driver/rules_sec.py#L70) · **Weight:** 2 (focused profile: 0.5) · **Checks:** no guarantee (its assertions label situations reached)

An administrator creates a workload user (sometimes with ACCOUNT LOCK).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a workload user was created | `Sometimes` | — | [92](antithesis/driver/tidb_driver/rules_sec.py#L92) |

<a id="sec_drop_user"></a>
### `sec_drop_user`

- **Kind:** rule · **Code:** [`rules_sec.py` line 95](antithesis/driver/tidb_driver/rules_sec.py#L95) · **Weight:** 1 (focused profile: 0.3) · **Checks:** no guarantee (its assertions label situations reached)

An administrator drops a workload user. Its open sessions are not killed (TiDB doesn't), and the driver keeps them, so later statements on them are tried.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a workload user with privileges was dropped | `Sometimes` | — | [115](antithesis/driver/tidb_driver/rules_sec.py#L115) |

<a id="sec_alter_user"></a>
### `sec_alter_user`

- **Kind:** rule · **Code:** [`rules_sec.py` line 118](antithesis/driver/tidb_driver/rules_sec.py#L118) · **Weight:** 1 (focused profile: 0.3) · **Checks:** no guarantee (its assertions label situations reached)

An administrator changes a user's password, or locks or unlocks the account.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a user's password was changed | `Sometimes` | — | [146](antithesis/driver/tidb_driver/rules_sec.py#L146) |
| an account was locked | `Sometimes` | — | [147](antithesis/driver/tidb_driver/rules_sec.py#L147) |

<a id="sec_rename_user"></a>
### `sec_rename_user`

- **Kind:** rule · **Code:** [`rules_sec.py` line 150](antithesis/driver/tidb_driver/rules_sec.py#L150) · **Weight:** 0.4 (focused profile: 0.1) · **Checks:** no guarantee (its assertions label situations reached)

An administrator renames a workload user to a free workload-user name.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a user was renamed | `Sometimes` | — | [174](antithesis/driver/tidb_driver/rules_sec.py#L174) |

<a id="sec_grant"></a>
### `sec_grant`

- **Kind:** rule · **Code:** [`rules_sec.py` line 187](antithesis/driver/tidb_driver/rules_sec.py#L187) · **Weight:** 4 (focused profile: 1) · **Checks:** no guarantee (its assertions label situations reached)

An administrator grants a privilege on secdb to a user, at the global (*.*), database (secdb.*) or table (secdb.data) level, sometimes WITH GRANT OPTION, through a drawn server.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a GRANT succeeded on one TiDB server, chosen directly | `Sometimes` | — | [208](antithesis/driver/tidb_driver/rules_sec.py#L208) |

<a id="sec_revoke"></a>
### `sec_revoke`

- **Kind:** rule · **Code:** [`rules_sec.py` line 212](antithesis/driver/tidb_driver/rules_sec.py#L212) · **Weight:** 4 (focused profile: 1) · **Checks:** no guarantee (its assertions label situations reached)

An administrator revokes a privilege the model says the user has (or, sometimes, all of them), through a drawn server.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a REVOKE of a held privilege succeeded | `Sometimes` | — | [246](antithesis/driver/tidb_driver/rules_sec.py#L246) |
| REVOKE ALL PRIVILEGES succeeded | `Sometimes` | — | [247](antithesis/driver/tidb_driver/rules_sec.py#L247) |

<a id="sec_role"></a>
### `sec_role`

- **Kind:** rule · **Code:** [`rules_sec.py` line 250](antithesis/driver/tidb_driver/rules_sec.py#L250) · **Weight:** 2 (focused profile: 0.5) · **Checks:** no guarantee (its assertions label situations reached)

An administrator manages roles: create a role, grant a privilege to it, grant it to a user, set it as the user's default role, revoke it, or drop it.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a role was granted to a user and made a default role | `Sometimes` | — | [312](antithesis/driver/tidb_driver/rules_sec.py#L312) |
| a role held by a user was dropped | `Sometimes` | — | [313](antithesis/driver/tidb_driver/rules_sec.py#L313) |

<a id="sec_access"></a>
### `sec_access`

- **Kind:** rule · **Code:** [`rules_sec.py` line 326](antithesis/driver/tidb_driver/rules_sec.py#L326) · **Weight:** 7 (focused profile: 2) · **Checks:** [Guarantee 1](speedrun-report.md#guarantee-1)

A workload user runs a statement that needs one privilege (SELECT, INSERT, UPDATE, DELETE, CREATE or DROP on secdb), on a drawn server, by a fresh login or on an existing session, sometimes after SET ROLE ALL, and records whether it was allowed or denied next to what the model expects. Guarantee 1 is judged here.

A SELECT is drawn from forms that read a column, or (probability `sec.select_no_columns`) from forms that read none (`COUNT(*)`, `SELECT 1`), which are judged under their own message. The user and privilege are drawn at random or (probability `sec.probe_revoked`) from the pairs whose privilege the model holds as revoked. The session reports its TiDB server (`SELECT @@hostname`) before the statement. Guarantee 1's model (privcheck.py) then says whether the statement must be refused: the privilege is absent at every level and through every role, at least one of those removals was an acknowledged revocation, and the session logged in after each removal had reached its server (0 s on the server that ran it, 10 s on any other). A refused login counts as refused; an error that is not an access denial (timeout, region unavailable) is inconclusive and not judged. A fresh login by a user whose DROP USER had reached the server must be refused.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a SELECT that reads no column, needing a revoked privilege, was refused | `Always` | [Guarantee 1](speedrun-report.md#guarantee-1) | [440](antithesis/driver/tidb_driver/rules_sec.py#L440) |
| a statement needing a revoked privilege was refused | `Always` | [Guarantee 1](speedrun-report.md#guarantee-1) | [442](antithesis/driver/tidb_driver/rules_sec.py#L442) |
| a dropped user's new login was refused | `Always` | [Guarantee 1](speedrun-report.md#guarantee-1) | [446](antithesis/driver/tidb_driver/rules_sec.py#L446) |
| a revoked privilege was checked on a different TiDB server within 10 s of the REVOKE | `Sometimes` | [Guarantee 1](speedrun-report.md#guarantee-1) | [454](antithesis/driver/tidb_driver/rules_sec.py#L454) |
| a statement was denied on a server other than the one that ran the REVOKE | `Sometimes` | [Guarantee 1](speedrun-report.md#guarantee-1) | [468](antithesis/driver/tidb_driver/rules_sec.py#L468) |
| a statement was allowed on a server other than the one that ran the GRANT | `Sometimes` | — | [471](antithesis/driver/tidb_driver/rules_sec.py#L471) |
| an existing session of a dropped user was refused | `Sometimes` | — | [474](antithesis/driver/tidb_driver/rules_sec.py#L474) |
| a login was refused for a dropped or locked user | `Sometimes` | [Guarantee 1](speedrun-report.md#guarantee-1) | [476](antithesis/driver/tidb_driver/rules_sec.py#L476) |
| a statement was allowed through a role | `Sometimes` | — | [478](antithesis/driver/tidb_driver/rules_sec.py#L478) |
| a workload user's statement was allowed | `Sometimes` | — | [479](antithesis/driver/tidb_driver/rules_sec.py#L479) |
| a workload user's statement was denied | `Sometimes` | — | [480](antithesis/driver/tidb_driver/rules_sec.py#L480) |

<a id="sec_show_grants"></a>
### `sec_show_grants`

- **Kind:** rule · **Code:** [`rules_sec.py` line 483](antithesis/driver/tidb_driver/rules_sec.py#L483) · **Weight:** 0.7 · **Checks:** no guarantee (its assertions label situations reached)

An administrator lists a user's grants on a drawn server.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| SHOW GRANTS listed a workload user's grants | `Reachable` | — | [495](antithesis/driver/tidb_driver/rules_sec.py#L495) |

<a id="sec_flush"></a>
### `sec_flush`

- **Kind:** rule · **Code:** [`rules_sec.py` line 501](antithesis/driver/tidb_driver/rules_sec.py#L501) · **Weight:** 0.3 · **Checks:** no guarantee (its assertions label situations reached)

An administrator runs FLUSH PRIVILEGES on a drawn server (a full privilege reload).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| FLUSH PRIVILEGES ran | `Reachable` | — | [511](antithesis/driver/tidb_driver/rules_sec.py#L511) |

## Schema-change rules

<a id="ddl_create_table"></a>
### `ddl_create_table`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 45](antithesis/driver/tidb_driver/rules_ddl.py#L45) · **Weight:** 1 (focused profile: 0.3) · **Checks:** no guarantee (its assertions label situations reached)

A developer creates a table: plain, or partitioned by RANGE, HASH or LIST, with a clustered or non-clustered primary key.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a partitioned table was created | `Sometimes` | — | [80](antithesis/driver/tidb_driver/rules_ddl.py#L80) |

<a id="ddl_drop_table"></a>
### `ddl_drop_table`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 83](antithesis/driver/tidb_driver/rules_ddl.py#L83) · **Weight:** 0.5 (focused profile: 0.1) · **Checks:** no guarantee (its assertions label situations reached)

A developer drops a table (it can be recovered within the GC life time).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a table holding rows was dropped | `Sometimes` | — | [104](antithesis/driver/tidb_driver/rules_ddl.py#L104) |

<a id="ddl_recover"></a>
### `ddl_recover`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 107](antithesis/driver/tidb_driver/rules_ddl.py#L107) · **Weight:** 0.3 (focused profile: 0.1) · **Checks:** no guarantee (its assertions label situations reached)

A developer recovers a recently dropped table with RECOVER TABLE (or FLASHBACK TABLE).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a dropped table was recovered | `Sometimes` | — | [126](antithesis/driver/tidb_driver/rules_ddl.py#L126) |

<a id="ddl_index"></a>
### `ddl_index`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 129](antithesis/driver/tidb_driver/rules_ddl.py#L129) · **Weight:** 1.5 · **Checks:** no guarantee (its assertions label situations reached)

A developer adds or drops a secondary index (unique or not) while DML runs on the table. ADD INDEX backfills (online reorg).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| an index was added to a table holding rows | `Sometimes` | — | [159](antithesis/driver/tidb_driver/rules_ddl.py#L159) |
| an index was dropped | `Sometimes` | — | [160](antithesis/driver/tidb_driver/rules_ddl.py#L160) |

<a id="ddl_column"></a>
### `ddl_column`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 163](antithesis/driver/tidb_driver/rules_ddl.py#L163) · **Weight:** 1.2 (focused profile: 0.3) · **Checks:** no guarantee (its assertions label situations reached)

A developer adds or drops a column, or changes column a between INT and BIGINT (widening is a metadata change; narrowing needs a reorg that checks every row).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a column type change that needs a data reorg succeeded | `Sometimes` | — | [203](antithesis/driver/tidb_driver/rules_ddl.py#L203) |
| a column was added | `Sometimes` | — | [204](antithesis/driver/tidb_driver/rules_ddl.py#L204) |

<a id="ddl_partition"></a>
### `ddl_partition`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 207](antithesis/driver/tidb_driver/rules_ddl.py#L207) · **Weight:** 0.8 (focused profile: 0.2) · **Checks:** no guarantee (its assertions label situations reached)

A developer maintains a RANGE-partitioned table: add the next partition, drop the oldest, truncate one, or reorganize the last two into one.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a partition was reorganized | `Sometimes` | — | [254](antithesis/driver/tidb_driver/rules_ddl.py#L254) |
| a partition holding rows was dropped or truncated | `Sometimes` | — | [255](antithesis/driver/tidb_driver/rules_ddl.py#L255) |

<a id="ddl_misc"></a>
### `ddl_misc`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 258](antithesis/driver/tidb_driver/rules_ddl.py#L258) · **Weight:** 0.6 (focused profile: 0.2) · **Checks:** no guarantee (its assertions label situations reached)

A developer truncates a table, replaces a view over it, or creates and drops a scratch database.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a misc DDL statement succeeded | `Reachable` | — | [286](antithesis/driver/tidb_driver/rules_ddl.py#L286) |

<a id="ddl_dml"></a>
### `ddl_dml`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 289](antithesis/driver/tidb_driver/rules_ddl.py#L289) · **Weight:** 4 (focused profile: 1) · **Checks:** no guarantee (its assertions label situations reached)

A service writes and reads the ddl tables while their schema changes: insert or upsert rows (ids within the partition ranges, sometimes past them), update, delete, or read through an index.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| DML hit a schema-changed error during concurrent DDL | `Sometimes` | — | [333](antithesis/driver/tidb_driver/rules_ddl.py#L333) |
| DML succeeded while a DDL job was running | `Sometimes` | — | [334](antithesis/driver/tidb_driver/rules_ddl.py#L334) |
| an insert fell outside every RANGE partition | `Sometimes` | — | [335](antithesis/driver/tidb_driver/rules_ddl.py#L335) |

<a id="ddl_admin"></a>
### `ddl_admin`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 338](antithesis/driver/tidb_driver/rules_ddl.py#L338) · **Weight:** 0.6 · **Checks:** no guarantee (its assertions label situations reached)

An operator looks at the DDL job queue (ADMIN SHOW DDL JOBS), sometimes cancels a running job (ADMIN CANCEL DDL JOBS), or checks a table's data and indexes agree (ADMIN CHECK TABLE).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a running DDL job was cancelled | `Sometimes` | — | [370](antithesis/driver/tidb_driver/rules_ddl.py#L370) |
| ADMIN CHECK TABLE passed on a table with indexes | `Sometimes` | — | [371](antithesis/driver/tidb_driver/rules_ddl.py#L371) |

<a id="analyze"></a>
### `analyze`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 374](antithesis/driver/tidb_driver/rules_ddl.py#L374) · **Weight:** 0.3 · **Checks:** no guarantee (its assertions label situations reached)

An operator refreshes statistics with ANALYZE TABLE.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| ANALYZE TABLE completed | `Reachable` | — | [391](antithesis/driver/tidb_driver/rules_ddl.py#L391) |

<a id="split_table"></a>
### `split_table`

- **Kind:** rule · **Code:** [`rules_ddl.py` line 397](antithesis/driver/tidb_driver/rules_ddl.py#L397) · **Weight:** 0.4 · **Checks:** no guarantee (its assertions label situations reached)

An operator pre-splits a table's key range into regions (SPLIT TABLE ... BY / REGIONS).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| SPLIT TABLE created new regions | `Sometimes` | — | [429](antithesis/driver/tidb_driver/rules_ddl.py#L429) |

## Operator rules

<a id="log_backup"></a>
### `log_backup`

- **Kind:** rule · **Code:** [`rules_ops.py` line 27](antithesis/driver/tidb_driver/rules_ops.py#L27) · **Weight:** 0.5 (focused profile: 2; backup-path profile: 1) · **Checks:** no guarantee (its assertions label situations reached)

The operator manages the log backup (PITR) task with br: pause and resume it, check its status, or (rarely) stop it and later start a new one, writing to the NFS backup export.

Runs on a background thread (br may block while NFS or PD is unreachable); one br log command at a time.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| log backup was paused and then resumed | `Sometimes` | — | [65](antithesis/driver/tidb_driver/rules_ops.py#L65) |
| a stopped log backup was started again | `Sometimes` | — | [66](antithesis/driver/tidb_driver/rules_ops.py#L66) |
| a br log command failed | `Sometimes` | — | [67](antithesis/driver/tidb_driver/rules_ops.py#L67) |

<a id="full_backup"></a>
### `full_backup`

- **Kind:** rule · **Code:** [`rules_ops.py` line 131](antithesis/driver/tidb_driver/rules_ops.py#L131) · **Weight:** 0.4 (backup-path profile: 4) · **Checks:** [Guarantee 4](speedrun-report.md#guarantee-4) (lead-ups of the backup release check)

The operator takes a full backup to the NFS backup export, with SQL (BACKUP DATABASE ... TO 'local:///mnt/backup/full/<n>' on a drawn TiDB server) or with the br CLI; it backs up bkdb and the bulk data in bkbulk (sometimes with kv and bank too). Sometimes (`backup.cancel`, probability 0.2; 0.5 in the backup-path profile) the operator cancels it after a drawn delay (1 to 30 s): KILL QUERY or KILL TIDB <connection id> from a second session on the same TiDB server (cancelled on the TiDB side), or Ctrl-C (SIGINT) to br, then kill -9 if br is still there 60 s later. Cancelled and failed backups are deleted; of the completed ones the last three are kept. No backup starts while the backup release check runs.

Paced by the `full_backup` cooldown (120 s; 20 s in the backup-path profile), on a background thread. Just before the backup it samples every TiKV's backup memory; the first such sample since the last backup release check is that check's pre-backup reference. When it cancels, it samples again right after the cancellation, to tell whether TiKV's backup threads were working at that moment. Each cancellation sent, with its server and time, is recorded for the backup release check and in `driver-ops.jsonl` (op `backup_cancel`).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a full backup to the NFS backup export completed | `Sometimes` | — | [263](antithesis/driver/tidb_driver/rules_ops.py#L263) |
| a full backup failed | `Sometimes` | — | [264](antithesis/driver/tidb_driver/rules_ops.py#L264) |
| a SQL BACKUP was cancelled mid-flight with KILL | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [266](antithesis/driver/tidb_driver/rules_ops.py#L266) |
| a br backup was cancelled mid-flight with SIGINT | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [268](antithesis/driver/tidb_driver/rules_ops.py#L268) |
| TiKV backup threads were working when a backup was cancelled | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [271](antithesis/driver/tidb_driver/rules_ops.py#L271) |
| TiKV backup memory rose during a backup | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [273](antithesis/driver/tidb_driver/rules_ops.py#L273) |

<a id="restore_backup"></a>
### `restore_backup`

- **Kind:** rule · **Code:** [`rules_ops.py` line 284](antithesis/driver/tidb_driver/rules_ops.py#L284) · **Weight:** 0.3 · **Checks:** no guarantee (its assertions label situations reached)

The operator restores the bkdb database from its latest full backup: DROP DATABASE bkdb, then RESTORE DATABASE bkdb FROM the backup, on a drawn TiDB server.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| bkdb was restored from a full backup | `Sometimes` | — | [334](antithesis/driver/tidb_driver/rules_ops.py#L334) |
| a restore failed | `Sometimes` | — | [335](antithesis/driver/tidb_driver/rules_ops.py#L335) |

<a id="pd_scheduler"></a>
### `pd_scheduler`

- **Kind:** rule · **Code:** [`rules_ops.py` line 347](antithesis/driver/tidb_driver/rules_ops.py#L347) · **Weight:** 0.6 · **Checks:** no guarantee (its assertions label situations reached)

The operator changes PD scheduling with the HTTP API pd-ctl wraps: drain leaders off a store before maintenance (evict-leader-scheduler) and undo it, add or remove the shuffle schedulers, or pause a balance scheduler for a while.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| an evict-leader scheduler was added for a store | `Sometimes` | — | [398](antithesis/driver/tidb_driver/rules_ops.py#L398) |
| a scheduler the operator added was removed | `Sometimes` | — | [399](antithesis/driver/tidb_driver/rules_ops.py#L399) |
| a balance scheduler was paused | `Sometimes` | — | [400](antithesis/driver/tidb_driver/rules_ops.py#L400) |

<a id="pd_config"></a>
### `pd_config`

- **Kind:** rule · **Code:** [`rules_ops.py` line 407](antithesis/driver/tidb_driver/rules_ops.py#L407) · **Weight:** 0.4 · **Checks:** no guarantee (its assertions label situations reached)

The operator changes PD schedule limits (leader/region schedule limits, merge thresholds; merge disabled with 0) and later sets them back to the tuned values.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| PD's schedule config was changed and later restored | `Sometimes` | — | [431](antithesis/driver/tidb_driver/rules_ops.py#L431) |

<a id="pd_operator"></a>
### `pd_operator`

- **Kind:** rule · **Code:** [`rules_ops.py` line 434](antithesis/driver/tidb_driver/rules_ops.py#L434) · **Weight:** 0.8 · **Checks:** no guarantee (its assertions label situations reached)

The operator moves regions by hand: transfer a region's leader to another of its peers, scatter it, split it, or merge two adjacent regions. Regions come from SHOW TABLE ... REGIONS for kv.kv or bank.accounts.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| PD accepted a transfer-leader operator | `Sometimes` | — | [480](antithesis/driver/tidb_driver/rules_ops.py#L480) |
| PD accepted a split-region or merge-region operator | `Sometimes` | — | [482](antithesis/driver/tidb_driver/rules_ops.py#L482) |

<a id="pd_leader"></a>
### `pd_leader`

- **Kind:** rule · **Code:** [`rules_ops.py` line 485](antithesis/driver/tidb_driver/rules_ops.py#L485) · **Weight:** 0.3 · **Checks:** no guarantee (its assertions label situations reached)

The operator moves PD leadership: the leader resigns, or leadership is transferred to a named member (pd-ctl member leader resign / transfer).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| PD leadership was handed over by the operator | `Sometimes` | — | [506](antithesis/driver/tidb_driver/rules_ops.py#L506) |

<a id="tikv_config"></a>
### `tikv_config`

- **Kind:** rule · **Code:** [`rules_ops.py` line 517](antithesis/driver/tidb_driver/rules_ops.py#L517) · **Weight:** 0.4 · **Checks:** no guarantee (its assertions label situations reached)

The operator changes TiKV configuration online (SET CONFIG tikv ...) and later sets it back to the tuned value.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a TiKV setting was changed online | `Sometimes` | — | [550](antithesis/driver/tidb_driver/rules_ops.py#L550) |

<a id="tidb_restart"></a>
### `tidb_restart`

- **Kind:** rule · **Code:** [`rules_ops.py` line 553](antithesis/driver/tidb_driver/rules_ops.py#L553) · **Weight:** 0.15 · **Checks:** no guarantee (its assertions label situations reached)

The operator restarts one TiDB server (rolling-restart style): SHUTDOWN on that server, after checking the other two answer. Its supervisor brings it back 15 s later; HAProxy routes around it meanwhile.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| a TiDB server accepted SHUTDOWN for a rolling restart | `Sometimes` | — | [596](antithesis/driver/tidb_driver/rules_ops.py#L596) |

<a id="gc_lifetime"></a>
### `gc_lifetime`

- **Kind:** rule · **Code:** [`rules_ops.py` line 599](antithesis/driver/tidb_driver/rules_ops.py#L599) · **Weight:** 0.2 · **Checks:** no guarantee (its assertions label situations reached)

The operator changes the MVCC GC life time (tidb_gc_life_time 10m or 20m).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| tidb_gc_life_time was changed | `Reachable` | — | [613](antithesis/driver/tidb_driver/rules_ops.py#L613) |

<a id="kill_session"></a>
### `kill_session`

- **Kind:** rule · **Code:** [`rules_ops.py` line 619](antithesis/driver/tidb_driver/rules_ops.py#L619) · **Weight:** 0.4 · **Checks:** no guarantee (its assertions label situations reached)

The operator kills a workload session (KILL QUERY or KILL CONNECTION) found in the cluster-wide process list, through any server (global kill).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| KILL of a session on another TiDB server succeeded | `Sometimes` | — | [648](antithesis/driver/tidb_driver/rules_ops.py#L648) |

<a id="cluster_status"></a>
### `cluster_status`

- **Kind:** rule · **Code:** [`rules_ops.py` line 651](antithesis/driver/tidb_driver/rules_ops.py#L651) · **Weight:** 0.5 · **Checks:** no guarantee (its assertions label situations reached)

The operator looks at cluster health: INFORMATION_SCHEMA.CLUSTER_INFO and TIKV_STORE_STATUS through SQL, or PD's /stores and /members.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| PD reported a TiKV store that was not Up | `Sometimes` | — | [682](antithesis/driver/tidb_driver/rules_ops.py#L682) |
| a TiKV store held no region leaders | `Sometimes` | — | [683](antithesis/driver/tidb_driver/rules_ops.py#L683) |

## Invariants (quiescent checks)

<a id="recovery_check"></a>
### `recovery_check`

- **Kind:** invariant, run with faults paused, paced by the `recovery_check` cooldown (180 s; 60 s in the focused profile) · **Code:** [`recovery.py` line 70](antithesis/driver/tidb_driver/recovery.py#L70) · **Checks:** [Guarantee 4](speedrun-report.md#guarantee-4)

Guarantee 4: once faults stop, a small read-write transaction sent through HAProxy commits again within 300 s.

Runs as a sampled invariant with hegel's pause-faults flag, at most once per `cooldowns.recovery_check` seconds (a sampled run inside the cooldown returns at once). It repeats for as long as the timeline runs, so the last one falls near the end of a long run. From the moment faults stop it retries, about once a second, one small transaction through HAProxy (`linkedin-tidb-haproxy:4000`) on a fresh connection: BEGIN; INSERT a row with a never-reused id into `probe.recovery`; SELECT it back; COMMIT. Each statement has a 10 s client-side connect/read/write timeout, so a statement stuck in TiDB's own backoff doesn't stop the loop. It stops at the first acknowledged COMMIT or once 300 s have passed since faults stopped. A timeout or lost connection counts as "not committed yet": that attempt may or may not have taken effect, which the check doesn't need to know, since every attempt writes its own id and the guarantee is about a later attempt being acknowledged. It does not wait for every server to be back before the window starts, and doesn't require it after: a cluster that can't commit through HAProxy because a server stayed down fails. PD's per-store state at the start and end is recorded in the details and the op log.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| transaction commits within 300 s after faults stop | `Always` | [Guarantee 4](speedrun-report.md#guarantee-4) | [185](antithesis/driver/tidb_driver/recovery.py#L185) |
| recovery check needed more than one attempt | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [186](antithesis/driver/tidb_driver/recovery.py#L186) |
| recovery check started while a TiKV node was unreachable or busy | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [192](antithesis/driver/tidb_driver/recovery.py#L192) |

<a id="durability_check"></a>
### `durability_check`

- **Kind:** invariant, run with faults paused, paced by the `durability_check` cooldown (240 s) · **Code:** [`durability.py` line 56](antithesis/driver/tidb_driver/durability.py#L56) · **Checks:** [Guarantee 2](speedrun-report.md#guarantee-2)

Guarantee 2: once faults stop, every key of the kv table reads back, through every TiDB server and through HAProxy, at its last acknowledged value or a later one.

Runs as a sampled invariant with hegel's pause-faults flag, at most once per `cooldowns.durability_check` seconds (a sampled run inside the cooldown returns at once), for as long as the timeline runs. From the moment faults stop it reads the whole table (`SELECT k, v FROM kv.kv` inside `BEGIN` ... `COMMIT`, with `@@tidb_current_ts` as the read timestamp) on a fresh connection to each of `linkedin-tidb-tidb1..3:4000` and `linkedin-tidb-haproxy:4000`. A server whose read fails or times out (15 s client-side) is retried in the next round, about once a second, until 300 s have passed since faults stopped; one that never serves is skipped and named in the details (the cluster may still be recovering; Guarantee 4 covers availability). Each served read is judged key by key, for every key the model has seen written and every row returned, against the write history: the value (or absence, after an acknowledged delete) of a write acknowledged before the read started and not overwritten since, or of any write sent after it, acknowledged, unknown (lost connection, timeout, error) or in flight. A write with an unknown outcome is allowed both ways. Values are unique per write (the model's `next_value` counter), so each value read names one write. PD's per-store state and start time (`/pd/api/v1/stores`) at the start tell whether a TiKV store was not `Up` or had restarted since the last check.

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| every acknowledged write reads back at its last acknowledged value or a later one | `Always` | [Guarantee 2](speedrun-report.md#guarantee-2) | [182](antithesis/driver/tidb_driver/durability.py#L182) |
| durability check read back keys after a TiKV node had been restarted | `Sometimes` | [Guarantee 2](speedrun-report.md#guarantee-2) | [195](antithesis/driver/tidb_driver/durability.py#L195) |
| durability check ran while a TiKV store was not Up | `Sometimes` | [Guarantee 2](speedrun-report.md#guarantee-2) | [198](antithesis/driver/tidb_driver/durability.py#L198) |

<a id="backup_release_check"></a>
### `backup_release_check`

- **Kind:** invariant, run with faults paused, paced by the `backup_release_check` cooldown (600 s; 240 s in the backup-path profile), and run only if a full backup started since the last one · **Code:** [`backup_release.py` line 184](antithesis/driver/tidb_driver/backup_release.py#L184) · **Checks:** [Guarantee 4](speedrun-report.md#guarantee-4)

Guarantee 4 (backup path): once faults stop and running backups are cancelled, each TiKV's backup work (full and log backup) ends and its backup memory returns to its calm level within 300 s, the operator can still control log backup with br within 300 s, and a new full backup to the NFS export then completes (within 600 s of faults stopping).

Runs as a sampled invariant with hegel's pause-faults flag, at most once per `cooldowns.backup_release_check` seconds, and only if a full backup started since the last check (a sampled run otherwise returns at once). While it runs, `full_backup` starts no new backup and `log_backup` runs no br command. From the moment faults stop: (1) every full backup the driver still has running is cancelled the way the operator cancels it (KILL QUERY on its TiDB server, or SIGINT to br); (2) meanwhile, on another thread, the operator checks log backup with br: `br log status`, then, if it shows the task running (NORMAL), `br log pause` and `br log resume` (if PAUSE: resume, then pause; stopped or anything else: status only), each retried until it succeeds or 300 s have passed since faults stopped; (3) every 2 s it scrapes all six TiKVs' status ports (`http://<tikv>:20180/metrics`), until for two scrapes in a row every TiKV answers and its full-backup threads (`bkwkr*`, `backup-io`; jemalloc's per-thread allocated minus freed bytes) hold at most 1 MiB more than its pre-backup reference, and every TiKV's log backup memory (`tikv_log_backup_temp_file_memory_usage` plus `tikv_log_backup_heap_memory`) has been within 32 MiB of its setup baseline at least once since faults stopped, or until 300 s have passed; (4) it takes a new full backup of bkdb and bkbulk with SQL BACKUP through HAProxy to `local:///mnt/backup/full/check-<n>`, retrying every 5 s, until one succeeds or 600 s have passed since faults stopped; the check's backup is deleted afterwards. The pre-backup reference is the sample `full_backup` took just before the first backup since the previous check (a TiKV that restarted since then, whose counters start again from zero, is compared with its setup baseline instead). Per-TiKV samples (held memory, backup I/O threads, log backup memory, RSS, threads in D state) at the start and end, and whether each TiKV's status port answered (a TiKV stuck in NFS I/O still answers; a stopped container doesn't), are in the details and in `driver-ops.jsonl` (op `backup_release_check`). Property: [cancelled-backup-releases-tikv](antithesis/scratchbook/properties/cancelled-backup-releases-tikv.md).

| Assertion | Type | Guarantee | Line |
|---|---|---|---|
| TiKV backup work ends and its memory is released within 300 s after faults stop | `Always` | [Guarantee 4](speedrun-report.md#guarantee-4) | [361](antithesis/driver/tidb_driver/backup_release.py#L361) |
| br log status and pause/resume complete within 300 s after faults stop | `Always` | [Guarantee 4](speedrun-report.md#guarantee-4) | [373](antithesis/driver/tidb_driver/backup_release.py#L373) |
| a new full backup to the NFS export completes within 600 s after faults stop | `Always` | [Guarantee 4](speedrun-report.md#guarantee-4) | [409](antithesis/driver/tidb_driver/backup_release.py#L409) |
| the backup release check ran after a cancelled backup | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [363](antithesis/driver/tidb_driver/backup_release.py#L363) |
| backup release check found TiKV backup work still in progress after faults stopped | `Sometimes` | [Guarantee 4](speedrun-report.md#guarantee-4) | [366](antithesis/driver/tidb_driver/backup_release.py#L366) |

# Mapped assertions, by guarantee

The table below is generated by `tests_doc.py` from [assertion-map.json](antithesis/scratchbook/assertion-map.json). The script can't see rules registered in a loop, so it lists every mapped assertion here, including those already shown under their rules above.

| Assertion | Type | Role | Guarantee | Where |
|---|---|---|---|---|
| a SELECT that reads no column, needing a revoked privilege, was refused | `always` | check | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 440](antithesis/driver/tidb_driver/rules_sec.py#L440) |
| a dropped user's new login was refused | `always` | check | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 446](antithesis/driver/tidb_driver/rules_sec.py#L446) |
| a login was refused for a dropped or locked user | `sometimes` | lead-up | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 476](antithesis/driver/tidb_driver/rules_sec.py#L476) |
| a revoked privilege was checked on a different TiDB server within 10 s of the REVOKE | `sometimes` | lead-up | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 454](antithesis/driver/tidb_driver/rules_sec.py#L454) |
| a statement needing a revoked privilege was refused | `always` | check | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 442](antithesis/driver/tidb_driver/rules_sec.py#L442) |
| a statement was denied on a server other than the one that ran the REVOKE | `sometimes` | lead-up | [Guarantee 1](speedrun-report.md#guarantee-1) | [rules_sec.py line 468](antithesis/driver/tidb_driver/rules_sec.py#L468) |
| a kv write had an unknown outcome | `sometimes` | lead-up | [Guarantee 2](speedrun-report.md#guarantee-2) | [rules_data.py line 399](antithesis/driver/tidb_driver/rules_data.py#L399) |
| a point get returned the key's last acknowledged value | `sometimes` | lead-up | [Guarantee 2](speedrun-report.md#guarantee-2) | [rules_data.py line 480](antithesis/driver/tidb_driver/rules_data.py#L480) |
| a read that started after a write was acknowledged returned that write or a later one | `always` | check | [Guarantee 2](speedrun-report.md#guarantee-2) | [rules_data.py line 473](antithesis/driver/tidb_driver/rules_data.py#L473) |
| durability check ran while a TiKV store was not Up | `sometimes` | lead-up | [Guarantee 2](speedrun-report.md#guarantee-2) | [durability.py line 198](antithesis/driver/tidb_driver/durability.py#L198) |
| durability check read back keys after a TiKV node had been restarted | `sometimes` | lead-up | [Guarantee 2](speedrun-report.md#guarantee-2) | [durability.py line 195](antithesis/driver/tidb_driver/durability.py#L195) |
| every acknowledged write reads back at its last acknowledged value or a later one | `always` | check | [Guarantee 2](speedrun-report.md#guarantee-2) | [durability.py line 182](antithesis/driver/tidb_driver/durability.py#L182) |
| a pessimistic transfer committed | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 158](antithesis/driver/tidb_driver/rules_data.py#L158) |
| a transaction re-read accounts in its snapshot and saw the same balances | `always` | check | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 277](antithesis/driver/tidb_driver/rules_data.py#L277) |
| a transfer re-read its source account after the debit and saw its read minus the amount | `always` | check | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 113](antithesis/driver/tidb_driver/rules_data.py#L113) |
| a transfer was refused for insufficient funds | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 167](antithesis/driver/tidb_driver/rules_data.py#L167) |
| a transfer's COMMIT lost its connection (unknown outcome) | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 168](antithesis/driver/tidb_driver/rules_data.py#L168) |
| an audit ran while a transfer with an unknown outcome was pending | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 284](antithesis/driver/tidb_driver/rules_data.py#L284) |
| an audit read its snapshot while transfers were in flight | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 281](antithesis/driver/tidb_driver/rules_data.py#L281) |
| an optimistic transfer committed | `sometimes` | lead-up | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 160](antithesis/driver/tidb_driver/rules_data.py#L160) |
| every audit snapshot sums to the bank's total | `always` | check | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 270](antithesis/driver/tidb_driver/rules_data.py#L270) |
| no account balance is negative in an audit snapshot | `always` | check | [Guarantee 3](speedrun-report.md#guarantee-3) | [rules_data.py line 272](antithesis/driver/tidb_driver/rules_data.py#L272) |
| TiKV backup memory rose during a backup | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [rules_ops.py line 273](antithesis/driver/tidb_driver/rules_ops.py#L273) |
| TiKV backup threads were working when a backup was cancelled | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [rules_ops.py line 271](antithesis/driver/tidb_driver/rules_ops.py#L271) |
| TiKV backup work ends and its memory is released within 300 s after faults stop | `always` | check | [Guarantee 4](speedrun-report.md#guarantee-4) | [backup_release.py line 361](antithesis/driver/tidb_driver/backup_release.py#L361) |
| a SQL BACKUP was cancelled mid-flight with KILL | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [rules_ops.py line 266](antithesis/driver/tidb_driver/rules_ops.py#L266) |
| a br backup was cancelled mid-flight with SIGINT | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [rules_ops.py line 268](antithesis/driver/tidb_driver/rules_ops.py#L268) |
| a new full backup to the NFS export completes within 600 s after faults stop | `always` | check | [Guarantee 4](speedrun-report.md#guarantee-4) | [backup_release.py line 409](antithesis/driver/tidb_driver/backup_release.py#L409) |
| backup release check found TiKV backup work still in progress after faults stopped | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [backup_release.py line 366](antithesis/driver/tidb_driver/backup_release.py#L366) |
| br log status and pause/resume complete within 300 s after faults stop | `always` | check | [Guarantee 4](speedrun-report.md#guarantee-4) | [backup_release.py line 373](antithesis/driver/tidb_driver/backup_release.py#L373) |
| recovery check needed more than one attempt | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [recovery.py line 186](antithesis/driver/tidb_driver/recovery.py#L186) |
| recovery check started while a TiKV node was unreachable or busy | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [recovery.py line 192](antithesis/driver/tidb_driver/recovery.py#L192) |
| the backup release check ran after a cancelled backup | `sometimes` | lead-up | [Guarantee 4](speedrun-report.md#guarantee-4) | [backup_release.py line 363](antithesis/driver/tidb_driver/backup_release.py#L363) |
| transaction commits within 300 s after faults stop | `always` | check | [Guarantee 4](speedrun-report.md#guarantee-4) | [recovery.py line 185](antithesis/driver/tidb_driver/recovery.py#L185) |

