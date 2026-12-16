"""The driver's model: what the workload attempted and what the system confirmed.

It lives only in the driver's memory (the driver is never faulted). Order comes from the
monotonic clock and a sequence counter bumped at send and at outcome, never from wall time.
Every operation's outcome is also written as one JSON line to
``$ANTITHESIS_OUTPUT_DIR/driver-ops.jsonl`` (live probes and reviews read the model from there).
"""

from __future__ import annotations

import itertools
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

import hegel
from hegel import generators as gs

from .db import OUT_DIR, TARGETS, TIDB_SERVERS, HAPROXY, Pool, now
from .focus import Focus
from .kvhist import KvHistory
from .privcheck import PrivModel

PRIVS = ["SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP"]
LEVELS = ["global", "db", "table"]
LEVEL_OBJ = {"global": "*.*", "db": "secdb.*", "table": "secdb.data"}


@dataclass
class KeyState:
    """One kv key: its last acknowledged value and the writes whose outcome is unknown."""

    acked: int | None = None          # value of the last acknowledged write (None = absent)
    acked_seq: int = 0
    unknown: list[tuple[int, float]] = field(default_factory=list)  # (value, sent_at)
    in_flight: int = 0


@dataclass
class UserState:
    exists: bool = False
    password: str = ""
    locked: bool = False
    privs: set[tuple[str, str]] = field(default_factory=set)       # (level, priv)
    roles: set[str] = field(default_factory=set)                   # roles granted
    default_roles: set[str] = field(default_factory=set)
    last_change: tuple[str, str, float] | None = None              # (kind, server, at)


@dataclass
class RoleState:
    exists: bool = False
    privs: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class DdlTable:
    name: str
    exists: bool = False
    partitioned: str | None = None              # None | "range" | "hash" | "list"
    partitions: list[tuple[str, int]] = field(default_factory=list)  # range: (name, upper)
    extra_cols: list[str] = field(default_factory=list)
    indexes: set[str] = field(default_factory=set)
    a_bigint: bool = False
    dropped_at: float | None = None
    next_part: int = 0


class Model:
    def __init__(self, focus: Focus) -> None:
        sz = focus.sizes
        self.lock = threading.Lock()
        self.seq = itertools.count(1)
        self.next_value = itertools.count(1)
        # bank
        self.accounts = sz["accounts"]
        self.initial_balance = 1000
        self.bank_total = self.accounts * self.initial_balance
        self.transfers_attempted = 0
        self.transfers_committed = 0
        self.transfers_unknown = 0
        self.transfers_in_flight = 0
        self.last_unknown_transfer_at: float | None = None  # last COMMIT with an unknown outcome
        # kv
        self.kv_keys = sz["kv_keys"]
        self.hot_base = 1_000_000      # keys long transactions lock
        self.keys: dict[int, KeyState] = {}
        self.kv_writes_in_flight = 0
        self.big_batches: list[int] = []
        # Guarantee 2: every write to kv.kv as an event, ordered by self.seq (kvhist.py)
        self.hist = KvHistory(self.seq)
        # long transactions: list of (conn, keys, started_at, id)
        self.long_txns: list[Any] = []
        # security
        self.users = {f"wl_u{i}": UserState() for i in range(sz["users"])}
        self.roles = {f"wl_r{i}": RoleState() for i in range(sz["roles"])}
        # ddl
        self.ddl = {f"t{i}": DdlTable(name=f"t{i}") for i in range(sz["ddl_tables"])}
        self.ddl_in_flight = 0
        # auto ids: server -> max id seen
        self.autoinc_max: dict[str, int] = {}
        self.autoinc_global_max = 0
        # bkdb (backup/restore target)
        self.bkdb_rows = 0
        self.backups: list[dict[str, Any]] = []     # completed backups of bkdb
        self.backup_seq = itertools.count(1)
        self.bkdb_restoring = False
        self.bulk_mib = sz["bulk_mib"]             # MiB of bulk data in bkbulk (>= 1)
        # cancelled backups and the backup release check (backup_release.py)
        self.backup_cancels: list[dict[str, Any]] = []  # {n, via, server, kind, by, at, wall}
        self.backup_running: dict[int, Any] = {}    # n -> rules_ops.RunningBackup
        self.backups_started = 0
        self.backup_check_active = False
        self.backup_baseline: dict[str, dict[str, Any]] = {}  # TiKV host -> calm sample
        # TiKV host -> sample just before the first full backup since the last release check
        self.backup_reference: dict[str, dict[str, Any]] = {}
        # operator state
        self.log_backup = "stopped"                 # running | paused | stopped
        self.log_task_seq = itertools.count(1)
        self.op_busy: set[str] = set()              # background operator actions in flight
        self.last_run: dict[str, float] = {}
        self.added_schedulers: set[str] = set()
        self.pd_config_changed = False
        self.tikv_config_changed: set[str] = set()
        self.restarts: dict[str, float] = {}


class Ctx:
    """Everything a rule needs: the pool, the focus knobs, the model, and the op log."""

    def __init__(self, focus: Focus) -> None:
        self.focus = focus
        self.pool = Pool()
        self.m = Model(focus)
        self.priv = PrivModel(list(self.m.users), list(self.m.roles), PRIVS)  # Guarantee 1
        self._log_lock = threading.Lock()
        os.makedirs(OUT_DIR, exist_ok=True)
        self._log = open(os.path.join(OUT_DIR, "driver-ops.jsonl"), "a", buffering=1)

    # --- draws ------------------------------------------------------------------------------

    def chance(self, tc: hegel.TestCase, name: str) -> bool:
        """A named weighted boolean draw; its probability is a focus knob."""
        p = self.focus.probabilities[name]
        if p <= 0:
            return False
        if p >= 1:
            return True
        return tc.draw(gs.weighted_booleans(p))

    def pick_target(self, tc: hegel.TestCase) -> str:
        if self.chance(tc, "target.direct"):
            return tc.draw(gs.sampled_from(TIDB_SERVERS))
        return HAPROXY

    def pick_server(self, tc: hegel.TestCase) -> str:
        return tc.draw(gs.sampled_from(TIDB_SERVERS))

    def int(self, tc: hegel.TestCase, lo: int, hi: int) -> int:
        return tc.draw(gs.integers(min_value=lo, max_value=hi))

    def pick(self, tc: hegel.TestCase, items: list[Any]) -> Any:
        return tc.draw(gs.sampled_from(items))

    # --- pacing -----------------------------------------------------------------------------

    def cooldown_ok(self, name: str) -> bool:
        """True (and the clock restarts) if the operator action ``name`` hasn't run for its
        cooldown. Disruptive actions are paced by time, not by weight."""
        cd = self.focus.cooldowns.get(name, 0)
        t = now()
        with self.m.lock:
            last = self.m.last_run.get(name)
            if last is not None and t - last < cd:
                return False
            self.m.last_run[name] = t
            return True

    def background(self, name: str, fn: Any) -> bool:
        """Run a slow operator action on its own thread, one at a time per name."""
        with self.m.lock:
            if name in self.m.op_busy:
                return False
            self.m.op_busy.add(name)

        def run() -> None:
            try:
                fn()
            except Exception as e:  # never kill the driver from a background action
                self.record(name, outcome="error", error=str(e)[:300])
            finally:
                with self.m.lock:
                    self.m.op_busy.discard(name)

        threading.Thread(target=run, name=f"bg-{name}", daemon=True).start()
        return True

    # --- op log -----------------------------------------------------------------------------

    def record(self, _op: str, **fields: Any) -> None:
        rec: dict[str, Any] = {"seq": next(self.m.seq), "t": round(now(), 3), "op": _op}
        for k, v in fields.items():
            rec["op_" + k if k in ("seq", "t", "op") else k] = v
        line = json.dumps(rec, default=str)
        with self._log_lock:
            self._log.write(line + "\n")


ALL_TARGETS = TARGETS
