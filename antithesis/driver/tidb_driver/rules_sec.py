"""Security rules: users, roles, GRANT / REVOKE / DROP USER, and access as those users.

Privilege changes are issued through HAProxy or on a chosen TiDB server; access is tried on a
drawn server, by a fresh login or an existing session, so a change made on one server is used
on another (sut-analysis.md, "Privilege change and propagation"). ``UserState`` keeps what
each user should be allowed, for the exploration assertions; Guarantee 1's model and check live
in ``privcheck.py``: every privilege change is bracketed by ``ctx.priv.begin`` / ``end`` with the
server that ran it, and ``sec_access`` judges each statement against it.
"""

from __future__ import annotations

import hegel
from antithesis.assertions import always, reachable, sometimes

from .db import HAPROXY, classify, err_text, execute, now, query
from .model import LEVEL_OBJ, LEVELS, PRIVS, Ctx, RoleState, UserState
from .privcheck import GUARANTEE, WINDOW_OTHER_S, server_of

SELECT_READS_COLUMNS = [
    "SELECT v FROM secdb.data WHERE id = 1",
    "SELECT COUNT(v) FROM secdb.data",
    "SELECT SUM(v) FROM secdb.data WHERE id > 0",
]
"""SELECT forms that read a column (TiDB checks SELECT per column read)."""
SELECT_NO_COLUMNS = [
    "SELECT COUNT(*) FROM secdb.data",
    "SELECT 1 FROM secdb.data LIMIT 1",
]
"""SELECT forms that read no column: they still need SELECT on the table (MySQL; TiDB v8.5.2
checks it per table), and Guarantee 1 judges them under their own message."""
ACCESS_SQL = {
    "SELECT": SELECT_READS_COLUMNS[0],
    "INSERT": "INSERT INTO secdb.data (id, v) VALUES (%s, 0) ON DUPLICATE KEY UPDATE v = v",
    "UPDATE": "UPDATE secdb.data SET v = v + 1 WHERE id = 1",
    "DELETE": "DELETE FROM secdb.data WHERE id = %s",
    "CREATE": "CREATE TABLE IF NOT EXISTS secdb.tmp_%s (id INT PRIMARY KEY)",
    "DROP": "DROP TABLE IF EXISTS secdb.tmp_%s",
}


def _admin(ctx: Ctx, target: str, sql: str, args=None, *, kind: str = "",
           add: list[tuple] = (), remove: list[tuple] = ()) -> tuple[str, int, str, str]:
    """Run one admin statement as root. Returns (outcome, code, error, server).

    A privilege change (``add`` / ``remove`` facts, see privcheck.py) first asks the session
    which TiDB server it is on, then is recorded in Guarantee 1's model around the statement.
    ``server`` is that TiDB server, or the target if it wasn't asked."""
    server = target
    ch = None
    try:
        with ctx.pool.conn(target) as c:
            if add or remove:
                server = server_of(c)
                ch = ctx.priv.begin(kind, sql, server, add=add, remove=remove)
            execute(c, sql, args)
        out, code, err = "ok", 0, ""
    except Exception as e:
        cls, code = classify(e)
        out, err = ("unknown" if cls == "lost" else cls), err_text(e)
    if ch is not None:
        ctx.priv.end(ch, out, code)
    return out, code, err, server


def _mark(st: UserState, kind: str, server: str) -> None:
    st.last_change = (kind, server, now())


def sec_create_user(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator creates a workload user (sometimes with ACCOUNT LOCK).

    Checks:
    - Sometimes: a workload user was created.
    """
    m = ctx.m
    u = ctx.pick(tc, list(m.users))
    target = ctx.pick_target(tc)
    locked = ctx.chance(tc, "sec.lock_account")
    with m.lock:
        pw = f"pw-{u}-{next(m.next_value)}"
    lock = " ACCOUNT LOCK" if locked else ""
    out, code, err, server = _admin(ctx, target, f"CREATE USER '{u}'@'%' IDENTIFIED BY '{pw}'{lock}",
                                    kind="create_user", add=[("exists", u)])
    with m.lock:
        if out == "ok":
            m.users[u] = UserState(exists=True, password=pw, locked=locked)
            _mark(m.users[u], "create", server)
    if out == "ok":
        ctx.pool.drop_user(u)  # sessions of the old incarnation, under its old password
    ctx.record("sec_create_user", user=u, target=target, locked=locked, outcome=out, code=code, error=err)
    sometimes(out == "ok", "a workload user was created", None)


def sec_drop_user(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator drops a workload user. Its open sessions are not killed (TiDB doesn't),
    and the driver keeps them, so later statements on them are tried.

    Checks:
    - Sometimes: a workload user with privileges was dropped.
    """
    m = ctx.m
    u = ctx.pick(tc, list(m.users))
    target = ctx.pick_target(tc)
    with m.lock:
        had = bool(m.users[u].privs)
    out, code, err, server = _admin(ctx, target, f"DROP USER IF EXISTS '{u}'@'%'",
                                    kind="drop_user", remove=ctx.priv.account_keys(u))
    with m.lock:
        if out == "ok":
            # keep the password: the driver's pooled sessions of this user stay usable
            m.users[u] = UserState(password=m.users[u].password)
            _mark(m.users[u], "drop", server)
    ctx.record("sec_drop_user", user=u, target=target, server=server, outcome=out, code=code, error=err)
    sometimes(out == "ok" and had, "a workload user with privileges was dropped", None)


def sec_alter_user(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator changes a user's password, or locks or unlocks the account.

    Checks:
    - Sometimes: a user's password was changed.
    - Sometimes: an account was locked.
    """
    m = ctx.m
    u = ctx.pick(tc, list(m.users))
    target = ctx.pick_target(tc)
    what = ctx.pick(tc, ["password", "lock", "unlock"])
    with m.lock:
        pw = f"pw-{u}-{next(m.next_value)}"
    sql = {"password": f"ALTER USER '{u}'@'%' IDENTIFIED BY '{pw}'",
           "lock": f"ALTER USER '{u}'@'%' ACCOUNT LOCK",
           "unlock": f"ALTER USER '{u}'@'%' ACCOUNT UNLOCK"}[what]
    out, code, err, server = _admin(ctx, target, sql)
    with m.lock:
        st = m.users[u]
        if out == "ok":
            if what == "password":
                st.password = pw
            else:
                st.locked = what == "lock"
            _mark(st, what, server)
    if out == "ok" and what == "password":
        ctx.pool.drop_user(u)
    ctx.record("sec_alter_user", user=u, target=target, what=what, outcome=out, code=code, error=err)
    sometimes(out == "ok" and what == "password", "a user's password was changed", None)
    sometimes(out == "ok" and what == "lock", "an account was locked", None)


def sec_rename_user(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator renames a workload user to a free workload-user name.

    Checks:
    - Sometimes: a user was renamed.
    """
    m = ctx.m
    target = ctx.pick_target(tc)
    with m.lock:
        have = [u for u, s in m.users.items() if s.exists]
        free = [u for u, s in m.users.items() if not s.exists]
    if not have or not free:
        return
    a, b = ctx.pick(tc, have), ctx.pick(tc, free)
    # Guarantee 1: a's account is removed; b may now hold anything a held.
    out, code, err, server = _admin(ctx, target, f"RENAME USER '{a}'@'%' TO '{b}'@'%'", kind="rename_user",
                                    remove=ctx.priv.account_keys(a), add=ctx.priv.account_keys(b))
    with m.lock:
        if out == "ok":
            m.users[b], m.users[a] = m.users[a], UserState()
            _mark(m.users[b], "rename", server)
            _mark(m.users[a], "rename", server)
    ctx.pool.drop_user(a)
    ctx.record("sec_rename_user", src=a, dst=b, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok", "a user was renamed", None)


def _pick_user(ctx: Ctx, tc: hegel.TestCase) -> str:
    """Mostly an existing workload user; sometimes any (a statement about a missing user is
    a realistic operator mistake, refused by TiDB)."""
    with ctx.m.lock:
        have = [u for u, s in ctx.m.users.items() if s.exists]
    if have and ctx.int(tc, 0, 9) > 0:
        return ctx.pick(tc, have)
    return ctx.pick(tc, list(ctx.m.users))


def sec_grant(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator grants a privilege on secdb to a user, at the global (*.*), database
    (secdb.*) or table (secdb.data) level, sometimes WITH GRANT OPTION, through a drawn server.

    Checks:
    - Sometimes: a GRANT succeeded on one TiDB server, chosen directly.
    """
    m = ctx.m
    u = _pick_user(ctx, tc)
    priv = ctx.pick(tc, PRIVS)
    level = ctx.pick(tc, LEVELS)
    target = ctx.pick_target(tc)
    opt = " WITH GRANT OPTION" if ctx.chance(tc, "sec.grant_option") else ""
    out, code, err, server = _admin(ctx, target, f"GRANT {priv} ON {LEVEL_OBJ[level]} TO '{u}'@'%'{opt}",
                                    kind="grant", add=[("u", u, level, priv)])
    with m.lock:
        st = m.users[u]
        if out == "ok":
            st.privs.add((level, priv))
            _mark(st, "grant", server)
    ctx.record("sec_grant", user=u, priv=priv, level=level, target=target, outcome=out, code=code, error=err)
    sometimes(out == "ok" and target != HAPROXY, "a GRANT succeeded on one TiDB server, chosen directly",
              {"target": target})


def sec_revoke(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator revokes a privilege the model says the user has (or, sometimes, all of
    them), through a drawn server.

    Checks:
    - Sometimes: a REVOKE of a held privilege succeeded.
    - Sometimes: REVOKE ALL PRIVILEGES succeeded.
    """
    m = ctx.m
    u = _pick_user(ctx, tc)
    target = ctx.pick_target(tc)
    with m.lock:
        held = sorted(m.users[u].privs)
    revoke_all = not held or ctx.int(tc, 0, 9) == 0
    if revoke_all:
        # TiDB turns this into a global-level REVOKE: db- and table-level grants stay.
        sql = f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM '{u}'@'%'"
        level, priv = "all", "ALL"
        facts = ctx.priv.user_keys(u, ["global"])
    else:
        level, priv = ctx.pick(tc, held)
        sql = f"REVOKE {priv} ON {LEVEL_OBJ[level]} FROM '{u}'@'%'"
        facts = [("u", u, level, priv)]
    out, code, err, server = _admin(ctx, target, sql, kind="revoke", remove=facts)
    with m.lock:
        st = m.users[u]
        if out == "ok":
            if revoke_all:
                st.privs = {(lv, p) for lv, p in st.privs if lv != "global"}
            else:
                st.privs.discard((level, priv))
            _mark(st, "revoke", server)
    ctx.record("sec_revoke", user=u, priv=priv, level=level, target=target, server=server, outcome=out,
               code=code, error=err)
    sometimes(out == "ok" and not revoke_all, "a REVOKE of a held privilege succeeded", None)
    sometimes(out == "ok" and revoke_all, "REVOKE ALL PRIVILEGES succeeded", None)


def sec_role(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator manages roles: create a role, grant a privilege to it, grant it to a
    user, set it as the user's default role, revoke it, or drop it.

    Checks:
    - Sometimes: a role was granted to a user and made a default role.
    - Sometimes: a role held by a user was dropped.
    """
    m = ctx.m
    with m.lock:
        have = [r for r, s in m.roles.items() if s.exists]
    # Mostly an existing role; a missing one is usually created first.
    r = ctx.pick(tc, have) if have and ctx.int(tc, 0, 9) > 0 else ctx.pick(tc, list(m.roles))
    u = _pick_user(ctx, tc)
    target = ctx.pick_target(tc)
    if r not in have and ctx.int(tc, 0, 3) > 0:
        op = "create"
    else:
        op = ctx.pick(tc, ["create", "grant_priv", "grant_role", "grant_role", "default",
                           "revoke_role", "drop"])
    priv = ctx.pick(tc, PRIVS)
    level = ctx.pick(tc, LEVELS)
    sql = {
        "create": f"CREATE ROLE IF NOT EXISTS '{r}'@'%'",
        "grant_priv": f"GRANT {priv} ON {LEVEL_OBJ[level]} TO '{r}'@'%'",
        "grant_role": f"GRANT '{r}'@'%' TO '{u}'@'%'",
        "default": f"SET DEFAULT ROLE ALL TO '{u}'@'%'",
        "revoke_role": f"REVOKE '{r}'@'%' FROM '{u}'@'%'",
        "drop": f"DROP ROLE IF EXISTS '{r}'@'%'",
    }[op]
    change = {  # Guarantee 1's facts each role statement adds or removes
        "grant_priv": {"kind": "grant_role_priv", "add": [("r", r, level, priv)]},
        "grant_role": {"kind": "grant_role", "add": [("edge", u, r)]},
        "revoke_role": {"kind": "revoke_role", "remove": [("edge", u, r)]},
        "drop": {"kind": "drop_role", "remove": ctx.priv.role_keys(r)},
    }.get(op, {})
    out, code, err, server = _admin(ctx, target, sql, **change)
    held_by_user = False
    with m.lock:
        rs, us = m.roles[r], m.users[u]
        held_by_user = any(r in s.roles for s in m.users.values())
        if out == "ok":
            if op == "create":
                rs.exists = True
            elif op == "grant_priv":
                rs.privs.add((level, priv))
            elif op == "grant_role":
                us.roles.add(r)
            elif op == "default":
                us.default_roles = set(us.roles)
            elif op == "revoke_role":
                us.roles.discard(r)
                us.default_roles.discard(r)
            elif op == "drop":
                m.roles[r] = RoleState()
                for s in m.users.values():
                    s.roles.discard(r)
                    s.default_roles.discard(r)
            _mark(us, f"role_{op}", server)
    ctx.record("sec_role", role=r, user=u, op=op, priv=priv, level=level, target=target,
               outcome=out, code=code, error=err)
    sometimes(out == "ok" and op == "default" and bool(us.roles),
              "a role was granted to a user and made a default role", None)
    sometimes(out == "ok" and op == "drop" and held_by_user, "a role held by a user was dropped", None)


def _expected(st: UserState, roles: dict[str, RoleState], priv: str, with_roles: bool) -> bool:
    if not st.exists or st.locked:
        return False
    privs = set(st.privs)
    if with_roles:
        for r in st.roles:
            privs |= roles[r].privs
    return any(p == priv for _, p in privs)


def sec_access(ctx: Ctx, tc: hegel.TestCase) -> None:
    """A workload user runs a statement that needs one privilege (SELECT, INSERT, UPDATE,
    DELETE, CREATE or DROP on secdb), on a drawn server, by a fresh login or on an existing
    session, sometimes after SET ROLE ALL, and records whether it was allowed or denied next to
    what the model expects. Guarantee 1 is judged here.

    A SELECT is drawn from forms that read a column, or (probability
    ``sec.select_no_columns``) from forms that read none (``COUNT(*)``, ``SELECT 1``), which are
    judged under their own message. The user and privilege are drawn at random or (probability ``sec.probe_revoked``) from the
    pairs whose privilege the model holds as revoked. The session reports its TiDB server
    (``SELECT @@hostname``) before the statement. Guarantee 1's model (privcheck.py) then says
    whether the statement must be refused: the privilege is absent at every level and through
    every role, at least one of those removals was an acknowledged revocation, and the session
    logged in after each removal had reached its server (0 s on the server that ran it, 10 s on
    any other). A refused login counts as refused; an error that is not an access denial
    (timeout, region unavailable) is inconclusive and not judged. A fresh login by a user whose
    DROP USER had reached the server must be refused.

    Checks:
    - Always (Guarantee 1): a statement needing a revoked privilege was refused.
    - Always (Guarantee 1): a SELECT that reads no column, needing a revoked privilege, was
      refused.
    - Always (Guarantee 1): a dropped user's new login was refused.
    - Sometimes (Guarantee 1): a revoked privilege was checked on a different TiDB server
      within 10 s of the REVOKE.
    - Sometimes: a statement was denied on a server other than the one that ran the REVOKE.
    - Sometimes: a statement was allowed on a server other than the one that ran the GRANT.
    - Sometimes: an existing session of a dropped user was refused.
    - Sometimes: a login was refused for a dropped or locked user.
    - Sometimes: a statement was allowed through a role.
    - Sometimes: a workload user's statement was allowed.
    - Sometimes: a workload user's statement was denied.
    """
    m = ctx.m
    u = _pick_user(ctx, tc)
    priv = ctx.pick(tc, PRIVS)
    if ctx.chance(tc, "sec.probe_revoked"):
        pairs = ctx.priv.revoked_pairs()
        if pairs:
            u, priv = ctx.pick(tc, pairs)
    target = ctx.pick_target(tc)
    fresh = ctx.chance(tc, "sec.fresh_login")
    set_role = ctx.chance(tc, "sec.set_role")
    arg = ctx.int(tc, 10, 40)
    sql = ACCESS_SQL[priv]
    no_columns = False
    if priv == "SELECT":
        no_columns = ctx.chance(tc, "sec.select_no_columns")
        sql = ctx.pick(tc, SELECT_NO_COLUMNS if no_columns else SELECT_READS_COLUMNS)
    with m.lock:
        st = m.users[u]
        pw = st.password
        exp_direct = _expected(st, m.roles, priv, False)
        exp_role = _expected(st, m.roles, priv, True)
        change = st.last_change
        dropped = (not st.exists) and change is not None and change[0] == "drop"
    if not pw:
        # never created (or dropped): try with the last known password scheme
        pw = f"pw-{u}-0"
    if not fresh:
        # An existing session means one this user already has open, wherever it is.
        idle = ctx.pool.idle_targets(u, pw)
        if idle:
            target = ctx.pick(tc, idle)
    args = (arg,) if "%s" in sql else None
    stage = "login"
    outcome, code, err = "allowed", 0, ""
    t_before = now()
    login = t_before
    sent = None
    server = target if target != HAPROXY else None
    new_session = False
    try:
        with ctx.pool.conn(target, u, pw, fresh=fresh) as c:
            login = getattr(c, "wl_login_sent", t_before)
            new_session = login >= t_before
            stage = "session"
            server = server_of(c)
            stage = "statement"
            if set_role:
                execute(c, "SET ROLE ALL")
            sent = now()
            execute(c, sql, args)
    except Exception as e:
        cls, code = classify(e)
        err = err_text(e)
        if cls == "denied":
            outcome = "login_denied" if stage == "login" else "denied"
        else:
            outcome = cls
        if stage == "login":
            new_session = True  # only a new session logs in
    done = now()
    # --- Guarantee 1 -------------------------------------------------------------------------
    verdict = ctx.priv.judge_priv(u, priv, login, server)
    revs = verdict["revocations"]
    latest = revs[0] if revs else None
    at = sent if sent is not None else login
    stmt = sql % arg if args else sql
    obj = f"secdb.tmp_{arg}" if priv in ("CREATE", "DROP") else "secdb.data"
    details = {
        **GUARANTEE, "user": u, "privilege": priv, "object": obj,
        "revoke_server": latest["server"] if latest else None, "check_server": server,
        "seconds_since_revoke": round(at - latest["since"], 3) if latest else None,
        "login_seconds_after_revoke": round(login - latest["since"], 3) if latest else None,
        "revoke_kind": latest["kind"] if latest else None,
        "revoke_statement": latest["stmt"] if latest else None,
        "statement": stmt, "result": outcome, "code": code, "error": err, "target": target,
        "fresh_session": new_session, "set_role": set_role, "revocations": revs[:6],
    }
    conclusive = outcome in ("allowed", "denied", "login_denied")
    if verdict["must_refuse"] and conclusive:
        if no_columns:
            always(outcome != "allowed",
                   "a SELECT that reads no column, needing a revoked privilege, was refused", details)
        else:
            always(outcome != "allowed", "a statement needing a revoked privilege was refused", details)
    if new_session:
        dropped_at = ctx.priv.judge_login(u, login, server)
        if dropped_at is not None and (stage != "login" or outcome == "login_denied"):
            always(stage == "login", "a dropped user's new login was refused",
                   {**GUARANTEE, "user": u, "drop_server": dropped_at["server"], "check_server": server,
                    "seconds_since_drop": round(login - dropped_at["since"], 3),
                    "drop_statement": dropped_at["stmt"], "statement": stmt if stage != "login" else None,
                    "result": outcome, "code": code, "error": err, "target": target})
    sometimes(verdict["revoked_now"] and sent is not None and latest is not None
              and latest["server"] is not None and server is not None and latest["server"] != server
              and 0 <= sent - latest["since"] < WINDOW_OTHER_S,
              "a revoked privilege was checked on a different TiDB server within 10 s of the REVOKE",
              details)
    # --- exploration -------------------------------------------------------------------------
    since = round(now() - change[2], 2) if change else None
    ctx.record("sec_access", user=u, priv=priv, target=target, server=server, fresh=fresh,
               new_session=new_session, set_role=set_role, outcome=outcome,
               expected_direct=exp_direct, expected_with_roles=exp_role,
               last_change=change[0] if change else None, change_server=change[1] if change else None,
               since_change=since, code=code, error=err, latency=round(done - t_before, 3),
               g1_must_refuse=verdict["must_refuse"], g1_revoked_now=verdict["revoked_now"],
               g1_latest=latest, statement=stmt)
    other_server = (change is not None and change[1] not in (None, HAPROXY) and server is not None
                    and change[1] != server)
    sometimes(outcome == "denied" and other_server and change[0] == "revoke",
              "a statement was denied on a server other than the one that ran the REVOKE",
              {"user": u, "priv": priv, "target": target, "server": server, **GUARANTEE})
    sometimes(outcome == "allowed" and other_server and change[0] == "grant",
              "a statement was allowed on a server other than the one that ran the GRANT",
              {"user": u, "priv": priv, "target": target, "server": server})
    sometimes(dropped and not fresh and stage == "statement" and outcome == "denied",
              "an existing session of a dropped user was refused", {"user": u})
    sometimes(outcome == "login_denied" and (dropped or st.locked),
              "a login was refused for a dropped or locked user", {"user": u, "code": code, **GUARANTEE})
    sometimes(outcome == "allowed" and exp_role and not exp_direct,
              "a statement was allowed through a role", {"user": u, "priv": priv})
    sometimes(outcome == "allowed", "a workload user's statement was allowed", None)
    sometimes(outcome == "denied", "a workload user's statement was denied", None)


def sec_show_grants(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator lists a user's grants on a drawn server.

    Checks:
    - Reachable: SHOW GRANTS listed a workload user's grants.
    """
    u = ctx.pick(tc, list(ctx.m.users))
    target = ctx.pick_target(tc)
    try:
        with ctx.pool.conn(target) as c:
            rows = query(c, f"SHOW GRANTS FOR '{u}'@'%'")
        ctx.record("sec_show_grants", user=u, target=target, outcome="ok", grants=[r[0] for r in rows][:10])
        reachable("SHOW GRANTS listed a workload user's grants", None)
    except Exception as e:
        cls, code = classify(e)
        ctx.record("sec_show_grants", user=u, target=target, outcome=cls, code=code, error=err_text(e))


def sec_flush(ctx: Ctx, tc: hegel.TestCase) -> None:
    """An administrator runs FLUSH PRIVILEGES on a drawn server (a full privilege reload).

    Checks:
    - Reachable: FLUSH PRIVILEGES ran.
    """
    target = ctx.pick_target(tc)
    out, code, err, _ = _admin(ctx, target, "FLUSH PRIVILEGES")
    ctx.record("sec_flush", target=target, outcome=out, code=code, error=err)
    if out == "ok":
        reachable("FLUSH PRIVILEGES ran", None)


RULES = {
    "sec_create_user": sec_create_user,
    "sec_drop_user": sec_drop_user,
    "sec_alter_user": sec_alter_user,
    "sec_rename_user": sec_rename_user,
    "sec_grant": sec_grant,
    "sec_revoke": sec_revoke,
    "sec_role": sec_role,
    "sec_access": sec_access,
    "sec_show_grants": sec_show_grants,
    "sec_flush": sec_flush,
}
