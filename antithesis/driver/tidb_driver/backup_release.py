"""The backup release check (Guarantee 4: the cluster recovers after faults, backup path).

LinkedIn's report: TiKV writes a full backup to an NFS mount, hangs when the NFS server stops
answering, and keeps holding memory after the backup was cancelled on the TiDB side. This check
asks, after faults stop and every backup still running has been cancelled, whether each TiKV's
backup work ends and its backup memory is released, and whether a new full backup to the NFS
export then completes.

Registered on the state machine as a sampled hegel invariant with ``pause_faults=True`` (like
recovery.py). The fault pause is the start of both windows: the check reads the monotonic clock
as its first act.

The signals come from each TiKV's status port (``http://<tikv>:20180/metrics``), the metrics an
operator's Grafana shows. TiKV's backup component (components/backup/src/metrics.rs) has no gauge
of in-flight backup work or buffered bytes, so the check uses TiKV's own per-thread metrics for
the two thread pools a full backup runs on (components/backup/src/endpoint.rs): ``bkwkr`` (scan
regions and build SST files in memory) and ``backup-io`` (a tokio runtime that writes those
files to external storage; for ``local://`` the writes run on its blocking threads, which carry
the same name):

- **held**: ``tikv_allocator_thread_allocation{type="alloc"}`` minus ``{type="dealloc"}``, summed
  over thread names ``bkwkr*`` and ``backup-io`` (jemalloc's per-thread counters). An SST built
  by ``bkwkr`` and freed by ``backup-io`` after the write nets to zero, so the sum is the backup
  data the two pools still hold. It also drifts (locally downward, ~20 MiB over 28 backups) when
  these threads free memory other threads allocated, so it is compared with a fresh
  **pre-backup reference**: the sample ``full_backup`` takes just before the first backup since
  the previous check (a TiKV that restarted since then, whose counters start again from zero, is
  compared with its setup baseline instead).

``tikv_thread_cpu_seconds_total{name="backup_io"}`` series (blocking threads, one of which stays
while stuck in an NFS write), ``tikv_threads_state{state="D"}`` and
``process_resident_memory_bytes`` are recorded for diagnosis only. TiKV refreshes its per-thread
list every 15 s to 10 min (tikv_util/src/metrics/threads_linux.rs, TidRetriever), so series of
threads that already exited linger (seen locally 45 s after the threads were gone); RSS moves by
±100 MiB with block cache and compaction, far more than a held backup file.

Log backup (PITR, the ``backup-stream`` component) writes to the same NFS export. Its per-thread
counters don't net out (events built on raftstore/apply threads are freed on backup-stream
threads), but it has its own memory gauges (components/backup-stream/src/metrics.rs):

- **log_mem**: ``tikv_log_backup_temp_file_memory_usage`` (data buffered for the next flush,
  bounded by ``log-backup.temp-file-memory-quota``, 512 MiB here) plus
  ``tikv_log_backup_heap_memory`` (events loaded by initial scans). A flush to storage empties
  the buffer; one stuck on a hung NFS mount doesn't, and the buffer keeps growing.

"""

from __future__ import annotations

import itertools
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import hegel
import pymysql
from antithesis.assertions import always, sometimes

from .db import HAPROXY, HOSTS, TIKV_HOSTS, classify, err_text, now
from .model import Ctx
from .setup import run_br

RELEASE_WINDOW_S = 300.0
"""Backup work ends and its memory is released within 300 s of faults stopping: the recovery
check's window (recovery.py). A hard NFS mount (timeo=600, i.e. 60 s, retrans=2) retries a lost
RPC within about a minute of the server answering again, and a cancelled backup stops at its next
region; 300 s leaves room for several retransmissions and a TiKV restart (supervisor: 15 s)."""
BACKUP_WINDOW_S = 600.0
"""A new full backup completes within 600 s of faults stopping: the 300 s release window plus
300 s for one backup, which takes ~5 s locally for 128 MiB and is retried on failure."""
LOG_ALLOWANCE = 32 << 20
"""Log backup memory (log_mem) above the calm baseline that a TiKV may show at its lowest point
in the window. With flushes at most 50 s apart (log-backup.max-flush-interval) the buffer holds
under a minute of this workload's writes (a few MiB, measured locally) right after a flush."""
LOG_CMD_TIMEOUT_S = 120
"""Client-side timeout of one br log command in the check (retried until the window ends)."""
HELD_ALLOWANCE = 1 << 20
"""Bytes above the pre-backup reference that a TiKV's backup threads may still hold. Measured
locally (v8.5.2): after calm backups every TiKV ended 1.2-19 MiB *below* its reference (block-
cache churn), while with the NFS server paused mid-backup every TiKV held 2.8-4.4 MiB above it
(one stuck SST plus buffers per TiKV; regions are at most 1.5 MiB here)."""

POLL_S = 2.0
SCRAPE_TIMEOUT_S = 2.0
ATTEMPT_PAUSE_S = 5.0

GUARANTEE = {"guarantee": "guarantee-4", "property": "cancelled-backup-releases-tikv"}

_ALLOC = re.compile(r'^tikv_allocator_thread_allocation\{thread_name="([^"]+)",type="(alloc|dealloc)"\} (\S+)$')
_THREAD = re.compile(r'^tikv_thread_cpu_seconds_total\{name="backup_io')


def _is_backup_thread(name: str) -> bool:
    return name.startswith("bkwkr") or name == "backup-io"


def scrape(host: str) -> dict[str, Any] | None:
    """One TiKV's backup signals from its status port, or None if it didn't answer."""
    try:
        with urllib.request.urlopen(f"http://{host}:20180/metrics", timeout=SCRAPE_TIMEOUT_S) as r:
            text = r.read().decode(errors="replace")
    except (OSError, urllib.error.URLError, ValueError):
        return None
    alloc = dealloc = 0
    io_threads = 0
    rss = d_threads = None
    log_mem = 0
    for line in text.splitlines():
        if line.startswith("tikv_allocator_thread_allocation{"):
            mt = _ALLOC.match(line)
            if mt and _is_backup_thread(mt.group(1)):
                v = int(float(mt.group(3)))
                if mt.group(2) == "alloc":
                    alloc += v
                else:
                    dealloc += v
        elif _THREAD.match(line):
            io_threads += 1
        elif line.startswith("process_resident_memory_bytes "):
            rss = int(float(line.split()[1]))
        elif line.startswith('tikv_threads_state{state="D"} '):
            d_threads = int(float(line.split()[1]))
        elif line.startswith(("tikv_log_backup_temp_file_memory_usage ", "tikv_log_backup_heap_memory ")):
            log_mem += int(float(line.split()[1]))
    return {"held": alloc - dealloc, "alloc": alloc, "io_threads": io_threads, "log_mem": log_mem,
            "rss": rss, "d_threads": d_threads or 0}


def sample_all() -> dict[str, dict[str, Any] | None]:
    """Every TiKV's backup signals, scraped in parallel (a paused TiKV costs one timeout)."""
    with ThreadPoolExecutor(max_workers=len(TIKV_HOSTS)) as ex:
        return dict(zip(TIKV_HOSTS, ex.map(scrape, TIKV_HOSTS)))


def wait_baseline() -> dict[str, dict[str, Any]]:
    """Setup: the calm per-TiKV baseline, before any full backup (no faults yet)."""
    t0 = time.monotonic()
    last = None
    while True:
        s = sample_all()
        missing = [h for h, v in s.items() if v is None]
        if not missing:
            print(f"setup: TiKV backup baseline after {time.monotonic() - t0:.0f}s: "
                  + ", ".join(f"{h.rsplit('-', 1)[-1]} held={v['held']} io_threads={v['io_threads']} "
                              f"rss={v['rss'] // (1 << 20)}MiB" for h, v in s.items()), flush=True)
            return s  # type: ignore[return-value]
        if missing != last:
            print(f"setup: waiting for TiKV metrics from {missing}", flush=True)
            last = missing
        time.sleep(1)


def log_low(base: dict[str, dict[str, Any]], s: dict[str, dict[str, Any] | None]) -> set[str]:
    """TiKVs whose log backup memory is within LOG_ALLOWANCE of their baseline in this sample."""
    return {h for h, v in s.items()
            if v is not None and v["log_mem"] <= (base.get(h) or {}).get("log_mem", 0) + LOG_ALLOWANCE}


def excess(base: dict[str, dict[str, Any]], ref: dict[str, dict[str, Any]],
           s: dict[str, dict[str, Any] | None]) -> dict[str, Any]:
    """Per TiKV, full-backup memory still held above its pre-backup reference (empty dict =
    released). Extra backup_io thread series ride along as diagnosis."""
    out: dict[str, Any] = {}
    for h, v in s.items():
        if v is None:
            out[h] = "no metrics"
            continue
        b = base.get(h) or {"held": 0, "alloc": 0, "io_threads": 2}
        r = ref.get(h) or b
        if v["alloc"] < r["alloc"]:  # counters restarted: TiKV restarted since the reference
            r = b
        if v["held"] > r["held"] + HELD_ALLOWANCE:
            out[h] = {"held_above_reference": v["held"] - r["held"],
                      "backup_io_series_above_baseline": v["io_threads"] - b["io_threads"],
                      "d_threads": v["d_threads"]}
    return out


class BackupReleaseCheck:
    """Guarantee 4 (backup path): once faults stop and running backups are cancelled, each
    TiKV's backup work (full and log backup) ends and its backup memory returns to its calm
    level within 300 s, the operator can still control log backup with br within 300 s, and a
    new full backup to the NFS export then completes (within 600 s of faults stopping).

    Runs as a sampled invariant with hegel's pause-faults flag, at most once per
    ``cooldowns.backup_release_check`` seconds, and only if a full backup started since the
    last check (a sampled run otherwise returns at once). While it runs, ``full_backup`` starts no
    new backup and ``log_backup`` runs no br command. From the moment faults stop:

    1. Every full backup the driver still has running is cancelled the way the operator cancels
       it (KILL QUERY on its TiDB server, or SIGINT to br).
    2. Meanwhile, on another thread, the operator checks log backup with br: ``br log status``,
       then, if it shows the task running (NORMAL), ``br log pause`` and ``br log resume`` (if
       PAUSE: resume, then pause; stopped ("task not found") or anything else: status only),
       each retried until it succeeds or 300 s have passed since faults stopped.
    3. Every 2 s it scrapes all six TiKVs' status ports, until (a) for two scrapes in a row every
       TiKV answers and its full-backup threads hold at most 1 MiB more than its pre-backup
       reference, and (b) every TiKV's log backup memory has been within 32 MiB of its setup
       baseline at least once since faults stopped; or until 300 s have passed.
    4. It takes a new full backup of bkdb and bkbulk with SQL BACKUP through HAProxy to
       ``local:///mnt/backup/full/check-<n>``, retrying every 5 s, until one succeeds or 600 s
       have passed since faults stopped; the check's backup is deleted afterwards.

    Per-TiKV samples (held, io_threads, log_mem, RSS, threads in D state) at the start and end,
    and whether each TiKV's status port answered (a TiKV stuck in NFS I/O still answers; a
    stopped container doesn't), are in the details and in driver-ops.jsonl (op
    ``backup_release_check``).

    Checks (Guarantee 4):
    - Always: TiKV backup work ends and its memory is released within 300 s after faults stop.
    - Always: br log status and pause/resume complete within 300 s after faults stop.
    - Always: a new full backup to the NFS export completes within 600 s after faults stop.
    - Sometimes: the backup release check ran after a cancelled backup.
    - Sometimes: backup release check found TiKV backup work still in progress after faults stopped.
    """

    def __init__(self, ctx: Ctx) -> None:
        self.ctx = ctx
        self.last_end: float | None = None
        self.checked_backups = 0
        self.checked_cancels = 0
        self.check_no = itertools.count(1)

    def __call__(self, tc: hegel.TestCase) -> None:
        t0 = now()  # faults were paused just before this call
        m = self.ctx.m
        cd = self.ctx.focus.cooldowns["backup_release_check"]
        if self.last_end is not None and t0 - self.last_end < cd:
            return
        with m.lock:
            if m.backups_started <= self.checked_backups or not m.backup_baseline:
                return
            m.backup_check_active = True
        try:
            self.run(t0)
        except Exception as e:  # never let a harness bug stop the state machine
            self.ctx.record("backup_release_check", outcome="driver_error", error=str(e)[:300])
            print(f"driver: backup release check raised {type(e).__name__}: {e}", flush=True)
        finally:
            with m.lock:
                m.backup_check_active = False
            self.last_end = now()

    def log_control(self, n: int, t0: float, out: dict[str, Any]) -> None:
        """Step 2: br log status; then, by the state it shows, pause+resume or resume+pause;
        each retried within the window."""
        m = self.ctx.m
        out.update(cmds=[], ok=False)
        cmds = ["status"]
        while cmds:
            cmd = cmds.pop(0)
            done, tries, text = False, 0, ""
            while not done and now() - t0 < RELEASE_WINDOW_S:
                tries += 1
                timeout = max(1.0, min(LOG_CMD_TIMEOUT_S, RELEASE_WINDOW_S - (now() - t0)))
                rc, text = run_br(["log", cmd, "--task-name=pitr"], timeout=timeout, tail=20000)
                # a stopped task: status answers "task not found", which is an answer
                done = rc == 0 or (cmd == "status" and "ErrTaskNotFound" in text)
                self.ctx.record("backup_release_log", check=n, cmd=cmd, attempt=tries, rc=rc,
                                at_s=round(now() - t0, 1), output=text[-600:])
                if not done:
                    time.sleep(ATTEMPT_PAUSE_S)
            out["cmds"].append({"cmd": cmd, "ok": done, "tries": tries, "at_s": round(now() - t0, 1)})
            if not done:
                return
            if cmd == "status":
                st = re.search(r"status:\s*\S*\s*([A-Z]+)", text)
                out["state"] = "stopped" if "ErrTaskNotFound" in text else (st.group(1) if st else "unknown")
                cmds = {"NORMAL": ["pause", "resume"], "PAUSE": ["resume", "pause"]}.get(out["state"], [])
            else:
                with m.lock:
                    m.log_backup = "paused" if cmd == "pause" else "running"
        out["ok"] = now() - t0 <= RELEASE_WINDOW_S

    def run(self, t0: float) -> None:
        m = self.ctx.m
        n = next(self.check_no)
        with m.lock:
            started, self.checked_backups = m.backups_started, m.backups_started
            cancels = [c for c in m.backup_cancels[self.checked_cancels:] if c.get("sent")]
            self.checked_cancels = len(m.backup_cancels)
            running = list(m.backup_running.values())
            base = m.backup_baseline
            ref, m.backup_reference = m.backup_reference, {}
        # 1. cancel what is still running, as the operator would
        cancelled_now = [r.cancel(by="check") for r in running]
        cancelled_now = [c for c in cancelled_now if c]
        # 2. log backup control through br, on its own thread (waits for, then holds, the br-log
        #    slot, so the workload's own br log command, possibly stuck, isn't raced)
        log_out: dict[str, Any] = {}

        def log_work() -> None:
            while True:
                with m.lock:
                    if "br-log" not in m.op_busy:
                        m.op_busy.add("br-log")
                        break
                if now() - t0 >= RELEASE_WINDOW_S:
                    log_out.update(ok=False, error="the workload's own br log command never finished")
                    return
                time.sleep(1)
            try:
                self.log_control(n, t0, log_out)
            finally:
                with m.lock:
                    m.op_busy.discard("br-log")

        log_thread = threading.Thread(target=log_work, name=f"backup-check-log-{n}", daemon=True)
        log_thread.start()
        # 3. wait for every TiKV's backup work to end and its memory to be released
        first = sample_all()
        first_excess = excess(base, ref, first)
        low = log_low(base, first)
        print(f"backup release check {n}: faults paused; {started} backups started so far, "
              f"{len(cancels)} cancelled since last check, {len(cancelled_now)} cancelled now; "
              f"above baseline: {first_excess or 'none'}; log backup memory low on {len(low)}/6",
              flush=True)
        self.ctx.record("backup_release_check", phase="start", check=n, cancels=cancels,
                        cancelled_now=cancelled_now, samples=first, excess=first_excess)
        s, ex, clean, released, released_at, scrapes = first, first_excess, 0, False, None, 1
        while True:
            clean = clean + 1 if not ex else 0
            if clean >= 2 and len(low) == len(TIKV_HOSTS):
                released, released_at = True, now() - t0
                break
            if now() - t0 >= RELEASE_WINDOW_S:
                break
            time.sleep(POLL_S)
            s = sample_all()
            ex = excess(base, ref, s)
            low |= log_low(base, s)
            scrapes += 1
        released = released and released_at <= RELEASE_WINDOW_S
        log_never_low = sorted(set(TIKV_HOSTS) - low)
        details = {
            **GUARANTEE,
            "check": n,
            "elapsed_s": round(released_at if released_at is not None else now() - t0, 1),
            "window_s": RELEASE_WINDOW_S,
            "held_allowance": HELD_ALLOWANCE,
            "log_allowance": LOG_ALLOWANCE,
            "scrapes": scrapes,
            "excess_at_start": first_excess,
            "excess_at_end": ex,
            "log_mem_never_low": log_never_low,
            # a TiKV stuck in NFS I/O still answers on its status port; a stopped one doesn't
            "status_port_answered_at_start": {h: v is not None for h, v in first.items()},
            "status_port_answered_at_end": {h: v is not None for h, v in s.items()},
            "baseline": base,
            "reference": ref,
            "samples_at_start": first,
            "samples_at_end": s,
            "cancels_since_last_check": cancels,
            "cancelled_by_check": cancelled_now,
        }
        always(released, "TiKV backup work ends and its memory is released within 300 s after faults stop",
               details)
        sometimes(bool(cancels), "the backup release check ran after a cancelled backup",
                  {**GUARANTEE, "cancels": cancels})
        sometimes(bool(first_excess) or len(log_low(base, first)) < len(TIKV_HOSTS),
                  "backup release check found TiKV backup work still in progress after faults stopped",
                  {**GUARANTEE, "excess_at_start": first_excess, "released": released})
        print(f"backup release check {n}: released={released} after {details['elapsed_s']} s; "
              f"still above baseline: {ex or 'none'}; log memory never low on {log_never_low or 'none'}",
              flush=True)
        log_thread.join(timeout=max(0.0, RELEASE_WINDOW_S - (now() - t0)) + LOG_CMD_TIMEOUT_S + 10)
        log_ok = bool(log_out.get("ok")) and not log_thread.is_alive()
        always(log_ok, "br log status and pause/resume complete within 300 s after faults stop",
               {**GUARANTEE, "check": n, "window_s": RELEASE_WINDOW_S, **log_out})
        print(f"backup release check {n}: br log control ok={log_ok}: {log_out}", flush=True)
        # 4. a new full backup to the NFS export completes
        ok, attempts, last_error, done_at = False, 0, None, None
        path = f"/mnt/backup/full/check-{n}"
        while now() - t0 < BACKUP_WINDOW_S:
            attempts += 1
            remaining = BACKUP_WINDOW_S - (now() - t0)
            try:
                c = pymysql.connect(host=HOSTS[HAPROXY], port=4000, user="root", password="",
                                    connect_timeout=10, read_timeout=max(10, int(remaining)),
                                    write_timeout=30, autocommit=True, charset="utf8mb4")
                try:
                    with c.cursor() as cur:
                        cur.execute(f"BACKUP DATABASE bkdb, bkbulk TO 'local://{path}/{attempts}'")
                        cur.fetchall()
                finally:
                    try:
                        c.close()
                    except Exception:
                        pass
                done_at = now() - t0
                ok = done_at <= BACKUP_WINDOW_S
                break
            except Exception as e:
                cls, code = classify(e)
                last_error = {"class": cls, "code": code, "error": err_text(e)[:200],
                              "at_s": round(now() - t0, 1)}
                self.ctx.record("backup_release_backup", check=n, attempt=attempts, outcome="failed",
                                **last_error)
            time.sleep(ATTEMPT_PAUSE_S)
        bdetails = {**GUARANTEE, "check": n, "attempts": attempts, "last_error": last_error,
                    "elapsed_s": round(done_at if done_at is not None else now() - t0, 1),
                    "window_s": BACKUP_WINDOW_S, "released": released,
                    "samples_at_end": sample_all()}
        always(ok, "a new full backup to the NFS export completes within 600 s after faults stop",
               bdetails)
        self.ctx.record("backup_release_check", phase="end", check=n, released=released,
                        status_port_answered={h: v is not None for h, v in s.items()},
                        released_at=released_at, excess=ex, log_mem_never_low=log_never_low,
                        log_control=log_out, backup_ok=ok, attempts=attempts,
                        last_error=last_error, backup_elapsed=bdetails["elapsed_s"])
        print(f"backup release check {n}: new backup ok={ok} after {bdetails['elapsed_s']} s, "
              f"{attempts} attempt(s); last error {last_error}", flush=True)
        try:  # the check's own backup is not kept
            subprocess.run(["rm", "-rf", path], timeout=120, check=False)
        except subprocess.TimeoutExpired:
            pass
