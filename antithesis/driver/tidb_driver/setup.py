"""Startup: wait for the cluster, run admin setup, load bulk backup data, start log backup,
measure TiKV's calm backup baseline.

Nothing here draws from hegel: every timeline branches from a snapshot taken while the driver
waits for /workload-active, so all randomness comes after setup.
"""

from __future__ import annotations

import os
import random
import subprocess
import time

from .db import (ADMIN_TIMEOUT, HAPROXY, PD_ENDPOINTS, TIDB_SERVERS, Pool, classify, execute,
                 pd_request, query)
from .model import Ctx
from . import recovery

BR = "/tools/br"
BACKUP_ROOT = "/mnt/backup"


class Waiter:
    """Prints what it waits for whenever the reason changes, not on every attempt."""

    def __init__(self, what: str) -> None:
        self.what = what
        self.last = None
        self.t0 = time.monotonic()

    def note(self, reason: str) -> None:
        if reason != self.last:
            print(f"setup: waiting for {self.what}: {reason} "
                  f"({time.monotonic() - self.t0:.0f}s)", flush=True)
            self.last = reason

    def done(self) -> None:
        print(f"setup: {self.what}: ready after {time.monotonic() - self.t0:.0f}s", flush=True)


def wait_pd() -> None:
    w = Waiter("PD cluster (3 members, a leader)")
    while True:
        st, members = pd_request("GET", "/pd/api/v1/members")
        if st == 200 and isinstance(members, dict):
            n = len(members.get("members") or [])
            if n == 3 and members.get("leader"):
                w.done()
                return
            w.note(f"{n} members, leader={bool(members.get('leader'))}")
        else:
            w.note(f"status {st}: {str(members)[:120]}")
        time.sleep(1)


def wait_stores() -> None:
    w = Waiter("6 TiKV stores Up")
    while True:
        st, body = pd_request("GET", "/pd/api/v1/stores")
        if st == 200 and isinstance(body, dict):
            states = sorted(s["store"].get("state_name", "?") for s in body.get("stores") or [])
            if states.count("Up") >= 6:
                w.done()
                return
            w.note(f"stores {states}")
        else:
            w.note(f"status {st}: {str(body)[:120]}")
        time.sleep(1)


def wait_sql(pool: Pool, target: str) -> None:
    w = Waiter(f"SQL on {target}")
    while True:
        try:
            c = pool.connect(target, read_timeout=30)
            try:
                query(c, "SELECT 1")
            finally:
                c.close()
            w.done()
            return
        except Exception as e:
            w.note(f"{classify(e)}: {str(e)[:120]}")
            time.sleep(1)


def admin(pool: Pool, statements: list[str], target: str = "tidb1") -> None:
    """Run setup statements in order, retrying each until it succeeds. Statements are
    idempotent (IF NOT EXISTS / INSERT IGNORE), so a retried one that already took effect is
    fine."""
    for sql in statements:
        w = Waiter(f"setup statement {sql[:70]!r}")
        while True:
            try:
                c = pool.connect(target, read_timeout=ADMIN_TIMEOUT)
                try:
                    execute(c, sql)
                finally:
                    c.close()
                break
            except Exception as e:
                cls, code = classify(e)
                if code in (1050, 1007, 1061, 1396) or "already exists" in str(e):
                    break
                w.note(f"{cls}/{code}: {str(e)[:150]}")
                time.sleep(1)


def schema_statements(ctx: Ctx) -> list[str]:
    m = ctx.m
    n = m.accounts
    stmts = [
        "CREATE USER IF NOT EXISTS 'haproxy_check'@'%'",
        "SET GLOBAL tidb_server_memory_limit = '768MiB'",
        "SET GLOBAL tidb_mem_quota_query = 268435456",
        "CREATE DATABASE IF NOT EXISTS bank",
        "CREATE DATABASE IF NOT EXISTS kv",
        "CREATE DATABASE IF NOT EXISTS secdb",
        "CREATE DATABASE IF NOT EXISTS ddl",
        "CREATE DATABASE IF NOT EXISTS bkdb",
        "CREATE DATABASE IF NOT EXISTS misc",
        "CREATE TABLE IF NOT EXISTS bank.accounts (id INT PRIMARY KEY, balance BIGINT NOT NULL, "
        "ops BIGINT NOT NULL DEFAULT 0)",
        "INSERT IGNORE INTO bank.accounts (id, balance) VALUES "
        + ", ".join(f"({i}, {m.initial_balance})" for i in range(n)),
        "SPLIT TABLE bank.accounts BY " + ", ".join(f"({i})" for i in range(2, n, 2)),
        "CREATE TABLE IF NOT EXISTS kv.kv (k BIGINT PRIMARY KEY, v BIGINT NOT NULL, "
        "writer VARCHAR(16), pad MEDIUMBLOB, KEY idx_v (v))",
        "SPLIT TABLE kv.kv BY " + ", ".join(f"({i})" for i in range(m.kv_keys // 8, m.kv_keys, m.kv_keys // 8)),
        "CREATE TABLE IF NOT EXISTS kv.big (batch BIGINT, i INT, v BIGINT, PRIMARY KEY (batch, i))",
        "CREATE TABLE IF NOT EXISTS secdb.data (id INT PRIMARY KEY, v INT)",
        "INSERT IGNORE INTO secdb.data VALUES (1, 1), (2, 2), (3, 3)",
        "CREATE TABLE IF NOT EXISTS misc.autoinc (id BIGINT AUTO_INCREMENT PRIMARY KEY, "
        "src VARCHAR(16))",
        "CREATE TABLE IF NOT EXISTS misc.autorand (id BIGINT AUTO_RANDOM PRIMARY KEY, "
        "src VARCHAR(16))",
        "CREATE SEQUENCE IF NOT EXISTS misc.seq",
        "CREATE TABLE IF NOT EXISTS misc.parent (id INT PRIMARY KEY)",
        "CREATE TABLE IF NOT EXISTS misc.child (id INT PRIMARY KEY, pid INT, "
        "FOREIGN KEY fk_pid (pid) REFERENCES misc.parent (id) ON DELETE CASCADE)",
        "CREATE TABLE IF NOT EXISTS misc.ttl_events (id BIGINT AUTO_RANDOM PRIMARY KEY, "
        "created_at DATETIME) TTL = created_at + INTERVAL 1 MINUTE TTL_JOB_INTERVAL = '1m'",
        "CREATE TABLE IF NOT EXISTS bkdb.items (id INT PRIMARY KEY, v BIGINT)",
        *recovery.SCHEMA,
        *BULK_SCHEMA,
    ]
    for i, (name, t) in enumerate(m.ddl.items()):
        if i % 2 == 0:
            stmts.append(f"CREATE TABLE IF NOT EXISTS ddl.{name} (id BIGINT PRIMARY KEY, a INT, "
                         "b VARCHAR(64), c BIGINT)")
            t.exists = True
    for i, (u, st) in enumerate(m.users.items()):
        if i % 2 == 0:
            pw = f"pw-{u}-0"
            stmts.append(f"CREATE USER IF NOT EXISTS '{u}'@'%' IDENTIFIED BY '{pw}'")
            stmts.append(f"GRANT SELECT ON secdb.data TO '{u}'@'%'")
            st.exists, st.password = True, pw
            st.privs.add(("table", "SELECT"))
    return stmts


def wait_haproxy(pool: Pool) -> None:
    w = Waiter("HAProxy routing to TiDB")
    while True:
        try:
            c = pool.connect(HAPROXY, read_timeout=10)
            try:
                host = query(c, "SELECT @@hostname")[0][0]
            finally:
                c.close()
            w.done()
            print(f"setup: HAProxy routed to {host}", flush=True)
            return
        except Exception as e:
            w.note(f"{classify(e)}: {str(e)[:120]}")
            time.sleep(1)


BULK_DB = "bkbulk"
BULK_SCHEMA = [
    f"CREATE DATABASE IF NOT EXISTS {BULK_DB}",
    f"CREATE TABLE IF NOT EXISTS {BULK_DB}.blobs (id INT PRIMARY KEY, pad MEDIUMBLOB NOT NULL)",
]
"""Bulk data that every full backup includes (``sizes.bulk_mib``, default 1 MiB), so a backup runs
long enough for an operator to cancel it while TiKV writes SST files to the NFS export. No rule
writes it and restore never drops it."""
BULK_ROW = 8192
BULK_BATCH = 256


def load_bulk(pool: Pool, mib: int) -> None:
    """Fill bkbulk.blobs with ``mib`` MiB of incompressible rows (8 KiB each, seeded random bytes:
    TiDB folds RANDOM_BYTES() to one value per statement, which compresses to nothing). Runs
    before log backup starts, so the log backup doesn't carry it. INSERT IGNORE: a retried batch
    is harmless."""
    rows = mib * (1 << 20) // BULK_ROW
    rng = random.Random(20261214)
    w = Waiter(f"bulk data ({mib} MiB in {BULK_DB}.blobs)")
    for base in range(0, rows, BULK_BATCH):
        batch = [(i, rng.randbytes(BULK_ROW)) for i in range(base, min(rows, base + BULK_BATCH))]
        sql = (f"INSERT IGNORE INTO {BULK_DB}.blobs (id, pad) VALUES "
               + ", ".join(["(%s, %s)"] * len(batch)))
        args = [x for r in batch for x in r]
        while True:
            try:
                c = pool.connect("tidb1", read_timeout=ADMIN_TIMEOUT)
                try:
                    execute(c, sql, args)
                finally:
                    c.close()
                break
            except Exception as e:
                cls, code = classify(e)
                w.note(f"{cls}/{code}: {str(e)[:150]}")
                time.sleep(1)
    w.done()


def run_br(args: list[str], timeout: float, tail: int = 600) -> tuple[int, str]:
    """Run the SUT's own br (published by tidb1 to /tools). Returns (rc, last ``tail`` characters
    of output); rc -1 means it timed out and was killed."""
    try:
        p = subprocess.run([BR, *args, "--pd", PD_ENDPOINTS, "--log-file", "/dev/null"],
                           capture_output=True, text=True, timeout=timeout)
        out = (p.stdout + p.stderr).strip()
        return p.returncode, out[-tail:]
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    except OSError as e:
        return -2, str(e)


def start_br(args: list[str]) -> subprocess.Popen:
    """Start the SUT's br without waiting (an operator's terminal: it can be interrupted with
    Ctrl-C, i.e. SIGINT). Same arguments as run_br."""
    return subprocess.Popen([BR, *args, "--pd", PD_ENDPOINTS, "--log-file", "/dev/null"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def wait_br() -> None:
    w = Waiter("br published at /tools/br and backup export at /mnt/backup")
    while True:
        ok_br = os.access(BR, os.X_OK)
        ok_mnt = os.path.ismount(BACKUP_ROOT)
        if ok_br and ok_mnt:
            w.done()
            return
        w.note(f"br={ok_br} mount={ok_mnt}")
        time.sleep(1)


def start_log_backup(ctx: Ctx) -> None:
    """The operator starts log backup (PITR) once, before traffic, as LinkedIn would."""
    w = Waiter("br log start")
    while True:
        n = next(ctx.m.log_task_seq)
        rc, out = run_br(["log", "start", "--task-name=pitr",
                          f"--storage=local://{BACKUP_ROOT}/log/{n}"], timeout=120)
        if rc == 0 or "already exists" in out or "ErrStreamTaskExists" in out:
            ctx.m.log_backup = "running"
            ctx.record("log_backup", action="start", outcome="ok", storage=n, phase="setup")
            w.done()
            return
        w.note(f"rc={rc}: {out[-200:]}")
        time.sleep(2)


def run_setup(ctx: Ctx) -> None:
    wait_pd()
    wait_stores()
    for s in TIDB_SERVERS:
        wait_sql(ctx.pool, s)
    admin(ctx.pool, schema_statements(ctx))
    # Guarantee 1's model starts from setup's acknowledged users and grants.
    ctx.priv.seed_held([k for u, st in ctx.m.users.items() if st.exists
                        for k in [("exists", u), *[("u", u, lv, p) for lv, p in st.privs]]])
    load_bulk(ctx.pool, ctx.m.bulk_mib)
    wait_haproxy(ctx.pool)
    wait_br()
    start_log_backup(ctx)
    # Calm per-TiKV baseline of the backup signals, before the first full backup and with log
    # backup running (backup_release.py imports this module, hence the late import).
    from . import backup_release
    ctx.m.backup_baseline = backup_release.wait_baseline()
