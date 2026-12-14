#!/bin/sh
# Process supervisor for the SUT servers, standing in for TiUP's systemd units (Restart=always,
# RestartSec=15s). Usage: supervise.sh <name> <command> [args...]
# Runs the command; when it exits, for any reason, logs the exit status and restarts it 15 s
# later. SIGTERM/SIGINT are passed on to the server, and the supervisor then exits, so
# `docker stop` shuts the server down cleanly.
name=$1; shift
child=0
stopping=0
on_term() {
  stopping=1
  echo "supervise[$name]: received stop signal; stopping pid $child"
  if [ "$child" -ne 0 ]; then kill -TERM "$child" 2>/dev/null; wait "$child"; fi
  echo "supervise[$name]: stopped"
  exit 0
}
trap on_term TERM INT
n=0
while :; do
  n=$((n+1))
  echo "supervise[$name]: starting (start #$n)"
  "$@" &
  child=$!
  wait "$child"
  rc=$?
  [ "$stopping" -eq 1 ] && exit 0
  echo "supervise[$name]: exited with status $rc (start #$n); restarting in 15 s"
  child=0
  sleep 15 &
  wait $!
done
