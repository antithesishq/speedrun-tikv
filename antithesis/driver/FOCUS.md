# Focus knobs

The driver reads an optional JSON profile from the path in `SPEEDRUN_FOCUS` (compose mounts
`antithesis/config/focus/` read-only at `/focus`, so a profile there is `/focus/<name>.json`).
Unset or empty means the broad workload, with the defaults below (`tidb_driver/focus.py`). At
startup the driver logs one line naming the profile and the keys it applied, and one line listing
unknown keys.

```json
{"description": "optional free text",
 "weights": {"sec_access": 12, "ddl_index": 0},
 "probabilities": {"target.direct": 0.6},
 "sizes": {"users": 4},
 "cooldowns": {"full_backup": 60}}
```

- **weights**: each rule's weight among the enabled rules (a hint to hegel; swarm testing still
  disables random subsets). `0` disables the rule.
- **probabilities**: the probability of each named weighted draw, clamped to [0, 1].
- **sizes**: the model's sizes (integers >= 1).
- **cooldowns**: seconds between runs of a paced operator action (monotonic clock).

## weights (rule: default)

- `bank_transfer`: 10
- `bank_audit`: 4
- `kv_write`: 8
- `kv_read`: 6
- `kv_delete`: 1.5
- `large_txn`: 1
- `savepoint_txn`: 1
- `long_txn_begin`: 0.7
- `long_txn_finish`: 0.7
- `prepared_stmt`: 2
- `autoid_insert`: 2
- `sequence_next`: 0.5
- `fk_ops`: 0.7
- `ttl_insert`: 0.5
- `bkdb_write`: 1
- `sec_create_user`: 2
- `sec_drop_user`: 1
- `sec_alter_user`: 1
- `sec_rename_user`: 0.4
- `sec_grant`: 4
- `sec_revoke`: 4
- `sec_role`: 2
- `sec_access`: 7
- `sec_show_grants`: 0.7
- `sec_flush`: 0.3
- `ddl_create_table`: 1
- `ddl_drop_table`: 0.5
- `ddl_recover`: 0.3
- `ddl_index`: 1.5
- `ddl_column`: 1.2
- `ddl_partition`: 0.8
- `ddl_misc`: 0.6
- `ddl_dml`: 4
- `ddl_admin`: 0.6
- `analyze`: 0.3
- `split_table`: 0.4
- `log_backup`: 0.5
- `full_backup`: 0.4
- `restore_backup`: 0.3
- `pd_scheduler`: 0.6
- `pd_config`: 0.4
- `pd_operator`: 0.8
- `pd_leader`: 0.3
- `tikv_config`: 0.4
- `tidb_restart`: 0.15
- `gc_lifetime`: 0.2
- `kill_session`: 0.4
- `cluster_status`: 0.5

## probabilities (draw: default)

- `target.direct`: 0.35 (a client connects to one TiDB server instead of HAProxy)
- `bank.optimistic`: 0.3 (BEGIN OPTIMISTIC instead of the pessimistic default)
- `bank.read_committed`: 0.2 (READ-COMMITTED instead of REPEATABLE-READ)
- `bank.conditional`: 0.3 (conditional UPDATE instead of SELECT ... FOR UPDATE)
- `bank.nowait`: 0.1 (SELECT ... FOR UPDATE NOWAIT)
- `bank.hot`: 0.5 (both accounts drawn from the 3 hottest)
- `bank.no_async_commit`: 0.2 (session tidb_enable_async_commit = OFF)
- `bank.no_1pc`: 0.2 (session tidb_enable_1pc = OFF)
- `bank.rollback`: 0.05 (client rolls back instead of committing)
- `bank.readback`: 0.5 (a non-conditional transfer re-reads its source account after the debit;
  judged by Guarantee 3's "a transfer re-read its source account after the debit ..." assertion)
- `audit.stale`: 0.25 (stale read (AS OF TIMESTAMP / tidb_read_staleness))
- `audit.replica_read`: 0.3 (session tidb_replica_read != leader)
- `audit.reread`: 0.5 (a transactional audit re-reads one hot account (point get) and all accounts
  (scan) in the same snapshot; judged by Guarantee 3's re-read assertion)
- `kv.batch`: 0.3 (multi-row write across regions)
- `kv.explicit_txn`: 0.3 (BEGIN ... COMMIT around a kv write)
- `kv.large_payload`: 0.05 (16-32 KiB payload instead of a few bytes)
- `kv.hot_range`: 0.1 (touch the keys long transactions lock)
- `long.commit`: 0.7 (a long transaction commits (else rolls back))
- `sec.fresh_login`: 0.5 (sec_access logs in anew instead of reusing a session)
- `sec.set_role`: 0.3 (SET ROLE ALL before the statement)
- `sec.select_no_columns`: 0.2 (sec_access's SELECT is `COUNT(*)` or `SELECT 1` (reads no
  column) instead of a column read; judged by its own Guarantee 1 assertion)
- `sec.probe_revoked`: 0.3 (sec_access draws its user and privilege from the pairs Guarantee 1's
  model holds as revoked, so revoked privileges are tried often; `0` leaves it to chance)
- `sec.grant_option`: 0.1 (GRANT ... WITH GRANT OPTION)
- `sec.lock_account`: 0.15 (CREATE/ALTER USER ... ACCOUNT LOCK)
- `ddl.partitioned`: 0.5 (a new ddl table is partitioned)
- `ddl.cancel`: 0.2 (ddl_admin cancels a running DDL job)
- `backup.sql`: 0.6 (full backup with SQL BACKUP (else br CLI))
- `backup.cancel`: 0.2 (the operator cancels a full backup after a drawn delay of 1-30 s: KILL QUERY
  or KILL TIDB <connection id> from a second session on the same TiDB server for SQL BACKUP,
  Ctrl-C (SIGINT) for br; checked by Guarantee 4's backup release check)
- `log.stop`: 0.1 (log_backup stops (then a later run restarts) the task)
- `restart.pd_leader_transfer`: 0.5 (pd_leader transfers (else resigns))

## sizes (name: default)

- `accounts`: 10 (bank accounts)
- `kv_keys`: 200 (kv keys)
- `users`: 6 (workload users wl_u0..)
- `roles`: 3 (workload roles wl_r0..)
- `ddl_tables`: 4 (ddl tables t0..)
- `max_concurrency`: 6 (hegel worker threads)
- `large_txn_rows`: 400 (rows in a large transaction (upper bound))
- `bulk_mib`: 1 (MiB of incompressible bulk data in `bkbulk.blobs`, loaded in setup before log
  backup starts and included in every full backup, so a backup runs long enough to be cancelled
  while TiKV writes it; 128 MiB takes ~75 s to load and ~5 s to back up locally)

## cooldowns (action: seconds)

- `log_backup`: 45
- `full_backup`: 120
- `restore_backup`: 180
- `pd_scheduler`: 20
- `pd_config`: 30
- `pd_operator`: 5
- `pd_leader`: 90
- `tikv_config`: 30
- `tidb_restart`: 240
- `gc_lifetime`: 60
- `kill_session`: 10
- `ddl_admin`: 5
- `split_table`: 30
- `analyze`: 30
- `recovery_check`: 180 (Guarantee 4's quiescent recovery check, a sampled hegel invariant with
  pause-faults: seconds from the end of one check to the start of the next; a sampled run inside
  the cooldown returns at once without pausing anything beyond hegel's own pause/unpause. `0` runs
  it at every sample (~1% of rounds); a very large value runs it only once, at machine start.
  Not a rule, so it has no weight)
- `durability_check`: 240 (Guarantee 2's quiescent durability check, a sampled hegel invariant
  with pause-faults that reads the whole kv table through every TiDB server and HAProxy:
  seconds from the end of one check to the start of the next; a sampled run inside the cooldown
  returns at once. `0` runs it at every sample; a very large value runs it only once, at machine
  start. Not a rule, so it has no weight)
- `backup_release_check`: 600 (Guarantee 4's backup release check, a sampled hegel invariant with
  pause-faults that cancels running backups, waits for every TiKV's backup work to end and its
  backup memory to be released, then takes a new full backup: seconds from the end of one check to
  the start of the next. A sampled run inside the cooldown, or with no full backup started since
  the last check, returns at once. Not a rule, so it has no weight)
