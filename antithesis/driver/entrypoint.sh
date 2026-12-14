#!/bin/sh
# Driver entrypoint: mount the NFS backup export at /mnt/backup (for br), then run the driver
# as this container's main process.
NFS_SERVER=${NFS_SERVER:-linkedin-tidb-nfs}
t0=$(date +%s)
until nc -z -w 2 "$NFS_SERVER" 2049 2>/dev/null; do sleep 2; done
while :; do
  if fuse-nfs -n "nfs://$NFS_SERVER/export/backup?version=3" -m /mnt/backup 2>&1 \
     && grep -qs ' /mnt/backup fuse' /proc/self/mounts; then
    echo "driver: mounted /export/backup at /mnt/backup"; break
  fi
  if [ $(( $(date +%s) - t0 )) -ge 120 ]; then echo "driver: FAILED to mount /export/backup"; break; fi
  sleep 2
done
mkdir -p /mnt/backup/log /mnt/backup/full 2>/dev/null || true
cd /driver
exec python -u -m tidb_driver.main
