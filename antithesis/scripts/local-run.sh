#!/usr/bin/env bash
# Local loop (plugin references/workload/local-loop.md): run the whole stack with the coverage
# builds, start the workload, let it run, stop it, and collect the evidence.
#
#   scripts/local-run.sh [minutes] [focus-profile]
#     minutes        how long the workload runs after setup complete (default 5)
#     focus-profile  optional path INSIDE the driver container, e.g.
#                    /focus-local/security-only.json (antithesis/local/focus/) or
#                    /focus/<name>.json (antithesis/config/focus/)
#
# Output: antithesis/scratchbook/logs/local-runs/<UTC time>/ with sdk*.jsonl (assertions),
# driver-ops.jsonl (the model's op log), every container's log, docker stats, NFS usage,
# Go coverage (go tool covdata) for tidb/pd, coverage.py for the driver, and unmet.txt (the
# assertions that would fail in a run, from the plugin's jq filter).
# Needs the pinned SUT images (linkedin-tidb-{tikv,tidb,pd}:<short ref>); builds them if missing.
set -euo pipefail
A=$(cd "$(dirname "$0")/.." && pwd)
MIN=${1:-5}
FOCUS=${2:-}
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$A/scratchbook/logs/local-runs/$TS"
mkdir -p "$OUT"
cd "$A/config"
export COMPOSE_FILE=docker-compose.yaml:../local/docker-compose.coverage.yaml
export SPEEDRUN_FOCUS="$FOCUS"

# 1. Pinned SUT base images (normally built by speedrun; slow, especially TiKV).
for spec in tikv:a1fdd6a59bb9c8a282c15677e1894501a52425cf:https://github.com/tikv/tikv \
            tidb:8b857efa20363d50a8fa2ea7dd9809a85a61b115:https://github.com/pingcap/tidb \
            pd:4ecadf2f59e4fa04fe0e611c6d7808e8b1806ce7:https://github.com/tikv/pd; do
  name=${spec%%:*}; rest=${spec#*:}; ref=${rest%%:*}; repo=${rest#*:}
  if ! docker image inspect "linkedin-tidb-$name:${ref:0:8}" >/dev/null 2>&1; then
    echo "building pinned linkedin-tidb-$name:${ref:0:8} (slow)"
    docker build -f "$A/$name/Dockerfile" "$A" --build-arg SUT_REPO="$repo" --build-arg SUT_REF="$ref" \
      -t "linkedin-tidb-$name:${ref:0:8}" > "$OUT/build-$name.txt" 2>&1
  fi
done
"$A/scripts/image-tags.sh" --write > "$OUT/image-tags.txt"
drv=$(sed -n 's/^ *image: \(linkedin-tidb-driver:[0-9a-f]*\)$/\1/p' docker-compose.yaml)
sed -i -E "s#BASE_IMAGE: linkedin-tidb-driver:[0-9a-f]+#BASE_IMAGE: $drv#" ../local/docker-compose.coverage.yaml

# 2. Build the workload images and coverage overrides; start from scratch.
# Services sharing an image tag (tidb1..3, tikv1..6, pd1..3) race when built in parallel; build
# one of each first, then the rest are cache hits.
docker compose -f docker-compose.yaml build nfs pd1 tikv1 tidb1 driver > "$OUT/build.txt" 2>&1
docker compose -f docker-compose.yaml build >> "$OUT/build.txt" 2>&1
docker compose build pd1 tidb1 driver > "$OUT/build-coverage.txt" 2>&1
docker compose build >> "$OUT/build-coverage.txt" 2>&1
docker compose down -v --remove-orphans > /dev/null 2>&1 || true
docker compose up -d
docker compose exec -T driver /opt/antithesis/test/v1/main/first_start_workload

# 3. Wait for setup complete (up to 15 min), then run.
echo "waiting for setup complete"
timeout 900 sh -c 'until docker compose exec -T driver grep -qs antithesis_setup /tmp/sdk.jsonl; do sleep 5; done' \
  || { echo "setup did not complete"; docker compose logs driver > "$OUT/driver.log" 2>&1; exit 1; }
echo "setup complete; running for $MIN min"
end=$(( $(date +%s) + MIN * 60 ))
while [ "$(date +%s)" -lt "$end" ]; do
  sleep 60
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}' >> "$OUT/docker-stats.txt" 2>&1 || true
  echo "--- $(date -u +%T)" >> "$OUT/docker-stats.txt"
  docker compose exec -T nfs df -h /export >> "$OUT/nfs-df.txt" 2>&1 || true
done
docker compose exec -T nfs du -sh /export/tikv1 /export/tikv2 /export/backup > "$OUT/nfs-du.txt" 2>&1 || true

# 4. Debug tools exist in each image.
{
  docker compose exec -T driver sh -c 'jq --version; curl --version | head -1; mysql --version; /tools/br --version | head -2'
  docker compose exec -T tikv1 sh -c 'jq --version; tikv-ctl --version | head -2'
  docker compose exec -T tidb1 sh -c 'jq --version; mysql --version'
  docker compose exec -T pd1 sh -c 'curl --version | head -1'
} > "$OUT/debug-tools.txt" 2>&1 || true

# 5. Collect, stop cleanly (coverage is written on exit), copy coverage out.
docker compose cp driver:/tmp/sdk.jsonl "$OUT/sdk.jsonl"
docker compose cp driver:/tmp/out/driver-ops.jsonl "$OUT/driver-ops.jsonl" || true
docker compose stop -t 60
for s in $(docker compose config --services); do docker compose logs --no-color "$s" > "$OUT/log-$s.txt" 2>&1; done
docker compose ps -a > "$OUT/ps.txt"
grep -h "supervise\[" "$OUT"/log-*.txt > "$OUT/supervisor-events.txt" || true
for n in tidb pd; do
  docker run --rm -v "linkedin-tidb_cov-$n":/gocover:ro -v "$OUT":/out golang:1.25.12-bookworm sh -c "
    go tool covdata percent -i=/gocover > /out/cov-$n-percent.txt 2>&1
    go tool covdata func -i=/gocover > /out/cov-$n-func.txt 2>&1" || true
done
docker run --rm -v linkedin-tidb_coverage:/coverage -v "$OUT":/out --entrypoint sh linkedin-tidb-driver-cover:local -c '
  cd /coverage/driver && coverage combine --data-file=/coverage/driver/.coverage >/dev/null 2>&1;
  coverage report -m --data-file=/coverage/driver/.coverage > /out/cov-driver.txt 2>&1' || true

# 6. Assertions that would fail in a run (plugin local-loop.md).
jq -rs '[.[].antithesis_assert // empty] | group_by(.message)[]
  | select(if .[0].assert_type == "sometimes" then any(.hit and .condition) | not
           else any(.hit and (.condition | not)) or (.[0].must_hit and (any(.hit) | not)) end)
  | "\(.[0].display_type)\t\(.[0].message)"' "$OUT"/sdk*.jsonl > "$OUT/unmet.txt" || true
jq -r 'select(.op) | "\(.op) \(.outcome // .status // "-")"' "$OUT/driver-ops.jsonl" 2>/dev/null \
  | sort | uniq -c | sort -rn > "$OUT/op-outcomes.txt" || true
# 7. Remove the containers and volumes (coverage is already extracted) so the next run or
# `snouty validate` starts from a clean project.
docker compose down -v --remove-orphans > /dev/null 2>&1 || true
echo "done: $OUT"
echo "unmet assertions: $(wc -l < "$OUT/unmet.txt")"
