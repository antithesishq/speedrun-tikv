#!/bin/sh
# Render the soft-mount variant of the backup-on-NFS configs (run scripts/render-backupnfs.sh first):
#   config-backupnfs/        -> config-backupnfs-soft/
#   config-prefix-backupnfs/ -> config-prefix-backupnfs-soft/
# The only change: NFS_MOUNT_OPTS on the kernel-NFS backup mount, so an unresponsive NFS server
# returns an error to TiKV/TiDB instead of blocking forever (hard). Two flavours, to cover both
# error paths: soft (EIO) on tikv1-3, tidb1-2; softerr (ETIMEDOUT) on tikv4-6, tidb3.
# timeo=20 (2 s), retrans=2: a request fails after roughly 2+4+6 = 12 s without a reply, inside
# the range of the NFS server pauses, throttles and partitions Antithesis injects.
set -eu
A=$(cd "$(dirname "$0")/.." && pwd)
SOFT="soft,timeo=20,retrans=2"; SOFTERR="softerr,timeo=20,retrans=2"
for src in config-backupnfs config-prefix-backupnfs; do
  dst="$A/$src-soft"; rm -rf "$dst"; mkdir -p "$dst"
  for f in "$A/$src"/*; do case "$(basename "$f")" in docker-compose.yaml) ;; *) cp -r "$f" "$dst/";; esac; done
  { echo "# Rendered by scripts/render-backupnfs-soft.sh from $src/: backup mount $SOFT on tikv1-3,tidb1-2; $SOFTERR on tikv4-6,tidb3."
    awk -v soft="$SOFT" -v softerr="$SOFTERR" '
      /^  [a-z0-9]+:$/ { svc = $1; sub(":", "", svc) }
      { print }
      /^ +NFS_CLIENT: kernel$/ {
        ind = $0; sub(/NFS_CLIENT.*/, "", ind)
        o = (svc ~ /^(tikv[4-6]|tidb3)$/) ? softerr : soft
        print ind "NFS_MOUNT_OPTS: " o
      }
    ' "$A/$src/docker-compose.yaml"
  } > "$dst/docker-compose.yaml"
  ns=$(grep -c "NFS_MOUNT_OPTS: $SOFT\$" "$dst/docker-compose.yaml")
  ne=$(grep -c "NFS_MOUNT_OPTS: $SOFTERR\$" "$dst/docker-compose.yaml")
  [ "$ns" = 5 ] && [ "$ne" = 4 ] || { echo "render-backupnfs-soft: $dst has $ns soft (want 5), $ne softerr (want 4)" >&2; exit 1; }
  docker compose -f "$dst/docker-compose.yaml" config -q
  echo "rendered $dst (soft x$ns, softerr x$ne)"
done
