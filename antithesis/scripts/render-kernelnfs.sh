#!/bin/sh
# Render the kernel-NFS variants of both configs (README "Kernel NFS mode"):
#   config/        -> config-kernelnfs/
#   config-prefix/ -> config-prefix-kernelnfs/   (run scripts/render-prefix.sh first)
# The only change: NFS_CLIENT=kernel on tikv1-6 and tidb1-3 (the services with NODE_INDEX), so
# their entrypoints mount with the kernel NFS client (nfs4, vers=4.1, hard) instead of fuse-nfs.
# Same images, same tags; build contexts stay relative (../tikv-node etc., same directory depth).
set -eu
A=$(cd "$(dirname "$0")/.." && pwd)
for src in config config-prefix; do
  dst="$A/$src-kernelnfs"
  rm -rf "$dst"; mkdir -p "$dst"
  for f in "$A/$src"/*; do case "$(basename "$f")" in docker-compose.yaml|compose.*) ;; *) cp -r "$f" "$dst/";; esac; done
  { echo "# Rendered by scripts/render-kernelnfs.sh from $src/: NFS_CLIENT=kernel on tikv1-6, tidb1-3."
    sed -E 's/^( +)NODE_INDEX: ("[0-9]+")$/\1NODE_INDEX: \2\n\1NFS_CLIENT: kernel/' "$A/$src/docker-compose.yaml"
  } > "$dst/docker-compose.yaml"
  n=$(grep -c 'NFS_CLIENT: kernel' "$dst/docker-compose.yaml")
  [ "$n" = 9 ] || { echo "render-kernelnfs: expected 9 NFS_CLIENT lines in $dst, got $n" >&2; exit 1; }
  docker compose -f "$dst/docker-compose.yaml" config -q
  echo "rendered $dst ($n services with NFS_CLIENT=kernel)"
done
