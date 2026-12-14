#!/bin/sh
# speedrun iterate #3 (v8.5.8): all four guarantee checks (1 revoke, 2 durability, 3 snapshot isolation, 4 recovery); full fault set incl. node kill/pause/throttle and clock jumps
cd /home/exedev/linkedin-tidb
snouty --json launch \
  --launcher simulation \
  --param attrs.tool=speedrun --param attrs.customer=linkedin-tidb --param attrs.system=tidb \
  --param attrs.purpose=iterate --param attrs.build=current --param attrs.ref=a1fdd6a5 \
  --param attrs.plugin_version=0.3.0 --param attrs.focus=broad \
  --param antithesis.performance_tier=turbo \
  --param "custom.exclude_from_faults=linkedin-tidb-driver" \
  --param "custom.include_for_node_pause=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_throttle=linkedin-tidb-nfs linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param "custom.include_for_node_termination=linkedin-tidb-pd1 linkedin-tidb-pd2 linkedin-tidb-pd3 linkedin-tidb-tikv1 linkedin-tidb-tikv2 linkedin-tidb-tikv3 linkedin-tidb-tikv4 linkedin-tidb-tikv5 linkedin-tidb-tikv6 linkedin-tidb-tidb1 linkedin-tidb-tidb2 linkedin-tidb-tidb3" \
  --param custom.clock_skip=true \
  --param custom.memory=20 \
  --config antithesis/config \
  --duration 312 \
  --source "speedrun-linkedin-tidb-current" \
  --test-name "speedrun/linkedin-tidb/tidb@a1fdd6a5" \
  --description "speedrun iterate #3 (v8.5.8): all four guarantee checks (1 revoke, 2 durability, 3 snapshot isolation, 4 recovery); full fault set incl. node kill/pause/throttle and clock jumps"
