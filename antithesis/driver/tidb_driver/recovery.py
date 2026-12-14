"""The quiescent recovery check (Guarantee 4: the cluster recovers after faults).

Registered on the state machine as a sampled hegel invariant with ``pause_faults=True``: hegel
asks Antithesis to stop injecting faults just before each run and resumes them just after, so
the workload goes on and one timeline runs many checks. The fault pause is the start of the
recovery window: the check reads the monotonic clock as its first act, and every later time is
measured from that moment.
"""

from __future__ import annotations

import itertools
import time
from typing import Any

import hegel
import pymysql
from antithesis.assertions import always, sometimes

from .db import HAPROXY, HOSTS, classify, err_text, now, pd_request
from .model import Ctx

WINDOW_S = 300.0
"""Guarantee 4's window: a transaction commits within 300 s of faults stopping (documented
RTO <= 30 s; checked at 10x, above TiDB's longest single-statement backoff of ~80 s)."""
ATTEMPT_TIMEOUT_S = 10
"""Client-side connect/read/write timeout of each statement of a probe attempt. TiDB may keep
one statement in its own backoff for 40-80 s; the client gives up at 10 s and tries again."""
PAUSE_S = 1.0
"""Pause between attempts, so Antithesis can fast-forward idle time."""

GUARANTEE = {"guarantee": "guarantee-4", "property": "recovers-after-faults"}

TIKV_SIDE_CODES = {9001, 9002, 9003, 9004, 9005, 9006, 9010, 1105}
"""Errors TiDB returns when a TiKV store is unreachable, busy or a region has no leader
(9002 TiKV server timeout, 9003 TiKV server is busy, 9005 region unavailable, 1105 a generic
TiKV/PD error)."""

PROBE_DB = "probe"
PROBE_TABLE = "probe.recovery"
SCHEMA = [
    f"CREATE DATABASE IF NOT EXISTS {PROBE_DB}",
    f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} (id BIGINT PRIMARY KEY, check_no BIGINT NOT NULL, "
    "attempt INT NOT NULL, v BIGINT NOT NULL)",
]
"""The probe's own table: no rule touches it, so no other check is affected."""


def store_states() -> dict[str, Any]:
    """Per-store state from PD's HTTP API (/pd/api/v1/stores), for diagnosis only."""
    st, body = pd_request("GET", "/pd/api/v1/stores", timeout=3)
    if st != 200 or not isinstance(body, dict):
        return {"pd_status": st, "pd_error": str(body)[:200]}
    out = []
    for s in body.get("stores") or []:
        store, status = s.get("store") or {}, s.get("status") or {}
        out.append({
            "id": store.get("id"),
            "address": store.get("address"),
            "state": store.get("state_name"),
            "last_heartbeat": status.get("last_heartbeat_ts"),
            "uptime": status.get("uptime"),
            "leaders": status.get("leader_count"),
            "regions": status.get("region_count"),
            "slow_score": status.get("slow_score"),
        })
    return {"pd_status": st, "stores": sorted(out, key=lambda x: x.get("id") or 0)}


class RecoveryCheck:
    """Guarantee 4: once faults stop, a small read-write transaction sent through HAProxy
    commits again within 300 s.

    Runs as a sampled invariant with hegel's pause-faults flag, at most once per
    ``cooldowns.recovery_check`` seconds (a sampled run inside the cooldown returns at once).
    It repeats for as long as the timeline runs, so the last one falls near the end of a long
    run. From the moment faults stop it retries, about once a second, one small transaction
    through HAProxy (``linkedin-tidb-haproxy:4000``) on a fresh connection: BEGIN; INSERT a row
    with a never-reused id into ``probe.recovery``; SELECT it back; COMMIT. Each statement has a
    10 s client-side connect/read/write timeout, so a statement stuck in TiDB's own backoff
    doesn't stop the loop. It stops at the first acknowledged COMMIT or once 300 s have passed
    since faults stopped. A timeout or lost connection counts as "not committed yet": that
    attempt may or may not have taken effect, which the check doesn't need to know, since every
    attempt writes its own id and the guarantee is about a later attempt being acknowledged. It
    does not wait for every server to be back before the window starts, and doesn't require it
    after: a cluster that can't commit through HAProxy because a server stayed down fails.
    PD's per-store state at the start and end is recorded in the details and the op log.

    Checks (Guarantee 4):
    - Always: transaction commits within 300 s after faults stop.
    - Sometimes: recovery check needed more than one attempt.
    - Sometimes: recovery check started while a TiKV node was unreachable or busy.
    """

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.last_end: float | None = None
        self.calls = 0
        self.check_no = itertools.count(1)
        self.row_id = itertools.count(1)
        self.id_base = int(time.time() * 1000) * 1000

    def __call__(self, tc: hegel.TestCase) -> None:
        t0 = now()  # faults were paused just before this call
        self.calls += 1
        cd = self.ctx.focus.cooldowns["recovery_check"]
        if self.last_end is not None and t0 - self.last_end < cd:
            return
        try:
            self.run(t0)
        except Exception as e:  # never let a harness bug stop the state machine
            self.ctx.record("recovery_check", outcome="driver_error", error=str(e)[:300])
            print(f"driver: recovery check raised {type(e).__name__}: {e}", flush=True)
        finally:
            self.last_end = now()

    def attempt(self, n: int, attempt: int) -> None:
        rid = self.id_base + next(self.row_id)
        c = pymysql.connect(host=HOSTS[HAPROXY], port=4000, user="root", password="",
                            connect_timeout=ATTEMPT_TIMEOUT_S, read_timeout=ATTEMPT_TIMEOUT_S,
                            write_timeout=ATTEMPT_TIMEOUT_S, autocommit=True, charset="utf8mb4")
        try:
            with c.cursor() as cur:
                cur.execute("BEGIN")
                cur.execute(f"INSERT INTO {PROBE_TABLE} (id, check_no, attempt, v) "
                            "VALUES (%s, %s, %s, %s)", (rid, n, attempt, rid))
                cur.execute(f"SELECT v FROM {PROBE_TABLE} WHERE id = %s", (rid,))
                row = cur.fetchone()
                if not row or row[0] != rid:
                    raise RuntimeError(f"probe row {rid} not read back inside its transaction: {row}")
                cur.execute("COMMIT")
        finally:
            try:
                c.close()
            except Exception:
                pass

    def run(self, t0: float) -> None:
        n = next(self.check_no)
        stores_start = store_states()
        print(f"recovery check {n}: faults paused; assertions start "
              f"(invariant calls so far {self.calls})", flush=True)
        self.ctx.record("recovery_check", phase="start", check=n, stores=stores_start)
        attempts = 0
        committed = False
        commit_elapsed: float | None = None
        first_error: dict[str, Any] | None = None
        last_error: dict[str, Any] | None = None
        while now() - t0 < WINDOW_S:
            attempts += 1
            a0 = now()
            try:
                self.attempt(n, attempts)
                commit_elapsed = now() - t0
                committed = commit_elapsed <= WINDOW_S
                self.ctx.record("recovery_probe", check=n, attempt=attempts, outcome="ok",
                                took=round(now() - a0, 3), elapsed=round(commit_elapsed, 3))
                break
            except Exception as e:
                cls, code = classify(e)
                if not isinstance(e, (pymysql.err.MySQLError, OSError, TimeoutError)):
                    cls = "error"
                last_error = {"class": cls, "code": code, "error": err_text(e)[:200],
                              "at_s": round(now() - t0, 1)}
                if first_error is None:
                    first_error = last_error
                self.ctx.record("recovery_probe", check=n, attempt=attempts,
                                outcome="unknown" if cls == "lost" else "failed",
                                cls=cls, code=code, error=err_text(e)[:200],
                                took=round(now() - a0, 3))
            time.sleep(PAUSE_S)
        elapsed = now() - t0
        stores_end = store_states()
        details = {
            **GUARANTEE,
            "elapsed_s": round(commit_elapsed if commit_elapsed is not None else elapsed, 1),
            "attempts": attempts,
            "last_error": last_error,
            "first_error": first_error,
            "window_s": WINDOW_S,
            "check": n,
            "stores_at_start": stores_start,
            "stores_at_end": stores_end,
        }
        always(committed, "transaction commits within 300 s after faults stop", details)
        sometimes(committed and attempts > 1, "recovery check needed more than one attempt",
                  {**GUARANTEE, "attempts": attempts, "elapsed_s": details["elapsed_s"],
                   "first_error": first_error})
        tikv_side = first_error is not None and (
            first_error["code"] in TIKV_SIDE_CODES or first_error["class"] == "lost"
            or any((s.get("state") != "Up") for s in stores_start.get("stores", [])))
        sometimes(tikv_side, "recovery check started while a TiKV node was unreachable or busy",
                  {**GUARANTEE, "first_error": first_error, "stores_at_start": stores_start})
        self.ctx.record("recovery_check", phase="end", check=n, committed=committed,
                        elapsed=round(elapsed, 3), attempts=attempts, last_error=last_error,
                        stores=stores_end)
        print(f"recovery check {n}: committed={committed} after {details['elapsed_s']} s, "
              f"{attempts} attempt(s); last error {last_error}", flush=True)

