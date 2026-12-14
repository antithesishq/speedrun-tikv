"""Guarantee 1's model and check: revoked access is denied.

The model keeps, for every workload user and role, one *fact* per thing a privilege change can
add or remove, and for each fact whether the privilege tables certainly lack it right now, and
since when:

- ``("u", user, level, priv)``: a direct privilege (levels global ``*.*``, db ``secdb.*``,
  table ``secdb.data``);
- ``("r", role, level, priv)``: a privilege held by a role;
- ``("edge", user, role)``: a role granted to a user;
- ``("exists", user)``: the account exists.

A change is *added* by GRANT, GRANT role, CREATE USER, RENAME USER (to the new name) and
*removed* by REVOKE, REVOKE role, DROP USER, DROP ROLE, RENAME USER (from the old name). A
fact is **absent** only when the model is sure: an acknowledged removal, with no add that may
have landed after it. Adds with an unknown outcome (lost connection, timeout, or any error but a
few refused before the grant tables are touched) may still land, now or later, so they make the
fact *not absent* until a removal sent at least ``UNKNOWN_SETTLE_S`` after that add was sent is
acknowledged. An add still in flight, or one that finished after a removal was sent (their order
is unknown), also leaves the fact not absent. The check never asserts on a fact that isn't
absent.

Each removal records the monotonic time its acknowledgement arrived and the TiDB server that ran
it (``SELECT @@hostname`` on the same session just before the statement, so a change sent
through HAProxy still has a server). A statement is judged only if its session logged in after
every removal it relies on had propagated: at once on the server that ran the removal (TiDB
reloads its own privilege cache before the statement returns), ``WINDOW_OTHER_S`` later on any
other server, or when either server is unknown (property file, "Designed propagation delay").

Roles: a privilege can also come through a role, so a user's privilege counts as revoked only if
every direct level is absent and, for every role, either the user-role edge or all of that
role's grants of the privilege are absent. Sessions that existed before the revocation are not
judged (Guarantee 1's check covers new sessions only).

``REVOKE ALL PRIVILEGES, GRANT OPTION FROM u`` removes only global-level privileges in TiDB
(the parser turns it into a global-level REVOKE, ``pkg/parser/parser.y`` RevokeRoleStmt), so
the model removes only the global facts.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any

from .db import HOSTS, now, query

GUARANTEE = {"guarantee": "guarantee-1", "property": "revoked-access-denied"}

WINDOW_OTHER_S = 10.0
"""Propagation window on a TiDB server other than the one that ran the revoke (etcd watch +
5 ms batching + a full privilege reload; property file "Designed propagation delay")."""
UNKNOWN_SETTLE_S = 120.0
"""How long an add with an unknown outcome may still land. TiDB may keep one statement in its
own backoff for 40-80 s under faults (sut-analysis.md); 120 s leaves margin. A removal sent at
least this long after the unknown add was sent is ordered after it."""
DEFINITE_FAIL = {1064, 1133, 1396, 1410, 3523}
"""Errors TiDB returns before it touches the grant tables (parse error, no such user, cannot
create a user with GRANT, unknown role): the add certainly did not apply. Every other error of
an add counts as an unknown outcome (a GRANT can commit, then fail on the notification)."""

LEVELS = ["global", "db", "table"]
SERVER_OF_HOST = {h: s for s, h in HOSTS.items()}


def server_of(c: Any) -> str | None:
    """The TiDB server behind a session (cached on the connection). Raises if the query fails."""
    s = getattr(c, "wl_server", None)
    if s is None:
        host = str(query(c, "SELECT @@hostname")[0][0])
        s = SERVER_OF_HOST.get(host, host)
        c.wl_server = s
    return s


@dataclass
class Fact:
    absent: bool = True
    since: float | None = None          # ack time of the removal that made it absent (None: never held)
    server: str | None = None           # TiDB server that ran that removal (None: unknown)
    kind: str = ""
    stmt: str = ""
    adds_in_flight: int = 0
    last_add_done: float = -math.inf    # outcome time of the latest add that may have applied
    pending_add_sent: float | None = None  # send time of the latest add with an unknown outcome


@dataclass
class Change:
    kind: str
    sql: str
    server: str | None
    add: list[tuple] = field(default_factory=list)
    remove: list[tuple] = field(default_factory=list)
    sent: float = 0.0


class PrivModel:
    def __init__(self, users: list[str], roles: list[str], privs: list[str]) -> None:
        self.lock = threading.Lock()
        self.users, self.roles, self.privs = users, roles, privs
        self.facts: dict[tuple, Fact] = {}

    def _f(self, key: tuple) -> Fact:
        f = self.facts.get(key)
        if f is None:
            f = self.facts[key] = Fact()
        return f

    # --- keys -------------------------------------------------------------------------------

    def user_keys(self, u: str, levels: list[str] | None = None) -> list[tuple]:
        """Every direct-privilege fact of a user (optionally only some levels)."""
        return [("u", u, lv, p) for lv in (levels or LEVELS) for p in self.privs]

    def account_keys(self, u: str) -> list[tuple]:
        """Everything DROP USER / RENAME USER removes from an account."""
        return [*self.user_keys(u), *[("edge", u, r) for r in self.roles], ("exists", u)]

    def role_keys(self, r: str) -> list[tuple]:
        """Everything DROP ROLE removes: the role's grants and every user-role edge."""
        return [*[("r", r, lv, p) for lv in LEVELS for p in self.privs],
                *[("edge", u, r) for u in self.users]]

    # --- changes ----------------------------------------------------------------------------

    def seed_held(self, keys: list[tuple]) -> None:
        """Setup's acknowledged adds (before any traffic)."""
        with self.lock:
            for k in keys:
                f = self._f(k)
                f.absent, f.last_add_done = False, now()

    def begin(self, kind: str, sql: str, server: str | None, *, add: list[tuple] = (),
              remove: list[tuple] = ()) -> Change:
        """Call right before the statement is sent."""
        ch = Change(kind, sql, server, list(add), list(remove))
        with self.lock:
            for k in ch.add:
                self._f(k).adds_in_flight += 1
            ch.sent = now()
        return ch

    def end(self, ch: Change, outcome: str, code: int) -> None:
        """Call when the statement's outcome is known (ok, or any failure)."""
        with self.lock:
            t = now()
            for k in ch.add:
                f = self._f(k)
                f.adds_in_flight -= 1
                if outcome == "ok":
                    f.absent, f.last_add_done = False, t
                elif outcome != "unknown" and code in DEFINITE_FAIL:
                    pass
                else:
                    f.absent, f.last_add_done = False, t
                    f.pending_add_sent = max(f.pending_add_sent or ch.sent, ch.sent)
            if outcome != "ok":
                return  # a failed or unknown removal never makes anything absent
            for k in ch.remove:
                f = self._f(k)
                ordered = (f.adds_in_flight == 0 and f.last_add_done <= ch.sent
                           and (f.pending_add_sent is None
                                or ch.sent >= f.pending_add_sent + UNKNOWN_SETTLE_S))
                if not ordered:
                    f.absent = False
                elif not f.absent:
                    f.absent, f.since, f.server, f.kind, f.stmt = True, t, ch.server, ch.kind, ch.sql
                    f.pending_add_sent = None
                else:
                    f.pending_add_sent = None

    # --- queries ----------------------------------------------------------------------------

    def revoked_pairs(self) -> list[tuple[str, str]]:
        """(user, privilege) pairs with a direct privilege revoked at some level and every
        direct level absent: the candidates for a check."""
        with self.lock:
            out = set()
            for u in self.users:
                for p in self.privs:
                    fs = [self._f(("u", u, lv, p)) for lv in LEVELS]
                    if all(f.absent for f in fs) and any(f.since is not None for f in fs):
                        out.add((u, p))
            return sorted(out)

    @staticmethod
    def _gone(f: Fact, login: float, server: str | None, window: bool) -> bool:
        """The fact is absent, and (if ``window``) its removal had reached ``server`` by
        ``login``."""
        if not f.absent or f.adds_in_flight:
            return False
        if f.since is None:
            return True
        if login < f.since:
            return False  # the session is older than the removal: not judged
        if not window:
            return True
        same = f.server is not None and server is not None and f.server == server
        return same or login >= f.since + WINDOW_OTHER_S

    def _priv_paths(self, u: str, p: str) -> list[list[tuple]]:
        """Each way user ``u`` could hold privilege ``p``, as alternatives: the path is closed
        if every fact of any one alternative is gone."""
        paths = [[[("u", u, lv, p)]] for lv in LEVELS]
        for r in self.roles:
            paths.append([[("edge", u, r)], [("r", r, lv, p) for lv in LEVELS]])
        return paths

    def judge_priv(self, u: str, p: str, login: float, server: str | None) -> dict[str, Any]:
        """Whether a statement needing ``p``, by ``u``, in a session that logged in at
        ``login`` on ``server``, must be refused. Call after the statement's outcome arrived.

        Returns {"must_refuse": bool (every path closed with propagation, and at least one
        closed by a revocation), "revoked_now": bool (the same ignoring the window),
        "revocations": [...] the removals relied on, latest first}."""
        with self.lock:
            res = {}
            for window in (True, False):
                used: list[tuple[tuple, Fact]] = []
                closed_all = True
                for alts in self._priv_paths(u, p):
                    best = None
                    for alt in alts:
                        fs = [(k, self._f(k)) for k in alt]
                        if all(self._gone(f, login, server, window) for _, f in fs):
                            revs = [(k, f) for k, f in fs if f.since is not None]
                            # prefer an alternative closed without needing a revocation
                            if best is None or len(revs) < len(best):
                                best = revs
                    if best is None:
                        closed_all = False
                        break
                    used.extend(best)
                res[window] = (closed_all and bool(used), used)
            ok_w, used_w = res[True]
            ok_n, used_n = res[False]
            used = used_w if ok_w else used_n
            revs = sorted(({"fact": list(k), "since": f.since, "server": f.server, "kind": f.kind,
                            "stmt": f.stmt} for k, f in used), key=lambda d: -d["since"])
            return {"must_refuse": ok_w, "revoked_now": ok_n, "revocations": revs}

    def judge_login(self, u: str, login: float, server: str | None) -> dict[str, Any] | None:
        """If ``u`` was dropped (acknowledged DROP USER, not re-created since) and the drop had
        reached ``server`` by ``login``: the removal; else None."""
        with self.lock:
            f = self._f(("exists", u))
            if f.since is None or f.kind != "drop_user" or not self._gone(f, login, server, True):
                return None
            return {"since": f.since, "server": f.server, "stmt": f.stmt}
