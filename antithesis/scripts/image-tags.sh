#!/bin/sh
# Content hashes for the images this workload builds itself, and the tags compose must use.
#   scripts/image-tags.sh          print the expected tags, and FAIL if compose disagrees
#   scripts/image-tags.sh --write  rewrite the tags in config/docker-compose.yaml
# Hash = speedrun's workload-tag formula (version-pinning.md) over one image directory.
# The driver tag never depends on the SUT ref; node tags are <SUT short ref>-<hash>.
set -eu
A=$(cd "$(dirname "$0")/.." && pwd)
COMPOSE="$A/config/docker-compose.yaml"
h() {
  (cd "$A" && find "$@" -type f ! -path '*/.git/*' ! -path '*/__pycache__/*' ! -name '*.pyc' \
     ! -path '*/node_modules/*' ! -path '*/target/*' -print0 2>/dev/null | LC_ALL=C sort -z | xargs -0 sha256sum) \
   | sha256sum | cut -c1-12
}
NFS=$(h nfs-server); TIKV=$(h tikv-node); TIDB=$(h tidb-node); DRIVER=$(h driver)
echo "nfs-server: $NFS"; echo "tikv-node:  $TIKV"; echo "tidb-node:  $TIDB"; echo "driver:     $DRIVER"
if [ "${1:-}" = "--write" ]; then
  sed -i -E \
    -e "s#(image: linkedin-tidb-nfs:)[0-9a-f]+#\1$NFS#" \
    -e "s#(image: linkedin-tidb-tikv-node:[0-9a-f]{8}-)[0-9a-f]+#\1$TIKV#" \
    -e "s#(image: linkedin-tidb-tidb-node:[0-9a-f]{8}-)[0-9a-f]+#\1$TIDB#" \
    -e "s#(image: linkedin-tidb-driver:)[0-9a-f]+#\1$DRIVER#" "$COMPOSE"
  echo "updated $COMPOSE"
fi
bad=0
grep -q "image: linkedin-tidb-nfs:$NFS\$" "$COMPOSE" || { echo "MISMATCH nfs tag"; bad=1; }
[ "$(grep -c "image: linkedin-tidb-tikv-node:[0-9a-f]\{8\}-$TIKV\$" "$COMPOSE")" = 6 ] || { echo "MISMATCH tikv-node tag"; bad=1; }
[ "$(grep -c "image: linkedin-tidb-tidb-node:[0-9a-f]\{8\}-$TIDB\$" "$COMPOSE")" = 3 ] || { echo "MISMATCH tidb-node tag"; bad=1; }
grep -q "image: linkedin-tidb-driver:$DRIVER\$" "$COMPOSE" || { echo "MISMATCH driver tag"; bad=1; }
exit $bad
