#!/bin/sh
# backup-NFS probe (v8.5.2): TiKV data local, kernel NFS (nfs4 vers=4.1 hard) only for the backup export; setup only (bulk data load, log backup start, TiKV backup baseline)
cd /home/exedev/linkedin-tidb
snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=setup --param attrs.build=prefix --param attrs.ref=a150e456 \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=backup-nfs \
  --param custom.nfs.enable=true \
  --param "custom.exclude_from_faults=linkedin-tidb-driver" \
  --param custom.memory=20 \
  --config antithesis/config-prefix-backupnfs \
  --duration 10 \
  --source "speedrun-linkedin-tidb-prefix" \
  --test-name "speedrun/linkedin-tidb/tidb@a150e456" \
  --description "speedrun backup-NFS probe (v8.5.2): TiKV data local, kernel NFS only for /mnt/backup; setup and mounts only"
