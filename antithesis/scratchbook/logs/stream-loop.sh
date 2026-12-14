#!/bin/sh
# Keep a run's property stream going: reconnect on drop until the run is no longer in progress.
R=$1; D=$(dirname "$0")
while :; do
  snouty --json runs stream "$R" >> "$D/stream-$R.ndjson" 2>> "$D/stream-$R.err"
  st=$(snouty --json runs show "$R" 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin).get("status"))' 2>/dev/null)
  [ "$st" = in_progress ] || [ -z "$st" ] || break
  sleep 15
done
