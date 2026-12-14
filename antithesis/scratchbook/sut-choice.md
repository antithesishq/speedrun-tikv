# SUT choice: LinkedIn

**Decision:** the open-source TiDB stack itself (rank: customer's own software, candidate #0): `tidb-server`, `tikv-server`, `pd-server`, built from source with Antithesis coverage instrumentation, behind HAProxy, in LinkedIn's stated topology ([inputs.md](inputs.md)).

**Why it's recognizable to LinkedIn:** it *is* what LinkedIn runs: TiDB v8.5.2, in the shape their engineer described (HAProxy in front of 3 TiDB servers, 3 PD, 5 copies of the data on 6 TiKV nodes). Tharanga already contributes to PD upstream.

| Component | Repo | Known-issue version (`prefix`) | Current (`current`) |
|---|---|---|---|
| TiKV | https://github.com/tikv/tikv | v8.5.2 `a150e4569fda1c64763fda297f4e09775759de4a` | v8.5.8 `a1fdd6a59bb9c8a282c15677e1894501a52425cf` |
| TiDB | https://github.com/pingcap/tidb | v8.5.2 `f43a13324440f92209e2a9f04c0bbe9cf763978d` | v8.5.8 `8b857efa20363d50a8fa2ea7dd9809a85a61b115` |
| PD | https://github.com/tikv/pd | v8.5.2 `4cd009c4db3c15215341a96521dd53e53c55e5bd` | v8.5.8 `4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7` |

v8.5.8 (2026-08-27) is the newest patch of the 8.5 LTS line, the latest stable release LinkedIn could upgrade to (the GitHub "Latest" badge sits on v7.5.8 only because it was published later). The `v26.x` tags on tidb/pd are a different line and not used.

## Order of work (user's instruction, overrides speedrun's default known-bug timing)

1. Reproduce the known NFS issue on **v8.5.2** from the first run loop onwards, not after the budget is spent.
2. Then hunt on **v8.5.8**, while v8.5.2 runs continue if the issue hasn't reproduced.

## Gate

- Buildable in a container from public repos: yes (Apache-2.0). TiKV is a large Rust build (needs ~16 cores / tens of GB of disk; machine has 16 CPUs, 62 GB, 132 GB free).
- Topology: 13 SUT containers (1 HAProxy, 3 TiDB, 3 PD, 6 TiKV) plus 1 NFS server and the driver: well above speedrun's ~4-container target, chosen by the customer. Memory must be miniaturised (TiKV block cache, memory quotas).
- Covers the guarantees: all four.
- Known-bug check: the customer-reported NFS issue ([positive-control.md](positive-control.md), pending), which breaks [Guarantee 4](guarantees.md#guarantee-4) as written.
- Runs in Antithesis: depends on mounting NFS in the guest; being checked with a small probe run (`antithesis/nfs-probe/`).
- TiCDC: deferred by the user.

## Guarantees it can express

All four ([guarantees.md](guarantees.md)).
