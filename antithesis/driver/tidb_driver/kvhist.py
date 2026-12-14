"""Guarantee 2's model of the kv table: every write to ``kv.kv``, in the order the driver saw it.

Each write (or delete) of a key is one event: its value (``None`` for a delete), the model
sequence number taken just before it was sent, and, once its outcome arrived, either
``ok`` (acknowledged, with the sequence number taken after the acknowledgement) or ``maybe``
(lost connection, timeout, or any error: it may or may not have taken effect, now or later).
A statement that provably changed nothing for a key (an UPDATE that matched no row, a statement
never sent) removes the event. Every key starts as an acknowledged "absent" event.

What a read may return. A read that started at sequence number ``rs`` and ended at ``re`` may
return the value (or absence) of any event E sent before ``re``, unless E was overwritten before
the read started, i.e. unless some write W acknowledged before ``rs``:

- was sent after E was acknowledged (E acknowledged): TiDB gives W a later commit timestamp
  (PD's TSO, ``tidb_guarantee_linearizability`` ON by default), so E can't be the latest; or
- was sent more than ``MAYBE_GRACE_S`` after E was sent (E's outcome unknown): an unknown write
  can still commit late (a delayed packet, TiDB's own 40-80 s commit backoff), so it stays
  possible for a long grace period, after which it would have had to start after W committed.

So "its last acknowledged value or a later one": the acknowledged writes not overwritten that
way, and every write sent after them (acknowledged, unknown or still in flight). Ordering uses
the model's sequence counter (and the monotonic clock only for the grace period), never wall
time.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Iterator

MAYBE_GRACE_S = 1800.0
"""Seconds an unknown-outcome write stays a possible current value even after a later write was
acknowledged. Generous on purpose: Linux retransmits a TCP segment for up to ~15 min
(tcp_retries2), so a statement the driver gave up on can still reach TiDB that late, and TiDB
then retries its commit for up to ~80 s."""

PRUNE_AT = 24
"""Prune a key's history once it holds this many events."""


@dataclass
class Event:
    key: int
    value: int | None           # None: a delete (the key is absent afterwards)
    op: str                     # the rule that sent it
    target: str
    send_seq: int
    sent_at: float              # monotonic
    status: str = "in_flight"   # in_flight | ok | maybe
    ack_seq: int | None = None

    def brief(self) -> dict[str, Any]:
        return {"v": self.value, "op": self.op, "target": self.target, "status": self.status,
                "send_seq": self.send_seq, "ack_seq": self.ack_seq}


class KvHistory:
    """Per-key event lists, with their own lock (never held while talking to TiDB)."""

    def __init__(self, seq: Iterator[int]) -> None:
        self._seq = seq
        self._lock = threading.Lock()
        self._keys: dict[int, list[Event]] = {}
        self._reads: dict[int, int] = {}   # read id -> start seq of reads in progress
        self._read_ids = iter(range(1, 2**62))

    def seq(self) -> int:
        return next(self._seq)

    def _events(self, k: int) -> list[Event]:
        evs = self._keys.get(k)
        if evs is None:
            evs = self._keys[k] = [Event(k, None, "initial", "-", 0, 0.0, "ok", 0)]
        return evs

    # --- writes -----------------------------------------------------------------------------

    def begin(self, values: dict[int, int | None], op: str, target: str) -> dict[int, Event]:
        """Record writes about to be sent (value None = delete); returns one event per key."""
        t = time.monotonic()
        with self._lock:
            s = self.seq()
            out = {}
            for k, v in values.items():
                ev = Event(k, v, op, target, s, t)
                self._events(k).append(ev)
                out[k] = ev
            return out

    def finish(self, ev: Event, status: str) -> None:
        """``ok``: acknowledged; ``maybe``: unknown or failed (may have taken effect);
        ``none``: provably no effect (removed)."""
        with self._lock:
            evs = self._events(ev.key)
            if status == "none":
                if ev in evs:
                    evs.remove(ev)
                return
            ev.status = status
            if status == "ok":
                ev.ack_seq = self.seq()
            if len(evs) >= PRUNE_AT:
                self._prune(ev.key)

    # --- reads ------------------------------------------------------------------------------

    def read_start(self) -> tuple[int, int]:
        """Mark a read about to be sent; returns (read id, start seq)."""
        with self._lock:
            rid, s = next(self._read_ids), self.seq()
            self._reads[rid] = s
            return rid, s

    def read_end(self, rid: int) -> int:
        """The read's response arrived; returns its end seq (the read stays registered until
        ``read_done``, so pruning keeps what it needs)."""
        return self.seq()

    def read_done(self, rid: int) -> None:
        with self._lock:
            self._reads.pop(rid, None)

    def keys(self) -> list[int]:
        with self._lock:
            return sorted(self._keys)

    def _excluders(self, evs: list[Event], rs: int) -> tuple[int, float]:
        """(max send seq, max sent_at) over writes acknowledged before seq ``rs``."""
        ms, mt = -1, -1.0
        for w in evs:
            if w.status == "ok" and w.ack_seq is not None and w.ack_seq < rs:
                ms, mt = max(ms, w.send_seq), max(mt, w.sent_at)
        return ms, mt

    @staticmethod
    def _excluded(e: Event, ms: int, mt: float) -> bool:
        if e.status == "ok":
            return e.ack_seq is not None and ms > e.ack_seq
        return mt > e.sent_at + MAYBE_GRACE_S

    def judge(self, k: int, got: int | None, rs: int, re: int) -> tuple[bool, dict[str, Any]]:
        """Whether a read of key ``k`` (started at seq ``rs``, ended at ``re``) may return
        ``got`` (None = no row); with the expectation for the details."""
        with self._lock:
            evs = list(self._events(k))
        ms, mt = self._excluders(evs, rs)
        allowed = [e for e in evs if e.send_seq < re and not self._excluded(e, ms, mt)]
        ok = any(e.value == got for e in allowed)
        floor = [e.value for e in allowed if e.status == "ok" and e.ack_seq is not None
                 and e.ack_seq < rs]
        later = [e.value for e in allowed if not (e.status == "ok" and e.ack_seq is not None
                                                  and e.ack_seq < rs)]
        return ok, {
            "key": k,
            "got": got,
            "expected": {"last_acknowledged": floor[-5:], "allowed_later": later[-15:],
                         "allowed_count": len(allowed)},
            "history_tail": [e.brief() for e in evs[-8:]],
            "read_start_seq": rs,
            "read_end_seq": re,
        }

    def _prune(self, k: int) -> None:
        """Drop events no read in progress or to come may return (lock held)."""
        evs = self._keys[k]
        horizon = min([self.seq(), *self._reads.values()])
        ms, mt = self._excluders(evs, horizon)
        keep = [e for e in evs if not self._excluded(e, ms, mt)]
        self._keys[k] = keep
