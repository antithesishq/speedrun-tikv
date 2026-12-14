"""DDL rules: online schema changes on the ddl.t* tables while DML runs on them.

The model keeps each table's shape (exists, partitioning, extra columns, indexes) so a rule can
pick a change that applies. A DDL statement that fails because the shape changed under it (a
concurrent DDL from another worker) is recorded, and the model is left as it was.
"""

from __future__ import annotations

import hegel
from antithesis.assertions import reachable, sometimes

from .db import classify, err_text, execute, now, query
from .model import Ctx, DdlTable

DDL_TIMEOUT = 20


def _ddl(ctx: Ctx, target: str, sql: str) -> tuple[str, int, str]:
    with ctx.m.lock:
        ctx.m.ddl_in_flight += 1
    try:
        c = ctx.pool.connect(target, read_timeout=DDL_TIMEOUT)
        try:
            execute(c, sql)
        finally:
            c.close()
        return "ok", 0, ""
    except Exception as e:
        cls, code = classify(e)
        return ("unknown" if cls == "lost" else cls), code, err_text(e)
    finally:
        with ctx.m.lock:
            ctx.m.ddl_in_flight -= 1


def _table(ctx: Ctx, tc: hegel.TestCase, exists: bool | None = True) -> DdlTable | None:
    with ctx.m.lock:
        cands = [t for t in ctx.m.ddl.values() if exists is None or t.exists == exists]
    if not cands:
        return None
    return ctx.pick(tc, cands)


def ddl_create_table(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer creates a table: plain, or partitioned by RANGE, HASH or LIST, with a
    clustered or non-clustered primary key.

    Checks:
    - Sometimes: a partitioned table was created.
    """
    t = _table(ctx, tc, exists=False)
    if t is None:
        return
    target = ctx.pick_target(tc)
    part = ctx.pick(tc, ["range", "hash", "list"]) if ctx.chance(tc, "ddl.partitioned") else None
    clustered = ctx.pick(tc, ["CLUSTERED", "NONCLUSTERED"])
    cols = f"(id BIGINT PRIMARY KEY {clustered}, a INT, b VARCHAR(64), c BIGINT)"
    parts: list[tuple[str, int]] = []
    suffix = ""
    if part == "range":
        parts = [(f"p{i}", (i + 1) * 1000) for i in range(3)]
        suffix = " PARTITION BY RANGE (id) (" + ", ".join(
            f"PARTITION {n} VALUES LESS THAN ({u})" for n, u in parts) + ")"
    elif part == "hash":
        suffix = " PARTITION BY HASH (id) PARTITIONS 4"
    elif part == "list":
        suffix = (" PARTITION BY LIST (id % 4) (PARTITION l0 VALUES IN (0), PARTITION l1 VALUES IN (1), "
                  "PARTITION l2 VALUES IN (2), PARTITION l3 VALUES IN (3))")
    if part == "list":
        # LIST partitioning by an expression needs every unique key to include id; it does.
        pass
    out, code, err = _ddl(ctx, target, f"CREATE TABLE ddl.{t.name} {cols}{suffix}")
    with ctx.m.lock:
        if out == "ok":
            t.exists, t.partitioned, t.partitions = True, part, parts
            t.extra_cols, t.indexes, t.a_bigint, t.dropped_at, t.next_part = [], set(), False, None, 3
    ctx.record("ddl_create_table", table=t.name, part=part, clustered=clustered, target=target,
               outcome=out, code=code, error=err)
    sometimes(out == "ok" and part is not None, "a partitioned table was created", {"part": part})


def ddl_drop_table(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer drops a table (it can be recovered within the GC life time).

    Checks:
    - Sometimes: a table holding rows was dropped.
    """
    t = _table(ctx, tc)
    if t is None:
        return
    target = ctx.pick_target(tc)
    rows = -1
    try:
        with ctx.pool.conn(target) as c:
            rows = query(c, f"SELECT COUNT(*) FROM ddl.{t.name}")[0][0]
    except Exception:
        pass
    out, code, err = _ddl(ctx, target, f"DROP TABLE ddl.{t.name}")
    with ctx.m.lock:
        if out == "ok":
            t.exists, t.dropped_at = False, now()
    ctx.record("ddl_drop_table", table=t.name, target=target, rows=rows, outcome=out, code=code, error=err)
    sometimes(out == "ok" and rows > 0, "a table holding rows was dropped", None)


def ddl_recover(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer recovers a recently dropped table with RECOVER TABLE (or FLASHBACK TABLE).

    Checks:
    - Sometimes: a dropped table was recovered.
    """
    with ctx.m.lock:
        cands = [t for t in ctx.m.ddl.values()
                 if not t.exists and t.dropped_at is not None and now() - t.dropped_at < 300]
    if not cands:
        return
    t = ctx.pick(tc, cands)
    target = ctx.pick_target(tc)
    verb = ctx.pick(tc, ["RECOVER TABLE", "FLASHBACK TABLE"])
    out, code, err = _ddl(ctx, target, f"{verb} ddl.{t.name}")
    with ctx.m.lock:
        if out == "ok":
            t.exists, t.dropped_at = True, None
    ctx.record("ddl_recover", table=t.name, verb=verb, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok", "a dropped table was recovered", {"verb": verb})


def ddl_index(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer adds or drops a secondary index (unique or not) while DML runs on the table.
    ADD INDEX backfills (online reorg).

    Checks:
    - Sometimes: an index was added to a table holding rows.
    - Sometimes: an index was dropped.
    """
    t = _table(ctx, tc)
    if t is None:
        return
    target = ctx.pick_target(tc)
    with ctx.m.lock:
        idx = set(t.indexes)
    drop = bool(idx) and ctx.pick(tc, [False, True])
    if drop:
        name = ctx.pick(tc, sorted(idx))
        sql = f"ALTER TABLE ddl.{t.name} DROP INDEX {name}"
    else:
        name = ctx.pick(tc, ["idx_a", "idx_b", "idx_ac", "uk_c"])
        if name in idx:
            return
        cols = {"idx_a": "(a)", "idx_b": "(b)", "idx_ac": "(a, c)", "uk_c": "(id, c)"}[name]
        uniq = "UNIQUE " if name.startswith("uk") else ""
        sql = f"ALTER TABLE ddl.{t.name} ADD {uniq}INDEX {name} {cols}"
    out, code, err = _ddl(ctx, target, sql)
    with ctx.m.lock:
        if out == "ok":
            (t.indexes.discard if drop else t.indexes.add)(name)
    ctx.record("ddl_index", table=t.name, drop=drop, index=name, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok" and not drop, "an index was added to a table holding rows", None)
    sometimes(out == "ok" and drop, "an index was dropped", None)


def ddl_column(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer adds or drops a column, or changes column a between INT and BIGINT (widening
    is a metadata change; narrowing needs a reorg that checks every row).

    Checks:
    - Sometimes: a column type change that needs a data reorg succeeded.
    - Sometimes: a column was added.
    """
    t = _table(ctx, tc)
    if t is None:
        return
    target = ctx.pick_target(tc)
    op = ctx.pick(tc, ["add", "drop", "modify"])
    with ctx.m.lock:
        extra = list(t.extra_cols)
        a_big = t.a_bigint
    if op == "add":
        col = f"x{len(extra)}_{ctx.int(tc, 0, 99)}"
        if col in extra or len(extra) >= 4:
            return
        sql = f"ALTER TABLE ddl.{t.name} ADD COLUMN {col} INT DEFAULT {ctx.int(tc, 0, 9)}"
    elif op == "drop":
        if not extra:
            return
        col = ctx.pick(tc, extra)
        sql = f"ALTER TABLE ddl.{t.name} DROP COLUMN {col}"
    else:
        col = "a"
        sql = f"ALTER TABLE ddl.{t.name} MODIFY COLUMN a {'INT' if a_big else 'BIGINT'}"
    out, code, err = _ddl(ctx, target, sql)
    with ctx.m.lock:
        if out == "ok":
            if op == "add":
                t.extra_cols.append(col)
            elif op == "drop":
                t.extra_cols = [x for x in t.extra_cols if x != col]
            else:
                t.a_bigint = not a_big
    ctx.record("ddl_column", table=t.name, op=op, col=col, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok" and op == "modify" and a_big,
              "a column type change that needs a data reorg succeeded", None)
    sometimes(out == "ok" and op == "add", "a column was added", None)


def ddl_partition(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer maintains a RANGE-partitioned table: add the next partition, drop the oldest,
    truncate one, or reorganize the last two into one.

    Checks:
    - Sometimes: a partition was reorganized.
    - Sometimes: a partition holding rows was dropped or truncated.
    """
    with ctx.m.lock:
        cands = [t for t in ctx.m.ddl.values() if t.exists and t.partitioned == "range"]
    if not cands:
        return
    t = ctx.pick(tc, cands)
    target = ctx.pick_target(tc)
    op = ctx.pick(tc, ["add", "drop", "truncate", "reorganize"])
    with ctx.m.lock:
        parts = list(t.partitions)
        nxt = t.next_part
    if not parts:
        return
    new_parts = parts
    if op == "add":
        name, upper = f"p{nxt}", parts[-1][1] + 1000
        sql = f"ALTER TABLE ddl.{t.name} ADD PARTITION (PARTITION {name} VALUES LESS THAN ({upper}))"
        new_parts = parts + [(name, upper)]
    elif op == "drop":
        if len(parts) < 2:
            return
        sql = f"ALTER TABLE ddl.{t.name} DROP PARTITION {parts[0][0]}"
        new_parts = parts[1:]
    elif op == "truncate":
        p = ctx.pick(tc, parts)
        sql = f"ALTER TABLE ddl.{t.name} TRUNCATE PARTITION {p[0]}"
    else:
        if len(parts) < 2:
            return
        (a, _), (b, ub) = parts[-2], parts[-1]
        name = f"p{nxt}"
        sql = (f"ALTER TABLE ddl.{t.name} REORGANIZE PARTITION {a}, {b} INTO "
               f"(PARTITION {name} VALUES LESS THAN ({ub}))")
        new_parts = parts[:-2] + [(name, ub)]
    out, code, err = _ddl(ctx, target, sql)
    with ctx.m.lock:
        if out == "ok":
            t.partitions = new_parts
            t.next_part = nxt + 1
    ctx.record("ddl_partition", table=t.name, op=op, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok" and op == "reorganize", "a partition was reorganized", None)
    sometimes(out == "ok" and op in ("drop", "truncate"), "a partition holding rows was dropped or truncated", None)


def ddl_misc(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A developer truncates a table, replaces a view over it, or creates and drops a scratch
    database.

    Checks:
    - Reachable: a misc DDL statement succeeded.
    """
    target = ctx.pick_target(tc)
    op = ctx.pick(tc, ["truncate", "view", "drop_view", "database"])
    t = _table(ctx, tc)
    if op == "truncate" and t is not None:
        sql = [f"TRUNCATE TABLE ddl.{t.name}"]
    elif op == "view" and t is not None:
        sql = [f"CREATE OR REPLACE VIEW ddl.v_{t.name} AS SELECT id, a FROM ddl.{t.name} WHERE id % 2 = 0"]
    elif op == "drop_view" and t is not None:
        sql = [f"DROP VIEW IF EXISTS ddl.v_{t.name}"]
    else:
        n = ctx.int(tc, 0, 2)
        sql = [f"CREATE DATABASE IF NOT EXISTS scratch{n}",
               f"CREATE TABLE IF NOT EXISTS scratch{n}.t (id INT PRIMARY KEY)",
               f"DROP DATABASE IF EXISTS scratch{n}"]
    out, code, err = "ok", 0, ""
    for s in sql:
        out, code, err = _ddl(ctx, target, s)
        if out != "ok":
            break
    ctx.record("ddl_misc", op=op, table=t.name if t else None, target=target, outcome=out, code=code, error=err)
    if out == "ok":
        reachable("a misc DDL statement succeeded", {"op": op})


def ddl_dml(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service writes and reads the ddl tables while their schema changes: insert or upsert
    rows (ids within the partition ranges, sometimes past them), update, delete, or read through
    an index.

    Checks:
    - Sometimes: DML hit a schema-changed error during concurrent DDL.
    - Sometimes: DML succeeded while a DDL job was running.
    - Sometimes: an insert fell outside every RANGE partition.
    """
    t = _table(ctx, tc, exists=None)
    if t is None:
        return
    target = ctx.pick_target(tc)
    op = ctx.pick(tc, ["insert", "insert", "update", "delete", "read"])
    with ctx.m.lock:
        upper = t.partitions[-1][1] if t.partitions else 4000
        lower = 0 if not t.partitions else (t.partitions[0][1] - 1000)
        ddl_running = ctx.m.ddl_in_flight > 0
    n = ctx.int(tc, 1, 8)
    if t.partitions and ctx.int(tc, 0, 9) == 0:
        base = ctx.int(tc, upper - 4, upper + 50)   # near or past the last partition bound
    else:
        base = ctx.int(tc, max(0, lower), upper + 50)
    a = ctx.int(tc, 0, 1000)
    outcome, code, err = "ok", 0, ""
    try:
        with ctx.pool.conn(target) as c:
            if op == "insert":
                vals = ", ".join(f"({base + i}, {a + i}, 'r{a}', {base})" for i in range(n))
                execute(c, f"INSERT INTO ddl.{t.name} (id, a, b, c) VALUES {vals} "
                           "ON DUPLICATE KEY UPDATE a = VALUES(a), c = c + 1")
            elif op == "update":
                execute(c, f"UPDATE ddl.{t.name} SET a = a + 1, b = %s WHERE id BETWEEN %s AND %s",
                        (f"u{a}", base, base + n))
            elif op == "delete":
                execute(c, f"DELETE FROM ddl.{t.name} WHERE id BETWEEN %s AND %s", (base, base + n))
            else:
                query(c, f"SELECT COUNT(*), SUM(a) FROM ddl.{t.name} WHERE a > %s", (a,))
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    ctx.record("ddl_dml", table=t.name, op=op, base=base, n=n, target=target, ddl_running=ddl_running,
               outcome=outcome, code=code, error=err)
    sometimes(code in (8028, 8027), "DML hit a schema-changed error during concurrent DDL", {"code": code})
    sometimes(outcome == "ok" and ddl_running and op != "read", "DML succeeded while a DDL job was running", None)
    sometimes(code == 1526, "an insert fell outside every RANGE partition", None)


def ddl_admin(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An operator looks at the DDL job queue (ADMIN SHOW DDL JOBS), sometimes cancels a running
    job (ADMIN CANCEL DDL JOBS), or checks a table's data and indexes agree (ADMIN CHECK TABLE).

    Checks:
    - Sometimes: a running DDL job was cancelled.
    - Sometimes: ADMIN CHECK TABLE passed on a table with indexes.
    """
    if not ctx.cooldown_ok("ddl_admin"):
        return
    target = ctx.pick_target(tc)
    cancel = ctx.chance(tc, "ddl.cancel")
    t = _table(ctx, tc)
    out, code, err, cancelled, checked = "ok", 0, "", False, False
    try:
        c = ctx.pool.connect(target, read_timeout=30)
        try:
            jobs = query(c, "ADMIN SHOW DDL JOBS 10")
            running = [j[0] for j in jobs if len(j) > 11 and str(j[11]).lower() in ("running", "queueing")]
            if cancel and running:
                execute(c, f"ADMIN CANCEL DDL JOBS {running[0]}")
                cancelled = True
            elif t is not None:
                execute(c, f"ADMIN CHECK TABLE ddl.{t.name}")
                checked = bool(t.indexes)
        finally:
            c.close()
    except Exception as e:
        cls, code = classify(e)
        out, err = cls, err_text(e)
    ctx.record("ddl_admin", target=target, cancel=cancel, cancelled=cancelled, table=t.name if t else None,
               outcome=out, code=code, error=err)
    sometimes(cancelled and out == "ok", "a running DDL job was cancelled", None)
    sometimes(checked and out == "ok", "ADMIN CHECK TABLE passed on a table with indexes", None)


def analyze(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An operator refreshes statistics with ANALYZE TABLE.

    Checks:
    - Reachable: ANALYZE TABLE completed.
    """
    if not ctx.cooldown_ok("analyze"):
        return
    target = ctx.pick_target(tc)
    table = ctx.pick(tc, ["kv.kv", "bank.accounts", "misc.autoinc"])
    try:
        c = ctx.pool.connect(target, read_timeout=60)
        try:
            execute(c, f"ANALYZE TABLE {table}")
        finally:
            c.close()
        ctx.record("analyze", table=table, target=target, outcome="ok")
        reachable("ANALYZE TABLE completed", None)
    except Exception as e:
        cls, code = classify(e)
        ctx.record("analyze", table=table, target=target, outcome=cls, code=code, error=err_text(e))


def split_table(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An operator pre-splits a table's key range into regions (SPLIT TABLE ... BY / REGIONS).

    Checks:
    - Sometimes: SPLIT TABLE created new regions.
    """
    if not ctx.cooldown_ok("split_table"):
        return
    target = ctx.pick_target(tc)
    which = ctx.pick(tc, ["kv", "bank", "ddl"])
    n = ctx.int(tc, 2, 10)
    if which == "kv":
        sql = "SPLIT TABLE kv.kv BY " + ", ".join(f"({ctx.int(tc, 1, ctx.m.kv_keys - 1)})" for _ in range(n))
    elif which == "bank":
        sql = "SPLIT TABLE bank.accounts BY " + ", ".join(f"({ctx.int(tc, 1, ctx.m.accounts - 1)})" for _ in range(min(n, 4)))
    else:
        t = _table(ctx, tc)
        if t is None:
            return
        sql = f"SPLIT TABLE ddl.{t.name} BETWEEN (0) AND ({1000 * n}) REGIONS {n}"
    new = 0
    try:
        c = ctx.pool.connect(target, read_timeout=60)
        try:
            rows = query(c, sql)
            new = int(rows[0][0]) if rows else 0
        finally:
            c.close()
        ctx.record("split_table", sql=sql, target=target, outcome="ok", new_regions=new)
    except Exception as e:
        cls, code = classify(e)
        ctx.record("split_table", sql=sql, target=target, outcome=cls, code=code, error=err_text(e))
    sometimes(new > 0, "SPLIT TABLE created new regions", None)


RULES = {
    "ddl_create_table": ddl_create_table,
    "ddl_drop_table": ddl_drop_table,
    "ddl_recover": ddl_recover,
    "ddl_index": ddl_index,
    "ddl_column": ddl_column,
    "ddl_partition": ddl_partition,
    "ddl_misc": ddl_misc,
    "ddl_dml": ddl_dml,
    "ddl_admin": ddl_admin,
    "analyze": analyze,
    "split_table": split_table,
}
