"""Focus knobs: an optional JSON profile that reweights the workload without a rebuild.

``SPEEDRUN_FOCUS`` names the profile file (mounted read-only at /focus). Unset or empty means
the broad workload, with the defaults below. A profile looks like::

    {"weights": {"sec_access": 12, "ddl_index": 0},
     "probabilities": {"target.direct": 0.6},
     "sizes": {"users": 4}}

A weight of 0 disables a rule. Every knob is listed in antithesis/driver/FOCUS.md.
"""

from __future__ import annotations

import json
import os
from typing import Any

DEFAULT_WEIGHTS: dict[str, float] = {
    # transactions and data (what clients depend on most)
    "bank_transfer": 10,
    "bank_audit": 4,
    "kv_write": 8,
    "kv_read": 6,
    "kv_delete": 1.5,
    "large_txn": 1,
    "savepoint_txn": 1,
    "long_txn_begin": 0.7,
    "long_txn_finish": 0.7,
    "prepared_stmt": 2,
    "autoid_insert": 2,
    "sequence_next": 0.5,
    "fk_ops": 0.7,
    "ttl_insert": 0.5,
    "bkdb_write": 1,
    # security
    "sec_create_user": 2,
    "sec_drop_user": 1,
    "sec_alter_user": 1,
    "sec_rename_user": 0.4,
    "sec_grant": 4,
    "sec_revoke": 4,
    "sec_role": 2,
    "sec_access": 7,
    "sec_show_grants": 0.7,
    "sec_flush": 0.3,
    # DDL
    "ddl_create_table": 1,
    "ddl_drop_table": 0.5,
    "ddl_recover": 0.3,
    "ddl_index": 1.5,
    "ddl_column": 1.2,
    "ddl_partition": 0.8,
    "ddl_misc": 0.6,
    "ddl_dml": 4,
    "ddl_admin": 0.6,
    "analyze": 0.3,
    "split_table": 0.4,
    # operator actions (each also has a cooldown)
    "log_backup": 0.5,
    "full_backup": 0.4,
    "restore_backup": 0.3,
    "pd_scheduler": 0.6,
    "pd_config": 0.4,
    "pd_operator": 0.8,
    "pd_leader": 0.3,
    "tikv_config": 0.4,
    "tidb_restart": 0.15,
    "gc_lifetime": 0.2,
    "kill_session": 0.4,
    "cluster_status": 0.5,
}

DEFAULT_PROBABILITIES: dict[str, float] = {
    "target.direct": 0.35,          # a client connects to one TiDB server instead of HAProxy
    "bank.optimistic": 0.3,         # BEGIN OPTIMISTIC instead of the pessimistic default
    "bank.read_committed": 0.2,     # READ-COMMITTED instead of REPEATABLE-READ
    "bank.conditional": 0.3,        # conditional UPDATE instead of SELECT ... FOR UPDATE
    "bank.nowait": 0.1,             # SELECT ... FOR UPDATE NOWAIT
    "bank.hot": 0.5,                # both accounts drawn from the 3 hottest
    "bank.no_async_commit": 0.2,    # session tidb_enable_async_commit = OFF
    "bank.no_1pc": 0.2,             # session tidb_enable_1pc = OFF
    "bank.rollback": 0.05,          # client rolls back instead of committing
    "bank.readback": 0.5,           # a transfer re-reads its source after the debit (Guarantee 3)
    "audit.stale": 0.25,            # stale read (AS OF TIMESTAMP / tidb_read_staleness)
    "audit.replica_read": 0.3,      # session tidb_replica_read != leader
    "audit.reread": 0.5,            # a transactional audit re-reads accounts in its snapshot (Guarantee 3)
    "kv.batch": 0.3,                # multi-row write across regions
    "kv.explicit_txn": 0.3,         # BEGIN ... COMMIT around a kv write
    "kv.large_payload": 0.05,       # 16-32 KiB payload instead of a few bytes
    "kv.hot_range": 0.1,            # touch the keys long transactions lock
    "long.commit": 0.7,             # a long transaction commits (else rolls back)
    "sec.fresh_login": 0.5,         # sec_access logs in anew instead of reusing a session
    "sec.set_role": 0.3,            # SET ROLE ALL before the statement
    "sec.select_no_columns": 0.2,   # sec_access's SELECT reads no column (COUNT(*), SELECT 1)
    "sec.probe_revoked": 0.3,       # sec_access uses a (user, privilege) the model holds as revoked
    "sec.grant_option": 0.1,        # GRANT ... WITH GRANT OPTION
    "sec.lock_account": 0.15,       # CREATE/ALTER USER ... ACCOUNT LOCK
    "ddl.partitioned": 0.5,         # a new ddl table is partitioned
    "ddl.cancel": 0.2,              # ddl_admin cancels a running DDL job
    "backup.sql": 0.6,              # full backup with SQL BACKUP (else br CLI)
    "backup.cancel": 0.2,           # the operator cancels a full backup after a drawn delay
    "log.stop": 0.1,                # log_backup stops (then a later run restarts) the task
    "restart.pd_leader_transfer": 0.5,  # pd_leader transfers (else resigns)
}

DEFAULT_SIZES: dict[str, int] = {
    "accounts": 10,          # bank accounts
    "kv_keys": 200,          # kv keys
    "users": 6,              # workload users wl_u0..
    "roles": 3,              # workload roles wl_r0..
    "ddl_tables": 4,         # ddl tables t0..
    "max_concurrency": 6,    # hegel worker threads
    "large_txn_rows": 400,   # rows in a large transaction (upper bound)
    "bulk_mib": 1,           # MiB of incompressible bulk data in bkbulk, part of every full backup
}

COOLDOWNS: dict[str, float] = {
    # seconds between runs of disruptive operator actions (monotonic clock)
    "log_backup": 45,
    "full_backup": 120,
    "restore_backup": 180,
    "pd_scheduler": 20,
    "pd_config": 30,
    "pd_operator": 5,
    "pd_leader": 90,
    "tikv_config": 30,
    "tidb_restart": 240,
    "gc_lifetime": 60,
    "kill_session": 10,
    "ddl_admin": 5,
    "split_table": 30,
    "analyze": 30,
    # Guarantee 4's quiescent recovery check: seconds from the end of one check to the next
    # (a sampled invariant inside the cooldown returns at once)
    "recovery_check": 180,
    # Guarantee 2's quiescent durability check: seconds from the end of one check to the next
    "durability_check": 240,
    # Guarantee 4's backup release check (backup_release.py): seconds from the end of one check
    # to the next; it runs only if a full backup started since the last one
    "backup_release_check": 600,
}


class Focus:
    def __init__(self) -> None:
        self.weights = dict(DEFAULT_WEIGHTS)
        self.probabilities = dict(DEFAULT_PROBABILITIES)
        self.sizes = dict(DEFAULT_SIZES)
        self.cooldowns = dict(COOLDOWNS)
        self.profile = "broad"

    @classmethod
    def load(cls) -> "Focus":
        f = cls()
        path = os.environ.get("SPEEDRUN_FOCUS", "").strip()
        if not path:
            print("focus: profile=broad (SPEEDRUN_FOCUS unset); applied: none", flush=True)
            print("focus: unknown keys: none", flush=True)
            return f
        f.profile = path
        applied: list[str] = []
        unknown: list[str] = []
        try:
            with open(path) as fh:
                data: dict[str, Any] = json.load(fh)
        except (OSError, ValueError) as e:
            print(f"focus: profile={path} could not be read ({e}); using broad defaults", flush=True)
            print("focus: unknown keys: none", flush=True)
            return f
        for section, table in (("weights", f.weights), ("probabilities", f.probabilities),
                               ("sizes", f.sizes), ("cooldowns", f.cooldowns)):
            for k, v in (data.get(section) or {}).items():
                if k not in table:
                    unknown.append(f"{section}.{k}")
                    continue
                try:
                    if section == "sizes":
                        table[k] = max(1, int(v))
                    elif section == "probabilities":
                        table[k] = min(1.0, max(0.0, float(v)))
                    else:
                        table[k] = max(0.0, float(v))
                    applied.append(f"{section}.{k}={table[k]}")
                except (TypeError, ValueError):
                    unknown.append(f"{section}.{k}(bad value)")
        for k in data:
            if k not in ("weights", "probabilities", "sizes", "cooldowns", "description"):
                unknown.append(k)
        print(f"focus: profile={path}; applied: {', '.join(applied) or 'none'}", flush=True)
        print(f"focus: unknown keys: {', '.join(unknown) or 'none'}", flush=True)
        return f
