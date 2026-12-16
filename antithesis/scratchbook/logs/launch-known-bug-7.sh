#!/bin/sh
# speedrun known-bug #7 (v8.5.2, backup path on NFS, SOFT mounts: soft on tikv1-3/tidb1-2, softerr on tikv4-6/tidb3, timeo=20 retrans=2 so an NFS outage of ~12 s returns an error instead of blocking): hunt LinkedIn's bug (TiKV hangs writing a backup to an unresponsive NFS server and holds memory after the backup is cancelled on the TiDB side).
# TiKV data local; kernel NFS (nfs4 vers=4.1 hard) only for the backup export; focus backup-nfs (frequent full backups of 128 MiB, cancelled half the time; log backup running).
# Node termination excludes the TiKVs (plus nfs and haproxy): stopping a container stuck in kernel NFS I/O never completes and the platform doesn't restart it (known-bug-5b), a harness artifact that would hide or fake the hang. TiKV stays in node pause and throttle.
cd /home/exedev/linkedin-tidb
snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=known-bug --param attrs.build=prefix --param attrs.ref=a150e456 \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=backup-nfs-soft \
  --param custom.nfs.enable=true \
  --param antithesis.performance_tier=turbo \
  --param "custom.exclude_from_faults=linkedin-tidb-driver" \
  --param "custom.include_for_node_pause=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_throttle=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_termination=linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param custom.clock_skip=true \
  --param custom.memory=20 \
  --config antithesis/config-prefix-backupnfs-soft \
  --duration 312 \
  --source "speedrun-linkedin-tidb-prefix" \
  --test-name "speedrun/linkedin-tidb/tidb@a150e456" \
  --description "speedrun known-bug #7 (v8.5.2, backup path on NFS): TiKV data local, kernel NFS only for backups; full backups cancelled on the TiDB side / br Ctrl-C; backup release check (Guarantee 4); full fault set incl. NFS server pause/throttle; no TiKV termination; backup mount soft/softerr timeo=20 retrans=2"
