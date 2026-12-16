#!/bin/sh
# manual test: pause NFS once some TiKV's backup threads are allocating (TiKV writing a backup),
# keep it paused until the next backup release check reports its release verdict, then unpause.
n0=$(docker logs linkedin-tidb-driver 2>&1 | grep -c "released=")
alloc() { for k in 1 2 3 4 5 6; do docker exec linkedin-tidb-driver curl -s -m 1 http://linkedin-tidb-tikv$k:20180/metrics | awk '/^tikv_allocator_thread_allocation\{thread_name="(bkwkr|backup-io)",type="alloc"/{s+=$2} END{printf "%d ", s}'; done; }
# trigger: some TiKV's backup-thread alloc counter grew by >= 4 MiB since the previous scrape
prev=$(alloc)
while :; do cur=$(alloc); python3 -c "import sys; a=list(map(int,'$prev'.split())); b=list(map(int,'$cur'.split())); sys.exit(0 if any(y-x >= 4<<20 for x,y in zip(a,b)) else 1)" && break; prev=$cur; done
docker pause linkedin-tidb-nfs; echo "paused nfs at $(date -u +%T) (alloc $prev -> $cur)"
sleep 20; /tmp/claude-1000/s/338297755402/scratchpad/held.sh
until [ $(docker logs linkedin-tidb-driver 2>&1 | grep -c "released=") -gt $n0 ]; do sleep 5; done
echo "verdict at $(date -u +%T)"; /tmp/claude-1000/s/338297755402/scratchpad/held.sh
docker unpause linkedin-tidb-nfs; echo "unpaused at $(date -u +%T)"; sleep 30; /tmp/claude-1000/s/338297755402/scratchpad/held.sh
