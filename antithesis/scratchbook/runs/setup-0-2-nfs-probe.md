# NFS probe runs (setup-0, setup-1, setup-2)

| Run | Result |
|---|---|
| setup-0 `ed717ec03cae8517a674ce89d59d2604-68-0` | guest kernel 6.6.32 has no NFS client (`mount.nfs4: No such device`); fuse-nfs refused because Ganesha couldn't export an overlayfs directory |
| setup-1 `cbf0696d15507df47a1827b4dcb9ca65-68-0` (cancelled once answered) | tmpfs export; Ganesha still refused it: `vfs_lookup_path: Could not get handle for path /export, error Operation not permitted` (seccomp blocks `open_by_handle_at`) |
| setup-2 `f7a315ca777d71637b36f7c1d7c843cf-68-0` (cancelled once answered) | **works**: NFS server with `seccomp:unconfined`, `apparmor:unconfined`, `SYS_ADMIN`, `DAC_READ_SEARCH`; `fuse-nfs` NFSv3 mount; write, fsync, directory fsync, rename, read-back and fallocate all ok. Under Antithesis network faults, some timelines show I/O **hung** for the probe's 25 s timeout and ok again later: the hard-mount-like behaviour the known issue needs |

See [fault-needs.md](../fault-needs.md) for the missing kernel NFS client.
