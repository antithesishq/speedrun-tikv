#!/bin/sh
# TiDB node entrypoint: mount the NFS backup export, publish br, run tidb-server supervised.
#   NODE_INDEX   k in 1..3 (hostname linkedin-tidb-tidb<k>)
#   NFS_SERVER   NFS server host (default linkedin-tidb-nfs)
#   NFS_MOUNT_OPTS  kernel client only: recovery options after vers=4.1,proto=tcp
#                (default hard,timeo=600,retrans=2; e.g. soft,timeo=20,retrans=2 or softerr,...)
#   NFS_CLIENT   fuse (default): fuse-nfs, NFSv3 over FUSE
#                kernel: the guest kernel's NFS client, mount -t nfs4 -o vers=4.1,hard,...
#                (needs NFS_FS/NFS_V4/NFS_V4_1 in the kernel; exits loudly if missing, never
#                falls back to fuse)
#   PUBLISH_BR   if set, copy /usr/local/bin/br to /tools/br (a volume the driver mounts), so the
#                driver's operator actions run the br that matches this SUT version
# Extra arguments are passed to tidb-server.
set -u
NFS_SERVER=${NFS_SERVER:-linkedin-tidb-nfs}
NFS_CLIENT=${NFS_CLIENT:-fuse}
NFS_MOUNT_OPTS=${NFS_MOUNT_OPTS:-hard,timeo=600,retrans=2}
k=${NODE_INDEX:?NODE_INDEX must be set}

log() { echo "tidb-node[$k]: $*"; }

wait_port() {
  i=0
  until nc -z -w 2 "$NFS_SERVER" 2049 2>/dev/null; do
    i=$((i+1)); [ $((i % 15)) -eq 1 ] && log "waiting for $NFS_SERVER:2049"
    sleep 2
  done
  log "$NFS_SERVER:2049 is reachable"
}

mount_nfs_fuse() {
  exp=$1; mnt=$2; t0=$(date +%s)
  mkdir -p "$mnt"
  while :; do
    if grep -qs " $mnt fuse" /proc/self/mounts; then fusermount -u -z "$mnt" 2>/dev/null || umount -l "$mnt" 2>/dev/null; fi
    if fuse-nfs -n "nfs://$NFS_SERVER$exp?version=3" -m "$mnt" 2>&1; then
      if grep -qs " $mnt fuse" /proc/self/mounts; then log "mounted $exp at $mnt"; return 0; fi
    fi
    now=$(date +%s)
    if [ $((now - t0)) -ge 120 ]; then log "FAILED to mount $exp at $mnt after 120 s"; return 1; fi
    log "mount of $exp at $mnt failed; retrying in 2 s"
    sleep 2
  done
}

# mount_nfs_kernel <export> <mountpoint>: kernel NFSv4.1 client, hard mount (the Linux default:
# I/O blocks while the server is unreachable). Ganesha's NFSv4 pseudo path equals the export path.
# Same retry loop as fuse; an unsupported filesystem type is fatal at once.
mount_nfs_kernel() {
  exp=$1; mnt=$2; t0=$(date +%s)
  mkdir -p "$mnt"
  while :; do
    if grep -qs " $mnt nfs" /proc/self/mounts; then umount -l "$mnt" 2>/dev/null; fi
    if out=$(mount -t nfs4 -o "vers=4.1,proto=tcp,$NFS_MOUNT_OPTS" "$NFS_SERVER:$exp" "$mnt" 2>&1); then
      if grep -qs " $mnt nfs4" /proc/self/mounts; then log "mounted $exp at $mnt (kernel nfs4 vers=4.1 $NFS_MOUNT_OPTS): $(grep " $mnt nfs4" /proc/self/mounts)"; return 0; fi
    fi
    [ -n "$out" ] && echo "$out"
    case "$out" in
      *"No such device"*|*"unknown filesystem type"*|*"not supported by the kernel"*)
        log "NFS_CLIENT=kernel unavailable: $out (/proc/filesystems nfs entries: $(grep -o 'nfs[0-9]*$' /proc/filesystems | tr '\n' ' '))"
        echo "NFS_CLIENT=kernel unavailable: $out" >&2
        exit 3;;
    esac
    now=$(date +%s)
    if [ $((now - t0)) -ge 120 ]; then log "FAILED to mount $exp at $mnt after 120 s"; return 1; fi
    log "mount of $exp at $mnt failed; retrying in 2 s"
    sleep 2
  done
}

mount_nfs() {
  case "$NFS_CLIENT" in
    fuse) mount_nfs_fuse "$@";;
    kernel) mount_nfs_kernel "$@";;
    *) log "unknown NFS_CLIENT=$NFS_CLIENT (want fuse or kernel)"; exit 2;;
  esac
}

if [ -n "${PUBLISH_BR:-}" ] && [ -d /tools ]; then
  cp /usr/local/bin/br /tools/br.tmp && chmod 0755 /tools/br.tmp && mv -f /tools/br.tmp /tools/br \
    && log "published br ($SPEEDRUN_SUT_REF) to /tools/br"
fi

wait_port
mount_nfs /export/backup /mnt/backup || exit 1

exec /bin/sh /usr/local/bin/supervise.sh tidb-server /usr/local/bin/tidb-server \
  --store tikv \
  --path linkedin-tidb-pd1:2379,linkedin-tidb-pd2:2379,linkedin-tidb-pd3:2379 \
  --host 0.0.0.0 -P 4000 --status 10080 \
  --advertise-address "linkedin-tidb-tidb$k" \
  --config /config/tidb.toml \
  "$@"
