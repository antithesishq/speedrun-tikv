# Briefing: LinkedIn · TiDB

<!-- Internal: for the customer-facing engineer who will turn this into a demo, a blog post or a
presentation. Rules: summary-template.md ("The briefing"). Never share this file with the
customer. -->

**Status:** COMPLETE (first round: budget reached, 2,500 compute hours, with one must-have guarantee, Guarantee 1, broken by three findings; second round, run at the user's direction: kernel-NFS and backup-path hunts for LinkedIn's NFS bug, which found a fourth finding)
**Dates:** first round 2026-12-11 20:03 UTC → 2026-12-12 ~05:05 UTC; second round 2026-12-14 17:51 UTC → 2026-12-15 (testing; documents updated 2026-12-16) · **Skill:** speedrun v0.8, variant baseline
**Budget used:** 18 runs launched, 16 ran:
- first round, 11 runs: 4 setup (3 NFS probes and 1 smoke run), 3 iterate on v8.5.8, 0 hunt, 4 known-bug on v8.5.2, 10 of them cancelled early;
- second round, 7 runs, all known-bug on v8.5.2: 2 kernel-NFS setup probes, 1 kernel-NFS data-path run (cancelled), 2 backup-path runs of full length, and 2 launches that never started (a platform kernel check failed).

Compute hours ~5,000 against a 2,500 budget. About 2,500 went to the first round; the extension was not used, since it is for runs where no must-have guarantee broke. Total 5,006, over the state's 5,000 maximum, at the user's direction. About 2,500 went to the second round, directed by the user: the kernel-NFS hunt once the tenant had NFS, then 2 × 1,000 on the backup path. known-bug-5b's ~490 is estimated from its wall time. Elapsed: ~9 h, then ~2 days.
**Customer report:** [speedrun-report.md](speedrun-report.md)

## The short version

The results are strong, and three of the four findings are on security, which LinkedIn ranked
first. All four broke a guarantee and survived the adversarial review, and three were reproduced
outside Antithesis. Lead with the upgrade story. LinkedIn's v8.5.2 has
[a lost REVOKE when two privilege changes race](speedrun-report.md#concurrent-revokes-lose-one),
which v8.5.6 fixed by accident. The same v8.5.6 column-privilege backports brought in
[`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check), which is in
v8.5.6 through v8.5.8 but not in v8.5.2. The two came from separate backports: the fix with
`ecc761a56d` (#66534), the bug with `d3f35a3d5b` (#66536). The lost REVOKE is also the most
repeatable result: it failed in one history in each of four v8.5.2 runs. The second-round find is
[a recovered table that crashes every TiDB server on every restart](speedrun-report.md#recovered-table-crashes-every-tidb).
It needs only ordinary schema changes, is on v8.5.2, and is only partly known upstream; the
upstream fix is not in v8.5.8. On a table without partitions, the same steps silently drop an
`UPDATE`, which speaks to LinkedIn's second priority, durability. The third security finding,
[a dropped user logging in on another server about 28 to 31 s later](speedrun-report.md#dropped-user-keeps-access-on-other-server),
is the most "Antithesis" of the set. One timeline needed a restart at the wrong moment, the other
a partition from PD.

How to tell the NFS story: **LinkedIn's NFS backup hang, the thing they asked for, was
reproduced, and it is a deployment problem, not a TiKV bug.** On a `hard` NFS mount, a backup
cancelled while the server is silent leaves TiKV threads stuck in the kernel with their memory
held, for as long as the server stays silent (locally, tikv3 still held 4.4 MiB after 300 s). It
was all released within 30 s of the server answering. The fix is in LinkedIn's deployment: back up
to object storage, or use a `soft` mount and watch for paused log backups, and upgrade past
v8.5.4 for [tikv#19238](https://github.com/tikv/tikv/issues/19238)
([what to change](speedrun-report.md#nfs-deployment-advice)). Two caveats when presenting it. The
reproduction was outside Antithesis, a hand-paused NFS server on one machine. Inside Antithesis,
about 2,000 compute hours on the backup path found no TiKV bug: no memory held after NFS came
back. And LinkedIn hasn't confirmed their mount options, so "this was your incident" is a strong
inference, not a fact.

## Sharing the report

- **Safe to share as is:** [speedrun-report.md](speedrun-report.md). Its relative links point to
  these files; share them with it, or the links break:
  - [antithesis/scratchbook/rca/count-star-skips-select-check.md](antithesis/scratchbook/rca/count-star-skips-select-check.md)
  - [antithesis/scratchbook/rca/concurrent-revokes-lose-one.md](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md)
  - [antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md)
  - [antithesis/fixes/count-star-skips-select-check.patch](antithesis/fixes/count-star-skips-select-check.patch)
  - [antithesis/fixes/concurrent-revokes-lose-one.patch](antithesis/fixes/concurrent-revokes-lose-one.patch)
  - [antithesis/fixes/dropped-user-keeps-access-on-other-server.patch](antithesis/fixes/dropped-user-keeps-access-on-other-server.patch)
  - [antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md)
    and [antithesis/fixes/recovered-table-crashes-every-tidb.patch](antithesis/fixes/recovered-table-crashes-every-tidb.patch);
  - [repro/recovered-table-crashes-every-tidb.md](antithesis/scratchbook/repro/recovered-table-crashes-every-tidb.md)
    with its script and its `repro/logs/` directory (its log paths are plain text, not links);
  - for the known-bug check: [runs/known-bug-5b-nfs-hang.md](antithesis/scratchbook/runs/known-bug-5b-nfs-hang.md)
    and the logs it links (`kb5b-timeline-636.txt`, `exec-*.txt`),
    [properties/cancelled-backup-releases-tikv.md](antithesis/scratchbook/properties/cancelled-backup-releases-tikv.md),
    [prefix-hang-nfs-pause.txt](antithesis/scratchbook/logs/local-backupnfs/prefix-hang-nfs-pause.txt) and
    [soft-pause.txt](antithesis/scratchbook/logs/local-backupnfs/soft-pause.txt),
    [prefix-hang-driver.log](antithesis/scratchbook/logs/local-backupnfs/prefix-hang-driver.log),
    [search-kb7-nfs-eio.ndjson](antithesis/scratchbook/logs/search-kb7-nfs-eio.ndjson) and
    [search-kb7-panic-early.ndjson](antithesis/scratchbook/logs/search-kb7-panic-early.ndjson);
  - [speedrun-tests.md](speedrun-tests.md), which the report links for every rule and check;
  - the driver in [antithesis/driver/](antithesis/driver/), and the harness files the report
    links: [config/](antithesis/config/), [config-prefix/](antithesis/config-prefix/),
    [config-focus/](antithesis/config-focus/), [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/),
    [config-prefix-backupnfs/](antithesis/config-prefix-backupnfs/),
    [config-prefix-backupnfs-soft/](antithesis/config-prefix-backupnfs-soft/), the Dockerfiles under [antithesis/](antithesis/),
    [patches/common](antithesis/patches/common), and these scratchbook files:
    [system-brief.md](antithesis/scratchbook/system-brief.md),
    [sut-choice.md](antithesis/scratchbook/sut-choice.md),
    [guarantees.md](antithesis/scratchbook/guarantees.md),
    [tuning.md](antithesis/scratchbook/tuning.md),
    [fault-needs.md](antithesis/scratchbook/fault-needs.md),
    [positive-control.md](antithesis/scratchbook/positive-control.md),
    [runs/setup-0-2-nfs-probe.md](antithesis/scratchbook/runs/setup-0-2-nfs-probe.md),
    [runs/triage-kb3-untriaged.md](antithesis/scratchbook/runs/triage-kb3-untriaged.md),
    [sut-analysis.md](antithesis/scratchbook/sut-analysis.md),
    [repro/concurrent-revokes-tally.py](antithesis/scratchbook/repro/concurrent-revokes-tally.py)
    (linked from the lost-REVOKE root cause),
    [assertion-map.json](antithesis/scratchbook/assertion-map.json), and the launch scripts in
    the Builds appendix (`logs/launch-setup-3.sh`, `logs/launch-iterate-1.sh` to `-3.sh`,
    `logs/launch-known-bug-1.sh` to `-7.sh` except `-5b`, `logs/launch-kernelnfs-probe.sh`,
    `logs/launch-backupnfs-probe.sh`).
  - Raw logs: the triage file links three raw run logs,
    [kb3-timeline-123.txt](antithesis/scratchbook/logs/kb3-timeline-123.txt),
    [kb3-timeline-132.txt](antithesis/scratchbook/logs/kb3-timeline-132.txt) and
    [kb3-timeline-148.txt.gz](antithesis/scratchbook/logs/kb3-timeline-148.txt.gz) (139 MB). Send them
    only on request; without them those links break.
- **Check before sending:** [inputs.md](antithesis/scratchbook/inputs.md) names LinkedIn's
  contact and links internal Zulip and Google documents. The report doesn't link it, but
  system-brief.md, guarantees.md, sut-choice.md, sut-analysis.md, tuning.md, positive-control.md
  and properties/cancelled-backup-releases-tikv.md do: send it with the "Internal notes" section
  removed, or leave it out and accept those links break. The root-cause files' Comparison sections
  and the violation write-ups link the adversarial reviews, which stay internal; those links break.
- **The report's run links** are plain run pages (`/run?run_id=…`), not tokenized report links:
  they need a login to the honey-whale tenant and won't open for LinkedIn as they are. If
  LinkedIn should open them, generate shareable report links first; remove them before
  publishing anything publicly.
- **Not for the customer:** this briefing and the rest of the scratchbook (speedrun state and
  log, adversarial reviews, violation write-ups, diagnosis notes). The report presents no
  unconfirmed findings as findings. It does mention the data-path NFS hang, plainly marked as
  caused by the test setup, because its run page shows a failed Guarantee 4 check. Its Runs table
  also lists two Guarantee 1 failures in `4be6b542` as "not yet diagnosed" ([below](#unconfirmed-findings)).
- **Disclosure:**
  - [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one) and
    [dropped user logs in on another server](speedrun-report.md#dropped-user-keeps-access-on-other-server)
    are **not reported upstream**. Each root-cause file has suggested issue text in its
    Comparison section ([lost REVOKE](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#comparison-with-upstream),
    [dropped user](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md#comparison-with-upstream)).
    The lost REVOKE affects only v8.5.0–v8.5.5 (fixed incidentally in v8.5.6) but still sits in
    supported releases; the dropped-user gap is unchanged on `master` as far as a reading shows.
    Coordinate with PingCAP (and LinkedIn) before any public content.
  - [Recovered table crashes every TiDB server](speedrun-report.md#recovered-table-crashes-every-tidb)
    is **partly known upstream**: pingcap/tidb#68222 reports the stale definition, without the
    crash or the lost `UPDATE`. Its fix #68229 is on `master` only, and v8.5.8 is still affected.
    Suggested issue text, not filed, is in the root cause's
    [Comparison](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md#comparison).
    It is an availability crash that any user with DDL rights can trigger, so tell PingCAP
    before publishing the steps.
  - [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) is known
    upstream ([pingcap/tidb#71495](https://github.com/pingcap/tidb/issues/71495)) and fixed on
    `release-8.5`, but **no release carries the fix**: v8.5.6–v8.5.8 users are exposed. It is a
    privilege bypass; hold public content until a release ships it, or coordinate with PingCAP.
- **Licence:** TiDB, TiKV and PD are Apache-2.0 ([sut-choice.md](antithesis/scratchbook/sut-choice.md)).
  Apache-2.0 puts no limit on publishing test results or benchmarks; the limits on sharing are
  the disclosure points above and LinkedIn's own wishes about its topology and incident.

## How confident we are

| Finding | Guarantee broken | Failing examples / runs | Adversarial verdict | Root cause | Fix check |
|---|---|---|---|---|---|
| [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) | [Guarantee 1](speedrun-report.md#guarantee-1) | 335 / 2 ([`165b47f0`][r-it2]: 92, [`589e9af3`][r-it3]: 243), v8.5.8 | stands ([review](antithesis/scratchbook/adversarial/count-star-skips-select-check.md)) | [same as upstream #71490](antithesis/scratchbook/rca/count-star-skips-select-check.md#comparison-with-upstream) | not run in Antithesis (upstream fix exists); patch passes the privilege package tests and a new regression test |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one) | [Guarantee 1](speedrun-report.md#guarantee-1) | 4 timelines / 4 runs ([`48e9ba2f`][r-kb2], [`ccff66bf`][r-kb3], [`98cb6a8b`][r-kb5b], [`0a2bbb2f`][r-kb6]; each of the last three also failed again later in the same history), v8.5.2; local 82/200, reviewer 39/100 | stands ([review](antithesis/scratchbook/adversarial/concurrent-revokes-lose-one.md)) | [partial: same mechanism, upstream's incidental fix differs](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#comparison-with-upstream) | verified locally (patched v8.5.2: 0/200); not run in Antithesis (budget) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server) | [Guarantee 1](speedrun-report.md#guarantee-1) | 2 timelines / 2 runs ([`165b47f0`][r-it2]: 7 examples of one history, [`589e9af3`][r-it3]: 5 examples of one history), v8.5.8; plus one uncounted lead on v8.5.2 (see [Leads](#leads)) | stands ([review](antithesis/scratchbook/adversarial/dropped-user-keeps-access-on-other-server.md)) | [new: no upstream fix to compare](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md#comparison-with-upstream) | not verified: patch compiles, no test run, not run in Antithesis (budget) |
| [Recovered table crashes every TiDB server](speedrun-report.md#recovered-table-crashes-every-tidb) | [Guarantee 4](speedrun-report.md#guarantee-4) | 1 timeline / 1 run ([`4be6b542`][r-kb7]: 22 failing recovery checks, all branches of one history, plus a second branch with the same panic at vtime 347.33), v8.5.2; local 2/2 FLASHBACK, 1/1 RECOVER | stands ([review](antithesis/scratchbook/adversarial/recovered-table-crashes-every-tidb.md)) | [partial: same stale snapshot as upstream #68222, crash not reported there; upstream fix #68229 is on `master` only](antithesis/scratchbook/rca/recovered-table-crashes-every-tidb.md#comparison) | verified locally (patched v8.5.2: no crash, no stale column, INSERT/UPDATE correct); not run in Antithesis (budget) |

**Caveats:**
- The root-cause analysis was blinded procedurally: the model may have seen these bugs or fixes
  in its training data. For `COUNT(*)`, the fix is public (#71490, dated 2026-10-02).
- [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server):
  in Timeline B the logs place the DROP inside tidb3's load-then-watch window; that the
  initial load missed it is inferred. Timeline A's mechanism (a watch on a
  member cut off from the etcd leader, or an unretried reload) is inferred from code and absent
  log lines. PingCAP may call it designed behaviour: its contributor guide calls the
  notification asynchronous and not guaranteed, while the user docs say "take effect
  immediately". The adversarial review read it as a documentation-versus-behaviour gap that
  still stands, mainly because Timeline B needed no network fault at all. The check allows a
  10 s window on other servers, so only gaps longer than that count.
- [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one): seen in one history per run in Antithesis;
  the weight is in the local reproduction (82/200 on v8.5.2, 0/200 on v8.5.8). The GRANT-vs-REVOKE
  variant was seen in Antithesis on v8.5.2 but not reproduced locally (0/200 on both versions),
  so the local GRANT-vs-REVOKE test can't tell the versions apart.
- [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) needs no faults;
  Antithesis found it fast because the workload deliberately draws column-less SELECTs. It is the
  least "Antithesis-specific" result.
- [Recovered table](speedrun-report.md#recovered-table-crashes-every-tidb): one history in
  Antithesis, but the local reproduction is deterministic with the right timing (wait until the
  drop column is in *write only*, then submit `DROP TABLE`). The v8.5.8 behaviour (no crash,
  `ADD COLUMN` cancelled forever) and the silently lost `UPDATE` on a table without partitions
  were seen only locally, never in Antithesis; they share the root cause the review confirmed.
  The trigger needs a `DROP TABLE` submitted while a `DROP COLUMN` on the same table is still
  running, then a recover and an `ADD COLUMN`: plausible in migration tooling, rare by hand.
- All four findings are in TiDB's SQL layer (privileges and DDL); nothing was found in TiKV or
  PD. The durability and isolation checks ([Guarantees 2 and 3](speedrun-report.md#guarantees))
  held: 2.6 h on v8.5.8, about 20 h on v8.5.2.

## Unconfirmed findings

<a id="kb7-cross-server-privilege-delay"></a>
- **Two Guarantee 1 failures in the soft-mount run, not diagnosed.** In [`4be6b542`][r-kb7] the
  check "a statement needing a revoked privilege was refused" failed in two histories
  ([search with the failure details](antithesis/scratchbook/logs/search-kb7-revoked.json)):
  - `REVOKE SELECT ON secdb.data FROM wl_u2` ran on tidb1 at vtime 122.48. A new session of
    `wl_u2` on tidb3 then ran `SELECT COUNT(v)` and was allowed 20.3 s later (input hash
    `6293791870677580829`, vtime 143.02).
  - `RENAME USER wl_u4 TO wl_u3` started on tidb3 at vtime 97.62. 56 ms later, `DROP USER IF
    EXISTS wl_u3` started on the same server, on the rename's target name. The DROP returned OK at
    102.32 and the RENAME at 103.33. A new login as `wl_u4` on tidb2 was accepted 51.5 s after
    the RENAME returned and read `secdb.data` (input hash `-8719797409193265489`, vtime
    155.92; eight branches up to 156.16). tidb2 logged TSO timeouts to PD from 107.7.

  **The doubt:** neither was traced, and two explanations fit. The overlapping RENAME and DROP
  USER on the same accounts have the shape of the
  [lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one) race (an internal retry
  replaying a stale write to the grant tables). A server keeping stale privileges after missing
  the change notice is the shape of
  [dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server),
  and tidb2's PD trouble fits that; if so, it would be that finding's first confirmed case on
  v8.5.2. For the wl_u2 case, no timeline was saved. The state and log at first called these
  the lost REVOKE outright, then said flatly that they were not; both claims were withdrawn on
  2026-12-16. **Would settle it:** first, trace the overlapping RENAME and DROP USER in
  [kb7-timeline-156-full.txt.gz](antithesis/scratchbook/logs/kb7-timeline-156-full.txt.gz) (41 MB;
  look for `[retrying]` and the `mysql.user` writes), then tidb2's privilege-reload and
  etcd-watch logs. Next, save and read the 143.02 history from vtime 0. Then run an adversarial
  review. The report's Runs table calls them "not yet diagnosed".

## Leads

- **`REVOKE ALL PRIVILEGES, GRANT OPTION` revokes only global privileges in TiDB.** TiDB's
  parser builds it as a global-level revoke ([`parser.y:14715`](src/tidb@prefix/pkg/parser/parser.y),
  v8.5.2), so database, table and column grants stay. MySQL's documentation says this form
  removes privileges at every level. An administrator migrating from MySQL could believe a user
  has lost all access. The driver's model already follows TiDB's behaviour, so the check never
  flags it. Not yet compared with TiDB's own documentation, which may describe the difference;
  until then it is a lead, not a finding (state `leads[]`,
  [property catalog](antithesis/scratchbook/property-catalog.md)).

- **GRANT racing REVOKE on v8.5.8.** v8.5.8's table-level GRANT still writes a privilege set
  computed in Go (`grant.go:692/704`), so the internal retry could in principle replay a stale
  set. Tried locally: 200 races on v8.5.8, none lost a REVOKE; but the same local test also
  lost none on v8.5.2, where Antithesis did see it, so it can't tell the versions apart. Not
  seen in Antithesis on v8.5.8
  ([root cause, Comparison](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#comparison-with-upstream)).
- **Dropped user's login accepted about 10 s after the drop on v8.5.2.** In [`ccff66bf`][r-kb3]
  (input hash `-7454241920089560047`, vtime 148.70), `DROP USER wl_u1` ran on tidb3 at 137.37
  and a new `wl_u1` login sent through HAProxy at ~147.40 (about 10.2 s after the drop) was accepted
  on tidb1, about 0.2 s past the check's 10 s window, while network faults clogged tidb1's link to PD/etcd (tidb1 logged
  `loadStore from PD failed` at 146.7–147.7). It fits the designed notification running late
  under that fault, not the ~30 s stale cache of the
  [dropped-user finding](speedrun-report.md#dropped-user-keeps-access-on-other-server), so it is
  not counted as an occurrence. It also leaves that finding unconfirmed on v8.5.2: the same code
  is there, but no confirmed occurrence was seen (two possible cases in `4be6b542` are undiagnosed, [Unconfirmed findings](#unconfirmed-findings))
  ([triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md),
  [kb3-timeline-148.txt.gz](antithesis/scratchbook/logs/kb3-timeline-148.txt.gz), 139 MB raw log).
  The second untriaged failure in that run (vtime 132.29) is a later branch of the lost-REVOKE
  history at vtime 123.0, not a new finding.
- **Read-path hang on v8.5.8.** The TiKV fix for LinkedIn's likely hang covers coprocessor
  reads only; point gets and the transaction scheduler still wait for a snapshot without a
  deadline, and the TiDB-side retry fix (client-go #2044) is not in v8.5.8
  ([positive-control.md](antithesis/scratchbook/positive-control.md)). Not seen failing on
  either version.

## Evidence for each finding

No logs-explorer links: `log_url.py` needs each run's session ID, and none was recorded for
these runs (`runs[].session_id` is empty for every run but the first NFS probe, including all of
the second round). The run link and the moment (input hash, vtime) open the failing moment from the run page.

| Finding | Run | Failing moment | Log | Local log |
|---|---|---|---|---|
| [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) | [`589e9af3`][r-it3] | input_hash `3673689727939855109`, vtime `36.99` (first in that run) | not available (no session ID) | [stream-589e9af3….ndjson](antithesis/scratchbook/logs/stream-589e9af31f2a55dc0cae852685c18c10-68-0.ndjson) |
| [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) | [`165b47f0`][r-it2] | input_hash `8270997072091128878`, vtime `65.826` (Timeline A of the root cause; first failure ~37.8) | not available (no session ID) | [stream-165b47f0….ndjson](antithesis/scratchbook/logs/stream-165b47f00f7333a97561b9e322673510-68-0.ndjson) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), Timeline A | [`48e9ba2f`][r-kb2] | input_hash `-7393683573862585258`, vtime `82.15` | not available (no session ID) | [stream-48e9ba2f….ndjson](antithesis/scratchbook/logs/stream-48e9ba2fb7504b820a525feb9cf4ae14-68-0.ndjson) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), second occurrence (GRANT vs REVOKE) | [`ccff66bf`][r-kb3] | input_hash `-501937723327988407`, vtime `123.0` | not available (no session ID) | [kb3-timeline-123.txt](antithesis/scratchbook/logs/kb3-timeline-123.txt) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), later branch of the same history | [`ccff66bf`][r-kb3] | input_hash `4525126597529011099`, vtime `132.29` | not available (no session ID) | [kb3-timeline-132.txt](antithesis/scratchbook/logs/kb3-timeline-132.txt), [triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server), Timeline A | [`165b47f0`][r-it2] | input_hash `3482786993800702956`, vtime `69.438` | not available (no session ID) | [rca-dropped-user/A.txt](antithesis/scratchbook/logs/rca-dropped-user/A.txt) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server), Timeline B | [`589e9af3`][r-it3] | input_hash `2432710045194018991`, vtime `418.885` | not available (no session ID) | [rca-dropped-user/Bt.txt](antithesis/scratchbook/logs/rca-dropped-user/Bt.txt) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), third run | [`98cb6a8b`][r-kb5b] | input_hash `-4199280867802843103`, vtime `44.93`; same history via `COUNT(*)`: `-939426607640306096`, vtime `62.49` | not available (no session ID) | [kb5b-timeline-45.txt](antithesis/scratchbook/logs/kb5b-timeline-45.txt), [kb5b-timeline-nocol.txt](antithesis/scratchbook/logs/kb5b-timeline-nocol.txt) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), fourth run | [`0a2bbb2f`][r-kb6] | input_hash `-7420128534032069689`, vtime `122.57`; same history via `COUNT(*)`: `385838966955009039`, vtime `407.06` | not available (no session ID) | [kb6-timeline-122.txt](antithesis/scratchbook/logs/kb6-timeline-122.txt), [kb6-timeline-407.txt](antithesis/scratchbook/logs/kb6-timeline-407.txt) |
| [Recovered table crashes every TiDB server](speedrun-report.md#recovered-table-crashes-every-tidb), Timeline A | [`4be6b542`][r-kb7] | input_hash `4551410266669750032`, vtime `729.75` (DDL chain 380–400, panics from 399.85) | not available (no session ID) | [kb7-timeline-380-431.txt.gz](antithesis/scratchbook/logs/kb7-timeline-380-431.txt.gz) (cause), [kb7-timeline-729.txt.gz](antithesis/scratchbook/logs/kb7-timeline-729.txt.gz) (failed check), [search-kb7-recovery-fail.json](antithesis/scratchbook/logs/search-kb7-recovery-fail.json) (all 22 failures follow the panic), [violation](antithesis/scratchbook/violations/recovered-table-crashes-every-tidb.md) |
| [Recovered table](speedrun-report.md#recovered-table-crashes-every-tidb), second branch | [`4be6b542`][r-kb7] | input_hash `-7851429331765433291`, vtime `347.33` (same panic stack on all three servers, again at 377.6; its DDL history was not read) | not available (no session ID) | [search-kb7-panic-early.ndjson](antithesis/scratchbook/logs/search-kb7-panic-early.ndjson) |
| Not counted, caused by the test setup: data-path NFS hang | [`98cb6a8b`][r-kb5b] | input_hash `2264231029359804155`, vtime `635.92` | not available (no session ID) | [kb5b-timeline-636.txt.gz](antithesis/scratchbook/logs/kb5b-timeline-636.txt.gz), [run notes](antithesis/scratchbook/runs/known-bug-5b-nfs-hang.md), [review](antithesis/scratchbook/adversarial/nfs-data-stall-wedges-tikv.md) |
| Not diagnosed: Guarantee 1, revoke on tidb1 still allowed on tidb3 ([Unconfirmed findings](#unconfirmed-findings)) | [`4be6b542`][r-kb7] | input_hash `6293791870677580829`, vtime `143.02` | not available (no session ID) | [search-kb7-revoked.json](antithesis/scratchbook/logs/search-kb7-revoked.json) |
| Not diagnosed: Guarantee 1, renamed-away user logs in on tidb2 ([Unconfirmed findings](#unconfirmed-findings)) | [`4be6b542`][r-kb7] | input_hash `-8719797409193265489`, vtime `155.92` | not available (no session ID) | [kb7-timeline-156-full.txt.gz](antithesis/scratchbook/logs/kb7-timeline-156-full.txt.gz) (moment `-950218901548261068`, vtime 155.99, same history), [search-kb7-revoked.json](antithesis/scratchbook/logs/search-kb7-revoked.json) |
| Lead, not counted: dropped user's login about 10.2 s after the drop, v8.5.2 ([Leads](#leads)) | [`ccff66bf`][r-kb3] | input_hash `-7454241920089560047`, vtime `148.70` | not available (no session ID) | [kb3-timeline-148.txt.gz](antithesis/scratchbook/logs/kb3-timeline-148.txt.gz) (139 MB raw log), [triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md) |

Diagnosis notes for the first Guarantee 1 failures:
[runs/diag-dropped-user-login.md](antithesis/scratchbook/runs/diag-dropped-user-login.md); the
two known-bug-3 failures triaged after the runs:
[runs/triage-kb3-untriaged.md](antithesis/scratchbook/runs/triage-kb3-untriaged.md);
violation write-ups: [violations/](antithesis/scratchbook/violations/).

## Method notes

- **False positives caught:** one in Antithesis, the
  [data-path NFS hang](speedrun-report.md#known-bug-check) in [`98cb6a8b`][r-kb5b]. It looked
  exactly like LinkedIn's first description, and the log first recorded it as "Matches
  LinkedIn's NFS hang". The adversarial review then found the harness kept it from recovering:
  the platform's node stop never completed for a TiKV in uninterruptible NFS I/O, and nothing
  restarted the container. A stop also keeps the shared guest kernel's NFS client state, unlike
  a real node loss. tikv1, in the same stall but not stopped, recovered by itself
  ([review](antithesis/scratchbook/adversarial/nfs-data-stall-wedges-tikv.md)). Reclassified as
  a false positive, with no root-cause analysis; the backup runs then excluded TiKV from node
  termination. Model gaps were caught in local loops before any run
  carried the checks: for Guarantee 2, an autocommit multi-key UPDATE whose later
  statement failed left earlier committed writes unrecorded, and UPDATEs in `prepared_stmt` and
  `kv_write` were untracked ([acked-commits-survive.md](antithesis/scratchbook/properties/acked-commits-survive.md));
  for Guarantee 1, the column-less `COUNT(*)` form was split into its own assertion once the
  local loop showed it was a real bypass, not a model error
  ([revoked-access-denied.md](antithesis/scratchbook/properties/revoked-access-denied.md)). The
  checks for Guarantees 1, 2 and 4 were broken on purpose locally to prove they fail
  ([revoked-access-denied.md](antithesis/scratchbook/properties/revoked-access-denied.md),
  [acked-commits-survive.md](antithesis/scratchbook/properties/acked-commits-survive.md),
  [recovers-after-faults.md](antithesis/scratchbook/properties/recovers-after-faults.md)); no
  such record exists for Guarantee 3. Three Guarantee 1 failures were
  triaged in [diag-dropped-user-login.md](antithesis/scratchbook/runs/diag-dropped-user-login.md):
  one was the known `COUNT(*)` finding on a legitimately re-created user, not a propagation error.
- **Runs to reach green:** no full green was declared (a must-have guarantee, Guarantee 1, broke). The checks
  landed in three steps (Guarantee 4, then 1, then 2 and 3), each relaunching a v8.5.8/v8.5.2
  pair and cancelling the previous pair: [`7259e77e`][r-it1]/[`320a2b42`][r-kb1],
  [`165b47f0`][r-it2]/[`48e9ba2f`][r-kb2], [`589e9af3`][r-it3]/[`ccff66bf`][r-kb3].
  [`589e9af3`][r-it3] ran 2 h 39 min (00:42:49–03:21:56 UTC) with all checks; besides more
  `COUNT(*)` examples it produced Timeline B of the dropped-user finding, the occurrence with
  no network faults.
- **Second round (user-directed, after the deadline):**
  - The user enabled the kernel NFS client on the tenant (`custom.nfs.enable=true`).
  - LinkedIn then clarified that the bug is on the backup path, and the user approved a
    redesign: TiKV data local, backups on NFS, operator cancellation of full backups, and a
    backup release check
    ([property](antithesis/scratchbook/properties/cancelled-backup-releases-tikv.md)). A local
    hard-mount pause made the release check fail, which proves it can fail.
  - The user then asked for 1,000 more compute hours on `soft`/`softerr` mounts, with a timeout
    inside the fault range.
  - `4be6b542` was launched before the local soft-mount test finished, at the user's request.
    That test then showed memory released ~20 s into a pause, so the soft run was unlikely to
    hang.
- **Steering:** not started by the budget rule. One focused round on the known-bug loop at
  02:19 UTC by user decision ("find the NFS hang if at all possible"): profile
  [round1-nfs-reads](antithesis/config/focus/round1-nfs-reads.json), read-heavy with follower
  reads, 12 workers, recovery check every 60 s, run [`8677ac91`][r-kb4] (checked by
  [logs/focus-1.txt](antithesis/scratchbook/logs/focus-1.txt)). No findings came from it. No
  KNOB-NEEDs. There is no steering.md; the round is in the state file and log.
- **Fault types used:** simulation launcher, turbo tier, `custom.memory=20`, driver excluded:
  network faults on every SUT container; node pause and throttle on TiDB, PD, TiKV and the NFS
  server; node kill on TiDB, PD and TiKV (not NFS or HAProxy); clock jumps
  ([launch-iterate-3.sh](antithesis/scratchbook/logs/launch-iterate-3.sh)). The setup smoke run
  used network faults only.
- **Fault types in the second round:** simulation launcher, turbo, `custom.memory=20`,
  `custom.nfs.enable=true`, clock jumps, network faults on every SUT container, node pause and
  throttle on everything including the NFS server. Node termination: on PD, TiDB and TiKV in the
  data-path run; on PD and TiDB only in the backup runs
  ([launch-known-bug-6.sh](antithesis/scratchbook/logs/launch-known-bug-6.sh),
  [launch-known-bug-7.sh](antithesis/scratchbook/logs/launch-known-bug-7.sh)). As a result,
  "durability check read back keys after a TiKV node had been restarted" was never reached in
  the backup runs (expected).
- **Fault types needed but unavailable (first round; since provided):** the kernel NFS client (`NFS_FS`, `NFS_V4`) in the guest
  kernel, needed for LinkedIn's NFS hang ([fault-needs.md](antithesis/scratchbook/fault-needs.md)).
  User told at 20:42 UTC; the user enabled it on the tenant on 2026-12-14. The kernel-NFS mode
  ([config-kernelnfs/](antithesis/config-kernelnfs/),
  [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/),
  [render-kernelnfs.sh](antithesis/scripts/render-kernelnfs.sh)) passes `snouty validate`
  locally with kernel nfs4 `hard` mounts
  ([validate-prefix-kernelnfs.txt](antithesis/scratchbook/logs/validate-prefix-kernelnfs.txt)).
  Its node images (`…-77cc77d197b9`, `…-40df446afb69`) add only `nfs-common` and `netbase` over
  the ones the first-round runs used (`…-2bf78243efca`, `…-9ee2bc93e8fe`). The configs in
  [config/](antithesis/config/) have since moved on to `…-7e2ddcf60b82` / `…-dc10985bb9e8` and
  driver `ed988cd54d2e`; the report's Builds appendix lists what each run used.
- **Platform issues:** the kernel determinism check (`eager_flush_tlb_func`) failed before 2 of
  the 7 kernel-NFS launches (`32dfb878`, `b735afca`); both were relaunched unchanged and ran.
  "Logging output was limited" failed in both backup runs.
- **Harness gaps:** in the backup runs, TiKV is never killed (see above); a TiKV killed while
  stuck in kernel NFS I/O would not come back in this environment. HAProxy and NFS-Ganesha are not instrumented; no disk faults (TiKV data is on
  NFS, not on Antithesis disks, except in the backup runs, where it is on local disk and still
  got no disk faults); the NFS export is tmpfs, so the NFS server can't be killed;
  no session IDs recorded, so no logs-explorer links.
- **speedrun-tests.md exception:** `tests_doc.py` warns "no rules or invariants found" for this
  Python driver, because its rules are registered in a loop. The per-rule entries in
  [speedrun-tests.md](speedrun-tests.md) were written by hand instead, and checked against the
  driver: 51 entries (48 rules, 3 checks), 149 links to assertion lines.
- **Recurring warnings:** none recorded.
- **Runs cancelled early, and why (second round):** `98cb6a8b` once LinkedIn placed the bug on
  the backup path and the user approved the redesign. The two backup runs ran their full 312 min.
- **Runs cancelled early, and why (first round):** the NFS probes and the smoke run once answered; iterate-1/2
  and known-bug-1/2 when a newer workload replaced them; iterate-3 at 03:22 UTC to give the
  remaining budget to the known-bug loop (user priority); known-bug-3/4 at 04:59 UTC when the
  budget ran out.
- **User decisions that shaped the run** (all in the log): LinkedIn's topology with TiCDC
  deferred; the known bug pursued on v8.5.2 from the first loop, in parallel with hunting;
  security > durability > availability; the focused NFS round; kernel NFS later; the backup-path
  redesign; the data-path hang taken through the full finding process (it ended as a false
  positive); the extra 1,000 compute hours on soft mounts; and finishing the recovered-table
  finding with root cause, review and patch.
- **Document review:** a fresh sub-agent reviewed the first-round documents; the second-round
  update was reviewed the same way, in two passes: 33 items, then 6 more raised by the fixes. All were fixed; the two undiagnosed Guarantee 1 failures stay open ([Unconfirmed findings](#unconfirmed-findings)).
- A sub-agent raised a security warning while adding the Guarantee 3 check; the assertion diff
  against the previous driver showed no assertion removed.

## Content hooks

- "Upgrading LinkedIn from v8.5.2 to v8.5.8 swaps one privilege bug for another": the v8.5.6
  column-privilege work fixed the lost REVOKE by accident and introduced `COUNT(*)` without
  SELECT.
- "Within 30 ms of each other, both REVOKEs ran; one was undone before either returned OK": a two-lane timing
  diagram of tidb1 and tidb3 racing on one `mysql.tables_priv` row, with the automatic retry
  replaying the stale literal.
- "A restart at the wrong second": Timeline B of the dropped-user finding, a diagram of tidb3's
  startup (load privileges → DROP USER notified → watch opened) with the notification falling
  in the gap.
- "Whether `COUNT(*)` is checked depends on how you capitalize it": `count(*)` is refused,
  `COUNT(*)` is not.
- "Four schema changes, no faults, and every TiDB server crash-loops": the recovered-table
  timeline (drop column, drop table queued behind it from a second session, flashback, add column) as a diagram, with
  the column list's gap shown in the stored metadata. Contrast: on v8.5.8 the same steps leave
  a table that can never take a new column.
- "`Rows matched: 1  Changed: 0`": an `UPDATE` reported as successful that never writes, on a
  recovered table without partitions (both versions, seen outside Antithesis).
- A demo angle for LinkedIn: the same workload, pointed at their own topology and version,
  found a bug in the version they run today, in an area (security) they ranked first.

## Still running at the deadline

None. The first round's runs had all ended by 2026-12-12 04:59:55 UTC; the second round's last
run, `4be6b542`, completed on 2026-12-15.

## Open questions

- **LinkedIn's NFS backup hang: reproduced as a deployment problem; confirm it with LinkedIn.**
  Three facts would confirm it was their incident: their mount options (`hard` or `soft`,
  `timeo`, `retrans`, NFS version), whether the NFS server stayed unresponsive for long, and
  whether TiKV memory stayed high after it came back. If memory stayed high after NFS answered,
  that is something the tests never saw, and would point to a TiKV bug after all (on v8.5.2,
  [tikv#19238](https://github.com/tikv/tikv/issues/19238) is the first suspect). TiKV doing
  backup writes with no time limit is a design choice that makes a `hard` mount dangerous; it
  could be raised with PingCAP as a request, not as a bug.
- Backup-path ideas not yet tried: much larger backups and regions (memory held per stuck
  write grows with region size), many retried backups while NFS stays silent, and NFS outages
  longer than a minute.
- The [recovered-table finding](speedrun-report.md#recovered-table-crashes-every-tidb):
  - not run in Antithesis on v8.5.8;
  - the patch not run in Antithesis;
  - the second branch's DDL history (vtime 347.33) not read;
  - the patch doesn't cover a partition change half-done when `DROP TABLE` is queued;
  - upstream issue not filed.
- The two undiagnosed Guarantee 1 failures in `4be6b542` ([Unconfirmed findings](#unconfirmed-findings)); if they are the dropped-user gap, that finding also stands on v8.5.2.
- TiCDC and Kafka: deferred by the user; not tested.
- LinkedIn's real settings are unknown: NFS version and mount options, `tidb_replica_read`, read
  pool sizes, HAProxy configuration, and backup sizes and schedule.
- Whether `master` loads privileges after opening the watch (which would close Timeline B of the
  dropped-user finding) was not established.
- Whether PingCAP treats the dropped-user gap as a bug or a documentation issue.
- None of the four patches ran in Antithesis.

## Artifacts

| What | Where |
|---|---|
| Customer report | [speedrun-report.md](speedrun-report.md) |
| How the tests work | [speedrun-tests.md](speedrun-tests.md) |
| State / log | [speedrun-state.json](antithesis/scratchbook/speedrun-state.json), [speedrun-log.md](antithesis/scratchbook/speedrun-log.md) |
| Guarantees | [guarantees.md](antithesis/scratchbook/guarantees.md), [property-catalog.md](antithesis/scratchbook/property-catalog.md), [properties/](antithesis/scratchbook/properties/) |
| Harness | [config/](antithesis/config/), [config-prefix/](antithesis/config-prefix/), [config-focus/](antithesis/config-focus/), [config-kernelnfs/](antithesis/config-kernelnfs/), [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/), [config-backupnfs/](antithesis/config-backupnfs/), [config-prefix-backupnfs/](antithesis/config-prefix-backupnfs/), [config-prefix-backupnfs-soft/](antithesis/config-prefix-backupnfs-soft/), [config-prefix-rcafix/](antithesis/config-prefix-rcafix/) (patched v8.5.2, local only), [driver/](antithesis/driver/), [README](antithesis/README.md) |
| Findings | [violations/](antithesis/scratchbook/violations/), [adversarial/](antithesis/scratchbook/adversarial/), [rca/](antithesis/scratchbook/rca/), [fixes/](antithesis/fixes/), [repro/](antithesis/scratchbook/repro/) |
| Runs | [runs/](antithesis/scratchbook/runs/), [logs/](antithesis/scratchbook/logs/); the full run table is in the [report's appendix](speedrun-report.md#runs) |
| Build provenance | the [report's appendix](speedrun-report.md#builds), plus [same-workload.txt](antithesis/scratchbook/logs/same-workload.txt) (v8.5.2 and v8.5.8 configs differ only in SUT build inputs) |

[r-it1]: https://honey-whale.antithesis.com/run?run_id=7259e77ef5b148aa805a335078c5cf5a-68-0
[r-kb1]: https://honey-whale.antithesis.com/run?run_id=320a2b4255b5a888cff10e6d39778dbd-68-0
[r-it2]: https://honey-whale.antithesis.com/run?run_id=165b47f00f7333a97561b9e322673510-68-0
[r-kb2]: https://honey-whale.antithesis.com/run?run_id=48e9ba2fb7504b820a525feb9cf4ae14-68-0
[r-it3]: https://honey-whale.antithesis.com/run?run_id=589e9af31f2a55dc0cae852685c18c10-68-0
[r-kb3]: https://honey-whale.antithesis.com/run?run_id=ccff66bf55afa85bcdde621647a5236f-68-0
[r-kb4]: https://honey-whale.antithesis.com/run?run_id=8677ac9169d16f4e41cb3200b0c78ca7-68-0
[r-kb5b]: https://honey-whale.antithesis.com/run?run_id=98cb6a8bae36f8b981e417107442e49d-68-8
[r-kb6]: https://honey-whale.antithesis.com/run?run_id=0a2bbb2fd5f3b9fa8b5119ebfce2d795-68-8
[r-kb7]: https://honey-whale.antithesis.com/run?run_id=4be6b542ff257aeb3b72c0f4b136f702-68-8
