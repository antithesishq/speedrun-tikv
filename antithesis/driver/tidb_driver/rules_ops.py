"""Operator actions: backups, PD scheduling, region operators, online config, restarts.

Each runs as its own rule with a cooldown (paced by time, not weight); hegel decides when.
Slow ones (br, BACKUP, RESTORE) run on a background thread, one at a time per action, so a
rule never stalls a round. Nothing here watches internal state to time an action.
"""

from __future__ import annotations

import subprocess

import hegel
from antithesis.assertions import reachable, sometimes

from .db import (ADMIN_TIMEOUT, TIDB_SERVERS, classify, err_text, execute,
                 now, pd_request, query)
from .model import Ctx
from .setup import BACKUP_ROOT, run_br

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


def full_backup(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The operator takes a full backup to the NFS backup export, with SQL
    (BACKUP DATABASE ... TO 'local:///mnt/backup/full/<n>' on a drawn TiDB server) or with the
    br CLI; it backs up bkdb (sometimes with kv and bank too). Old backups are deleted, keeping
    the last three.

    Checks:
    - Sometimes: a full backup to the NFS backup export completed.
    - Sometimes: a full backup failed.
    """
    if not ctx.cooldown_ok("full_backup"):
        return
    m = ctx.m
    sql_path = ctx.chance(tc, "backup.sql")
    server = ctx.pick(tc, TIDB_SERVERS)
    wide = ctx.pick(tc, [False, True])
    dbs = ["bkdb", "kv", "bank"] if wide else ["bkdb"]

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
        if sql_path:
            try:
                c = ctx.pool.connect(server, read_timeout=ADMIN_TIMEOUT)
                try:
                    query(c, f"BACKUP DATABASE {', '.join(dbs)} TO 'local://{path}'")
                finally:
                    c.close()
                ok, out = True, ""
            except Exception as e:
                ok, out = False, f"{classify(e)} {err_text(e)}"
        else:
            rc, out = run_br(["backup", "db" if not wide else "full", *(["--db=bkdb"] if not wide else []),
                              f"--storage=local://{path}"], timeout=ADMIN_TIMEOUT)
            ok = rc == 0
        old: list[str] = []
        with m.lock:
            if ok:
                m.backups.append({"n": n, "path": path, "rows": rows, "at": now(), "dbs": dbs})
                old = [b["path"] for b in m.backups[:-3]]
                m.backups = m.backups[-3:]
        ctx.record("full_backup", n=n, via="sql" if sql_path else "br", server=server, dbs=dbs,
                   outcome="ok" if ok else "failed", bkdb_rows=rows, output=out[-300:])
        sometimes(ok, "a full backup to the NFS backup export completed", {"via": "sql" if sql_path else "br"})
        sometimes(not ok, "a full backup failed", {"output": out[-200:]})
        for p in old:  # retention, as an operator's cron job would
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
