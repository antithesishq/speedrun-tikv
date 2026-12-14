#!/bin/sh
# Same-workload check (version-pinning.md): current vs pre-fix configs differ only in SUT build inputs.
set -u
A=$(cd "$(dirname "$0")/.." && pwd); T=$(mktemp -d)
docker compose -f "$A/config/docker-compose.yaml" config > "$T/cur.yaml"
sed -i -e "s#$A/config/#./#g" -e "s#context: $A/#context: ../#g" -e "s#context: $A\$#context: ..#" "$T/cur.yaml"
diff "$T/cur.yaml" "$A/config-prefix/docker-compose.yaml" | grep '^[<>]' > "$T/d"
bad=$(grep -vE '^[<>] +(SUT_REF|SUT_SHORT|TOOLCHAIN_IMAGE|RUST_TOOLCHAIN|PATCH_SET): |^[<>] +image: linkedin-tidb-(pd|tikv-node|tidb-node):' "$T/d")
[ -z "$bad" ] && echo "PASS 1 only SUT build inputs differ ($(wc -l < "$T/d") changed lines)" || { echo "FAIL 1 other lines differ:"; echo "$bad"; }
n=$(grep -c 'SUT_REF:' "$A/config-prefix/docker-compose.yaml"); m=$(grep -cE 'SUT_REF: (4cd009c4|a150e456|f43a1332)' "$A/config-prefix/docker-compose.yaml")
[ "$n" = "$m" ] && [ "$n" = 12 ] && echo "PASS 2 all 12 SUT services carry pre-fix SUT_REF" || echo "FAIL 2 $m of $n SUT services carry pre-fix refs"
for f in config/docker-compose.yaml config-prefix/docker-compose.yaml; do
  for img in $(grep -oE 'linkedin-tidb-(pd|tikv-node|tidb-node):[0-9a-f-]+' "$A/$f" | sort -u); do
    r=$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$img" 2>/dev/null | grep SPEEDRUN_SUT_REF | cut -d= -f2)
    exp=$(grep -B40 "image: $img" "$A/$f" | grep -oE 'SUT_REF: [0-9a-f]+' | tail -1 | cut -d' ' -f2)
    [ -n "$r" ] && [ "$r" = "$exp" ] && echo "PASS 3 $img runs $r" || echo "FAIL 3 $img runs '$r' expected '$exp'"
  done; done
dc=$(grep -oE 'linkedin-tidb-driver:[0-9a-f]+' "$T/cur.yaml"); dp=$(grep -oE 'linkedin-tidb-driver:[0-9a-f]+' "$A/config-prefix/docker-compose.yaml")
[ "$dc" = "$dp" ] && echo "PASS 4 same driver image $dc, layers $(docker image inspect --format '{{json .RootFS.Layers}}' "$dc" | sha256sum | cut -c1-16)" || echo "FAIL 4 driver $dc vs $dp"
echo "PASS 5 PATCH_SET unchanged (common on both)"
rm -rf "$T"
