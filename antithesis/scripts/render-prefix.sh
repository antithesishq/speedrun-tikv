#!/bin/sh
# Render antithesis/config-prefix/ from config/ + the pre-fix override (version-pinning.md, P7).
set -eu
A=$(cd "$(dirname "$0")/.." && pwd)
TIKVH=$(sh "$A/scripts/image-tags.sh" 2>/dev/null | awk '/^tikv-node:/{print $2}')
TIDBH=$(sh "$A/scripts/image-tags.sh" 2>/dev/null | awk '/^tidb-node:/{print $2}')
T=$(mktemp -d); sed -e "s/TIKVH/$TIKVH/" -e "s/TIDBH/$TIDBH/" "$A/config/compose.prefix.override.tmpl.yaml" > "$T/override.yaml"
rm -rf "$A/config-prefix"; mkdir -p "$A/config-prefix"
docker compose -f "$A/config/docker-compose.yaml" -f "$T/override.yaml" config > "$A/config-prefix/docker-compose.yaml"
# compose config makes paths absolute: make them relative to config-prefix/ again
sed -i -e "s#$A/config/#./#g" -e "s#source: $A/config\$#source: .#" -e "s#context: $A/#context: ../#g" -e "s#context: $A\$#context: ..#" "$A/config-prefix/docker-compose.yaml"
for f in "$A"/config/*; do case "$(basename "$f")" in docker-compose.yaml|compose.*) ;; *) cp -r "$f" "$A/config-prefix/";; esac; done
rm -rf "$T"; echo "rendered $A/config-prefix (tikv-node $TIKVH, tidb-node $TIDBH)"
