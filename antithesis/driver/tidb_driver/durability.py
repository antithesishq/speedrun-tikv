"""The quiescent durability check (Guarantee 2: acknowledged commits survive).

Registered on the state machine as a sampled hegel invariant with ``pause_faults=True``, like
Guarantee 4's recovery check (``recovery.py``): hegel asks Antithesis to stop injecting faults
just before each run and resumes them just after. Invariants run on hegel's main thread between
rounds, so no rule is in flight (a long transaction may still hold its locks, and background
operator actions may run); the write history (``kvhist.py``) allows for anything in flight.
"""

from __future__ import annotations

import itertools
import time
from typing import Any

import hegel
import pymysql
from antithesis.assertions import always, sometimes

from .db import HAPROXY, HOSTS, TIDB_SERVERS, classify, err_text, now, pd_request
from .model import Ctx

WINDOW_S = 300.0
"""Seconds from faults stopping during which each server gets retried until it serves the read
(Guarantee 4's window; a server still not serving after it is skipped, and Guarantee 4's own
check covers availability)."""
ATTEMPT_TIMEOUT_S = 15
"""Client-side connect/read/write timeout of each statement of a read attempt."""
PAUSE_S = 1.0
"""Pause between rounds of attempts, so Antithesis can fast-forward idle time."""

GUARANTEE = {"guarantee": "guarantee-2", "property": "acked-commits-survive"}
SERVERS = [*TIDB_SERVERS, HAPROXY]
"""Every TiDB server directly, then HAProxy (the path most clients use)."""


def tikv_stores() -> dict[str, Any]:
    """Per-store state and process start time from PD's HTTP API (/pd/api/v1/stores)."""
    st, body = pd_request("GET", "/pd/api/v1/stores", timeout=3)
    if st != 200 or not isinstance(body, dict):
        return {"pd_status": st, "pd_error": str(body)[:200], "stores": []}
    out = []
    for s in body.get("stores") or []:
        store, status = s.get("store") or {}, s.get("status") or {}
        out.append({
            "id": store.get("id"),
            "address": store.get("address"),
            "state": store.get("state_name"),
            "start_ts": status.get("start_ts"),
            "uptime": status.get("uptime"),
            "last_heartbeat": status.get("last_heartbeat_ts"),
        })
    return {"pd_status": st, "stores": sorted(out, key=lambda x: x.get("id") or 0)}


class DurabilityCheck:
    """Guarantee 2: once faults stop, every key of the kv table reads back, through every TiDB
    server and through HAProxy, at its last acknowledged value or a later one.

    Runs as a sampled invariant with hegel's pause-faults flag, at most once per
    ``cooldowns.durability_check`` seconds (a sampled run inside the cooldown returns at once),
    for as long as the timeline runs. From the moment faults stop it reads the whole table
    (``SELECT k, v FROM kv.kv`` inside ``BEGIN`` ... ``COMMIT``, with ``@@tidb_current_ts`` as
    the read timestamp) on a fresh connection to each of ``linkedin-tidb-tidb1..3:4000`` and
    ``linkedin-tidb-haproxy:4000``. A server whose read fails or times out (15 s client-side) is
    retried in the next round, about once a second, until 300 s have passed since faults
    stopped; one that never serves is skipped and named in the details (the cluster may still
    be recovering; Guarantee 4 covers availability). Each served read is judged key by key, for
    every key the model has seen written and every row returned, against the write history:
    the value (or absence, after an acknowledged delete) of a write acknowledged before the read
    started and not overwritten since, or of any write sent after it, acknowledged, unknown
    (lost connection, timeout, error) or in flight. A write with an unknown outcome is allowed
    both ways. Values are unique per write (the model's ``next_value`` counter), so each value
    read names one write. PD's per-store state and start time (``/pd/api/v1/stores``) at the
    start tell whether a TiKV store was not ``Up`` or had restarted since the last check.

    Checks (Guarantee 2):
    - Always: every acknowledged write reads back at its last acknowledged value or a later one.
    - Sometimes: durability check read back keys after a TiKV node had been restarted.
    - Sometimes: durability check ran while a TiKV store was not Up.
    """

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.last_end: float | None = None
        self.calls = 0
        self.check_no = itertools.count(1)
        self.seen_start: dict[Any, Any] = {}    # store id -> start_ts at the last check

    def __call__(self, tc: hegel.TestCase) -> None:
        t0 = now()  # faults were paused just before this call
        self.calls += 1
        cd = self.ctx.focus.cooldowns["durability_check"]
        if self.last_end is not None and t0 - self.last_end < cd:
            return
        try:
            self.run(t0)
        except Exception as e:  # never let a harness bug stop the state machine
            self.ctx.record("durability_check", outcome="driver_error", error=str(e)[:300])
            print(f"driver: durability check raised {type(e).__name__}: {e}", flush=True)
        finally:
            self.last_end = now()

    def read(self, server: str) -> tuple[list[tuple], int | None]:
        c = pymysql.connect(host=HOSTS[server], port=4000, user="root", password="",
                            connect_timeout=ATTEMPT_TIMEOUT_S, read_timeout=ATTEMPT_TIMEOUT_S,
                            write_timeout=ATTEMPT_TIMEOUT_S, autocommit=True, charset="utf8mb4")
        try:
            with c.cursor() as cur:
                cur.execute("SET SESSION tidb_read_staleness = 0, tidb_replica_read = 'leader'")
                cur.execute("BEGIN")
                cur.execute("SELECT @@tidb_current_ts")
                ts = cur.fetchone()
                cur.execute("SELECT k, v FROM kv.kv")
                rows = list(cur.fetchall())
                cur.execute("COMMIT")
                return rows, (int(ts[0]) if ts and ts[0] is not None else None)
        finally:
            try:
                c.close()
            except Exception:
                pass

    def judge(self, server: str, rows: list[tuple], rs: int, re: int) -> list[dict[str, Any]]:
        hist = self.ctx.m.hist
        seen = {int(k): int(v) for k, v in rows}
        bad = []
        for k in sorted(set(hist.keys()) | set(seen)):
            ok, det = hist.judge(k, seen.get(k), rs, re)
            if not ok:
                bad.append(det)
        return bad

    def run(self, t0: float) -> None:
        n = next(self.check_no)
        hist = self.ctx.m.hist
        stores = tikv_stores()
        not_up = [s for s in stores["stores"] if s.get("state") != "Up"]
        restarted = [s for s in stores["stores"]
                     if s["id"] in self.seen_start and s.get("start_ts")
                     and self.seen_start[s["id"]] != s.get("start_ts")]
        for s in stores["stores"]:
            if s.get("start_ts"):
                self.seen_start[s["id"]] = s.get("start_ts")
        print(f"durability check {n}: faults paused; assertions start "
              f"(invariant calls so far {self.calls}; stores not Up {len(not_up)}, "
              f"restarted since last check {len(restarted)})", flush=True)
        self.ctx.record("durability_check", phase="start", check=n, stores=stores)
        pending = list(SERVERS)
        attempts: dict[str, int] = {s: 0 for s in SERVERS}
        last_error: dict[str, Any] = {}
        served: dict[str, dict[str, Any]] = {}
        while pending and now() - t0 < WINDOW_S:
            for server in list(pending):
                if now() - t0 >= WINDOW_S:
                    break
                attempts[server] += 1
                rid, rs = hist.read_start()
                try:
                    rows, read_ts = self.read(server)
                    re = hist.read_end(rid)
                    bad = self.judge(server, rows, rs, re)
                except Exception as e:
                    cls, code = classify(e)
                    if not isinstance(e, (pymysql.err.MySQLError, OSError, TimeoutError)):
                        cls = "error"
                    last_error[server] = {"class": cls, "code": code, "error": err_text(e)[:200],
                                          "at_s": round(now() - t0, 1)}
                    self.ctx.record("durability_read", check=n, server=server,
                                    attempt=attempts[server], outcome=cls, code=code,
                                    error=err_text(e)[:200])
                    continue
                finally:
                    hist.read_done(rid)
                pending.remove(server)
                served[server] = {"rows": len(rows), "read_ts": read_ts, "violations": len(bad),
                                  "attempts": attempts[server], "at_s": round(now() - t0, 1)}
                self.ctx.record("durability_read", check=n, server=server,
                                attempt=attempts[server], outcome="ok", rows=len(rows),
                                read_ts=read_ts, violations=len(bad), first_violations=bad[:3])
                always(not bad,
                       "every acknowledged write reads back at its last acknowledged value or a "
                       "later one",
                       {**GUARANTEE, "server": server, "read_ts": read_ts, "rows": len(rows),
                        "keys_judged": len(set(hist.keys()) | {int(r[0]) for r in rows}),
                        "violations": len(bad), "first_violations": bad[:5], "check": n,
                        "elapsed_s": round(now() - t0, 1), "attempts": attempts[server],
                        "skipped_so_far": [s for s in SERVERS if s in pending],
                        "stores_at_start": stores})
            if pending:
                time.sleep(PAUSE_S)
        skipped = {s: last_error.get(s) for s in pending}
        if served:
            sometimes(bool(restarted),
                      "durability check read back keys after a TiKV node had been restarted",
                      {**GUARANTEE, "restarted": restarted, "servers_read": sorted(served),
                       "check": n})
            sometimes(bool(not_up), "durability check ran while a TiKV store was not Up",
                      {**GUARANTEE, "not_up": not_up, "servers_read": sorted(served),
                       "check": n})
        self.ctx.record("durability_check", phase="end", check=n, served=served,
                        skipped=skipped, elapsed=round(now() - t0, 3))
        print(f"durability check {n}: served {sorted(served)} skipped {sorted(skipped)}; "
              f"violations {sum(v['violations'] for v in served.values())}; "
              f"{round(now() - t0, 1)} s", flush=True)
