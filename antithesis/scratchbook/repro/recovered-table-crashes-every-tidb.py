#!/usr/bin/env python3
"""Reproduce: a table recovered with FLASHBACK/RECOVER TABLE keeps a half-dropped column, and the
next ADD COLUMN makes every TiDB server panic while loading the schema (partitioned table).

Plain SQL in three sessions; runs from the driver container (python3 + pymysql):
  python3 repro.py [--mode flashback|recover] [--nonpartitioned] [--host linkedin-tidb-tidb1]

Steps (metadata lock on, the default):
  S1  CREATE TABLE test.t (...) PARTITION BY HASH(id) PARTITIONS 4; INSERT two rows
  S3  BEGIN; SELECT * FROM test.t;            -- holds the metadata lock on the old schema version
  S1  ALTER TABLE test.t DROP COLUMN x;       -- blocks once x is committed as 'write only'
      (wait until ADMIN SHOW DDL JOBS shows the drop column job in 'write only')
  S2  DROP TABLE test.t;                      -- queued; its start ts sees x in 'write only'
  S3  COMMIT;                                 -- both DDLs finish
  S1  FLASHBACK TABLE test.t;  (or RECOVER TABLE test.t)
  S1  ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9;
"""
import argparse
import json
import threading
import time
import urllib.request

import pymysql

T0 = time.time()


def log(msg):
    print(f"[{time.time() - T0:7.2f}s] {msg}", flush=True)


def conn(host, timeout=120):
    return pymysql.connect(host=host, port=4000, user="root", password="", autocommit=True,
                           connect_timeout=10, read_timeout=timeout, write_timeout=timeout)


def q(c, sql):
    with c.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall() if cur.description else None


def ddl_jobs(c, n=6):
    rows = q(c, f"ADMIN SHOW DDL JOBS {n} WHERE table_name = 't'")
    # job_id, db, table, job_type, schema_state, schema_id, table_id, row_count, create_time,
    # start_time, end_time, state  (column set differs slightly per version; print raw)
    return rows


def print_jobs(c, title):
    log(f"--- ADMIN SHOW DDL JOBS ({title})")
    for r in ddl_jobs(c, 10):
        print("    " + " | ".join(str(x) for x in r), flush=True)


def table_info_http(host):
    """Raw stored table info via the TiDB status API (shows non-public columns and their state)."""
    try:
        with urllib.request.urlopen(f"http://{host}:10080/schema/test/t", timeout=10) as r:
            ti = json.load(r)
        return [(col["name"]["L"], col["offset"], col["state"], col["id"]) for col in ti["cols"]]
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


class Bg(threading.Thread):
    def __init__(self, name, host, sql):
        super().__init__(daemon=True)
        self.name_, self.host, self.sql = name, host, sql
        self.result, self.error, self.t_done = None, None, None

    def run(self):
        c = conn(self.host, timeout=300)
        try:
            t = time.time()
            q(c, self.sql)
            self.result = "ok"
            log(f"{self.name_}: '{self.sql}' returned ok after {time.time() - t:.2f}s")
        except Exception as e:  # noqa: BLE001
            self.error = e
            log(f"{self.name_}: '{self.sql}' failed: {e}")
        finally:
            self.t_done = time.time()
            c.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="linkedin-tidb-tidb1")
    ap.add_argument("--mode", choices=["flashback", "recover"], default="flashback")
    ap.add_argument("--nonpartitioned", action="store_true")
    a = ap.parse_args()
    h = a.host
    part = "" if a.nonpartitioned else " PARTITION BY HASH(id) PARTITIONS 4"

    s1 = conn(h)
    log(f"version: {q(s1, 'SELECT tidb_version()')[0][0].splitlines()[:3]}")
    log(f"tidb_enable_metadata_lock = {q(s1, 'SELECT @@global.tidb_enable_metadata_lock')[0][0]}")
    q(s1, "DROP TABLE IF EXISTS test.t")
    create = ("CREATE TABLE test.t (id BIGINT PRIMARY KEY, a INT, b VARCHAR(64), c BIGINT, x INT)"
              + part)
    log(f"S1: {create}")
    q(s1, create)
    q(s1, "INSERT INTO test.t VALUES (1, 1, 'a', 1, 1), (2, 2, 'b', 2, 2)")

    s3 = conn(h)
    log("S3: BEGIN; SELECT * FROM test.t")
    q(s3, "BEGIN")
    log(f"S3 sees: {q(s3, 'SELECT * FROM test.t ORDER BY id')}")

    dropcol = Bg("S1", h, "ALTER TABLE test.t DROP COLUMN x")
    log("S1: ALTER TABLE test.t DROP COLUMN x (background)")
    dropcol.start()
    mon = conn(h)
    deadline = time.time() + 60
    while True:
        jobs = [r for r in ddl_jobs(mon) if "drop column" in str(r[3]).lower()
                and str(r[-1]).lower() not in ("synced", "done", "cancelled")]
        if jobs and str(jobs[0][4]).lower() == "write only":
            log(f"drop column job {jobs[0][0]} is in 'write only' (state {jobs[0][-1]})")
            break
        if time.time() > deadline:
            raise SystemExit("drop column never reached write only")
        time.sleep(0.2)
    time.sleep(1.5)
    log(f"stored columns now: {table_info_http(h)}")

    droptbl = Bg("S2", h, "DROP TABLE test.t")
    log("S2: DROP TABLE test.t (background)")
    droptbl.start()
    time.sleep(2)
    print_jobs(mon, "after DROP TABLE queued")

    log("S3: COMMIT")
    q(s3, "COMMIT")
    dropcol.join(120)
    droptbl.join(120)
    print_jobs(mon, "after both DDLs")

    stmt = "FLASHBACK TABLE test.t" if a.mode == "flashback" else "RECOVER TABLE test.t"
    log(f"S1: {stmt}")
    t = time.time()
    q(s1, stmt)
    log(f"{stmt} ok after {time.time() - t:.2f}s")
    log("SHOW CREATE TABLE test.t:\n" + q(s1, "SHOW CREATE TABLE test.t")[0][1])
    log(f"SELECT: {q(s1, 'SELECT * FROM test.t ORDER BY id')}")
    log(f"stored columns (name, offset, state, id) via :10080/schema/test/t: {table_info_http(h)}")

    log("S1: ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9")
    t = time.time()
    try:
        q(conn(h, timeout=90), "ALTER TABLE test.t ADD COLUMN y INT DEFAULT 9")
        log(f"ADD COLUMN ok after {time.time() - t:.2f}s")
    except Exception as e:  # noqa: BLE001
        log(f"ADD COLUMN failed after {time.time() - t:.2f}s: {e}")

    # Probe every server for a while.
    for i in range(12):
        time.sleep(5)
        status = {}
        for n in (1, 2, 3):
            host = f"linkedin-tidb-tidb{n}"
            try:
                c = conn(host, timeout=10)
                r = q(c, "SELECT * FROM test.t ORDER BY id")
                status[n] = f"ok {r}"
                c.close()
            except Exception as e:  # noqa: BLE001
                status[n] = f"ERR {str(e)[:80]}"
        log(f"probe {i}: {status}")
    try:
        c = conn(h, timeout=10)
        log("SHOW CREATE TABLE test.t (final):\n" + q(c, "SHOW CREATE TABLE test.t")[0][1])
        print_jobs(c, "final")
        log(f"stored columns final: {table_info_http(h)}")
    except Exception as e:  # noqa: BLE001
        log(f"final inspection failed: {e}")


if __name__ == "__main__":
    main()
