"""Connections to the TiDB stack: targets, a per-(target, user) connection pool, error classes.

Clients reach TiDB the way LinkedIn's services and operators do: through HAProxy
(``linkedin-tidb-haproxy:4000``) for most traffic, or straight to one TiDB server
(``linkedin-tidb-tidb<k>:4000``). The MySQL protocol keeps only a session, so the driver speaks
it itself with PyMySQL; there is no client library state to fault.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pymysql

HAPROXY = "haproxy"
TIDB_SERVERS = ["tidb1", "tidb2", "tidb3"]
TARGETS = [HAPROXY, *TIDB_SERVERS]
HOSTS = {
    HAPROXY: "linkedin-tidb-haproxy",
    "tidb1": "linkedin-tidb-tidb1",
    "tidb2": "linkedin-tidb-tidb2",
    "tidb3": "linkedin-tidb-tidb3",
}
PD_HOSTS = ["linkedin-tidb-pd1", "linkedin-tidb-pd2", "linkedin-tidb-pd3"]
PD_ENDPOINTS = ",".join(f"{h}:2379" for h in PD_HOSTS)
TIKV_HOSTS = [f"linkedin-tidb-tikv{k}" for k in range(1, 7)]

CONNECT_TIMEOUT = 3
READ_TIMEOUT = 10
"""Seconds a rule's statement may take before the driver gives up on it. TiDB itself may retry
a statement for 40-80 s under faults (sut-analysis.md, "TiDB when TiKV regions are
unavailable"); a statement cut off here is recorded as an unknown outcome."""
ADMIN_TIMEOUT = 600
"""For operator statements that are slow by design (BACKUP, RESTORE, DDL in setup)."""

POOL_MAX_IDLE = 6

# --- error classes ---------------------------------------------------------------------------

LOST = {2006, 2013, 2014, 2055, 1053, 1317}
"""The connection went away or the statement was interrupted: outcome unknown."""
CONNECT = {2003, 2005}
DENIED = {1044, 1045, 1142, 1143, 1227, 1370, 3118, 1290, 8121}
"""Authentication or authorization refused (3118: account locked; 8121: TiDB's "privilege check
for '%s' fail")."""
CONFLICT = {9007, 1213, 1205, 3572, 8022, 8002}
"""Write conflict, deadlock, lock wait timeout, NOWAIT lock, txn retry errors."""
SCHEMA = {8028, 8027, 1146, 1054, 1049, 1051, 1091, 1060, 1061, 1050, 1007, 1008, 1526, 1735, 1507, 1508, 1517}
"""Schema changed / objects missing or already there (expected under concurrent DDL)."""
UNAVAILABLE = {9001, 9002, 9005, 9006, 9010, 8176, 8175, 1105, 8252}
"""Region unavailable, TiKV/PD timeouts, memory quota, generic TiKV errors."""


def classify(exc: BaseException) -> tuple[str, int]:
    """Map an exception to (class, code): ok-adjacent classes the rules record in the model."""
    code = 0
    if isinstance(exc, pymysql.err.MySQLError) and exc.args and isinstance(exc.args[0], int):
        code = exc.args[0]
    elif isinstance(exc, (OSError, TimeoutError)):
        return "lost", 2013
    if code in LOST:
        return "lost", code
    if code in CONNECT:
        return "connect", code
    if code in DENIED:
        return "denied", code
    if code in CONFLICT:
        return "conflict", code
    if code in SCHEMA:
        return "schema", code
    if code in UNAVAILABLE:
        return "unavailable", code
    if code == 1062:
        return "duplicate", code
    if code in (1451, 1452):
        return "fk", code
    if isinstance(exc, pymysql.err.InterfaceError):
        return "lost", code or 2013
    return "error", code


def err_text(exc: BaseException) -> str:
    s = str(exc)
    return s[:300]


# --- connections -----------------------------------------------------------------------------


class Pool:
    """Idle connections per (target, user, password). A rule takes one for the length of its
    work; a connection that saw a connection-level error is closed, never reused."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, str], list[pymysql.connections.Connection]] = {}

    def connect(self, target: str, user: str = "root", password: str = "", *,
                read_timeout: float = READ_TIMEOUT, database: str | None = None,
                autocommit: bool = True) -> pymysql.connections.Connection:
        sent = now()
        c = pymysql.connect(
            host=HOSTS[target], port=4000, user=user, password=password, database=database,
            connect_timeout=CONNECT_TIMEOUT, read_timeout=read_timeout, write_timeout=read_timeout,
            autocommit=autocommit, charset="utf8mb4",
        )
        c.wl_login_sent = sent  # when this session's login was sent (Guarantee 1's check)
        return c

    @contextlib.contextmanager
    def conn(self, target: str, user: str = "root", password: str = "", *,
             fresh: bool = False) -> Iterator[pymysql.connections.Connection]:
        key = (target, user, password)
        c = None
        if not fresh:
            with self._lock:
                idle = self._idle.get(key)
                if idle:
                    c = idle.pop()
        if c is None:
            c = self.connect(target, user, password)
        healthy = False
        try:
            yield c
            healthy = True
        except pymysql.err.MySQLError as e:
            cls, _ = classify(e)
            healthy = cls not in ("lost", "connect")
            raise
        finally:
            if healthy:
                try:
                    if c.get_autocommit() is False or _in_txn(c):
                        c.rollback()
                        c.autocommit(True)
                except Exception:
                    healthy = False
            if healthy:
                with self._lock:
                    idle = self._idle.setdefault(key, [])
                    if len(idle) < POOL_MAX_IDLE:
                        idle.append(c)
                        c = None
            if c is not None:
                with contextlib.suppress(Exception):
                    c.close()

    def idle_targets(self, user: str, password: str) -> list[str]:
        """Targets holding an idle pooled session of this user under this password."""
        with self._lock:
            return sorted(t for (t, u, pw), idle in self._idle.items()
                          if u == user and pw == password and idle)

    def drop_user(self, user: str) -> None:
        """Forget the idle connections of a user (they stay open on the server until closed)."""
        with self._lock:
            for key in [k for k in self._idle if k[1] == user]:
                for c in self._idle.pop(key):
                    with contextlib.suppress(Exception):
                        c.close()

    def idle_users(self, target: str) -> list[tuple[str, str]]:
        with self._lock:
            return [(k[1], k[2]) for k, v in self._idle.items() if k[0] == target and v]


def _in_txn(c: pymysql.connections.Connection) -> bool:
    # SERVER_STATUS_IN_TRANS = 1
    return bool(getattr(c, "server_status", 0) & 1)


def query(c: pymysql.connections.Connection, sql: str, args: Any = None) -> list[tuple]:
    with c.cursor() as cur:
        cur.execute(sql, args)
        return list(cur.fetchall()) if cur.description else []


def execute(c: pymysql.connections.Connection, sql: str, args: Any = None) -> int:
    with c.cursor() as cur:
        return cur.execute(sql, args)


# --- PD HTTP API (what pd-ctl wraps) ---------------------------------------------------------


def pd_request(method: str, path: str, body: Any = None, *, timeout: float = 5,
               host: str | None = None) -> tuple[int, Any]:
    """Call PD's HTTP API on one PD (any member forwards to the leader). Returns (status, json or
    text); status 0 means no answer."""
    hosts = [host] if host else PD_HOSTS
    last: tuple[int, Any] = (0, "no PD answered")
    for h in hosts:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://{h}:2379{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode(errors="replace")
                try:
                    return resp.status, json.loads(raw) if raw else None
                except ValueError:
                    return resp.status, raw
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")[:300]
        except (OSError, urllib.error.URLError) as e:
            last = (0, str(e)[:200])
    return last


def http_get(url: str, timeout: float = 3) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (OSError, urllib.error.URLError) as e:
        return 0, str(e)


def now() -> float:
    """Monotonic seconds: the model orders events by this, never by wall clock."""
    return time.monotonic()


OUT_DIR = os.environ.get("ANTITHESIS_OUTPUT_DIR") or "/tmp"
