#!/bin/sh
# speedrun known-bug #5 (v8.5.2, kernel NFS client): hunt the NFS stall with nfs4 vers=4.1 hard mounts on tikv/tidb; same workload as iterate #3
cd /home/exedev/linkedin-tidb
snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=known-bug --param attrs.build=prefix --param attrs.ref=a150e456 \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=kernel-nfs \
  --param custom.nfs.enable=true \
  --param antithesis.performance_tier=turbo \
  --param "custom.exclude_from_faults=linkedin-tidb-driver" \
  --param "custom.include_for_node_pause=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_throttle=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_termination=linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param custom.clock_skip=true \
  --param custom.memory=20 \
  --config antithesis/config-prefix-kernelnfs \
  --duration 312 \
  --source "speedrun-linkedin-tidb-prefix" \
  --test-name "speedrun/linkedin-tidb/tidb@a150e456" \
  --description "speedrun known-bug #5 (v8.5.2, kernel NFS client): hunt the NFS stall that leaves TiKV unresponsive; nfs4 vers=4.1 hard mounts; same workload as iterate #3; full fault set incl. NFS server pause/throttle"
