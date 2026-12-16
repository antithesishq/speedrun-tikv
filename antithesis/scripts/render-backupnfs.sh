#!/bin/sh
# Render the backup-on-NFS variants of both configs (README "Backup-NFS mode"):
#   config/        -> config-backupnfs/
#   config-prefix/ -> config-prefix-backupnfs/   (run scripts/render-prefix.sh first)
# The only changes:
#   - NFS_CLIENT=kernel on tikv1-6 and tidb1-3 (kernel NFS client, nfs4 vers=4.1 hard, as in
#     config-kernelnfs/), used only for the backup export at /mnt/backup;
#   - NFS_DATA=local on tikv1-6: TiKV data stays on the container's disk;
#   - the driver runs the focus profile /focus/backup-nfs.json.
# Same images and tags as the source configs; build contexts stay relative (same directory depth).
set -eu
A=$(cd "$(dirname "$0")/.." && pwd)
for src in config config-prefix; do
  case "$src" in config) dst="$A/config-backupnfs";; *) dst="$A/config-prefix-backupnfs";; esac
  rm -rf "$dst"; mkdir -p "$dst"
  for f in "$A/$src"/*; do case "$(basename "$f")" in docker-compose.yaml|compose.*) ;; *) cp -r "$f" "$dst/";; esac; done
  { echo "# Rendered by scripts/render-backupnfs.sh from $src/: TiKV data local (NFS_DATA=local on tikv1-6);"
    echo "# kernel NFS (NFS_CLIENT=kernel on tikv1-6, tidb1-3) only for the backup export; focus backup-nfs."
    awk '
      /^  [a-z0-9]+:$/ { svc = $1; sub(":", "", svc) }
      { print }
      /^ +NODE_INDEX: "[0-9]+"$/ {
        ind = $0; sub(/NODE_INDEX.*/, "", ind)
        print ind "NFS_CLIENT: kernel"
        if (svc ~ /^tikv[1-6]$/) print ind "NFS_DATA: local"
      }
    ' "$A/$src/docker-compose.yaml" \
    | sed -E 's#^( +)SPEEDRUN_FOCUS: .*$#\1SPEEDRUN_FOCUS: /focus/backup-nfs.json#'
  } > "$dst/docker-compose.yaml"
  nk=$(grep -c 'NFS_CLIENT: kernel' "$dst/docker-compose.yaml")
  nd=$(grep -c 'NFS_DATA: local' "$dst/docker-compose.yaml")
  nf=$(grep -c 'SPEEDRUN_FOCUS: /focus/backup-nfs.json' "$dst/docker-compose.yaml")
  [ "$nk" = 9 ] && [ "$nd" = 6 ] && [ "$nf" = 1 ] \
    || { echo "render-backupnfs: $dst has $nk NFS_CLIENT (want 9), $nd NFS_DATA (want 6), $nf focus (want 1)" >&2; exit 1; }
  [ -f "$dst/focus/backup-nfs.json" ] || { echo "render-backupnfs: $dst/focus/backup-nfs.json missing" >&2; exit 1; }
  docker compose -f "$dst/docker-compose.yaml" config -q
  echo "rendered $dst (NFS_CLIENT=kernel x$nk, NFS_DATA=local x$nd, focus backup-nfs)"
done
