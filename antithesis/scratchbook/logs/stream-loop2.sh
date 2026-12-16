#!/bin/sh
# Keep a run's property stream going until the run reaches a terminal status.
R=$1; D=$(dirname "$0")
while :; do
  snouty --json runs stream "$R" >> "$D/stream-$R.ndjson" 2>> "$D/stream-$R.err"
  st=$(snouty --json runs show "$R" 2>/dev/null | python3 -c 'import json,sys;t=sys.stdin.read();print(json.loads(t[t.index("{"):]).get("status"))' 2>/dev/null)
  case "$st" in completed|cancelled|incomplete|failed|error) break;; esac
  sleep 30
done
