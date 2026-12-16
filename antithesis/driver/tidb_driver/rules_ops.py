"""Operator actions: backups, PD scheduling, region operators, online config, restarts.

Each runs as its own rule with a cooldown (paced by time, not weight); hegel decides when.
Slow ones (br, BACKUP, RESTORE) run on a background thread, one at a time per action, so a
rule never stalls a round. Nothing here watches internal state to time an action.
"""

from __future__ import annotations

import signal
import subprocess
import threading
import time

import hegel
from antithesis.assertions import reachable, sometimes

from .db import (ADMIN_TIMEOUT, TIDB_SERVERS, classify, err_text, execute,
                 now, pd_request, query)
from . import backup_release
from .model import Ctx
from .setup import BACKUP_ROOT, BULK_DB, run_br, start_br

BKDB_TABLE = "bkdb.items"


def log_backup(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator manages the log backup (PITR) task with br: pause and resume it, check its
    status, or (rarely) stop it and later start a new one, writing to the NFS backup export.

    Runs on a background thread (br may block while NFS or PD is unreachable); one br log
    command at a time.

    Checks:
    - Sometimes: log backup was paused and then resumed.
    - Sometimes: a stopped log backup was started again.
    - Sometimes: a br log command failed.
    """
    if not ctx.cooldown_ok("log_backup"):
        return
    m = ctx.m
    with m.lock:
        state = m.log_backup
    if state == "running":
        action = "stop" if ctx.chance(tc, "log.stop") else ctx.pick(tc, ["pause", "status"])
    elif state == "paused":
        action = ctx.pick(tc, ["resume", "resume", "status"])
    else:
        action = "start"

    def work() -> None:
        args = ["log", action, "--task-name=pitr"]
        storage = None
        if action == "start":
            storage = next(m.log_task_seq)
            args.append(f"--storage=local://{BACKUP_ROOT}/log/{storage}")
        rc, out = run_br(args, timeout=180)
        ok = rc == 0
        with m.lock:
            if ok:
                m.log_backup = {"start": "running", "resume": "running", "pause": "paused",
                                "stop": "stopped"}.get(action, m.log_backup)
        ctx.record("log_backup", action=action, from_state=state, storage=storage, rc=rc,
                   outcome="ok" if ok else "failed", output=out[-300:])
        sometimes(ok and action == "resume", "log backup was paused and then resumed", None)
        sometimes(ok and action == "start", "a stopped log backup was started again", None)
        sometimes(not ok, "a br log command failed", {"action": action, "rc": rc, "output": out[-200:]})

    ctx.background("br-log", work)


CANCEL_DELAYS = [1, 2, 3, 5, 8, 13, 20, 30]
"""Seconds the operator waits before cancelling a full backup (drawn). Locally a 128 MiB backup
takes ~5 s; under faults it takes longer, so the long delays still land mid-flight."""
BR_SIGINT_GRACE_S = 60
"""After Ctrl-C, how long the operator waits for br to exit before kill -9."""


class RunningBackup:
    """A full backup the driver has running, and how the operator cancels it: KILL QUERY (or
    KILL TIDB) <connection id> from a second session on the same TiDB server for SQL BACKUP, or
    SIGINT (Ctrl-C) for br. Every cancellation sent while the backup still runs is recorded in
    ``m.backup_cancels`` with the server and time."""

    def __init__(self, ctx: Ctx, n: int, via: str, server: str) -> None:
        self.ctx, self.n, self.via, self.server = ctx, n, via, server
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.conn_id: int | None = None
        self.proc: subprocess.Popen | None = None
        self.cancelled: dict | None = None

    def cancel(self, by: str, kind: str = "KILL QUERY") -> dict | None:
        """Cancel if still running; returns the cancellation record (None if nothing to do)."""
        with self.lock:
            if self.done.is_set() or self.cancelled is not None:
                return None
            rec = {"n": self.n, "via": self.via, "server": self.server, "by": by,
                   "at": round(now(), 3), "wall": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            self.cancelled = rec
        if self.via == "br":
            rec["kind"] = "SIGINT"
            try:
                if self.proc is not None:
                    self.proc.send_signal(signal.SIGINT)
                rec["sent"] = True
            except OSError as e:
                rec["sent"], rec["error"] = False, str(e)[:200]
        elif self.conn_id is None:  # its session hasn't logged in yet: nothing to kill
            rec["kind"], rec["sent"], rec["error"] = kind, False, "no connection id yet"
        else:
            rec["kind"] = f"{kind} {self.conn_id}"
            try:
                c = self.ctx.pool.connect(self.server, read_timeout=30)
                try:
                    execute(c, f"{kind} {int(self.conn_id)}")
                finally:
                    c.close()
                rec["sent"] = True
            except Exception as e:
                rec["sent"], rec["error"] = False, f"{classify(e)} {err_text(e)}"[:200]
        if not rec["sent"]:
            with self.lock:
                self.cancelled = None  # not cancelled: a later cancel may try again
        with self.ctx.m.lock:
            self.ctx.m.backup_cancels.append(rec)
        self.ctx.record("backup_cancel", **rec)
        return rec


def full_backup(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator takes a full backup to the NFS backup export, with SQL
    (BACKUP DATABASE ... TO 'local:///mnt/backup/full/<n>' on a drawn TiDB server) or with the
    br CLI; it backs up bkdb and the bulk data in bkbulk (sometimes with kv and bank too).
    Sometimes (``backup.cancel``) the operator cancels it after a drawn delay: KILL QUERY or
    KILL TIDB <connection id> from a second session on the same TiDB server (cancelled on the
    TiDB side), or Ctrl-C (SIGINT) to br, then kill -9 if br is still there 60 s later.
    Cancelled and failed backups are deleted; of the completed ones the last three are kept.
    No backup starts while the backup release check runs.

    Checks:
    - Sometimes: a full backup to the NFS backup export completed.
    - Sometimes: a full backup failed.
    - Sometimes: a SQL BACKUP was cancelled mid-flight with KILL.
    - Sometimes: a br backup was cancelled mid-flight with SIGINT.
    - Sometimes: TiKV backup threads were working when a backup was cancelled.
    - Sometimes: TiKV backup memory rose during a backup.
    """
    if not ctx.cooldown_ok("full_backup"):
        return
    m = ctx.m
    with m.lock:
        if m.backup_check_active:
            return
    sql_path = ctx.chance(tc, "backup.sql")
    server = ctx.pick(tc, TIDB_SERVERS)
    wide = ctx.pick(tc, [False, True])
    dbs = ["bkdb", BULK_DB, "kv", "bank"] if wide else ["bkdb", BULK_DB]
    cancel = ctx.chance(tc, "backup.cancel")
    delay = ctx.pick(tc, CANCEL_DELAYS) if cancel else None
    kill_kind = ctx.pick(tc, ["KILL QUERY", "KILL TIDB"]) if cancel and sql_path else "KILL QUERY"
    via = "sql" if sql_path else "br"

    def work() -> None:
        n = next(m.backup_seq)
        path = f"{BACKUP_ROOT}/full/{n}"
        rows = None
        try:
            c = ctx.pool.connect(server, read_timeout=30)
            try:
                rows = int(query(c, f"SELECT COUNT(*) FROM {BKDB_TABLE}")[0][0])
            finally:
                c.close()
        except Exception:
            pass
        run = RunningBackup(ctx, n, via, server)
        # the pre-backup level, for the backup release check and the lead-ups below
        before = backup_release.sample_all()
        result: dict = {"ok": False, "out": ""}
        with m.lock:
            if m.backup_check_active:
                ctx.record("full_backup", n=n, via=via, server=server, outcome="skipped_check_active")
                return
            m.backup_running[n] = run
            m.backups_started += 1
            for h, v in before.items():
                if v is not None:
                    m.backup_reference.setdefault(h, v)
        t_start = now()
        if sql_path:
            def sql() -> None:
                try:
                    c = ctx.pool.connect(server, read_timeout=ADMIN_TIMEOUT)
                    try:
                        run.conn_id = int(query(c, "SELECT CONNECTION_ID()")[0][0])
                        query(c, f"BACKUP DATABASE {', '.join(dbs)} TO 'local://{path}'")
                    finally:
                        c.close()
                    result.update(ok=True, out="")
                except Exception as e:
                    result.update(ok=False, out=f"{classify(e)} {err_text(e)}")
                finally:
                    run.done.set()

            threading.Thread(target=sql, name=f"backup-sql-{n}", daemon=True).start()
        else:
            if wide:
                args = ["backup", "full"]
            else:
                args = ["backup", "full", *[f"--filter={d}.*" for d in dbs]]
            try:
                run.proc = start_br([*args, f"--storage=local://{path}"])
            except OSError as e:
                result.update(ok=False, out=str(e))
                run.done.set()

            def br() -> None:
                assert run.proc is not None
                try:
                    out, _ = run.proc.communicate(timeout=ADMIN_TIMEOUT)
                    result.update(ok=run.proc.returncode == 0, out=(out or "").strip()[-600:])
                except subprocess.TimeoutExpired:
                    run.proc.kill()
                    out, _ = run.proc.communicate()
                    result.update(ok=False, out="timed out " + (out or "").strip()[-500:])
                finally:
                    run.done.set()

            if run.proc is not None:
                threading.Thread(target=br, name=f"backup-br-{n}", daemon=True).start()
        cancelled, during = None, {}
        if cancel and not run.done.wait(timeout=delay):
            cancelled = run.cancel(by="operator", kind=kill_kind)
            during = backup_release.sample_all()
            if not sql_path and run.proc is not None and not run.done.wait(timeout=BR_SIGINT_GRACE_S):
                try:
                    run.proc.kill()  # the operator's kill -9 after Ctrl-C did not stop br
                except OSError:
                    pass
        run.done.wait(timeout=ADMIN_TIMEOUT + 60)
        took = round(now() - t_start, 3)
        ok, out = result["ok"], result["out"]
        if run.cancelled is not None:
            cancelled = run.cancelled
        old: list[str] = []
        with m.lock:
            m.backup_running.pop(n, None)
            if ok:
                m.backups.append({"n": n, "path": path, "rows": rows, "at": now(), "dbs": dbs})
                old = [b["path"] for b in m.backups[:-3]]
                m.backups = m.backups[-3:]
            else:
                old = [path]  # a cancelled or failed backup is never restored from
        grew = {h: during[h]["alloc"] - before[h]["alloc"] for h in during
                if during.get(h) and before.get(h)}
        rose = {h: during[h]["held"] - before[h]["held"] for h in during
                if during.get(h) and before.get(h)
                and during[h]["held"] - before[h]["held"] > backup_release.HELD_ALLOWANCE}
        ctx.record("full_backup", n=n, via=via, server=server, dbs=dbs,
                   outcome="ok" if ok else ("cancelled" if cancelled and cancelled.get("sent") else "failed"),
                   cancel_delay=delay, cancelled=cancelled, took=took, bkdb_rows=rows,
                   alloc_growth=grew or None, held_above_pre_backup=rose or None, output=out[-300:])
        sometimes(ok, "a full backup to the NFS backup export completed", {"via": via})
        sometimes(not ok, "a full backup failed", {"output": out[-200:]})
        mid = cancelled is not None and cancelled.get("by") == "operator" and cancelled.get("sent")
        sometimes(bool(mid) and via == "sql", "a SQL BACKUP was cancelled mid-flight with KILL",
                  {"cancel": cancelled, "delay": delay})
        sometimes(bool(mid) and via == "br", "a br backup was cancelled mid-flight with SIGINT",
                  {"cancel": cancelled, "delay": delay})
        sometimes(bool(mid) and any(v > 0 for v in grew.values()),
                  "TiKV backup threads were working when a backup was cancelled",
                  {"alloc_growth": grew, "via": via, "delay": delay})
        sometimes(bool(rose), "TiKV backup memory rose during a backup",
                  {"held_above_pre_backup": rose, "via": via, "delay": delay})
        for p in old:  # retention and cleanup, as an operator's cron job would
            try:
                subprocess.run(["rm", "-rf", p], timeout=120, check=False)
            except subprocess.TimeoutExpired:
                pass

    ctx.background("full-backup", work)


def restore_backup(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator restores the bkdb database from its latest full backup: DROP DATABASE bkdb,
    then RESTORE DATABASE bkdb FROM the backup, on a drawn TiDB server.

    Checks:
    - Sometimes: bkdb was restored from a full backup.
    - Sometimes: a restore failed.
    """
    if not ctx.cooldown_ok("restore_backup"):
        return
    m = ctx.m
    with m.lock:
        backups = [b for b in m.backups if "bkdb" in b["dbs"]]
    if not backups:
        return
    b = backups[-1]
    server = ctx.pick(tc, TIDB_SERVERS)

    def work() -> None:
        with m.lock:
            m.bkdb_restoring = True
        stage, ok, err, rows = "drop", False, "", None
        try:
            c = ctx.pool.connect(server, read_timeout=ADMIN_TIMEOUT)
            try:
                execute(c, "DROP DATABASE IF EXISTS bkdb")
                stage = "restore"
                query(c, f"RESTORE DATABASE bkdb FROM 'local://{b['path']}'")
                stage = "count"
                rows = int(query(c, f"SELECT COUNT(*) FROM {BKDB_TABLE}")[0][0])
                ok = True
            finally:
                c.close()
        except Exception as e:
            err = f"{classify(e)} {err_text(e)}"
        if not ok and stage != "drop":
            # put an empty bkdb back so the workload goes on, as an operator would
            try:
                c = ctx.pool.connect(server, read_timeout=60)
                try:
                    execute(c, "CREATE DATABASE IF NOT EXISTS bkdb")
                    execute(c, "CREATE TABLE IF NOT EXISTS bkdb.items (id INT PRIMARY KEY, v BIGINT)")
                finally:
                    c.close()
            except Exception:
                pass
        with m.lock:
            m.bkdb_restoring = False
        ctx.record("restore_backup", backup=b["n"], server=server, stage=stage, outcome="ok" if ok else "failed",
                   rows=rows, backup_rows=b["rows"], error=err)
        sometimes(ok, "bkdb was restored from a full backup", {"rows": rows, "backup_rows": b["rows"]})
        sometimes(not ok, "a restore failed", {"stage": stage, "error": err[-200:]})

    ctx.background("restore", work)


def _stores() -> list[dict]:
    st, body = pd_request("GET", "/pd/api/v1/stores")
    if st != 200 or not isinstance(body, dict):
        return []
    return body.get("stores") or []


def pd_scheduler(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator changes PD scheduling with the HTTP API pd-ctl wraps: drain leaders off a
    store before maintenance (evict-leader-scheduler) and undo it, add or remove the shuffle
    schedulers, or pause a balance scheduler for a while.

    Checks:
    - Sometimes: an evict-leader scheduler was added for a store.
    - Sometimes: a scheduler the operator added was removed.
    - Sometimes: a balance scheduler was paused.
    """
    if not ctx.cooldown_ok("pd_scheduler"):
        return
    m = ctx.m
    with m.lock:
        added = sorted(m.added_schedulers)
    remove = bool(added) and ctx.pick(tc, [False, True, True])
    store_ids = [s["store"]["id"] for s in _stores()]
    status, body, action = 0, "", ""
    if remove:
        name = ctx.pick(tc, added)
        action = f"remove {name}"
        status, body = pd_request("DELETE", f"/pd/api/v1/schedulers/{name}")
        if status == 200 or (status in (404, 500) and "not found" in str(body).lower()):
            with m.lock:
                m.added_schedulers.discard(name)
    else:
        kind = ctx.pick(tc, ["evict-leader", "evict-leader", "shuffle-leader", "shuffle-region", "pause"])
        if kind == "evict-leader":
            if not store_ids or any(a.startswith("evict-leader") for a in added):
                return
            sid = ctx.pick(tc, sorted(store_ids))
            action = f"add evict-leader-scheduler store {sid}"
            status, body = pd_request("POST", "/pd/api/v1/schedulers",
                                      {"name": "evict-leader-scheduler", "store_id": sid})
            if status == 200:
                with m.lock:
                    m.added_schedulers.add("evict-leader-scheduler")
        elif kind == "pause":
            name = ctx.pick(tc, ["balance-region-scheduler", "balance-leader-scheduler"])
            delay = ctx.int(tc, 10, 120)
            action = f"pause {name} {delay}s"
            status, body = pd_request("POST", f"/pd/api/v1/schedulers/{name}", {"delay": delay})
        else:
            name = f"{kind}-scheduler"
            action = f"add {name}"
            status, body = pd_request("POST", "/pd/api/v1/schedulers", {"name": name})
            if status == 200:
                with m.lock:
                    m.added_schedulers.add(name)
    ctx.record("pd_scheduler", action=action, status=status, body=str(body)[:200])
    sometimes(status == 200 and action.startswith("add evict-leader"),
              "an evict-leader scheduler was added for a store", None)
    sometimes(status == 200 and action.startswith("remove"), "a scheduler the operator added was removed", None)
    sometimes(status == 200 and action.startswith("pause"), "a balance scheduler was paused", None)


TUNED_PD = {"leader-schedule-limit": 4, "region-schedule-limit": 2048, "max-merge-region-keys": 50,
            "max-merge-region-size": 1}


def pd_config(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator changes PD schedule limits (leader/region schedule limits, merge thresholds;
    merge disabled with 0) and later sets them back to the tuned values.

    Checks:
    - Sometimes: PD's schedule config was changed and later restored.
    """
    if not ctx.cooldown_ok("pd_config"):
        return
    m = ctx.m
    with m.lock:
        changed = m.pd_config_changed
    if changed:
        body = dict(TUNED_PD)
    else:
        key = ctx.pick(tc, list(TUNED_PD))
        val = {"leader-schedule-limit": [1, 8, 16], "region-schedule-limit": [1, 64, 4096],
               "max-merge-region-keys": [0, 200], "max-merge-region-size": [0, 4]}[key]
        body = {key: ctx.pick(tc, val)}
    status, resp = pd_request("POST", "/pd/api/v1/config", body)
    with m.lock:
        if status == 200:
            m.pd_config_changed = not changed
    ctx.record("pd_config", body=body, restore=changed, status=status, resp=str(resp)[:200])
    sometimes(status == 200 and changed, "PD's schedule config was changed and later restored", None)


def pd_operator(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator moves regions by hand: transfer a region's leader to another of its peers,
    scatter it, split it, or merge two adjacent regions. Regions come from
    SHOW TABLE ... REGIONS for kv.kv or bank.accounts.

    Checks:
    - Sometimes: PD accepted a transfer-leader operator.
    - Sometimes: PD accepted a split-region or merge-region operator.
    """
    if not ctx.cooldown_ok("pd_operator"):
        return
    table = ctx.pick(tc, ["kv.kv", "bank.accounts"])
    target = ctx.pick_target(tc)
    try:
        with ctx.pool.conn(target) as c:
            regions = query(c, f"SHOW TABLE {table} REGIONS")
    except Exception as e:
        cls, code = classify(e)
        ctx.record("pd_operator", table=table, outcome=cls, code=code, error=err_text(e))
        return
    if not regions:
        return
    # columns: REGION_ID, START_KEY, END_KEY, LEADER_ID, LEADER_STORE_ID, PEERS, ...
    i = ctx.int(tc, 0, len(regions) - 1)
    r = regions[i]
    rid, leader_store = int(r[0]), int(r[4])
    peers = [int(x) for x in str(r[5]).split(",") if x.strip().isdigit()]
    kind = ctx.pick(tc, ["transfer-leader", "scatter-region", "split-region", "merge-region"])
    body: dict
    if kind == "transfer-leader":
        stores = {int(s["store"]["id"]) for s in _stores()}
        cands = sorted(stores - {leader_store})
        if not cands:
            return
        body = {"name": "transfer-leader", "region_id": rid, "to_store_id": ctx.pick(tc, cands)}
    elif kind == "scatter-region":
        body = {"name": "scatter-region", "region_id": rid}
    elif kind == "split-region":
        body = {"name": "split-region", "region_id": rid, "policy": ctx.pick(tc, ["approximate", "scan"])}
    else:
        if len(regions) < 2:
            return
        j = i + 1 if i + 1 < len(regions) else i - 1
        body = {"name": "merge-region", "source_region_id": rid, "target_region_id": int(regions[j][0])}
    status, resp = pd_request("POST", "/pd/api/v1/operators", body)
    ctx.record("pd_operator", table=table, body=body, peers=peers, status=status, resp=str(resp)[:200])
    sometimes(status == 200 and kind == "transfer-leader", "PD accepted a transfer-leader operator", None)
    sometimes(status == 200 and kind in ("split-region", "merge-region"),
              "PD accepted a split-region or merge-region operator", {"kind": kind})


def pd_leader(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator moves PD leadership: the leader resigns, or leadership is transferred to a
    named member (pd-ctl member leader resign / transfer).

    Checks:
    - Sometimes: PD leadership was handed over by the operator.
    """
    if not ctx.cooldown_ok("pd_leader"):
        return
    transfer = ctx.chance(tc, "restart.pd_leader_transfer")
    st, leader = pd_request("GET", "/pd/api/v1/leader")
    lname = leader.get("name") if isinstance(leader, dict) else None
    if transfer:
        others = [f"pd{k}" for k in (1, 2, 3) if f"pd{k}" != lname]
        to = ctx.pick(tc, others)
        status, resp = pd_request("POST", f"/pd/api/v1/leader/transfer/{to}")
        action = f"transfer {lname}->{to}"
    else:
        status, resp = pd_request("POST", "/pd/api/v1/leader/resign")
        action = f"resign {lname}"
    ctx.record("pd_leader", action=action, status=status, resp=str(resp)[:200])
    sometimes(status == 200, "PD leadership was handed over by the operator", {"action": action})


TIKV_KEYS = {
    "raftstore.raft-log-gc-count-limit": ["1000", "300", "3000"],
    "storage.block-cache.capacity": ["'128MiB'", "'96MiB'"],
    "gc.ratio-threshold": ["1.1", "2.0"],
    "split.qps-threshold": ["3000", "100"],
}


def tikv_config(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator changes TiKV configuration online (SET CONFIG tikv ...) and later sets it
    back to the tuned value.

    Checks:
    - Sometimes: a TiKV setting was changed online.
    """
    if not ctx.cooldown_ok("tikv_config"):
        return
    m = ctx.m
    with m.lock:
        changed = sorted(m.tikv_config_changed)
    if changed and ctx.pick(tc, [False, True]):
        key = ctx.pick(tc, changed)
        val = TIKV_KEYS[key][0]
    else:
        key = ctx.pick(tc, list(TIKV_KEYS))
        val = ctx.pick(tc, TIKV_KEYS[key])
    target = ctx.pick_target(tc)
    out, code, err = "ok", 0, ""
    try:
        c = ctx.pool.connect(target, read_timeout=30)
        try:
            execute(c, f"SET CONFIG tikv `{key}` = {val}")
        finally:
            c.close()
    except Exception as e:
        cls, code = classify(e)
        out, err = cls, err_text(e)
    with m.lock:
        if out == "ok":
            (m.tikv_config_changed.discard if val == TIKV_KEYS[key][0] else m.tikv_config_changed.add)(key)
    ctx.record("tikv_config", key=key, value=val, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok" and val != TIKV_KEYS[key][0], "a TiKV setting was changed online", {"key": key})


def tidb_restart(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator restarts one TiDB server (rolling-restart style): SHUTDOWN on that server,
    after checking the other two answer. Its supervisor brings it back 15 s later; HAProxy routes
    around it meanwhile.

    Checks:
    - Sometimes: a TiDB server accepted SHUTDOWN for a rolling restart.
    """
    if not ctx.cooldown_ok("tidb_restart"):
        return
    server = ctx.pick(tc, TIDB_SERVERS)
    others_ok = True
    for s in TIDB_SERVERS:
        if s == server:
            continue
        try:
            c = ctx.pool.connect(s, read_timeout=3)
            try:
                query(c, "SELECT 1")
            finally:
                c.close()
        except Exception:
            others_ok = False
    if not others_ok:
        ctx.record("tidb_restart", server=server, outcome="skipped_others_down")
        return
    out, code, err = "ok", 0, ""
    try:
        c = ctx.pool.connect(server, read_timeout=10)
        try:
            execute(c, "SHUTDOWN")
        finally:
            try:
                c.close()
            except Exception:
                pass
    except Exception as e:
        cls, code = classify(e)
        out, err = ("ok" if cls == "lost" else cls), err_text(e)
    with ctx.m.lock:
        if out == "ok":
            ctx.m.restarts[server] = now()
    ctx.record("tidb_restart", server=server, outcome=out, code=code, error=err)
    sometimes(out == "ok", "a TiDB server accepted SHUTDOWN for a rolling restart", {"server": server})


def gc_lifetime(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator changes the MVCC GC life time (tidb_gc_life_time 10m or 20m).

    Checks:
    - Reachable: tidb_gc_life_time was changed.
    """
    if not ctx.cooldown_ok("gc_lifetime"):
        return
    val = ctx.pick(tc, ["10m", "20m"])
    target = ctx.pick_target(tc)
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "SET GLOBAL tidb_gc_life_time = %s", (val,))
        ctx.record("gc_lifetime", value=val, target=target, outcome="ok")
        reachable("tidb_gc_life_time was changed", None)
    except Exception as e:
        cls, code = classify(e)
        ctx.record("gc_lifetime", value=val, target=target, outcome=cls, code=code, error=err_text(e))


def kill_session(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator kills a workload session (KILL QUERY or KILL CONNECTION) found in the
    cluster-wide process list, through any server (global kill).

    Checks:
    - Sometimes: KILL of a session on another TiDB server succeeded.
    """
    if not ctx.cooldown_ok("kill_session"):
        return
    target = ctx.pick_target(tc)
    query_only = ctx.pick(tc, [False, True])
    out, code, err, killed, other = "none", 0, "", None, False
    try:
        with ctx.pool.conn(target) as c:
            me = query(c, "SELECT @@hostname")[0][0]
            rows = query(c, "SELECT ID, INSTANCE FROM INFORMATION_SCHEMA.CLUSTER_PROCESSLIST "
                            "WHERE USER LIKE 'wl\\_%%' OR (USER = 'root' AND COMMAND = 'Sleep') "
                            "ORDER BY ID LIMIT 50")
            if rows:
                pick = rows[ctx.int(tc, 0, len(rows) - 1)]
                killed = int(pick[0])
                other = me not in str(pick[1])
                execute(c, f"KILL {'QUERY ' if query_only else ''}{killed}")
                out = "ok"
    except Exception as e:
        cls, code = classify(e)
        out, err = cls, err_text(e)
    ctx.record("kill_session", target=target, query_only=query_only, id=killed, other_server=other,
               outcome=out, code=code, error=err)
    sometimes(out == "ok" and other, "KILL of a session on another TiDB server succeeded", None)


def cluster_status(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator looks at cluster health: INFORMATION_SCHEMA.CLUSTER_INFO and
    TIKV_STORE_STATUS through SQL, or PD's /stores and /members.

    Checks:
    - Sometimes: PD reported a TiKV store that was not Up.
    - Sometimes: a TiKV store held no region leaders.
    """
    via = ctx.pick(tc, ["sql", "pd"])
    states: list[str] = []
    leaders: list[int] = []
    out = "ok"
    if via == "pd":
        stores = _stores()
        states = [s["store"].get("state_name", "?") for s in stores]
        leaders = [int(s.get("status", {}).get("leader_count", 0) or 0) for s in stores]
        pd_request("GET", "/pd/api/v1/members")
        if not stores:
            out = "no_answer"
    else:
        target = ctx.pick_target(tc)
        try:
            with ctx.pool.conn(target) as c:
                query(c, "SELECT TYPE, INSTANCE, VERSION, UPTIME FROM INFORMATION_SCHEMA.CLUSTER_INFO")
                rows = query(c, "SELECT STORE_STATE_NAME, LEADER_COUNT FROM INFORMATION_SCHEMA.TIKV_STORE_STATUS")
                states = [r[0] for r in rows]
                leaders = [int(r[1] or 0) for r in rows]
        except Exception as e:
            cls, _ = classify(e)
            out = cls
    ctx.record("cluster_status", via=via, outcome=out, states=states, leaders=leaders)
    sometimes(any(s != "Up" for s in states), "PD reported a TiKV store that was not Up", {"states": states})
    sometimes(len(leaders) == 6 and min(leaders) == 0, "a TiKV store held no region leaders", None)


RULES = {
    "log_backup": log_backup,
    "full_backup": full_backup,
    "restore_backup": restore_backup,
    "pd_scheduler": pd_scheduler,
    "pd_config": pd_config,
    "pd_operator": pd_operator,
    "pd_leader": pd_leader,
    "tikv_config": tikv_config,
    "tidb_restart": tidb_restart,
    "gc_lifetime": gc_lifetime,
    "kill_session": kill_session,
    "cluster_status": cluster_status,
}
