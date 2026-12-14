# Briefing: LinkedIn · TiDB

<!-- Internal: for the customer-facing engineer who will turn this into a demo, a blog post or a
presentation. Rules: summary-template.md ("The briefing"). Never share this file with the
customer. -->

**Status:** COMPLETE (budget reached: 2,500 compute hours, with one must-have guarantee, Guarantee 1, broken by three findings)
**Dates:** 2026-12-11 20:03 UTC → 2026-12-12 ~05:05 UTC · **Skill:** speedrun v0.8, variant baseline
**Budget used:** 11 runs (4 setup: 3 NFS probes and 1 smoke run; 3 iterate on v8.5.8; 0 hunt; 4 known-bug on v8.5.2; 10 cancelled early) · compute hours ~2,500 / 2,500 (extension not used: it is for runs where no must-have guarantee broke, and Guarantee 1 did, by three findings) · elapsed ~9 h
**Customer report:** [speedrun-report.md](speedrun-report.md)

## The short version

The results are strong and all on security, which LinkedIn ranked first: three findings, each
breaking [Guarantee 1](speedrun-report.md#guarantee-1), each surviving the adversarial review,
and two of them reproduced outside Antithesis on a single idle server. Lead with the upgrade
story: LinkedIn's v8.5.2 has
[a lost REVOKE when two privilege changes race](speedrun-report.md#concurrent-revokes-lose-one),
which v8.5.6 fixed by accident, and the same v8.5.6 column-privilege backports brought in
[`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check), which is in
v8.5.6 through v8.5.8 (not in v8.5.2). The two are separate backports: the fix came with
`ecc761a56d` (#66534), the bug with `d3f35a3d5b` (#66536). The third,
[a dropped user logging in on another server about 28 to 31 s later](speedrun-report.md#dropped-user-keeps-access-on-other-server),
is the most "Antithesis" of the three: one timeline needed a restart at the wrong moment, the
other a partition from PD. The caveat not to forget: **LinkedIn's NFS hang, the thing they asked
for, did not reproduce**, and the NFS client was a user-space stand-in because the tenant's guest
kernel has no NFS client. Kernel-NFS mode is built and waiting for the tenant switch.

## Sharing the report

- **Safe to share as is:** [speedrun-report.md](speedrun-report.md). Its relative links point to
  these files; share them with it, or the links break:
  - [antithesis/scratchbook/rca/count-star-skips-select-check.md](antithesis/scratchbook/rca/count-star-skips-select-check.md)
  - [antithesis/scratchbook/rca/concurrent-revokes-lose-one.md](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md)
  - [antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md)
  - [antithesis/fixes/count-star-skips-select-check.patch](antithesis/fixes/count-star-skips-select-check.patch)
  - [antithesis/fixes/concurrent-revokes-lose-one.patch](antithesis/fixes/concurrent-revokes-lose-one.patch)
  - [antithesis/fixes/dropped-user-keeps-access-on-other-server.patch](antithesis/fixes/dropped-user-keeps-access-on-other-server.patch)
  - [speedrun-tests.md](speedrun-tests.md), which the report links for every rule and check;
  - the driver in [antithesis/driver/](antithesis/driver/), and the harness files the report
    links: [config/](antithesis/config/), [config-prefix/](antithesis/config-prefix/),
    [config-focus/](antithesis/config-focus/), the Dockerfiles under [antithesis/](antithesis/),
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
    `logs/launch-known-bug-1.sh` to `-4.sh`).
  - Raw logs: the triage file links three raw run logs,
    [kb3-timeline-123.txt](antithesis/scratchbook/logs/kb3-timeline-123.txt),
    [kb3-timeline-132.txt](antithesis/scratchbook/logs/kb3-timeline-132.txt) and
    [kb3-timeline-148.txt](antithesis/scratchbook/logs/kb3-timeline-148.txt) (139 MB). Send them
    only on request; without them those links break.
- **Check before sending:** [inputs.md](antithesis/scratchbook/inputs.md) names LinkedIn's
  contact and links internal Zulip and Google documents. The report doesn't link it, but
  system-brief.md, guarantees.md, sut-choice.md, sut-analysis.md, tuning.md and positive-control.md do: send it with the "Internal notes" section
  removed, or leave it out and accept those links break.
- **The report's run links** are plain run pages (`/run?run_id=…`), not tokenized report links:
  they need a login to the honey-whale tenant and won't open for LinkedIn as they are. If
  LinkedIn should open them, generate shareable report links first; remove them before
  publishing anything publicly.
- **Not for the customer:** this briefing and the rest of the scratchbook (speedrun state and
  log, adversarial reviews, violation write-ups, diagnosis notes). The report mentions no
  unconfirmed findings; there are none.
- **Disclosure:**
  - [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one) and
    [dropped user logs in on another server](speedrun-report.md#dropped-user-keeps-access-on-other-server)
    are **not reported upstream**. Each root-cause file has suggested issue text in its
    Comparison section ([lost REVOKE](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#comparison-with-upstream),
    [dropped user](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md#comparison-with-upstream)).
    The lost REVOKE affects only v8.5.0–v8.5.5 (fixed incidentally in v8.5.6) but still sits in
    supported releases; the dropped-user gap is unchanged on `master` as far as a reading shows.
    Coordinate with PingCAP (and LinkedIn) before any public content.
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
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one) | [Guarantee 1](speedrun-report.md#guarantee-1) | 2 timelines / 2 runs ([`48e9ba2f`][r-kb2], [`ccff66bf`][r-kb3]; the latter also failed again at vtime 132.29 on a later branch of the same history), v8.5.2; local 82/200, reviewer 39/100 | stands ([review](antithesis/scratchbook/adversarial/concurrent-revokes-lose-one.md)) | [partial: same mechanism, upstream's incidental fix differs](antithesis/scratchbook/rca/concurrent-revokes-lose-one.md#comparison-with-upstream) | verified locally (patched v8.5.2: 0/200); not run in Antithesis (budget) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server) | [Guarantee 1](speedrun-report.md#guarantee-1) | 2 timelines / 2 runs ([`165b47f0`][r-it2]: 7 examples of one history, [`589e9af3`][r-it3]: 5 examples of one history), v8.5.8; plus one uncounted lead on v8.5.2 (see [Leads](#leads)) | stands ([review](antithesis/scratchbook/adversarial/dropped-user-keeps-access-on-other-server.md)) | [new: no upstream fix to compare](antithesis/scratchbook/rca/dropped-user-keeps-access-on-other-server.md#comparison-with-upstream) | not verified: patch compiles, no test run, not run in Antithesis (budget) |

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
- [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one): seen once per run in Antithesis;
  the weight is in the local reproduction (82/200 on v8.5.2, 0/200 on v8.5.8). The GRANT-vs-REVOKE
  variant was seen in Antithesis on v8.5.2 but not reproduced locally (0/200 on both versions),
  so the local GRANT-vs-REVOKE test can't tell the versions apart.
- [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) needs no faults;
  Antithesis found it fast because the workload deliberately draws column-less SELECTs. It is the
  least "Antithesis-specific" result.
- All three findings are in TiDB's SQL layer; nothing was found in TiKV or PD, and the
  durability, isolation and recovery checks ([Guarantees 2–4](speedrun-report.md#guarantees))
  held. Guarantees 2 and 3 were only checked in the last runs (2.6 h on v8.5.8, about 7 h on v8.5.2).

## Unconfirmed findings

None.

## Leads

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
  is there, but no clear occurrence was seen
  ([triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md),
  [kb3-timeline-148.txt](antithesis/scratchbook/logs/kb3-timeline-148.txt), 139 MB raw log).
  The second untriaged failure in that run (vtime 132.29) is a later branch of the lost-REVOKE
  history at vtime 123.0, not a new finding.
- **Read-path hang on v8.5.8.** The TiKV fix for LinkedIn's likely hang covers coprocessor
  reads only; point gets and the transaction scheduler still wait for a snapshot without a
  deadline, and the TiDB-side retry fix (client-go #2044) is not in v8.5.8
  ([positive-control.md](antithesis/scratchbook/positive-control.md)). Not seen failing on
  either version.

## Evidence for each finding

No logs-explorer links: `log_url.py` needs each run's session ID, and none was recorded for
these runs (all were cancelled, and `runs[].session_id` is empty for every run but the first NFS
probe). The run link and the moment (input hash, vtime) open the failing moment from the run page.

| Finding | Run | Failing moment | Log | Local log |
|---|---|---|---|---|
| [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) | [`589e9af3`][r-it3] | input_hash `3673689727939855109`, vtime `36.99` (first in that run) | not available (no session ID) | [stream-589e9af3….ndjson](antithesis/scratchbook/logs/stream-589e9af31f2a55dc0cae852685c18c10-68-0.ndjson) |
| [`COUNT(*)` without SELECT](speedrun-report.md#count-star-skips-select-check) | [`165b47f0`][r-it2] | input_hash `8270997072091128878`, vtime `65.826` (Timeline A of the root cause; first failure ~37.8) | not available (no session ID) | [stream-165b47f0….ndjson](antithesis/scratchbook/logs/stream-165b47f00f7333a97561b9e322673510-68-0.ndjson) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), Timeline A | [`48e9ba2f`][r-kb2] | input_hash `-7393683573862585258`, vtime `82.15` | not available (no session ID) | [stream-48e9ba2f….ndjson](antithesis/scratchbook/logs/stream-48e9ba2fb7504b820a525feb9cf4ae14-68-0.ndjson) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), second occurrence (GRANT vs REVOKE) | [`ccff66bf`][r-kb3] | input_hash `-501937723327988407`, vtime `123.0` | not available (no session ID) | [kb3-timeline-123.txt](antithesis/scratchbook/logs/kb3-timeline-123.txt) |
| [Lost REVOKE](speedrun-report.md#concurrent-revokes-lose-one), later branch of the same history | [`ccff66bf`][r-kb3] | input_hash `4525126597529011099`, vtime `132.29` | not available (no session ID) | [kb3-timeline-132.txt](antithesis/scratchbook/logs/kb3-timeline-132.txt), [triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server), Timeline A | [`165b47f0`][r-it2] | input_hash `3482786993800702956`, vtime `69.438` | not available (no session ID) | [rca-dropped-user/A.txt](antithesis/scratchbook/logs/rca-dropped-user/A.txt) |
| [Dropped user logs in elsewhere](speedrun-report.md#dropped-user-keeps-access-on-other-server), Timeline B | [`589e9af3`][r-it3] | input_hash `2432710045194018991`, vtime `418.885` | not available (no session ID) | [rca-dropped-user/Bt.txt](antithesis/scratchbook/logs/rca-dropped-user/Bt.txt) |
| Lead, not counted: dropped user's login about 10.2 s after the drop, v8.5.2 ([Leads](#leads)) | [`ccff66bf`][r-kb3] | input_hash `-7454241920089560047`, vtime `148.70` | not available (no session ID) | [kb3-timeline-148.txt](antithesis/scratchbook/logs/kb3-timeline-148.txt) (139 MB raw log), [triage](antithesis/scratchbook/runs/triage-kb3-untriaged.md) |

Diagnosis notes for the first Guarantee 1 failures:
[runs/diag-dropped-user-login.md](antithesis/scratchbook/runs/diag-dropped-user-login.md); the
two known-bug-3 failures triaged after the runs:
[runs/triage-kb3-untriaged.md](antithesis/scratchbook/runs/triage-kb3-untriaged.md);
violation write-ups: [violations/](antithesis/scratchbook/violations/).

## Method notes

- **False positives caught:** none in Antithesis runs. Model gaps were caught in local loops
  before any run carried the checks: for Guarantee 2, an autocommit multi-key UPDATE whose later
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
- **Fault types needed but unavailable:** the kernel NFS client (`NFS_FS`, `NFS_V4`) in the guest
  kernel, needed for LinkedIn's NFS hang ([fault-needs.md](antithesis/scratchbook/fault-needs.md)).
  User told at 20:42 UTC. The user will have it enabled on the tenant; the kernel-NFS mode
  ([config-kernelnfs/](antithesis/config-kernelnfs/),
  [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/),
  [render-kernelnfs.sh](antithesis/scripts/render-kernelnfs.sh)) passes `snouty validate`
  locally with kernel nfs4 `hard` mounts
  ([validate-prefix-kernelnfs.txt](antithesis/scratchbook/logs/validate-prefix-kernelnfs.txt)).
  Its node images (`…-77cc77d197b9`, `…-40df446afb69`) add only `nfs-common` and `netbase` over
  the ones the live runs used (`…-2bf78243efca`, `…-9ee2bc93e8fe`); the configs in
  [config/](antithesis/config/) now name the new tags.
- **Harness gaps:** HAProxy and NFS-Ganesha are not instrumented; no disk faults (TiKV data is on
  NFS, not on Antithesis disks); the NFS export is tmpfs, so the NFS server can't be killed;
  no session IDs recorded, so no logs-explorer links.
- **speedrun-tests.md exception:** `tests_doc.py` warns "no rules or invariants found" for this
  Python driver, because its rules are registered in a loop. The per-rule entries in
  [speedrun-tests.md](speedrun-tests.md) were written by hand instead, and checked against the
  driver: 50 entries, 104 links to assertion lines.
- **Recurring warnings:** none recorded.
- **Runs cancelled early, and why:** the NFS probes and the smoke run once answered; iterate-1/2
  and known-bug-1/2 when a newer workload replaced them; iterate-3 at 03:22 UTC to give the
  remaining budget to the known-bug loop (user priority); known-bug-3/4 at 04:59 UTC when the
  budget ran out.
- **User decisions that shaped the run** (all in the log): LinkedIn's topology with TiCDC
  deferred; the known bug pursued on v8.5.2 from the first loop, in parallel with hunting;
  security > durability > availability; the focused NFS round; kernel NFS later.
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
- A demo angle for LinkedIn: the same workload, pointed at their own topology and version,
  found a bug in the version they run today, in an area (security) they ranked first.

## Still running at the deadline

None: every run had ended by 04:59:55 UTC.

## Open questions

- LinkedIn's NFS hang: untested with a kernel NFS client. Rerun the known-bug loop in
  kernel-NFS mode once the tenant's guest kernel has `NFS_FS`/`NFS_V4`
  ([inputs.md](antithesis/scratchbook/inputs.md), last line).
- TiCDC and Kafka: deferred by the user; not tested.
- LinkedIn's real settings are unknown: NFS version and mount options, `tidb_replica_read`, read
  pool sizes, HAProxy configuration, and whether log backup or BR to NFS is in use.
- Whether `master` loads privileges after opening the watch (which would close Timeline B of the
  dropped-user finding) was not established.
- Whether PingCAP treats the dropped-user gap as a bug or a documentation issue.
- None of the three patches ran in Antithesis.

## Artifacts

| What | Where |
|---|---|
| Customer report | [speedrun-report.md](speedrun-report.md) |
| How the tests work | [speedrun-tests.md](speedrun-tests.md) |
| State / log | [speedrun-state.json](antithesis/scratchbook/speedrun-state.json), [speedrun-log.md](antithesis/scratchbook/speedrun-log.md) |
| Guarantees | [guarantees.md](antithesis/scratchbook/guarantees.md), [property-catalog.md](antithesis/scratchbook/property-catalog.md), [properties/](antithesis/scratchbook/properties/) |
| Harness | [config/](antithesis/config/), [config-prefix/](antithesis/config-prefix/), [config-focus/](antithesis/config-focus/), [config-kernelnfs/](antithesis/config-kernelnfs/), [config-prefix-kernelnfs/](antithesis/config-prefix-kernelnfs/), [driver/](antithesis/driver/), [README](antithesis/README.md) |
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
