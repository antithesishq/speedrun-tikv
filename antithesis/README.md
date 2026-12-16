# LinkedIn TiDB stack under Antithesis

LinkedIn's topology, built from source at pinned refs: 1 HAProxy, 3 TiDB, 3 PD, 6 TiKV with 5
replicas of every region (PD `max-replicas = 5`), TiKV data on NFS (NFS-Ganesha server, fuse-nfs
clients), plus a hegel driver. Research and decisions: `scratchbook/` (deployment-topology.md,
tuning.md, surface.md, guarantees.md).

## Containers

| Container | Image | Role |
|---|---|---|
| `linkedin-tidb-haproxy` | `haproxy:2.8` (`config/haproxy.cfg`) | SUT (network faults only, one HAProxy) |
| `linkedin-tidb-tidb1..3` | `tidb-node/` over `tidb/` (pinned) | SUT |
| `linkedin-tidb-pd1..3` | `pd/` (pinned) | SUT |
| `linkedin-tidb-tikv1..6` | `tikv-node/` over `tikv/` (pinned) | SUT |
| `linkedin-tidb-nfs` | `nfs-server/` | SUT-side dependency (network faults, pause, throttle; never killed: tmpfs export) |
| `linkedin-tidb-driver` | `driver/` | driver: never faulted |

No client containers: MySQL clients keep only a session, so the driver speaks the protocol
itself (no stateful-clients pattern). No log forwarding or retroactive logging either: the
workload's guarantee checks run in the driver, and every SUT log goes to its container's stdout/stderr.

**Version pinning.** `tikv/`, `tidb/`, `pd/` build the SUT from source at `SUT_REF`
(instrumented). The TiKV and TiDB services run a thin node layer (`tikv-node/`, `tidb-node/`)
`FROM linkedin-tidb-<x>:${SUT_SHORT}` that only adds fuse-nfs and the entrypoint; it checks
`SUT_REF` against the base image's `SPEEDRUN_SUT_REF`. To run another version, change
`SUT_REF`, `SUT_SHORT` and the image tag of every SUT service together (pd: `SUT_REF` and tag).
Each SUT service also carries its toolchain as an explicit build arg (`RUST_TOOLCHAIN` on tikv,
`TOOLCHAIN_IMAGE` on pd and tidb; the node Dockerfiles accept and ignore it): v8.5.2 needs
`RUST_TOOLCHAIN=nightly-2023-12-28` and `TOOLCHAIN_IMAGE=golang:1.24.13-bookworm`.
Node tags are `<short ref>-<content hash>`; the driver tag is a content hash only
(`scripts/image-tags.sh`, `--write` to update compose).

**Process supervision.** Like TiUP's systemd units, `config/supervise.sh` restarts
`tikv-server`, `tidb-server` and `pd-server` 15 s after any exit and logs each exit. No compose
restart policies.

**NFS.** Every TiKV mounts `nfs://linkedin-tidb-nfs/export/tikv<k>` at `/data` (its whole
`data-dir`: RocksDB and raft-engine) and `/export/backup` at `/mnt/backup`; TiDB servers and the
driver mount `/export/backup` too, so `local:///mnt/backup` is the same storage everywhere (BR
requirement). The export is a 2 GiB tmpfs.

## The driver

Python, hegel (`hegeltest`), Antithesis Python SDK, PyMySQL (`driver/tidb_driver/`). One
concurrent state machine run forever; ~48 rules covering the surface in `scratchbook/surface.md`:

- **Transactions and data** (heaviest): bank transfers (pessimistic/optimistic, RR/RC, FOR UPDATE
  / NOWAIT / conditional update, async commit and 1PC on/off), audits (snapshot, read-only, stale
  and follower reads), kv writes/reads/deletes (point, batch, index, range, aggregates), large
  2PC transactions, savepoints, long-lived lock-holding transactions, prepared statements,
  AUTO_INCREMENT/AUTO_RANDOM, sequences, foreign keys, TTL.
- **Security**: CREATE/ALTER/RENAME/DROP USER, GRANT/REVOKE at global/db/table level, roles, and
  access as workload users on a drawn server (fresh login or existing session).
- **DDL**: create/drop/recover tables (incl. RANGE/HASH/LIST partitions), add/drop index, add/
  drop/modify column, partition add/drop/truncate/reorganize, views, ADMIN SHOW/CANCEL DDL JOBS,
  ADMIN CHECK TABLE, ANALYZE, SPLIT TABLE, with concurrent DML.
- **Operator actions** (each with a cooldown): log backup start/pause/resume/status/stop (br),
  full backup (SQL BACKUP or br) to `local:///mnt/backup`, sometimes cancelled mid-flight (KILL QUERY /
  KILL TIDB on the TiDB server, or Ctrl-C to br), RESTORE of `bkdb`, PD schedulers,
  PD config, region operators, PD leader resign/transfer, TiKV online config, TiDB rolling restart
  (`SHUTDOWN`), GC life time, KILL, cluster status.

Traffic goes through HAProxy, or (probability `target.direct`) straight to one TiDB server.
Assertions are mostly exploration assertions (`sometimes`/`reachable`); guarantee checks are
added one guarantee at a time (map: `scratchbook/assertion-map.json`). Guarantee 1 (revoked
access is denied) is checked in `sec_access` against the privilege model in
`tidb_driver/privcheck.py`: a new session that needs a privilege acknowledged as revoked (or a
dropped user's new login) must be refused, at once on the TiDB server that ran the revoke and
after 10 s on the others. Guarantee 4 (recovery) is
a quiescent check, the hegel invariant `recovery_check` (`tidb_driver/recovery.py`): with faults
paused it retries a small transaction through HAProxy and asserts it commits within 300 s
(paced by `cooldowns.recovery_check`). Its backup-path sibling, the invariant `backup_release_check`
(`tidb_driver/backup_release.py`), cancels running backups with faults paused and asserts that
every TiKV's backup threads and log-backup buffer return to their calm level within 300 s (TiKV
status-port metrics), that `br log` status/pause/resume complete within 300 s, and that a new full
backup completes within 600 s. Guarantee 2 (acknowledged commits survive) is checked
against a write history of the kv table (`tidb_driver/kvhist.py`: every write is an event with a
unique value, acked / maybe / in flight): every point or batch get in `kv_read` must return a
write not overwritten before the read started, and the quiescent hegel invariant
`durability_check` (`tidb_driver/durability.py`, paced by `cooldowns.durability_check`) reads
the whole table through tidb1..3 directly and HAProxy with faults paused and asserts the same. Guarantee 3
(snapshot isolation) is checked in `bank_audit` and `bank_transfer` (`tidb_driver/rules_data.py`):
transfers only move money and check the source balance in the transaction, so every audit
snapshot (any read style or replica mode) must sum to the bank's total with no negative balance,
a re-read in the same snapshot must see the same balances, and a transfer must read back its own
debit. Each operation's outcome is one line in
`$ANTITHESIS_OUTPUT_DIR/driver-ops.jsonl`. Setup: waits for PD/TiKV/TiDB, creates schema and
users, waits for HAProxy, starts log backup, reports setup complete, waits for `/workload-active`.

`br` comes from the SUT: `tidb1` copies its own `br` into the `tools` volume, which the driver
mounts read-only, so the driver always runs the `br` of the version under test.

**Focus knobs:** `SPEEDRUN_FOCUS=/focus/<profile>.json` (`driver/FOCUS.md`).

## Faults (speedrun's launcher parameters)

SUT: haproxy, tidb1-3, pd1-3, tikv1-6 (all fault types in the run loop), nfs (network, pause,
throttle; no termination). Driver: `linkedin-tidb-driver`, excluded from every fault. No disk
fault mounts.

## Build, validate, run locally

```sh
# pinned SUT images (slow; speedrun normally builds them)
docker build -f antithesis/tikv/Dockerfile antithesis/ --build-arg SUT_REF=<tikv sha> -t linkedin-tidb-tikv:<short>
# ... same for tidb/ and pd/
cd antithesis/config && docker compose build && cd ../..
snouty validate antithesis/config --timeout 15m
antithesis/scripts/local-run.sh 5                                   # broad
antithesis/scripts/local-run.sh 5 /focus-local/security-only.json   # with a focus profile
```

`scripts/local-run.sh` uses `local/docker-compose.coverage.yaml` (Go coverage builds of TiDB and
PD, coverage.py for the driver; TiKV keeps its instrumented image) and writes everything to
`scratchbook/logs/local-runs/<time>/`. Launching is speedrun's job (no launch script here).

## Kernel NFS mode

The TiKV and TiDB node entrypoints read `NFS_CLIENT`: `fuse` (default, fuse-nfs NFSv3, what
`config/` and `config-prefix/` run) or `kernel`, which mounts the same Ganesha exports with the
guest kernel's client: `mount -t nfs4 -o vers=4.1,hard,proto=tcp,timeo=600,retrans=2
linkedin-tidb-nfs:/export/<name>` (Ganesha's NFSv4 pseudo paths equal the export paths). If the
kernel lacks NFS (`No such device` / unknown filesystem type), the entrypoint logs
`NFS_CLIENT=kernel unavailable: <error>` and exits 3; it never falls back to fuse. The driver
still mounts the backup export with fuse-nfs.

`scripts/render-kernelnfs.sh` renders `config-kernelnfs/` (from `config/`) and
`config-prefix-kernelnfs/` (from `config-prefix/`; run `scripts/render-prefix.sh` first), adding
only `NFS_CLIENT: kernel` to tikv1-6 and tidb1-3. Same images and tags as the default configs.
Use these once the tenant's guest kernel has NFS_FS, NFS_V4 and NFS_V4_1
(`scratchbook/fault-needs.md`); today's guest kernel would fail them at startup.

## Backup-NFS mode

LinkedIn's bug is on the backup path (TiKV writing a backup to NFS, hanging when the NFS server
stops answering, holding memory after the backup is cancelled on the TiDB side). The TiKV node
entrypoint reads `NFS_DATA`: `nfs` (default) mounts `/export/tikv<k>` at `/data`; `local` keeps
`/data` on the container's own disk, so NFS carries only the backup export at `/mnt/backup`.

`scripts/render-backupnfs.sh` renders `config-backupnfs/` (from `config/`) and
`config-prefix-backupnfs/` (from `config-prefix/`), adding `NFS_CLIENT: kernel` to tikv1-6 and
tidb1-3, `NFS_DATA: local` to tikv1-6, and `SPEEDRUN_FOCUS: /focus/backup-nfs.json` to the
driver (128 MiB of bulk data in every full backup, full backups often, cancelled half the time).
Same images and tags as the source configs; launches need `custom.nfs.enable=true`. Guarantee 4's
backup release check (`tidb_driver/backup_release.py`, property
`scratchbook/properties/cancelled-backup-releases-tikv.md`) runs in every config.

## Known limits

- No SUT-side assertions yet (`patches/common/` is empty): the SUT images were built before
  this workload, and adding patches means rebuilding them.
- fuse-nfs (user-space NFSv3) stands in for the kernel NFS client the guest kernel lacks
  (`scratchbook/fault-needs.md`).
