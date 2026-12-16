# Two Guarantee 1 failures in known-bug-3 that were not triaged during the run

Run `ccff66bf55afa85bcdde621647a5236f-68-0` (v8.5.2, driver `f66ab9d4e0b2`). Found by the document review; triaged 2026-12-12 after the runs ended.

## "a statement needing a revoked privilege was refused", input hash `4525126597529011099`, vtime 132.29

The same event as the lost REVOKE at vtime 123 (user `wl_u0`, Table_priv replayed by tidb3's internal retry), on a later branch of the same history. Its logs ([kb3-timeline-132.txt](../logs/kb3-timeline-132.txt)) are identical to the vtime 123 moment's ([kb3-timeline-123.txt](../logs/kb3-timeline-123.txt)) up to vtime ~120, including tidb3's `[retrying]` replay at 65.64 that writes `Table_priv='Select,Update,Drop'` for `wl_u0`. At vtime 132.06 a new session as `wl_u0` on tidb3 ran `SELECT SUM(v) FROM secdb.data` and was allowed, 67 s after `REVOKE SELECT ON secdb.data FROM 'wl_u0'@'%'` was acknowledged by the same server. It is an occurrence of [the lost REVOKE](../../../speedrun-report.md#concurrent-revokes-lose-one), not a new finding.

## "a dropped user's new login was refused", input hash `-7454241920089560047`, vtime 148.70

Logs: [kb3-timeline-148.txt.gz](../logs/kb3-timeline-148.txt.gz) (downloaded with `snouty runs logs`).

| vtime | source | event |
|---|---|---|
| 137.368 | tidb3 | `DROP USER IF EXISTS 'wl_u1'@'%'` (driver acknowledged at 137.465) |
| 141.9–149 | fault injector | network clogs of up to 4.9 s, three overlapping, covering PD 1–3, tidb1, HAProxy and TiKV |
| 146.72–147.73 | tidb1 | `loadStore from PD failed`: tidb1 can't reach PD (which hosts etcd) |
| ~147.40 | driver → HAProxy → tidb1 | new login as `wl_u1` sent about 10.2 s after the DROP and **accepted** (the statement completed at 148.47, 11.2 s after the DROP; latency 1.06 s); the SELECT then gets 1142 |
| 148.70 | driver | `FAIL Always "a dropped user's new login was refused"` |

**Verdict: not counted as an occurrence of [the dropped-user finding](../../../speedrun-report.md#dropped-user-keeps-access-on-other-server).**
- The login was sent about 10.2 s after the DROP and accepted by 11.2 s. The driver allows 10 s for a change to reach another server ([privcheck.py](../../driver/tidb_driver/privcheck.py), `WINDOW_OTHER_S`).
- During that window tidb1's link to PD/etcd, which carries the change notice, was clogged.
- A delay of about 0.2 s past the window during a network fault on that very link fits the designed propagation path running late. It is not the ~30 s stale cache of the finding.
- This is a lead, not a finding: the check's window assumes a healthy network. It also leaves the v8.5.2 status of the dropped-user finding unconfirmed. The same code is present there, but no clear occurrence was seen.
