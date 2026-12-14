"""Rules for what LinkedIn's services do most: transactions, writes and reads.

Every rule draws its inputs, sends SQL through HAProxy or straight to one TiDB server, and
records the outcome in the model and the op log. Every write to ``kv.kv`` is also an event in
Guarantee 2's write history (``kvhist.py``), and kv_read judges point and batch gets against it;
bank_audit checks Guarantee 3 (snapshot isolation): every audit snapshot sums to the bank's
total, no balance is negative, and a re-read in the same snapshot sees the same balance;
bank_transfer checks that a transfer reads back its own debit. The other assertions mark
situations worth reaching.
"""

from __future__ import annotations

import os

import hegel
from antithesis.assertions import always, reachable, sometimes, sometimes_greater_than


from .db import classify, err_text, execute, now, query
from .model import Ctx, KeyState

G2 = {"guarantee": "guarantee-2", "property": "acked-commits-survive"}
G3 = {"guarantee": "guarantee-3", "property": "snapshot-isolation-holds"}

UNKNOWN_PENDING = 30.0
"""Seconds after a transfer's COMMIT got an unknown outcome during which an audit counts as
running while that transfer may still be resolving (its locks may not be resolved yet)."""

UNKNOWN_WINDOW = 120.0
"""Seconds a write with an unknown outcome stays possible in the model before it is pruned."""


def _session_vars(c, *, async_commit: bool, one_pc: bool, isolation: str) -> None:
    execute(c, "SET SESSION tidb_enable_async_commit = %s, tidb_enable_1pc = %s, "
               "transaction_isolation = %s, innodb_lock_wait_timeout = 5",
            (int(async_commit), int(one_pc), isolation))


def bank_transfer(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A client moves money between two accounts in one transaction, and records the outcome.

    Draws the target (HAProxy or one TiDB server), pessimistic or optimistic mode, isolation
    level, the commit path (async commit and 1PC on or off for the session), how the balance is
    checked (SELECT ... FOR UPDATE, FOR UPDATE NOWAIT, or a conditional UPDATE), the two accounts
    (often among the three hottest, so transfers contend) and an amount that may exceed the
    balance. A lost connection during COMMIT is an unknown outcome: the transfer may or may not
    have happened.

    Checks:
    - Sometimes: a pessimistic transfer committed.
    - Sometimes: an optimistic transfer committed.
    - Sometimes: an optimistic transfer failed at COMMIT with a write conflict.
    - Sometimes: a transfer failed with a deadlock or lock wait timeout.
    - Sometimes: a SELECT ... FOR UPDATE NOWAIT found the row locked.
    - Sometimes: a transfer was refused for insufficient funds.
    - Sometimes: a transfer's COMMIT lost its connection (unknown outcome).
    - Sometimes: a transfer committed with async commit and 1PC off (classic 2PC).
    - Always: a transfer that re-read its source account after the debit saw its read minus the
      amount (Guarantee 3; drawn with ``bank.readback``, not on conditional transfers).
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    optimistic = ctx.chance(tc, "bank.optimistic")
    rc = ctx.chance(tc, "bank.read_committed")
    conditional = ctx.chance(tc, "bank.conditional")
    nowait = (not conditional) and (not optimistic) and ctx.chance(tc, "bank.nowait")
    async_commit = not ctx.chance(tc, "bank.no_async_commit")
    one_pc = not ctx.chance(tc, "bank.no_1pc")
    hot = ctx.chance(tc, "bank.hot")
    hi = min(2, m.accounts - 1) if hot else m.accounts - 1
    src = ctx.int(tc, 0, hi)
    dst = ctx.int(tc, 0, hi)
    if src == dst:
        dst = (src + 1) % m.accounts
    amount = ctx.int(tc, 1, 400)
    rollback = ctx.chance(tc, "bank.rollback")
    readback = (not conditional) and ctx.chance(tc, "bank.readback")
    read_bal: int | None = None
    after_bal: int | None = None
    iso = "READ-COMMITTED" if rc else "REPEATABLE-READ"
    mode = "OPTIMISTIC" if optimistic else "PESSIMISTIC"
    stage = "connect"
    outcome, code, err = "committed", 0, ""
    with m.lock:
        m.transfers_attempted += 1
        m.transfers_in_flight += 1
    try:
        with ctx.pool.conn(target) as c:
            stage = "session"
            _session_vars(c, async_commit=async_commit, one_pc=one_pc, isolation=iso)
            stage = "begin"
            execute(c, f"BEGIN {mode}")
            stage = "read"
            if conditional:
                n = execute(c, "UPDATE bank.accounts SET balance = balance - %s, ops = ops + 1 "
                               "WHERE id = %s AND balance >= %s", (amount, src, amount))
                enough = n == 1
            else:
                lock = " FOR UPDATE NOWAIT" if nowait else ("" if optimistic else " FOR UPDATE")
                rows = query(c, f"SELECT balance FROM bank.accounts WHERE id = %s{lock}", (src,))
                enough = bool(rows) and rows[0][0] >= amount
                if enough:
                    read_bal = int(rows[0][0])
                    stage = "update"
                    execute(c, "UPDATE bank.accounts SET balance = balance - %s, ops = ops + 1 "
                               "WHERE id = %s", (amount, src))
                    if readback:
                        stage = "readback"
                        r2 = query(c, "SELECT balance FROM bank.accounts WHERE id = %s", (src,))
                        after_bal = int(r2[0][0]) if r2 else None
                        always(after_bal == read_bal - amount,
                               "a transfer re-read its source account after the debit and saw its "
                               "read minus the amount",
                               {**G3, "server": target, "mode": mode, "isolation": iso,
                                "nowait": nowait, "src": src, "amount": amount,
                                "balance_read": read_bal, "balance_after": after_bal,
                                "expected": read_bal - amount})
            if not enough:
                execute(c, "ROLLBACK")
                outcome = "insufficient"
            else:
                stage = "update"
                execute(c, "UPDATE bank.accounts SET balance = balance + %s, ops = ops + 1 "
                           "WHERE id = %s", (amount, dst))
                if rollback:
                    execute(c, "ROLLBACK")
                    outcome = "rolled_back"
                else:
                    stage = "commit"
                    execute(c, "COMMIT")
    except Exception as e:
        cls, code = classify(e)
        err = err_text(e)
        if cls == "lost" and stage == "commit":
            outcome = "unknown"
        elif cls == "lost":
            outcome = "lost_before_commit"
        elif cls == "conflict" and code == 3572:
            outcome = "nowait"
        elif cls == "conflict" and code in (1213, 1205):
            outcome = "deadlock_or_lockwait"
        elif cls == "conflict":
            outcome = "write_conflict"
        else:
            outcome = cls
    with m.lock:
        m.transfers_in_flight -= 1
        if outcome == "committed":
            m.transfers_committed += 1
        elif outcome == "unknown":
            m.transfers_unknown += 1
            m.last_unknown_transfer_at = now()
    ctx.record("bank_transfer", target=target, mode=mode, iso=iso, conditional=conditional,
               nowait=nowait, async_commit=async_commit, one_pc=one_pc, src=src, dst=dst,
               amount=amount, stage=stage, outcome=outcome, code=code, error=err,
               balance_read=read_bal, balance_after=after_bal)
    sometimes(outcome == "committed" and not optimistic, "a pessimistic transfer committed",
              {**G3, "target": target})
    sometimes(outcome == "committed" and optimistic, "an optimistic transfer committed",
              {**G3, "target": target})
    sometimes(outcome == "write_conflict" and optimistic and stage == "commit",
              "an optimistic transfer failed at COMMIT with a write conflict", {"code": code})
    sometimes(outcome == "deadlock_or_lockwait", "a transfer failed with a deadlock or lock wait timeout",
              {"code": code})
    sometimes(outcome == "nowait", "a SELECT FOR UPDATE NOWAIT found the account locked", None)
    sometimes(outcome == "insufficient", "a transfer was refused for insufficient funds", G3)
    sometimes(outcome == "unknown", "a transfer's COMMIT lost its connection (unknown outcome)",
              {**G3, "target": target, "error": err})
    sometimes(outcome == "committed" and not async_commit and not one_pc,
              "a transfer committed with async commit and 1PC off (classic 2PC)", None)


def bank_audit(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An auditor reads every balance in one snapshot, checks the sum and the signs, and records
    the result (Guarantee 3: snapshot isolation).

    Draws the target and the read style: a plain REPEATABLE-READ transaction, START TRANSACTION
    WITH CONSISTENT SNAPSHOT, a stale read (AS OF TIMESTAMP a few seconds ago on a statement or a
    read-only transaction, or tidb_read_staleness), and the replica-read mode (leader, follower,
    leader-and-follower, closest-replicas). A transactional audit sometimes (``audit.reread``)
    re-reads one account with a point get and all accounts with a scan, in the same snapshot.

    Every transfer moves money between accounts and checks the source balance in its
    transaction (SELECT ... FOR UPDATE, a conditional UPDATE, or an optimistic read whose
    conflict is caught at COMMIT), so every snapshot sums to accounts * initial balance and no
    balance is negative, whatever the transfers with unknown outcomes did. A stale snapshot from
    before setup inserted the accounts (one INSERT) is empty. An audit that errors is
    inconclusive.

    Checks:
    - Always: every audit snapshot sums to the bank's total.
    - Always: no account balance is negative in an audit snapshot.
    - Always: a transaction re-read accounts in its snapshot and saw the same balances.
    - Sometimes: an audit read its snapshot while transfers were in flight.
    - Sometimes: an audit ran while a transfer with an unknown outcome was pending.
    - Sometimes: a stale read (AS OF TIMESTAMP) returned the accounts.
    - Sometimes: a follower read returned the accounts.
    - Sometimes: a stale read was refused.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    stale = ctx.chance(tc, "audit.stale")
    replica = "leader"
    if ctx.chance(tc, "audit.replica_read"):
        replica = ctx.pick(tc, ["follower", "leader-and-follower", "closest-replicas"])
    style = (ctx.pick(tc, ["as_of", "staleness", "txn_as_of"]) if stale
             else ctx.pick(tc, ["begin", "consistent_snapshot"]))
    secs = ctx.int(tc, 1, 10)
    txn = style in ("begin", "consistent_snapshot", "txn_as_of")
    reread = txn and ctx.chance(tc, "audit.reread")
    probe = ctx.int(tc, 0, min(2, m.accounts - 1))  # one of the hottest accounts
    scan = "SELECT id, balance FROM bank.accounts ORDER BY id"
    got: list[tuple] = []
    again: list[tuple] = []
    point: list[tuple] = []
    read_ts, server = None, None
    outcome, code, err = "ok", 0, ""
    with m.lock:
        in_flight = m.transfers_in_flight
        unknown_at = m.last_unknown_transfer_at
    started = now()
    unknown_pending = unknown_at is not None and started - unknown_at <= UNKNOWN_PENDING
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "SET SESSION tidb_replica_read = %s, tidb_read_staleness = 0, "
                       "transaction_isolation = 'REPEATABLE-READ'", (replica,))
            if style == "as_of":
                got = query(c, "SELECT id, balance FROM bank.accounts AS OF TIMESTAMP "
                               f"NOW() - INTERVAL {secs} SECOND ORDER BY id")
            elif style == "staleness":
                execute(c, f"SET SESSION tidb_read_staleness = -{secs}")
                try:
                    got = query(c, scan)
                finally:
                    execute(c, "SET SESSION tidb_read_staleness = 0")
            else:
                execute(c, {"begin": "BEGIN",
                            "consistent_snapshot": "START TRANSACTION WITH CONSISTENT SNAPSHOT",
                            "txn_as_of": "START TRANSACTION READ ONLY AS OF TIMESTAMP "
                                         f"NOW() - INTERVAL {secs} SECOND"}[style])
                got = query(c, scan)
                r = query(c, "SELECT @@tidb_current_ts, @@hostname")
                read_ts, server = int(r[0][0]), r[0][1]
                if reread:
                    point = query(c, "SELECT id, balance FROM bank.accounts WHERE id = %s", (probe,))
                    again = query(c, scan)
                execute(c, "COMMIT")
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    balances = {int(i): int(b) for i, b in got}
    total = sum(balances.values())
    ok = outcome == "ok"
    full = ok and sorted(balances) == list(range(m.accounts))
    empty_stale = ok and stale and not balances   # snapshot from before setup's INSERT
    ctx.record("bank_audit", target=target, server=server, style=style, replica=replica,
               secs=secs, read_ts=read_ts, outcome=outcome, rows=len(balances), total=total,
               expected=m.bank_total, transfers_in_flight=in_flight,
               unknown_pending=unknown_pending, reread=reread, code=code, error=err)
    details = {**G3, "style": style, "replica_read": replica, "target": target, "server": server,
               "read_ts": read_ts, "stale_secs": secs if stale else None,
               "balances": [balances.get(i) for i in range(m.accounts)],
               "extra_ids": sorted(set(balances) - set(range(m.accounts))),
               "sum": total, "expected": m.bank_total, "transfers_in_flight": in_flight,
               "unknown_transfer_pending": unknown_pending,
               "transfers_unknown_so_far": m.transfers_unknown}
    if ok:
        always((full and total == m.bank_total) or empty_stale,
               "every audit snapshot sums to the bank's total", details)
        always(all(b >= 0 for b in balances.values()),
               "no account balance is negative in an audit snapshot", details)
    if ok and reread:
        again_bal = {int(i): int(b) for i, b in again}
        point_bal = {int(i): int(b) for i, b in point}
        same = again_bal == balances and point_bal.get(probe) == balances.get(probe)
        always(same, "a transaction re-read accounts in its snapshot and saw the same balances",
               {**details, "probe_id": probe, "probe_first": balances.get(probe),
                "probe_point_get": point_bal.get(probe),
                "rescan": [again_bal.get(i) for i in range(m.accounts)]})
    sometimes(full and in_flight > 0, "an audit read its snapshot while transfers were in flight",
              {**G3, "in_flight": in_flight, "style": style})
    sometimes(full and unknown_pending,
              "an audit ran while a transfer with an unknown outcome was pending",
              {**G3, "style": style, "since_unknown": round(started - unknown_at, 3) if unknown_at else None})
    sometimes(full and style == "as_of", "a stale read (AS OF TIMESTAMP) returned the accounts", None)
    sometimes(full and replica == "follower", "a follower read returned the accounts", None)
    sometimes(stale and outcome != "ok", "a stale read was refused", {"code": code, "error": err})


# --- kv -------------------------------------------------------------------------------------


def _key_state(ctx: Ctx, k: int) -> KeyState:
    ks = ctx.m.keys.get(k)
    if ks is None:
        ks = ctx.m.keys[k] = KeyState()
    return ks


def _prune(ks: KeyState, t: float) -> None:
    ks.unknown = [(v, at) for v, at in ks.unknown if t - at < UNKNOWN_WINDOW]


def kv_write(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service writes unique values to one or more keys and records each write.

    Draws the target, the statement (INSERT ... ON DUPLICATE KEY UPDATE, REPLACE, or UPDATE),
    single-key or a multi-row batch spread over several regions, autocommit or an explicit
    transaction, and the payload size. Each value comes from a counter, so any later read is
    attributable to one write. The write is recorded as in flight before it is sent; an
    acknowledged write becomes the key's acknowledged value, and a lost connection leaves it
    unknown (it may still land).

    Checks:
    - Sometimes: a multi-row write spanning several regions was acknowledged.
    - Sometimes: a write with a large payload was acknowledged.
    - Sometimes: a kv write had an unknown outcome.
    - Sometimes: a kv write overlapped another write in flight.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    batch = ctx.chance(tc, "kv.batch")
    nkeys = ctx.int(tc, 2, 16) if batch else 1
    hot = ctx.chance(tc, "kv.hot_range")
    keys = []
    for _ in range(nkeys):
        k = ctx.int(tc, 0, m.kv_keys - 1)
        keys.append(m.hot_base + (k % 10) if hot else k)
    keys = sorted(set(keys))
    stmt = ctx.pick(tc, ["upsert", "replace", "update"])
    explicit = ctx.chance(tc, "kv.explicit_txn")
    large = ctx.chance(tc, "kv.large_payload")
    pad = os.urandom(ctx.int(tc, 16, 32) * 1024) if large else b"x"
    t0 = now()
    with m.lock:
        vals = {k: next(m.next_value) for k in keys}
        overlapped = m.kv_writes_in_flight > 0
        m.kv_writes_in_flight += 1
        for k in keys:
            _key_state(ctx, k).in_flight += 1
    evs = m.hist.begin(vals, "kv_write", target)
    # Guarantee 2: per key, how many rows its UPDATE matched (None: unknown), and the index of
    # the autocommit UPDATE that failed (keys after it were never sent).
    hit: dict[int, int | None] = {k: None for k in keys}
    failed_at: int | None = None
    outcome, code, err, affected = "ok", 0, "", 0
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "SET SESSION innodb_lock_wait_timeout = 5")
            if explicit:
                execute(c, "BEGIN")
            if stmt == "update":
                for i, k in enumerate(keys):
                    failed_at = i
                    n = execute(c, "UPDATE kv.kv SET v = %s, writer = %s, pad = %s "
                                   "WHERE k = %s", (vals[k], target, pad, k))
                    hit[k] = n
                    affected += n
                failed_at = None
            else:
                verb = "REPLACE" if stmt == "replace" else "INSERT"
                tail = "" if stmt == "replace" else (" ON DUPLICATE KEY UPDATE v = VALUES(v), "
                                                     "writer = VALUES(writer), pad = VALUES(pad)")
                ph = ", ".join(["(%s, %s, %s, %s)"] * len(keys))
                args = [x for k in keys for x in (k, vals[k], target, pad)]
                affected = execute(c, f"{verb} INTO kv.kv (k, v, writer, pad) VALUES {ph}{tail}", args)
            if explicit:
                execute(c, "COMMIT")
    except Exception as e:
        cls, code = classify(e)
        outcome, err = ("unknown" if cls == "lost" else cls), err_text(e)
    t1 = now()
    for i, k in enumerate(keys):
        if outcome == "ok" or (stmt == "update" and not explicit and failed_at is not None
                               and i < failed_at):
            st = "ok" if stmt != "update" or hit[k] else "none"   # UPDATE of an absent row
        elif stmt == "update" and not explicit and failed_at is not None and i > failed_at:
            st = "none"                                           # never sent
        else:
            st = "maybe"                                          # unknown, or any error
        m.hist.finish(evs[k], st)
    with m.lock:
        m.kv_writes_in_flight -= 1
        for k in keys:
            ks = _key_state(ctx, k)
            ks.in_flight -= 1
            _prune(ks, t1)
            if outcome == "ok" and (stmt != "update" or ks.acked is not None):
                ks.acked, ks.acked_seq = vals[k], next(m.seq)
            elif outcome == "unknown":
                ks.unknown.append((vals[k], t0))
    ctx.record("kv_write", target=target, stmt=stmt, explicit=explicit, keys=keys,
               values=[vals[k] for k in keys], large=large, outcome=outcome, affected=affected,
               code=code, error=err, sent=round(t0, 3), done=round(t1, 3))
    sometimes(outcome == "ok" and len(keys) >= 4,
              "a multi-row write spanning several regions was acknowledged", {"keys": len(keys)})
    sometimes(outcome == "ok" and large, "a write with a large payload was acknowledged", None)
    sometimes(outcome == "unknown", "a kv write had an unknown outcome",
              {**G2, "error": err, "keys": keys[:8], "target": target})
    sometimes(overlapped and outcome == "ok", "a kv write overlapped another write in flight", None)


def kv_read(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service reads keys: point get, batch get, secondary-index lookup, range scan or a
    pushed-down aggregate, and records what it saw.

    Draws the target, the read shape, the keys, the replica-read mode and sometimes a stale
    read. Each statement is its own autocommit transaction, started after the read was marked
    in the model (``tidb_read_staleness`` is reset first, since pooled sessions are shared). A
    point or batch get is judged against Guarantee 2's write history (``kvhist.py``): each key
    must read as a write not overwritten before the read started, i.e. the value of the last
    write acknowledged before the read or of a write sent after it (acknowledged, unknown or in
    flight); a key whose last acknowledged write was a delete may be absent. Other shapes only
    label situations.

    Checks:
    - Always: a read that started after a write was acknowledged returned that write or a later
      one (Guarantee 2).
    - Sometimes: a read returned a value whose write had an unknown outcome.
    - Sometimes: a point get returned the key's last acknowledged value.
    - Sometimes: a secondary-index lookup found a row.
    - Sometimes: a range scan returned rows from several regions.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    shape = ctx.pick(tc, ["point", "batch", "index", "range", "aggregate"])
    replica = "leader"
    if ctx.chance(tc, "audit.replica_read"):
        replica = ctx.pick(tc, ["follower", "leader-and-follower"])
    k = ctx.int(tc, 0, m.kv_keys - 1)
    n = ctx.int(tc, 2, 20)
    with m.lock:
        ks = m.keys.get(k)
        acked = ks.acked if ks else None
        unknown_vals = {v for s in m.keys.values() for v, _ in s.unknown}
    judged = [k] if shape == "point" else list(range(k, min(k + n, m.kv_keys))) if shape == "batch" else []
    rid, rs, re = 0, 0, 0
    outcome, code, err, got = "ok", 0, "", []
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "SET SESSION tidb_replica_read = %s, tidb_read_staleness = 0", (replica,))
            rid, rs = m.hist.read_start()
            if shape == "point":
                got = query(c, "SELECT k, v FROM kv.kv WHERE k = %s", (k,))
            elif shape == "batch":
                got = query(c, "SELECT k, v FROM kv.kv WHERE k IN (" + ",".join(["%s"] * len(judged)) + ")", judged)
            elif shape == "index":
                got = query(c, "SELECT k, v FROM kv.kv USE INDEX (idx_v) WHERE v = %s",
                            (acked if acked is not None else k,))
            elif shape == "range":
                got = query(c, "SELECT k, v FROM kv.kv WHERE k BETWEEN %s AND %s ORDER BY k "
                               "LIMIT 100", (k, k + 10 * n))
            else:
                got = query(c, "SELECT COUNT(*), MAX(v) FROM kv.kv")
            re = m.hist.read_end(rid)
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    bad: list[dict] = []
    if outcome == "ok" and judged:
        seen = {int(row[0]): int(row[1]) for row in got}
        for kk in judged:
            ok_, det = m.hist.judge(kk, seen.get(kk), rs, re)
            if not ok_:
                bad.append(det)
    if rid:
        m.hist.read_done(rid)
    vals = [row[1] for row in got] if shape != "aggregate" else []
    ctx.record("kv_read", target=target, shape=shape, replica=replica, key=k, n=n, outcome=outcome,
               rows=len(got), values=vals[:20], code=code, error=err, violations=len(bad))
    if outcome == "ok" and judged:
        always(not bad, "a read that started after a write was acknowledged returned that write "
                        "or a later one",
               {**G2, "server": target, "shape": shape, "replica_read": replica,
                "keys_read": len(judged), "violations": len(bad), "first_violations": bad[:3]})
    sometimes(any(v in unknown_vals for v in vals),
              "a read returned a value whose write had an unknown outcome", None)
    sometimes(shape == "point" and outcome == "ok" and acked is not None and vals == [acked],
              "a point get returned the key's last acknowledged value",
              {**G2, "key": k, "value": acked, "server": target})
    sometimes(shape == "index" and len(got) > 0, "a secondary-index lookup found a row", None)
    sometimes_greater_than(len(got) if shape == "range" else 0, 20,
                           "a range scan returned rows from several regions", None)


def kv_delete(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service deletes one key and records it as absent once acknowledged.

    The delete is an event in Guarantee 2's write history (value: absent); an error or lost
    connection leaves it possible.

    Checks:
    - Sometimes: a delete removed an existing row.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    k = ctx.int(tc, 0, m.kv_keys - 1)
    ev = m.hist.begin({k: None}, "kv_delete", target)[k]
    outcome, code, err, n = "ok", 0, "", 0
    try:
        with ctx.pool.conn(target) as c:
            n = execute(c, "DELETE FROM kv.kv WHERE k = %s", (k,))
    except Exception as e:
        cls, code = classify(e)
        outcome, err = ("unknown" if cls == "lost" else cls), err_text(e)
    m.hist.finish(ev, "ok" if outcome == "ok" else "maybe")
    with m.lock:
        if outcome == "ok":
            _key_state(ctx, k).acked = None
    ctx.record("kv_delete", target=target, key=k, outcome=outcome, affected=n, code=code, error=err)
    sometimes(outcome == "ok" and n == 1, "a delete removed an existing row", None)


def large_txn(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A batch job writes hundreds of rows in one transaction (past async commit's 256-key
    limit, over many regions, so it takes the classic two-phase commit path), then trims old
    batches so the table stays small.

    Checks:
    - Sometimes: a large transaction (over 256 keys) committed.
    - Sometimes: a large transaction failed.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    rows = ctx.int(tc, 50, max(60, m_size(ctx, "large_txn_rows")))
    with m.lock:
        batch = next(m.next_value)
    outcome, code, err, stage = "committed", 0, "", "begin"
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "BEGIN")
            stage = "insert"
            for start in range(0, rows, 100):
                chunk = range(start, min(rows, start + 100))
                execute(c, "INSERT INTO kv.big (batch, i, v) VALUES "
                           + ", ".join(f"({batch}, {i}, {batch * 1000 + i})" for i in chunk))
            stage = "commit"
            execute(c, "COMMIT")
            with m.lock:
                m.big_batches.append(batch)
                old = m.big_batches[:-3]
                m.big_batches = m.big_batches[-3:]
            if old:
                execute(c, "DELETE FROM kv.big WHERE batch <= %s", (max(old),))
    except Exception as e:
        cls, code = classify(e)
        outcome, err = (("unknown" if stage == "commit" else "lost") if cls == "lost" else cls), err_text(e)
    ctx.record("large_txn", target=target, batch=batch, rows=rows, stage=stage, outcome=outcome,
               code=code, error=err)
    sometimes(outcome == "committed" and rows > 256, "a large transaction (over 256 keys) committed",
              {"rows": rows})
    sometimes(outcome != "committed", "a large transaction failed", {"outcome": outcome, "code": code})


def m_size(ctx: Ctx, name: str) -> int:
    return ctx.focus.sizes[name]


def savepoint_txn(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service uses a savepoint: writes a key, sets a savepoint, writes another, rolls back
    to the savepoint, and commits (only the first write survives).

    Checks:
    - Sometimes: a transaction rolled back to a savepoint and committed.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    k1 = ctx.int(tc, 0, m.kv_keys - 1)
    k2 = ctx.int(tc, 0, m.kv_keys - 1)
    with m.lock:
        v1, v2 = next(m.next_value), next(m.next_value)
    ev = m.hist.begin({k1: v1}, "savepoint_txn", target)[k1]   # v2 is rolled back: no event
    outcome, code, err = "committed", 0, ""
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "BEGIN")
            execute(c, "INSERT INTO kv.kv (k, v, writer) VALUES (%s, %s, 'sp') "
                       "ON DUPLICATE KEY UPDATE v = VALUES(v), writer = 'sp'", (k1, v1))
            execute(c, "SAVEPOINT sp1")
            execute(c, "INSERT INTO kv.kv (k, v, writer) VALUES (%s, %s, 'sp2') "
                       "ON DUPLICATE KEY UPDATE v = VALUES(v), writer = 'sp2'", (k2, v2))
            execute(c, "ROLLBACK TO SAVEPOINT sp1")
            execute(c, "RELEASE SAVEPOINT sp1")
            execute(c, "COMMIT")
    except Exception as e:
        cls, code = classify(e)
        outcome, err = ("unknown" if cls == "lost" else cls), err_text(e)
    m.hist.finish(ev, "ok" if outcome == "committed" else "maybe")
    with m.lock:
        if outcome == "committed":
            ks = _key_state(ctx, k1)
            ks.acked, ks.acked_seq = v1, next(m.seq)
            if k2 != k1:
                pass  # k2's write was rolled back
        elif outcome == "unknown":
            _key_state(ctx, k1).unknown.append((v1, now()))
    ctx.record("savepoint_txn", target=target, k1=k1, v1=v1, k2=k2, v2=v2, outcome=outcome,
               code=code, error=err)
    sometimes(outcome == "committed", "a transaction rolled back to a savepoint and committed", None)


def long_txn_begin(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A slow client opens a pessimistic transaction, locks a few keys of the hot range and
    keeps it open across later rules (long_txn_finish ends it). Other writers to those keys
    wait, time out or resolve its locks.

    At most two are open at a time; one open longer than 90 s is ended here first.

    Checks:
    - Reachable: a long transaction holds locks across rules.
    """
    m = ctx.m
    _finish_stale(ctx)
    with m.lock:
        if len(m.long_txns) >= 2:
            return
    target = ctx.pick_target(tc)
    keys = sorted({m.hot_base + ctx.int(tc, 0, 9) for _ in range(ctx.int(tc, 1, 3))})
    with m.lock:
        vals = {k: next(m.next_value) for k in keys}
    evs = m.hist.begin(vals, "long_txn", target)   # finished by _end_long
    try:
        c = ctx.pool.connect(target)
        execute(c, "BEGIN PESSIMISTIC")
        for k in keys:
            execute(c, "INSERT INTO kv.kv (k, v, writer) VALUES (%s, %s, 'long') "
                       "ON DUPLICATE KEY UPDATE v = VALUES(v), writer = 'long'", (k, vals[k]))
    except Exception as e:
        cls, code = classify(e)
        ctx.record("long_txn_begin", target=target, keys=keys, outcome=cls, code=code, error=err_text(e))
        for ev in evs.values():
            m.hist.finish(ev, "maybe")
        try:
            c.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        return
    with m.lock:
        m.long_txns.append((c, keys, vals, now(), target, evs))
    ctx.record("long_txn_begin", target=target, keys=keys, values=list(vals.values()), outcome="open")
    reachable("a long transaction holds locks across rules", {"keys": keys})


def _end_long(ctx: Ctx, entry, commit: bool, reason: str) -> None:
    c, keys, vals, started, target, evs = entry
    age = now() - started
    outcome, code, err = ("committed" if commit else "rolled_back"), 0, ""
    try:
        execute(c, "COMMIT" if commit else "ROLLBACK")
    except Exception as e:
        cls, code = classify(e)
        outcome, err = ("unknown" if cls == "lost" and commit else cls), err_text(e)
    finally:
        try:
            c.close()
        except Exception:
            pass
    for ev in evs.values():
        ctx.m.hist.finish(ev, "ok" if outcome == "committed" else "maybe")
    with ctx.m.lock:
        for k in keys:
            ks = _key_state(ctx, k)
            if outcome == "committed":
                ks.acked, ks.acked_seq = vals[k], next(ctx.m.seq)
            elif outcome == "unknown":
                ks.unknown.append((vals[k], started))
    ctx.record("long_txn_finish", target=target, keys=keys, age=round(age, 1), reason=reason,
               outcome=outcome, code=code, error=err)
    sometimes_greater_than(age if outcome == "committed" else 0, 20,
                           "a long transaction committed after being open over 20 s", None)
    sometimes(outcome not in ("committed", "rolled_back"),
              "a long transaction could not be ended cleanly", {"outcome": outcome, "code": code})


def _finish_stale(ctx: Ctx) -> None:
    with ctx.m.lock:
        t = now()
        stale = [e for e in ctx.m.long_txns if t - e[3] > 90]
        ctx.m.long_txns = [e for e in ctx.m.long_txns if t - e[3] <= 90]
    for e in stale:
        _end_long(ctx, e, commit=False, reason="stale")


def long_txn_finish(ctx: Ctx, tc: hegel.TestCase) -> None:
    """The slow client ends one of its open transactions: COMMIT (usually) or ROLLBACK.

    Checks:
    - Sometimes: a long transaction committed after being open over 20 s.
    - Sometimes: a long transaction could not be ended cleanly.
    """
    _finish_stale(ctx)
    with ctx.m.lock:
        if not ctx.m.long_txns:
            return
        i = ctx.int(tc, 0, len(ctx.m.long_txns) - 1)
        entry = ctx.m.long_txns.pop(i)
    _end_long(ctx, entry, commit=ctx.chance(tc, "long.commit"), reason="rule")


def prepared_stmt(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service uses server-side prepared statements (PREPARE / EXECUTE / DEALLOCATE), read
    and write, so the plan cache is used.

    Checks:
    - Sometimes: an EXECUTE was served from the plan cache.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    k = ctx.int(tc, 0, m.kv_keys - 1)
    write = ctx.pick(tc, [False, True])
    with m.lock:
        v = next(m.next_value)
    ev = m.hist.begin({k: v}, "prepared_stmt", target)[k] if write else None
    hit: int | None = None
    outcome, code, err, cached = "ok", 0, "", 0
    try:
        with ctx.pool.conn(target) as c:
            if write:
                execute(c, "PREPARE pw FROM 'UPDATE kv.kv SET v = ?, writer = ? WHERE k = ?'")
                execute(c, "SET @v = %s, @w = 'prep', @k = %s", (v, k))
                hit = execute(c, "EXECUTE pw USING @v, @w, @k")
                execute(c, "DEALLOCATE PREPARE pw")
            else:
                execute(c, "PREPARE pr FROM 'SELECT v FROM kv.kv WHERE k = ?'")
                for kk in (k, (k + 1) % m.kv_keys):
                    execute(c, "SET @k = %s", (kk,))
                    query(c, "EXECUTE pr USING @k")
                cached = query(c, "SELECT @@last_plan_from_cache")[0][0]
                execute(c, "DEALLOCATE PREPARE pr")
    except Exception as e:
        cls, code = classify(e)
        outcome, err = ("unknown" if cls == "lost" else cls), err_text(e)
    if ev is not None:
        # acknowledged only if the UPDATE matched the row; an error before EXECUTE is "maybe"
        m.hist.finish(ev, ("ok" if hit else "none") if outcome == "ok" else
                      ("none" if hit == 0 else "maybe"))
    with m.lock:
        ks = m.keys.get(k)
        if write and ks is not None and ks.acked is not None:
            if outcome == "ok":
                ks.acked, ks.acked_seq = v, next(m.seq)
            elif outcome == "unknown":
                ks.unknown.append((v, now()))
    ctx.record("prepared_stmt", target=target, write=write, key=k, value=v, outcome=outcome,
               cached=cached, code=code, error=err)
    sometimes(bool(cached), "an EXECUTE was served from the plan cache", None)


def autoid_insert(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service inserts rows with AUTO_INCREMENT or AUTO_RANDOM ids through a drawn server,
    and records the ids each server hands out (each TiDB server caches its own id range).

    Checks:
    - Sometimes: a server handed out an AUTO_INCREMENT id lower than one another server already had.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    rand = ctx.pick(tc, [False, True])
    table = "misc.autorand" if rand else "misc.autoinc"
    outcome, code, err, new_id, host = "ok", 0, "", None, ""
    try:
        with ctx.pool.conn(target) as c:
            execute(c, f"INSERT INTO {table} (src) VALUES (%s)", (target,))
            new_id, host = query(c, "SELECT LAST_INSERT_ID(), @@hostname")[0]
            if ctx.int(tc, 0, 19) == 0:
                execute(c, f"DELETE FROM {table} WHERE id < %s LIMIT 1000", (new_id,))
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    lower = False
    if outcome == "ok" and not rand and new_id is not None:
        with m.lock:
            lower = new_id < m.autoinc_global_max and m.autoinc_max.get(host, 0) < m.autoinc_global_max
            m.autoinc_max[host] = max(m.autoinc_max.get(host, 0), new_id)
            m.autoinc_global_max = max(m.autoinc_global_max, new_id)
    ctx.record("autoid_insert", target=target, table=table, id=new_id, host=host, outcome=outcome,
               code=code, error=err)
    sometimes(lower, "a server handed out an AUTO_INCREMENT id lower than one another server already had",
              {"host": host, "id": new_id})


def sequence_next(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service takes the next value of a SEQUENCE through a drawn server.

    Checks:
    - Reachable: NEXTVAL returned a value.
    """
    target = ctx.pick_target(tc)
    try:
        with ctx.pool.conn(target) as c:
            v = query(c, "SELECT NEXTVAL(misc.seq)")[0][0]
        ctx.record("sequence_next", target=target, value=v, outcome="ok")
        reachable("NEXTVAL returned a value", None)
    except Exception as e:
        cls, code = classify(e)
        ctx.record("sequence_next", target=target, outcome=cls, code=code, error=err_text(e))


def fk_ops(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service writes parent and child rows linked by a foreign key with ON DELETE CASCADE:
    insert a parent, insert a child (sometimes of a missing parent), or delete a parent.

    Checks:
    - Sometimes: a child insert was refused by the foreign key.
    - Sometimes: deleting a parent cascaded to its children.
    """
    target = ctx.pick_target(tc)
    op = ctx.pick(tc, ["parent", "child", "delete"])
    pid = ctx.int(tc, 0, 5)      # few parents, so deletes often find children
    cid = ctx.int(tc, 0, 300)
    outcome, code, err, n = "ok", 0, "", 0
    try:
        with ctx.pool.conn(target) as c:
            if op == "parent":
                n = execute(c, "INSERT IGNORE INTO misc.parent (id) VALUES (%s)", (pid,))
            elif op == "child":
                n = execute(c, "REPLACE INTO misc.child (id, pid) VALUES (%s, %s)", (cid, pid))
            else:
                before = query(c, "SELECT COUNT(*) FROM misc.child WHERE pid = %s", (pid,))[0][0]
                execute(c, "DELETE FROM misc.parent WHERE id = %s", (pid,))
                n = before
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    ctx.record("fk_ops", target=target, op=op, pid=pid, cid=cid, outcome=outcome, n=n, code=code, error=err)
    sometimes(outcome == "fk", "a child insert was refused by the foreign key", None)
    sometimes(op == "delete" and outcome == "ok" and n > 0, "deleting a parent cascaded to its children", None)


def ttl_insert(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service inserts events into a TTL table (rows expire one minute after created_at; a
    background TTL job deletes them every minute) and counts what is left.

    Checks:
    - Sometimes: the TTL job had deleted expired rows.
    """
    target = ctx.pick_target(tc)
    ago = ctx.int(tc, 0, 5)
    outcome, code, err, expired = "ok", 0, "", -1
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "INSERT INTO misc.ttl_events (created_at) VALUES (NOW() - INTERVAL %s MINUTE)", (ago,))
            expired = query(c, "SELECT COUNT(*) FROM misc.ttl_events WHERE created_at < NOW() - INTERVAL 3 MINUTE")[0][0]
            total = query(c, "SELECT COUNT(*) FROM misc.ttl_events")[0][0]
    except Exception as e:
        cls, code = classify(e)
        outcome, err, total = cls, err_text(e), -1
    ctx.record("ttl_insert", target=target, ago=ago, outcome=outcome, expired=expired, total=total,
               code=code, error=err)
    with ctx.m.lock:
        ttl_ran = ctx.m.last_run.setdefault("ttl_first", now()) < now() - 180
    sometimes(outcome == "ok" and ttl_ran and expired == 0, "the TTL job had deleted expired rows", None)


def bkdb_write(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A service writes to the bkdb database, the one operators back up and restore, so each
    backup captures different contents.

    Checks:
    - Sometimes: a write to bkdb was refused while it was being restored.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    i = ctx.int(tc, 0, 50)
    with m.lock:
        v = next(m.next_value)
        restoring = m.bkdb_restoring
    outcome, code, err = "ok", 0, ""
    try:
        with ctx.pool.conn(target) as c:
            execute(c, "REPLACE INTO bkdb.items (id, v) VALUES (%s, %s)", (i, v))
    except Exception as e:
        cls, code = classify(e)
        outcome, err = cls, err_text(e)
    ctx.record("bkdb_write", target=target, id=i, v=v, outcome=outcome, code=code, error=err)
    sometimes(restoring and outcome != "ok", "a write to bkdb was refused while it was being restored", None)


RULES = {
    "bank_transfer": bank_transfer,
    "bank_audit": bank_audit,
    "kv_write": kv_write,
    "kv_read": kv_read,
    "kv_delete": kv_delete,
    "large_txn": large_txn,
    "savepoint_txn": savepoint_txn,
    "long_txn_begin": long_txn_begin,
    "long_txn_finish": long_txn_finish,
    "prepared_stmt": prepared_stmt,
    "autoid_insert": autoid_insert,
    "sequence_next": sequence_next,
    "fk_ops": fk_ops,
    "ttl_insert": ttl_insert,
    "bkdb_write": bkdb_write,
}
