# Violation: `concurrent-revokes-lose-one`

- **Guarantee 1 (must-have):** "Once a REVOKE or DROP USER has returned success, no later
  statement from that user, on any TiDB server behind HAProxy, is allowed what was revoked."
  Source: https://docs.pingcap.com/tidb/stable/privilege-management
- **Version:** TiDB v8.5.2 (f43a1332), LinkedIn's production version. REVOKE+REVOKE is not
  reproduced on v8.5.8, because v8.5.6 changed it (ecc761a56d).
- **What happens:** two table-level privilege changes for the same user and table run
  concurrently, either REVOKE+REVOKE or REVOKE+GRANT. Both return OK. The internal optimistic
  transaction of the second one hits a write conflict and is auto-retried. The retry replays a
  literal `Table_priv` computed from a stale read, which restores the revoked privilege.
- **Adversarial verdict:** stands. See
  [../adversarial/concurrent-revokes-lose-one.md](../adversarial/concurrent-revokes-lose-one.md).

## Evidence
| Where | Detail |
|---|---|
| Run `48e9ba2fb7504b820a525feb9cf4ae14-68-0` (known-bug-2), input_hash `-7393683573862585258`, vtime 82.15 | An UPDATE is allowed after `REVOKE UPDATE ON secdb.data` returned OK. tidb3 logged `Write conflict ... tables_priv`, then `[retrying] UPDATE mysql.Tables_priv SET Table_priv='Select,Update'` (vtime 64.609–64.619). `SHOW GRANTS` still lists UPDATE. |
| Run `ccff66bf55afa85bcdde621647a5236f-68-0` (known-bug-3), input_hash `-501937723327988407`, vtime 123.0 | `REVOKE SELECT` raced `GRANT DROP`. The retry wrote `Table_priv='Select,Update,Drop'` (vtime 65.64), and SELECT was allowed 57 s later. Log copy: [../logs/kb3-timeline-123.txt](../logs/kb3-timeline-123.txt). |
| Local repro, single standalone v8.5.2 tidb-server (unistore, no faults) | [../repro/concurrent-revokes-tally.py](../repro/concurrent-revokes-tally.py), [../repro/concurrent-revokes.py](../repro/concurrent-revokes.py). RCA results: 82/200 lost on v8.5.2, 0/200 on v8.5.8, 0/200 on patched v8.5.2. Adversarial re-run: 39/100 lost on v8.5.2. |

## Links
- RCA: [../rca/concurrent-revokes-lose-one.md](../rca/concurrent-revokes-lose-one.md)
- Diagnosis: [../runs/diag-dropped-user-login.md](../runs/diag-dropped-user-login.md) (case B)
- Property: [../properties/revoked-access-denied.md](../properties/revoked-access-denied.md)
- Patch: [../../fixes/concurrent-revokes-lose-one.patch](../../fixes/concurrent-revokes-lose-one.patch)
- Adversarial review: [../adversarial/concurrent-revokes-lose-one.md](../adversarial/concurrent-revokes-lose-one.md)
