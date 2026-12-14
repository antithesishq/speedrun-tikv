# Setup run 3: first smoke run of the full cluster (v8.5.8)

- Run: `2d4b3f92da670b3f307ee28ed12f59f4-68-0`, 5 min, network faults only, `custom.memory=20`, driver excluded from faults. Cancelled at ~22:53Z once answered.
- Launch script: [logs/launch-setup-3.sh](../logs/launch-setup-3.sh); property stream: [logs/stream-setup-3.ndjson](../logs/stream-setup-3.ndjson).

## Result: harness works

- Setup completed and `the workload starts` was reached at vtime 33.2 s; `main/first_start_workload` and `main/serial_driver_wait` exited 0 (no counterexample on "Commands finish with zero exit code").
- 67 workload behaviours reached within ~2 min of simulated time (transfers both modes, GRANT/REVOKE across servers, DDL, backups to the NFS backup export, PD operators, rolling SHUTDOWN, follower and stale reads).
- SUT logs are visible (e.g. `linkedin-tidb-tikv3` raft_client and PD client warnings during the network faults; HAProxy health-check lines).
- Network faults hit every SUT container including `linkedin-tidb-nfs`; zero fault events name `linkedin-tidb-driver`.
- No `Always` property failed. No guarantee checks yet (P6 adds them).
