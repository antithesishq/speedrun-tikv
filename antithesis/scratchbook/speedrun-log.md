2026-12-11T20:03:52Z setup started; invocation dir /home/exedev
2026-12-11T20:26:31Z P0 pending→done preflight ok (snouty 0.11.0, tenant 68.0, registry creds, 16cpu/62GB/132GB)
2026-12-11T20:26:31Z USER-DECISION topology 1 haproxy/3 tidb/3 pd/6 tikv (max-replicas 5); ticdc deferred
2026-12-11T20:26:31Z USER-DECISION deadline 08:00 America/New_York 2026-12-12 (cutoff 07:00 ET)
2026-12-11T20:26:31Z USER-DECISION known bug = NFS thread-hang/resource exhaustion (overrides known-bug rules: pursue from the start on v8.5.2, alongside hunting); then hunt on latest stable
2026-12-11T20:26:31Z USER-DECISION severity order security > durability > availability
2026-12-11T20:27:00Z P1 pending→running delegated customer research (background)
2026-12-11T20:28:51Z P2 pending→done 4 guarantees, all must-have; known NFS issue breaks Guarantee 4 as written
2026-12-11T20:29:35Z P3 pending→done tidb stack; prefix v8.5.2, current v8.5.8
2026-12-11T20:29:56Z P1 running→done system-brief.md; leads tikv#19238 (log backup stuck, threads), tikv#19626, tikv#18916, tidb#46363
2026-12-11T20:30:59Z P4 pending→running research sub-agent (analysis, catalog, evidence, tuning)
2026-12-11T20:30:59Z P6b pending→running NFS-hang mechanism analysis sub-agent
2026-12-11T20:30:59Z P5 pending→running early slice: instrumented SUT image builds (6 images), plus NFS feasibility probe harness
2026-12-11T20:35:10Z P6b running→done top mechanism tikv#18491+client-go#2028 (read-pool tasks wait forever on async_snapshot after store stall; TiDB retries same store); TiKV fix 1830c3f7 in v8.5.6; client-go fix not in v8.5.8; secondary tikv#19238 log-backup (fixed v8.5.5). NFS: all 6 TiKV data dirs hard-mounted + log-backup export
2026-12-11T20:36:26Z RUN setup-0 ed717ec03cae8517a674ce89d59d2604-68-0 launched (nfs probe, 5 m)
2026-12-11T20:41:49Z P4 research artifacts written (sut-analysis, catalog, 4 evidence files, tuning); deployment-topology pending probe
2026-12-11T20:42:37Z FAULT-NEED kernel NFS client missing in guest kernel; FUSE stand-in in progress
2026-12-11T20:50:18Z RUN setup-1 cbf0696d15507df47a1827b4dcb9ca65-68-0 launched (nfs probe v2)
2026-12-11T20:55:12Z RUN setup-1 cancelled (answered); setup-2 f7a315ca777d71637b36f7c1d7c843cf-68-0 launched (probe v3)
2026-12-11T21:00:11Z RUN setup-2 cancelled (answered): fuse-nfs v3 works in guest; I/O hangs under network faults, then ok. NFS server needs seccomp/apparmor unconfined + SYS_ADMIN, tmpfs export
2026-12-11T21:01:01Z P4 running→done deployment-topology.md written (LinkedIn topology, fuse-nfs, supervisor, memory 20)
2026-12-11T21:01:01Z P5 workload sub-agent started (adopts image Dockerfiles; NFS recipe from probe)
2026-12-11T22:09:14Z P5 SUT images built (6): tikv a1fdd6a5/a150e456 (prefix needs RUST_TOOLCHAIN=nightly-2023-12-28), tidb/pd (prefix needs TOOLCHAIN_IMAGE=golang:1.24.13-bookworm); instrumentation verified; no pd-ctl in PD image
2026-12-11T22:42:53Z RUN setup-3 2d4b3f92da670b3f307ee28ed12f59f4-68-0 launched (full cluster smoke, v8.5.8)
- 2026-12-11T22:52:12Z P5 done: smoke run 2d4b3f92 answered (setup ok, workload starts, SUT logs, 0 driver faults); cancelled. P6 running (Guarantee 4 sub-agent).
- 2026-12-11T23:08:24Z P6 Guarantee 4 check implemented (driver d9e14001ca52); starting Guarantee 1.
- 2026-12-11T23:13:20Z P7 done (same-workload all PASS, prefix validate ok). P8 started: iterate-1 7259e77e (v8.5.8) and known-bug-1 320a2b42 (v8.5.2), turbo 312 m, driver d9e14001ca52 (Guarantee 4 check only). Known-bug loop starts now per USER-DECISION override. Both will be replaced when Guarantee 1-3 checks land.
- 2026-12-11T23:58:57Z P6 Guarantee 1 check implemented (driver 84869cf27c13). VIOLATION count-star-skips-select-check (must-have, security) found in the local loop and confirmed by hand on standalone tidb-server: v8.5.8 allows SELECT COUNT(*)/COUNT(1)/SELECT 1/EXISTS without SELECT privilege; v8.5.2 denies. Introduced by d3f35a3d5b (v8.5.6). Launched iterate-2 165b47f0 and known-bug-2 48e9ba2f (driver 84869cf27c13); iterate-1/known-bug-1 to be cancelled after 5 min. Guarantee 2 sub-agent started.
- 2026-12-12T00:04:07Z cancelled iterate-1 and known-bug-1 (superseded; no Always failures).
- 2026-12-12T00:07:53Z iterate-2 reproduces count-star-skips-select-check in Antithesis at vtime 38 (Always 'a SELECT that reads no column, needing a revoked privilege, was refused').
- 2026-12-12T00:21:18Z Diagnosis (runs/diag-dropped-user-login.md): concurrent-revokes-lose-one REAL on v8.5.2 (orchestrator repro 82/200 on single unistore server; v8.5.8 0/200; fixed by ecc761a56d in v8.5.6); dropped-user-keeps-access-on-other-server is designed limitation contradicting docs (v8.5.8 run, 26 s). wl_u4 case = known COUNT(*) bug. GRANT-vs-REVOKE race not reproduced (0/200 both).
- 2026-12-12T00:23:00Z P6 Guarantee 2 check implemented (driver b6fb9f2edc62; quiescent durability_check + live linearizable reads). Guarantee 3 sub-agent started; relaunch pair once Guarantee 3 lands.
- 2026-12-12T00:42:49Z P6 done (Guarantee 3 check, driver f66ab9d4e0b2; verified no assertion removed after a sub-agent security warning). Same-workload PASS, both configs validate. Launched iterate-3 589e9af3 and known-bug-3 ccff66bf; iterate-2/known-bug-2 cancel in 5 min.
- 2026-12-12T00:47:56Z cancelled iterate-2 and known-bug-2 (superseded).
- 2026-12-12T01:09:12Z P10 count-star-skips-select-check: blinded RCA+patch (compiles, unit test) hashed; comparison = same as upstream #71490 (release-8.5, untagged). Known upstream as #71495.
- 2026-12-12T01:20:10Z P10 concurrent-revokes-lose-one: blinded RCA matches (stale literal replayed by internal optimistic retry); patch verified locally on v8.5.2 (0/200 vs 82/200). Comparison partial vs upstream ecc761a56d.
- 2026-12-12T01:31:21Z known-bug-3 vtime 123: second instance of concurrent-revokes-lose-one (REVOKE SELECT vs concurrent GRANT DROP; tidb3 retry wrote stale Table_priv incl. Select). Not the count-star bug (v8.5.2).
- 2026-12-12T02:19:54Z launched known-bug-4 8677ac91 (v8.5.2, focus round1-nfs-reads) as a 3rd slot. Basis: USER-DECISION (find the NFS hang if at all possible). Focus config validated (6 min timeout; first try timed out at 2 min locally).
- 2026-12-12T03:21:56Z spend ~1860/2500. Cancelled iterate-3 (v8.5.8; nothing new beyond count-star in 2h20m) so the two v8.5.2 known-bug runs get the remaining budget (USER-DECISION: find the NFS hang). Budget limit expected ~05:00Z.
- 2026-12-12T03:24:49Z adversarial: concurrent-revokes-lose-one STANDS (no patches, defaults; reviewer reproduced 39/100 on standalone v8.5.2; TiDB docs say auto-retry may lose updates).
- 2026-12-12T03:29:03Z adversarial: count-star-skips-select-check STANDS (official pingcap/tidb:v8.5.8 image reproduces; no patches; MySQL docs require privilege for table access). Removed leftover reviewer container adv-cr (started by the lost-REVOKE reviewer).
- 2026-12-12T03:29:45Z adversarial: dropped-user-keeps-access-on-other-server STANDS (doc-vs-behaviour gap; 2nd occurrence in 589e9af3 with only a tidb3 restart, suspected startup race).
- 2026-12-12T03:37:48Z P10 dropped-user-keeps-access-on-other-server: blinded RCA (Timeline B startup ordering proven: initial load before watch-from-now; Timeline A inferred: watch without RequireLeader / unretried reload); patch compiles, not verified.
- 2026-12-12T04:40:53Z USER-DECISION: user will enable kernel NFS on the tenant later; keep trying to repro meanwhile only if close (not close: >1500 recovery checks, none >10 s); hunt the NFS bug once NFS is enabled. Started a sub-agent to prepare kernel-NFS harness mode (config-kernelnfs/, config-prefix-kernelnfs/).
- 2026-12-12T04:49:53Z kernel-NFS mode prepared and validated locally (config-kernelnfs/, config-prefix-kernelnfs/; node tags …-77cc77d197b9 / …-40df446afb69). Waiting for the user to enable the guest NFS client.
- 2026-12-12T04:59:55Z budget reached; cancelled known-bug-3 and known-bug-4 (no slow recovery). Known bug not reproduced; check moot (must-have violations stand on current). Starting P11.
2026-12-12T05:17:06Z P11 doc-review: triaged 2 untriaged known-bug-3 failures (vtime 132.29 = lost REVOKE again; vtime 148.70 dropped-user login 11.2 s after DROP under PD clogs = lead, not counted) runs/triage-kb3-untriaged.md
2026-12-12T05:23:59Z P11 done: doc review pass 2 items fixed (132.29 verified via logs/kb3-timeline-132.txt; 148.70 margin corrected to ~0.2 s); check_links clean
