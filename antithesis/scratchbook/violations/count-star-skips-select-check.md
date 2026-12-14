# Violation: `count-star-skips-select-check`

- **Guarantee 1 (must-have):** "Once a REVOKE or DROP USER has returned success, no later
  statement from that user, on any TiDB server behind HAProxy, is allowed what was revoked."
  Source: https://docs.pingcap.com/tidb/stable/privilege-management ("will take effect
  immediately").
- **Version:** TiDB v8.5.8, commit `8b857efa20363d50a8fa2ea7dd9809a85a61b115`. v8.5.2
  (`f43a1332`) is not affected.
- **Root-cause analysis:** [../rca/count-star-skips-select-check.md](../rca/count-star-skips-select-check.md)
- **Adversarial review (verdict: stands):** [../adversarial/count-star-skips-select-check.md](../adversarial/count-star-skips-select-check.md)
- **Upstream:** pingcap/tidb#71495, fixed on `release-8.5` by PR #71490. No tagged release
  contains the fix yet.

## What broke

Some SELECT statements touch a table without reading any of its columns. A user with no SELECT
privilege on the table can run them and get results. It makes no difference whether the
privilege was revoked, removed by DROP USER or RENAME USER, or never granted. The affected
statements are:

- `SELECT COUNT(*) FROM t`
- `SELECT Count(*) FROM t`
- `SELECT COUNT(1) FROM t`
- `SELECT 1 FROM t [LIMIT 1]`
- `SELECT EXISTS(SELECT 1 FROM t)`

All other SELECT statements are refused correctly:

- `select count(*) …` (all lowercase) gets ERROR 1142.
- Any statement that reads a column (`SELECT v`, `COUNT(v)`, `… WHERE col = …`) gets ERROR 1143.

So any user who can log in can read the row count of any table, and can check whether the
table is empty. Whether `COUNT(*)` is checked depends on how the function name is capitalized.

## Where it was seen

The failing check was the Always assertion "a SELECT that reads no column, needing a revoked
privilege, was refused" (`sec_access` in `antithesis/driver/tidb_driver/rules_sec.py`).

| Run | Failing / passing | First failure | Notes |
|---|---|---|---|
| `165b47f00f7333a97561b9e322673510-68-0` (iterate-2, driver `84869cf27c13`) | 92 / 70 | vtime ~37.8 | 51 `COUNT(*)` and 41 `SELECT 1 … LIMIT 1` failures. They span all three TiDB servers, direct and HAProxy connections, and removal by REVOKE, DROP USER and RENAME USER. All 70 passes were refused logins of dropped users. |
| `589e9af31f2a55dc0cae852685c18c10-68-0` (iterate-3, driver `f66ab9d4e0b2`) | 243 / 218 | input_hash `3673689727939855109`, vtime 36.99 | The first failure came about 0.03 s after acknowledged `REVOKE SELECT ON secdb.data` statements on tidb1 and tidb2 (vtime 36.96). |

Sampled timelines from run `165b47f0`, as (input_hash, vtime):

| Timeline | Statement | User | Where it ran | What removed SELECT |
|---|---|---|---|---|
| A: `8270997072091128878` @ 65.826 | `SELECT COUNT(*)` | `wl_u0` | tidb3 | REVOKE on tidb2, 26 s earlier |
| B: `-6219379471869860696` @ 94.988 | `SELECT 1 … LIMIT 1` | `wl_u0` | tidb2 | REVOKE on the same server (tidb2), 56 s earlier |

In both timelines, the same server refused the same user's column reads (ERROR 1143) just
before it allowed the statement. More timelines are listed in the
[root-cause analysis](../rca/count-star-skips-select-check.md#where-it-failed).

**No faults are needed.** The bug reproduces on an idle standalone server.

## Reproduction

The script is [`../repro/count-star-no-privilege.py`](../repro/count-star-no-privilege.py). It
creates `d.t` and two users:

- `u`, with `USAGE` only
- `v`, whose SELECT on `d.t` is granted and then revoked

Then it runs each statement as each user.

```sh
docker run -d --name adv-cs --entrypoint /usr/local/bin/tidb-server \
  linkedin-tidb-tidb:8b857efa --store=unistore --path=/tmp/u -P 4000
docker run --rm --network container:adv-cs -v "$PWD/antithesis/scratchbook/repro":/t:ro \
  --entrypoint python3 linkedin-tidb-driver:f66ab9d4e0b2 -I /t/count-star-no-privilege.py
docker rm -f adv-cs
```

Both users got the same results on three images:

- Instrumented v8.5.8 (`linkedin-tidb-tidb:8b857efa`).
- The **official `pingcap/tidb:v8.5.8`** image. To run it, drop `--entrypoint`.
- v8.5.2 (`linkedin-tidb-tidb:f43a1332`), which refused every statement with ERROR 1142.

| Statement | v8.5.8 (both images) | v8.5.2 |
|---|---|---|
| `SELECT COUNT(*) FROM d.t` | `3`, allowed | 1142 |
| `SELECT Count(*) FROM d.t` | `3`, allowed | 1142 |
| `SELECT COUNT(1) FROM d.t` | `3`, allowed | 1142 |
| `SELECT 1 FROM d.t` | 3 rows, allowed | 1142 |
| `SELECT EXISTS(SELECT 1 FROM d.t)` | `1`, allowed | 1142 |
| `SELECT count(*) FROM d.t` | 1142 | 1142 |
| `SELECT a FROM d.t`; `… WHERE secret='y'` | 1143 | 1142 |

None of these runs used a config file, so they used TiDB's default settings.
