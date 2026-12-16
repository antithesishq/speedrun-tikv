## Kernel NFS client in the guest, needed by the known bug (LinkedIn's NFS hang)
- Why: LinkedIn's TiKV data directories sit on a kernel NFS mount (a `hard` mount blocks threads in the kernel while the server is unreachable). The guest kernel (6.6.32, slim config) has no NFS client: `/proc/filesystems` lacks nfs/nfs4 and `mount -t nfs4` fails "No such device" (probe run ed717ec03cae8517a674ce89d59d2604-68-0). The missing kernel switches (NFS_FS, NFS_V4, NFS_V4_1) can be enabled for a tenant on request.
- Available in current launcher (simulation, tenant honey-whale): no
- Effect if missing: the harness uses a user-space NFS client over FUSE (fuse-nfs / libnfs, NFSv3) against NFS-Ganesha. It blocks I/O while the server is unreachable, as a hard mount does, but the blocking happens in a FUSE daemon, not in the kernel's NFS client, so the reproduction is a close stand-in rather than LinkedIn's exact stack.
- User told: 2026-12-11T20:42:37Z
- Prepared: config-kernelnfs/, config-prefix-kernelnfs/ (NFS_CLIENT=kernel, vers=4.1 hard). Validation 2026-12-12 on the local docker host (kernel 6.12, nfs/nfs4 built in): `snouty validate --timeout 6m config-prefix-kernelnfs` passed, all 15 node mounts kernel nfs4 vers=4.1 hard (logs/validate-prefix-kernelnfs.txt); default fuse `config/` still passes (logs/validate-fuse.txt); without kernel NFS the entrypoint prints `NFS_CLIENT=kernel unavailable: mount.nfs4: No such device` and exits 3 (shim test). Images tikv-node *-77cc77d197b9, tidb-node *-40df446afb69.

## Update 2026-12-16

- The kernel NFS client was enabled on the tenant on 2026-12-14 (`custom.nfs.enable=true`) and
  used by every second-round run (NFSv4.1; `hard`, then `soft`/`softerr` mounts).
- LinkedIn later said its NFS bug is on the backup path (TiKV writing backups to NFS), not the
  data directories; the "Why" above reflects what was known on 2026-12-11.
