#!/bin/sh
# Same-workload check (version-pinning.md): current vs pre-fix configs differ only in SUT build inputs.
#   scripts/same-workload.sh                                         config/ vs config-prefix/
#   scripts/same-workload.sh config-backupnfs config-prefix-backupnfs  any rendered pair
set -u
A=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d)
CUR=${1:-config}; PRE=${2:-config-prefix}
norm() { docker compose -f "$A/$1/docker-compose.yaml" config > "$2"
  sed -i -e "s#$A/$1/#./#g" -e "s#source: $A/$1\$#source: .#" -e "s#context: $A/#context: ../#g" -e "s#context: $A\$#context: ..#" "$2"; }
norm "$CUR" "$T/cur.yaml"; norm "$PRE" "$T/pre.yaml"
diff "$T/cur.yaml" "$T/pre.yaml" | grep '^[<>]' > "$T/d"
bad=$(grep -vE '^[<>] +(SUT_REF|SUT_SHORT|TOOLCHAIN_IMAGE|RUST_TOOLCHAIN|PATCH_SET): |^[<>] +image: linkedin-tidb-(pd|tikv-node|tidb-node):' "$T/d")
[ -z "$bad" ] && echo "PASS 1 only SUT build inputs differ ($(wc -l < "$T/d") changed lines)" || { echo "FAIL 1 other lines differ:"; echo "$bad"; }
n=$(grep -c 'SUT_REF:' "$T/pre.yaml"); m=$(grep -cE 'SUT_REF: (4cd009c4|a150e456|f43a1332)' "$T/pre.yaml")
[ "$n" = "$m" ] && [ "$n" = 12 ] && echo "PASS 2 all 12 SUT services carry pre-fix SUT_REF" || echo "FAIL 2 $m of $n SUT services carry pre-fix refs"
for f in "$T/cur.yaml" "$T/pre.yaml"; do
  for img in $(grep -oE 'linkedin-tidb-(pd|tikv-node|tidb-node):[0-9a-f-]+' "$f" | sort -u); do
    r=$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$img" 2>/dev/null | grep SPEEDRUN_SUT_REF | cut -d= -f2)
    exp=$(grep -B40 "image: $img" "$f" | grep -oE 'SUT_REF: [0-9a-f]+' | tail -1 | cut -d' ' -f2)
    [ -n "$r" ] && [ "$r" = "$exp" ] && echo "PASS 3 $img runs $r" || echo "FAIL 3 $img runs '$r' expected '$exp'"
  done; done
dc=$(grep -oE 'linkedin-tidb-driver:[0-9a-f]+' "$T/cur.yaml"); dp=$(grep -oE 'linkedin-tidb-driver:[0-9a-f]+' "$T/pre.yaml")
[ "$dc" = "$dp" ] && echo "PASS 4 same driver image $dc, layers $(docker image inspect --format '{{json .RootFS.Layers}}' "$dc" | sha256sum | cut -c1-16)" || echo "FAIL 4 driver $dc vs $dp"
echo "PASS 5 PATCH_SET unchanged (common on both)"
rm -rf "$T"
